"""Linked and pending WorkBoard attempt reconciliation and workflow readback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
from typing import Any, Mapping, cast

from sqlalchemy import and_, func, or_
from sqlmodel import col, select

from config.settings import settings
from src.artifacts.registry import artifact_id_for
from src.db.engine import get_session
from src.db.models import (
    Goal,
    WorkBoardAttempt,
    WorkBoardInputArtifact,
    WorkBoardLink,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.guardian.goal_snapshot_to_file import CAPABILITY_ID as GOAL_SNAPSHOT_CAPABILITY
from src.utils.clock import get_clock
from src.work_board.authored_packages import is_authored, is_tool_package
from src.work_board.dispatcher_contracts import (
    DISPATCH_PASS_LIMIT,
    DISPATCHER_PRINCIPAL,
    DISPATCHER_SERVICE,
    DISPATCHER_SESSION,
    REGISTERED_CAPABILITIES,
    TypedInputError,
    _BOARD_DRAFT_CAPABILITIES,
    _NOT_ADOPTED_SUMMARY,
    _SHA256,
    _WorkBoardDispatcherBase,
    _as_list,
    _as_mapping,
    _board_attempt_uuid,
    _browser_verified_artifact_reference,
    _github_approval_block_projection,
    _lease,
    _load_json_mapping,
    _mapping_field,
    _now,
    _refused_draft_detail,
    _repair_approval_resume_recovery_ready,
    _resolve_approval_repository,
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
from src.workflows.job_runtime import (
    DurableJobError,
    DurableJobIdempotencyConflict,
    DurableJobLeaseError,
    UNCERTAIN_EXTERNAL_EFFECT_STATUSES,
    _job_has_unsafe_effects,
    _terminal_remote_settlement_effect,
)

logger = logging.getLogger("src.work_board.dispatcher")


class DispatcherReconciliationMixin(_WorkBoardDispatcherBase):
    """Linked and pending attempt reconciliation, workflow readback, and expired finance recovery."""

    async def _reconcile_linked_failure(
        self,
        claim: BoardDispatchClaim,
        workflow_run_id: str,
    ) -> bool:
        """Reconcile a linked root before deciding what the board may show.

        A durable admission can outlive the coroutine that admitted it.  A
        caller exception therefore cannot directly turn the board attempt
        into a terminal block: the durable root may still be queued/running or
        may already have produced a verified terminal result.  This helper
        reads the current root and uses the same conservative rules as restart
        recovery before projecting a board status.
        """

        try:
            current = await self._refresh_claim(claim)
            if current.task.capability_id == "agent.task.v1" and current.attempt.cancel_requested_at is not None:
                try:
                    if self.general_tasks is not None:
                        await self.general_tasks.observe_native_cancellation(self.jobs, workflow_run_id)
                    from src.workflows.general_task_guard import read_general_task_native_cancel
                    async with self.session_provider() as db:
                        read_general_task_native_cancel(await self.jobs._fetch(db, workflow_run_id),
                            await db.get(WorkBoardTask, current.task.task_id),
                            await db.get(WorkBoardAttempt, current.attempt.attempt_id))
                except Exception as exc:
                    logger.info("native cancellation retains Unknown recovery: %s", type(exc).__name__)
                return True
            projection = await self.jobs.get_job(workflow_run_id)
            if not isinstance(projection, Mapping):
                await self._project_blocked(current, "unknown_effect", "reconcile_admission_binding")
                return True
            status = _status(projection)
            effects = _as_list(projection.get("effects"))
            uncertain = status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES or any(
                isinstance(effect, Mapping)
                and _status(effect.get("status")) in {"unknown", "intent", "dispatched"}
                for effect in effects
            )
            if uncertain:
                await self._project_blocked(current, "unknown_effect", "reconcile_external_effect")
                return True

            # Accepted and queued roots are safe to leave Running on the board;
            # the next managed pass will resume them through the exact binding.
            if status in {"accepted", "queued"}:
                return True

            if status == "running":
                lease = _as_mapping(projection.get("lease"))
                expires_at = lease.get("expires_at")
                lease_expired = True
                if expires_at:
                    try:
                        expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                        if expiry.tzinfo is None:
                            expiry = expiry.replace(tzinfo=timezone.utc)
                        lease_expired = expiry <= self.now()
                    except (TypeError, ValueError):
                        lease_expired = True
                if not lease_expired:
                    # The authoritative worker still owns the run. Keep the
                    # board Running instead of presenting a contradictory
                    # blocked projection while that worker continues.
                    return True
                recover = getattr(self.jobs, "recover_stale_job", None)
                if recover is None:
                    await self._project_blocked(current, "unknown_effect", "reconcile_external_effect")
                    return True
                projection = await recover(workflow_run_id, now=self.now())
                status = _status(projection)
                if status in {"accepted", "queued", "running"}:
                    return True

            if (
                _text(current.task.capability_id) == "work.github-followthrough.v1"
                and status == "awaiting_approval"
            ):
                projection, approval_outcome = await self._resume_github_followthrough(
                    current.task,
                    current.attempt,
                    workflow_run_id,
                    projection,
                )
                status = _status(projection)
                if approval_outcome.get("status") == "awaiting_approval":
                    return True
                if approval_outcome.get("unknown_effect") or status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES:
                    await self._project(
                        current.task,
                        current.attempt,
                        board_revision=current.task.task_revision,
                        status=WorkBoardStatus.blocked,
                        outcome="unknown_effect",
                        block_kind="unknown_effect",
                        block_reason=str(approval_outcome.get("reason_code") or "reconcile_external_effect"),
                        result_refs=[
                            {
                                "job_id": workflow_run_id,
                                "workflow_run_id": workflow_run_id,
                                "status": "unknown",
                                "reason_code": approval_outcome.get("reason_code") or "reconcile_external_effect",
                                "recovery_action": "reconcile_external_effect",
                            }
                        ],
                        lease_owner=current.attempt.lease_owner or self.runner_id,
                    )
                    return True
                if approval_outcome.get("status") == "blocked":
                    block_projection = _github_approval_block_projection(
                        approval_outcome,
                        job_id=workflow_run_id,
                    )
                    await self._project(
                        current.task,
                        current.attempt,
                        board_revision=current.task.task_revision,
                        status=WorkBoardStatus.blocked,
                        outcome=block_projection["outcome"],
                        block_kind=block_projection["block_kind"],
                        block_reason=block_projection["block_reason"],
                        result_refs=block_projection["result_refs"],
                        lease_owner=current.attempt.lease_owner or self.runner_id,
                    )
                    return True

            if status == "succeeded":
                proof = self._workflow_readback(projection, workflow_run_id)
                if proof is not None:
                    if current.task.capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
                        await self._verify_cpu_completion(current.task, current.attempt,
                            _resolve_parse_typed_input(current.task), projection, proof)
                    target = WorkBoardStatus.review if current.task.requires_review else WorkBoardStatus.done
                    await self._project(
                        current.task,
                        current.attempt,
                        board_revision=current.task.task_revision,
                        status=target,
                        outcome="verified",
                        proof=proof,
                        result_refs=[
                            {
                                "job_id": workflow_run_id,
                                "workflow_run_id": workflow_run_id,
                                "status": "succeeded",
                                "verified": True,
                            }
                        ],
                        lease_owner=current.attempt.lease_owner or self.runner_id,
                    )
                    return True

            await self._project_blocked(current, "unknown_effect", "reconcile_external_effect")
            return True
        except Exception:
            logger.exception("linked work-board run %s could not be reconciled after adapter failure", workflow_run_id)
            return False

    async def _lookup_linked_binding(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
    ) -> str | None:
        """Resolve the persisted root through its immutable admission binding."""

        lookup = getattr(self.jobs, "get_by_idempotency_binding", None)
        if lookup is None:
            raise DurableJobError("durable_binding_lookup_unavailable")
        capability_id = _text(task.capability_id)
        if capability_id == "agent.task.v1":
            # Native phase changes advance the live fences without changing
            # the original admission. Resolve that persisted admission rather
            # than rebuilding a spec, deadline or authority during recovery.
            from src.workflows.general_task_guard import _current, _assert_joint_manifest
            from src.work_board.channel_capture import staged_captured_source_identity
            expected_job_id = f"work-board:{task.task_id}:{attempt.attempt_id}"
            # Recovery reaches this outside any request frame; stage the
            # Source identity the positive parent journal is scoped to.
            with staged_captured_source_identity():
                async with self.session_provider() as db:
                    from src.workflows.specialist_delegation import is_specialist_root,assert_specialist_root_current
                    from src.workflows.general_task_guard import read_manifest
                    parent = await self.jobs._fetch(db,expected_job_id)
                    if is_specialist_root(parent) and read_manifest(parent) is None:
                        from src.workflows.specialist_lifecycle import verify_unclaimed_specialist
                        await verify_unclaimed_specialist(db,parent,task,attempt)
                        current_task,current_attempt = task,attempt
                    else:
                        from src.workflows.general_task_guard import stage_positive_parent
                        await stage_positive_parent(self.jobs, db, expected_job_id)
                        parent, current_task, current_attempt, manifest, _ = await _current(self.jobs, db, expected_job_id)
                        _assert_joint_manifest(parent, current_task, current_attempt, manifest)
                    if (current_task.task_id != task.task_id or current_attempt.attempt_id != attempt.attempt_id
                        or current_task.task_revision != task.task_revision
                        or current_attempt.fencing_token != attempt.fencing_token):
                        raise DurableJobIdempotencyConflict("original native board binding changed")
                    expected = dict(owner_principal_id=parent.owner_principal_id,
                        goal_id=parent.goal_id, goal_revision=parent.goal_revision,
                        idempotency_scope="work-board-attempt", idempotency_key=f"{task.task_id}:{attempt.attempt_id}",
                        expected_job_id=expected_job_id, owner_kind="user", service_id=None,
                        session_id=parent.session_id, operator_session_id=parent.operator_session_id,
                        job_kind="agent.task.v1", capability_version="1", input_digest=parent.input_digest,
                        authority_digest=parent.authority_digest, run_fingerprint=parent.run_fingerprint)
            found = await lookup(**expected)
            return expected_job_id if isinstance(found, Mapping) else None
        if capability_id == "browser.public-task.v1":
            projection = await self.jobs.get_job(f"browser-task:{task.task_id}:{attempt.attempt_id}")
            if not isinstance(projection, Mapping):
                return None
            expected = self._persisted_browser_identity(task, attempt, inputs, projection)
            found = await lookup(**{key: expected[key] for key in ("owner_principal_id", "goal_id", "goal_revision", "idempotency_scope", "idempotency_key", "owner_kind", "service_id", "session_id", "operator_session_id", "job_kind", "capability_version", "input_digest", "authority_digest", "run_fingerprint")}, expected_job_id=expected["job_id"])
            return expected["job_id"] if isinstance(found, Mapping) else None
        if capability_id == GOAL_SNAPSHOT_CAPABILITY:
            expected_job_id = f"work-board:{task.task_id}:{attempt.attempt_id}"
            owner_principal_id = DISPATCHER_PRINCIPAL
            owner_kind = "service"
            service_id = DISPATCHER_SERVICE
            job_kind = capability_id
            capability_version = REGISTERED_CAPABILITIES[capability_id].version
            spec, _, _, _, _ = self._build_spec(
                task,
                attempt,
                runtime_seconds=await self._effective_runtime(task),
            )
            expected_input_digest = _safe_digest(spec.inputs)
            expected_authority_digest = _safe_digest(spec.declared_authority)
            expected_run_fingerprint = spec.run_fingerprint
        else:
            if is_tool_package(capability_id) or capability_id in {"guardian-routine.v1", "engineering.repo-repair.v1", "calendar.meeting-prep.v1", "work.mail-reply-draft.v1", "work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
                # Routine invocation roots are already admitted and may be
                # waiting on the operator approval boundary.  Re-entering
                # RoutineService.invoke here (or rebuilding a repair Durable
                # JobSpec) would rebuild a fresh deadline and authority
                # envelope, causing a false immutable-field conflict during
                # recovery.  Inspect the deterministic root and validate its
                # persisted projection instead.
                expected_job_id, expected_owner, expected_kind, expected_service, binding_key = (
                    self._direct_job_identity(task, attempt, inputs)
                )
                projection = await self.jobs.get_job(expected_job_id)
                if not isinstance(projection, Mapping):
                    return None
                expected = self._canonical_identity_from_projection(
                    task,
                    attempt,
                    inputs,
                    projection,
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
                    return None
                if _text(found.get("job_id") or found.get("run_identity")) != expected_job_id:
                    raise DurableJobIdempotencyConflict("durable admission returned a different root")
                return expected_job_id
            _response, projection, _expected = await self._canonical_direct_admission(
                task,
                attempt,
                inputs,
                runtime_seconds=await self._effective_runtime(task),
            )
            return _text(projection.get("job_id") or projection.get("run_identity")) or None
        try:
            projection = await lookup(
                owner_principal_id=owner_principal_id,
                goal_id=task.goal_id,
                goal_revision=task.goal_revision,
                idempotency_scope="work-board-attempt",
                idempotency_key=f"{task.task_id}:{attempt.attempt_id}",
                expected_job_id=expected_job_id,
                owner_kind=owner_kind,
                service_id=service_id,
                session_id=task.owner_session_id,
                operator_session_id=task.owner_session_id,
                job_kind=job_kind,
                capability_version=capability_version,
                input_digest=expected_input_digest,
                authority_digest=expected_authority_digest,
                run_fingerprint=expected_run_fingerprint,
            )
        except DurableJobIdempotencyConflict:
            raise
        if not isinstance(projection, Mapping):
            return None
        return _text(projection.get("job_id") or projection.get("run_identity")) or None

    async def recover_expired_near_finance(self, *, now):
        # Finance classification precedes question loading and current execution
        # grants. An expired grant cannot erase an already contacted liability.
        from src.work_board.near_text_native import expired_finance_binding
        async with self.session_provider() as db:
            try:
                candidates = await self.repository.list_expired_near_attempts(db, now=now)
            except (ValueError, TypeError):
                # A malformed persisted timestamp cannot authorize finance
                # recovery or abort the rest of the dispatch pass.
                return []
            identities = []
            for task, attempt, run in candidates:
                try:
                    if await expired_finance_binding(db, task, attempt, run, observed=now):
                        identities.append(run.run_identity)
                except (ValueError, TypeError, KeyError):
                    # Malformed historical metadata cannot grant recovery.
                    continue
        for identity in identities:
            try:
                await self.jobs.recover_stale_job(identity, now=now)
            except DurableJobLeaseError:
                # A renewed/current lease or competing recovery owns the CAS.
                continue
        return identities

    async def reconcile_linked_attempts(self, *, now: datetime | None = None) -> list[str]:
        """Reconcile already-linked roots after a dispatcher restart.

        This path never reconstructs a fresh root or blindly calls an adapter.
        It adopts the persisted binding, lets the durable runtime recover an
        expired lease, and projects only a terminal state with an independent
        readback. Accepted/queued roots with an empty effect ledger may resume
        through their existing exact binding; any uncertain effect stops in a
        visible recovery block.
        """
        observed_at = now or self.now()
        recovered: list[str] = []
        async def check_captured_source_before_private_read(selected):
            if selected.capability_id != "agent.task.v1":
                return
            from src.work_board.channel_capture import check_capture_origin, stage_captured_identity
            owner = WorkBoardOwner(principal_id=selected.owner_principal_id, session_id=selected.owner_session_id)
            async with self.session_provider() as source_db:
                if not await check_capture_origin(source_db, owner, selected, _classify_only=True):
                    return
            identity = stage_captured_identity()
            async with self.session_provider() as source_db:
                current = await source_db.get(WorkBoardTask, selected.creation_sequence, populate_existing=True)
                if (current is None or current.task_id != selected.task_id
                    or current.task_revision != selected.task_revision
                    or current.typed_input_digest != selected.typed_input_digest):
                    raise BoardError("channel_capture_recovery_changed", "Refresh the original captured Task", status_code=409)
                await check_capture_origin(source_db, owner, current,
                    _workspace_digest=identity.workspace_digest, _identity=identity)
        async with self.session_provider() as db:
            linked = await self.repository.list_linked_active_attempts(
                db,
                limit=DISPATCH_PASS_LIMIT,
            )
        for task, attempt in linked:
            job_id = _text(attempt.workflow_run_id)
            if not job_id:
                continue
            if task.capability_id == "agent.task.v1" and attempt.cancel_requested_at is not None:
                # Cancelled native work has no execution authority. Missing or
                # corrupt proof remains its visible Unknown recovery; generic
                # cleanup, tree cancellation and output projection cannot act.
                try:
                    if self.general_tasks is not None:
                        await self.general_tasks.observe_native_cancellation(self.jobs, job_id)
                    from src.workflows.general_task_guard import read_general_task_native_cancel
                    async with self.session_provider() as db:
                        parent = await self.jobs._fetch(db, job_id)
                        current_task = await db.get(WorkBoardTask, task.task_id)
                        current_attempt = await db.get(WorkBoardAttempt, attempt.attempt_id)
                        read_general_task_native_cancel(parent, current_task, current_attempt)
                except Exception as exc:
                    logger.info("native cancellation %s retains Unknown recovery: %s", task.task_id, type(exc).__name__)
                recovered.append(job_id)
                continue
            if getattr(attempt, "ended_at", None) is not None:
                # An explicit owning readback may settle an ended unknown
                # GitHub attempt. This branch never prepares or executes work.
                try:
                    projection = await self.jobs.get_job(job_id)
                    try:
                        await check_captured_source_before_private_read(task)
                    except BoardError as source_error:
                        logger.info("captured linked source retains original recovery: %s", source_error.code)
                        recovered.append(job_id)
                        continue
                    inputs = _resolve_parse_typed_input(task)
                    expected = self._canonical_identity_from_projection(task, attempt, inputs, projection)
                    bound = await self.jobs.get_by_idempotency_binding(
                        expected_job_id=expected["job_id"],
                        **{key: expected[key] for key in ("owner_principal_id", "owner_kind", "service_id", "goal_id", "goal_revision", "operator_session_id", "session_id", "job_kind", "capability_version", "idempotency_scope", "idempotency_key", "input_digest", "authority_digest", "run_fingerprint")})
                    proof = self._workflow_readback(projection, job_id)
                    if bound is None or _status(projection) != "succeeded" or proof is None:
                        continue
                    await self._project(task, attempt, board_revision=task.task_revision,
                        status=WorkBoardStatus.review if task.requires_review else WorkBoardStatus.done,
                        outcome="verified", proof=proof, reconciled_github_root=projection,
                        result_refs=[{"job_id": job_id, "workflow_run_id": job_id, "status": "succeeded", "verified": True}],
                        artifact_refs=projection.get("artifacts"))
                    recovered.append(job_id)
                except (BoardError, DurableJobError, ValueError, TypeError):
                    logger.info("ended GitHub task %s retains its exact recovery block", task.task_id)
                continue
            snapshot_revision: Any | None = None
            snapshot_fence: Any | None = None
            snapshot_owner: str = ""
            try:
                projection = await self.jobs.get_job(job_id)
                if not isinstance(projection, Mapping):
                    await self._project(
                        task,
                        attempt,
                        board_revision=task.task_revision,
                        status=WorkBoardStatus.blocked,
                        outcome="unknown_effect",
                        block_kind="unknown_effect",
                        block_reason="durable_run_projection_missing",
                        result_refs=[{"job_id": job_id, "status": "unknown", "recovery_action": "reconcile_admission_binding"}],
                        lease_owner=attempt.lease_owner or self.runner_id,
                    )
                    recovered.append(job_id)
                    continue

                # Keep the exact durable snapshot that this reconciliation
                # pass adopted.  A later fenced claim may advance the root
                # under the same canonical board owner, so owner equality
                # alone cannot identify a benign CAS loser.
                snapshot_revision = projection.get("revision")
                snapshot_lease = (
                    _as_mapping(projection.get("lease"))
                )
                snapshot_fence = snapshot_lease.get("fencing_token")
                snapshot_owner = _text(snapshot_lease.get("owner"))

                if task.capability_id == 'inference.near-text.v1' and attempt.cancel_requested_at is None:
                    worker=self._active_worker_tasks.get((task.task_id,attempt.attempt_id))
                    if worker is not None and not worker.done():
                        # The original worker owns its one paid contact; another
                        # reconciliation pass cannot execute or adopt its answer.
                        continue
                if is_tool_package(task.capability_id) and attempt.cancel_requested_at is None:
                    from src.work_board.tool_package_native import live_original_owner
                    if await live_original_owner(self.jobs,task,attempt):
                        # A current native owner is still responsible for its
                        # exact process. Deferral never adopts output, renews
                        # authority or declares quiescence from a live lease.
                        continue

                # A linked row is recoverable only when the persisted durable
                # admission still matches the exact per-capability root and
                # common board binding.  Looking up by a reconstructed job id
                # alone could adopt an unrelated run after a crash.
                try:
                    await check_captured_source_before_private_read(task)
                except BoardError as source_error:
                    # Source loss does not authorize generic projection,
                    # cancellation, lease renewal or any private input read.
                    logger.info("captured linked source retains original recovery: %s", source_error.code)
                    recovered.append(job_id)
                    continue
                inputs = _resolve_parse_typed_input(task)
                binding_job_id = await self._lookup_linked_binding(
                    task,
                    attempt,
                    inputs,
                )
                if binding_job_id != job_id:
                    raise DurableJobIdempotencyConflict(
                        "linked attempt durable binding does not match its root"
                    )

                if attempt.cancel_requested_at is not None:
                    cleanup_receipts, cleanup_proven = await self._cleanup_adapter(
                        task,
                        attempt,
                        inputs,
                        projection,
                        reason="operator_cancelled",
                    )
                    try:
                        tree_receipts = await self.jobs.cancel_job_tree(
                            job_id,
                            reason="operator_cancelled",
                        )
                    except Exception:
                        tree_receipts = []
                        cleanup_proven = False
                    latest_projection = await self.jobs.get_job(job_id) or projection
                    await self._project_cancel_result(
                        task,
                        attempt,
                        latest_projection,
                        [*cleanup_receipts, *tree_receipts],
                        cleanup_proven=cleanup_proven,
                    )
                    recovered.append(job_id)
                    continue

                status = _status(projection)
                effects = _as_list(projection.get("effects"))
                accounting_resume = False
                if (task.capability_id == "agent.task.v1" and status == "paused"
                    and projection.get("failure_reason") == "general_task_approval_required"):
                    if task.status is WorkBoardStatus.running:
                        await self._pause_general_task(task, attempt, projection)
                    recovered.append(job_id)
                    continue
                if (task.capability_id == "agent.task.v1" and status == "paused"
                    and projection.get("failure_reason") in {"general_task_native_wait", "general_task_operator_paused"}):
                    # The native owner may continue only an original unclaimed
                    # child or positively closed completed work. Operator pause,
                    # active callbacks and Unknown remain their existing waits.
                    if projection.get("failure_reason") == "general_task_operator_paused":
                        recovered.append(job_id)
                        continue
                    try:
                        # A fixed repository preparation has already claimed
                        # its original child. Only its exact consent/start CAS
                        # may invoke that child; generic recovery must not
                        # reclaim it or use the postcontact resume path.
                        from src.workflows.repo_repair_source import repository_review_projection
                        async with self.session_provider() as review_db:
                            review = await repository_review_projection(review_db,
                                task=task, attempt=attempt,
                                owner=WorkBoardOwner(principal_id=task.owner_principal_id,
                                    session_id=task.owner_session_id))
                        if review is not None:
                            recovered.append(job_id)
                            continue
                        from src.workflows.specialist_result import settle_specialist_waits
                        await settle_specialist_waits(self.jobs,job_id)
                        task, attempt, _owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, job_id)
                        outcome = await self._execute_registered(task, attempt, inputs, job_id=job_id,
                            parent_runtime_owner=f"{self.runner_id}:{attempt.attempt_id}",
                            parent_fence=parent_fence, runtime_seconds=await self._effective_runtime(task))
                        task, attempt, parent_owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, job_id)
                        if outcome.get("awaiting_approval"):
                            await self._pause_general_task(task, attempt, await self.jobs.get_job(job_id))
                        elif outcome.get("verified"):
                            await self._settle_parent(job_id, parent_owner, parent_fence, outcome)
                            settled = await self.jobs.get_job(job_id)
                            proof = self._workflow_readback(settled, job_id)
                            if settled.get("status") != "succeeded" or proof is None:
                                raise DurableJobError("general_task_readback_missing")
                            await self._project(task, attempt, board_revision=task.task_revision,
                                status=WorkBoardStatus.review if task.requires_review else WorkBoardStatus.done,
                                outcome="verified", proof=proof,
                                result_refs=outcome.get("result_refs"), artifact_refs=outcome.get("artifact_refs"))
                    except Exception as exc:
                        logger.info("native task %s retains original wait: %s", task.task_id, type(exc).__name__)
                    recovered.append(job_id)
                    continue
                if _text(task.capability_id) == "engineering.repo-repair.v1" and status in {"accepted", "queued"}:
                    # #1328: while the repository seam is down a waiting repair root
                    # (one the seam deferred, or any other) stays untouched; once the
                    # seam is active it is claimed below as usual.
                    from src.runtime_plugins.repository_seam import repository_unavailable
                    if repository_unavailable():
                        recovered.append(job_id)
                        continue
                if _text(task.capability_id) in {"calendar.meeting-prep.v1", "work.mail-reply-draft.v1"}:
                    resume_check = getattr(self.jobs, "inference_precontact_resume_allowed", None)
                    accounting_resume = bool(resume_check is not None and await resume_check(job_id))
                unsafe_effect = status in {"unknown_external_effect", "cost_liability"} or any(
                    isinstance(effect, Mapping)
                    and _status(effect.get("status")) in {"unknown", "intent", "dispatched"}
                    for effect in effects
                )
                if unsafe_effect:
                    await self._project(
                        task,
                        attempt,
                        board_revision=task.task_revision,
                        status=WorkBoardStatus.blocked,
                        outcome="unknown_effect",
                        block_kind="unknown_effect",
                        block_reason="reconcile_external_effect",
                        result_refs=[{"job_id": job_id, "status": "unknown", "recovery_action": "reconcile_external_effect"}],
                        lease_owner=attempt.lease_owner or self.runner_id,
                    )
                    recovered.append(job_id)
                    continue

                lease = _as_mapping(projection.get("lease"))
                lease_expired = False
                expires_at = lease.get("expires_at")
                if status == "running" and not expires_at:
                    # A running durable root without an expiry cannot be
                    # fenced or safely resumed after restart.  Keep the
                    # uncertainty visible instead of leaving the board
                    # Running forever.
                    await self._project(
                        task,
                        attempt,
                        board_revision=task.task_revision,
                        status=WorkBoardStatus.blocked,
                        outcome="unknown_effect",
                        block_kind="unknown_effect",
                        block_reason="reconcile_external_effect",
                        result_refs=[
                            {
                                "job_id": job_id,
                                "status": "unknown",
                                "recovery_action": "reconcile_external_effect",
                            }
                        ],
                        lease_owner=attempt.lease_owner or self.runner_id,
                    )
                    recovered.append(job_id)
                    continue
                if expires_at:
                    try:
                        expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                        if expiry.tzinfo is None:
                            expiry = expiry.replace(tzinfo=timezone.utc)
                        lease_expired = expiry <= observed_at
                    except (TypeError, ValueError):
                        lease_expired = True
                if status == "running" and lease_expired:
                    recover = getattr(self.jobs, "recover_stale_job", None)
                    if recover is None:
                        raise DurableJobError("stale_workflow_recovery_unavailable")
                    projection = await recover(job_id, now=observed_at)
                    status = _status(projection)
                    effects = _as_list(projection.get("effects"))
                    if status in {"unknown_external_effect", "cost_liability"} or any(
                        isinstance(effect, Mapping)
                        and _status(effect.get("status")) in {"unknown", "intent", "dispatched"}
                        for effect in effects
                    ):
                        await self._project(
                            task,
                            attempt,
                            board_revision=task.task_revision,
                            status=WorkBoardStatus.blocked,
                            outcome="unknown_effect",
                            block_kind="unknown_effect",
                            block_reason="stale_workflow_requires_reconciliation",
                            result_refs=[{"job_id": job_id, "status": "unknown", "recovery_action": "reconcile_external_effect"}],
                            lease_owner=attempt.lease_owner or self.runner_id,
                        )
                        recovered.append(job_id)
                        continue

                # Approval/consent recovery may leave the same repair root in
                # ``queued`` with its settled model-admission effect and one
                # durable ``approval_resume`` receipt.  Those two receipts
                # prove the already-approved root; they must not be mistaken
                # for a new admission.  Claim the exact queued root, then
                # re-enter the existing proof-discriminated executor below.
                repair_approval_resume = (
                    _text(task.capability_id) == "engineering.repo-repair.v1"
                    and status == "queued"
                    and _repair_approval_resume_recovery_ready(projection)
                )
                native_continuation = (task.capability_id == "agent.task.v1" and status == "queued"
                    and attempt.outcome == "operator_recovery_running")
                if status in {"accepted", "queued"} and (not effects or repair_approval_resume or accounting_resume or native_continuation):
                    # The root was admitted before the process stopped. Resume
                    # its durable state under the same binding. Only the local
                    # deterministic GoalSnapshot worker is resumed here; the
                    # other services own their existing approval/recovery
                    # routes and are invoked only through the exact binding.
                    if _text(task.capability_id) in {GOAL_SNAPSHOT_CAPABILITY, "agent.task.v1"}:
                        if status == "accepted":
                            projection = await self.jobs.queue_job(
                                job_id,
                                expected_revision=projection.get("revision"),
                            )
                        if _status(projection) == "queued":
                            projection = await self.jobs.claim_job(
                                job_id,
                                owner=f"{self.runner_id}:{attempt.attempt_id}",
                                lease_seconds=await self._effective_runtime(task),
                                expected_state="queued",
                                expected_revision=projection.get("revision"),
                                expected_fencing_token=(projection.get("lease") or {}).get("fencing_token"),
                                continue_existing_attempt=native_continuation,
                            )
                        parent_owner, parent_fence = _lease(projection)
                        if parent_owner is None or parent_fence is None:
                            raise DurableJobError("stale_workflow_fence")
                        if task.capability_id == "agent.task.v1" and parent_fence != attempt.fencing_token:
                            raise DurableJobError("stale_workflow_fence")
                        outcome = await self._execute_registered(
                            task,
                            attempt,
                            inputs,
                            job_id=job_id,
                            parent_runtime_owner=parent_owner,
                            parent_fence=parent_fence,
                            runtime_seconds=await self._effective_runtime(task),
                        )
                        if task.capability_id == "agent.task.v1":
                            task, attempt, parent_owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, job_id)
                        if task.capability_id == "agent.task.v1" and outcome.get("awaiting_approval"):
                            await self._pause_general_task(task, attempt, await self.jobs.get_job(job_id))
                            recovered.append(job_id)
                            continue
                        if outcome.get("native_execution") and not outcome.get("verified") and task.status is WorkBoardStatus.blocked:
                            recovered.append(job_id)
                            continue
                        await self._settle_parent(job_id, parent_owner, parent_fence, outcome)
                        projection = await self.jobs.get_job(job_id) or projection
                    elif _text(task.capability_id) == "engineering.repo-repair.v1":
                        if status == "accepted":
                            projection = await self.jobs.queue_job(
                                job_id,
                                expected_revision=projection.get("revision"),
                            )
                        if _status(projection) == "queued":
                            projection = await self.jobs.claim_job(
                                job_id,
                                # The durable root must retain the canonical
                                # board lease owner while its fence advances
                                # for this same approved attempt.  A runner
                                # identity is an in-process scheduler handle;
                                # persisting it here would make the repair
                                # authority compare unequal and falsely reject
                                # the exact board attempt during source review.
                                owner=attempt.lease_owner or self.runner_id,
                                lease_seconds=await self._effective_runtime(task),
                                expected_state="queued",
                                expected_revision=projection.get("revision"),
                                expected_fencing_token=(projection.get("lease") or {}).get("fencing_token"),
                                continue_existing_attempt=int(projection.get("attempt_count") or 0) > 0,
                            )
                        if _status(projection) != "running":
                            raise DurableJobError("repair_durable_job_not_running")
                        adapter_result = await self._execute_direct_adapter(
                            task,
                            attempt,
                            inputs,
                            runtime_seconds=await self._effective_runtime(task),
                        )
                        returned_job_id = self._adapter_job_id(adapter_result)
                        if returned_job_id and returned_job_id != job_id:
                            raise DurableJobIdempotencyConflict(
                                "repository repair recovery returned a different durable root"
                            )
                        projection = await self.jobs.get_job(job_id) or projection
                    else:
                        # Direct adapters own their historical root, but each
                        # has a durable idempotent resume path.  Re-enter the
                        # service only while the exact root is accepted or
                        # queued and its effect ledger is empty; this is the
                        # admission crash window and cannot replay an effect.
                        if _text(task.capability_id) in {"calendar.meeting-prep.v1", "work.mail-reply-draft.v1"}:
                            if status == "accepted":
                                projection = await self.jobs.queue_job(job_id, expected_revision=projection.get("revision"))
                            projection = await self.jobs.claim_job(job_id, owner=self.runner_id,
                                lease_seconds=await self._effective_runtime(task), expected_state="queued",
                                expected_revision=projection.get("revision"), expected_fencing_token=(projection.get("lease") or {}).get("fencing_token"))
                        adapter_result = await self._execute_direct_adapter(
                            task,
                            attempt,
                            inputs,
                            runtime_seconds=await self._effective_runtime(task),
                        )
                        returned_job_id = self._adapter_job_id(adapter_result)
                        if returned_job_id and returned_job_id != job_id:
                            raise DurableJobIdempotencyConflict(
                                "direct adapter returned a different durable root"
                            )
                        projection = await self.jobs.get_job(job_id) or projection
                    status = _status(projection)

                if (
                    _text(task.capability_id) == "work.github-followthrough.v1"
                    and status == "awaiting_approval"
                ):
                    # GitHub prepare has already created the exact durable
                    # root and approval. Keep pending approval visible, then
                    # consume the same job only after its bound approval and
                    # current owner grant both validate.
                    projection, approval_outcome = await self._resume_github_followthrough(
                        task,
                        attempt,
                        job_id,
                        projection,
                    )
                    status = _status(projection)
                    effects = _as_list(projection.get("effects"))
                    if approval_outcome.get("status") == "awaiting_approval":
                        recovered.append(job_id)
                        continue
                    if approval_outcome.get("unknown_effect") or status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES or any(
                        isinstance(effect, Mapping)
                        and _status(effect.get("status")) in {"unknown", "intent", "dispatched"}
                        for effect in effects
                    ):
                        await self._project(
                            task,
                            attempt,
                            board_revision=task.task_revision,
                            status=WorkBoardStatus.blocked,
                            outcome="unknown_effect",
                            block_kind="unknown_effect",
                            block_reason=str(approval_outcome.get("reason_code") or "reconcile_external_effect"),
                            result_refs=[
                                {
                                    "job_id": job_id,
                                    "workflow_run_id": job_id,
                                    "status": "unknown",
                                    "reason_code": approval_outcome.get("reason_code") or "reconcile_external_effect",
                                    "recovery_action": "reconcile_external_effect",
                                }
                            ],
                            lease_owner=attempt.lease_owner or self.runner_id,
                        )
                        recovered.append(job_id)
                        continue
                    if approval_outcome.get("status") == "blocked":
                        block_projection = _github_approval_block_projection(
                            approval_outcome,
                            job_id=job_id,
                        )
                        await self._project(
                            task,
                            attempt,
                            board_revision=task.task_revision,
                            status=WorkBoardStatus.blocked,
                            outcome=block_projection["outcome"],
                            block_kind=block_projection["block_kind"],
                            block_reason=block_projection["block_reason"],
                            result_refs=block_projection["result_refs"],
                            lease_owner=attempt.lease_owner or self.runner_id,
                        )
                        recovered.append(job_id)
                        continue

                if (
                    _text(task.capability_id) == "guardian-routine.v1"
                    and status == "awaiting_approval"
                ):
                    # Approval resolution changes only the canonical approval
                    # row.  Reconcile the same linked routine parent and let
                    # RoutineService consume that exact approval; do not call
                    # invoke/admit a second parent.
                    if task.status is WorkBoardStatus.running:
                        paused = await self._pause_routine_for_operator(
                            task,
                            attempt,
                            projection,
                            reason="awaiting_approval",
                        )
                        task, attempt = paused.task, paused.attempt
                    session_code, _session_reason = await self._routine_recovery_session_error(task)
                    if session_code:
                        # The task is already Blocked with no board lease. The
                        # authenticated recovery action will require a current
                        # owner session before it can resume this attempt.
                        if task.status is WorkBoardStatus.blocked:
                            recovered.append(job_id)
                            continue
                        await self._project(
                            task,
                            attempt,
                            board_revision=task.task_revision,
                            status=WorkBoardStatus.blocked,
                            outcome="capability",
                            block_kind="capability",
                            block_reason=session_code,
                            result_refs=[
                                {
                                    "job_id": job_id,
                                    "workflow_run_id": job_id,
                                    "status": "blocked",
                                    "reason_code": session_code,
                                    "recovery_action": "restore_prerequisite",
                                }
                            ],
                            lease_owner=attempt.lease_owner or self.runner_id,
                        )
                        recovered.append(job_id)
                        continue
                    if task.status is WorkBoardStatus.blocked:
                        try:
                            resumed = await self.resume_routine_attempt_for_operator_recovery(
                                WorkBoardOwner(
                                    principal_id=task.owner_principal_id,
                                    session_id=task.owner_session_id,
                                ),
                                task,
                                attempt,
                                projection,
                                expected_revision=task.task_revision,
                            )
                        except BoardError as exc:
                            if exc.code == "approval_not_current":
                                recovered.append(job_id)
                                continue
                            raise
                        task, attempt = resumed.task, resumed.attempt
                    adapter_result = await self._execute_direct_adapter(
                        task,
                        attempt,
                        inputs,
                        runtime_seconds=await self._effective_runtime(task),
                        admission_only=False,
                    )
                    returned_job_id = self._adapter_job_id(adapter_result)
                    if returned_job_id and returned_job_id != job_id:
                        raise DurableJobIdempotencyConflict(
                            "routine execution returned a different durable root"
                        )
                    projection = await self.jobs.get_job(job_id) or projection
                    status = _status(projection)
                    effects = _as_list(projection.get("effects"))
                    if status == "awaiting_approval":
                        recovered.append(job_id)
                        continue

                if (
                    _text(task.capability_id) == "engineering.repo-repair.v1"
                    and status == "awaiting_approval"
                ):
                    # Repair approval is an explicit operator wait on the
                    # same open board attempt.  Keep the task recoverable with
                    # the repair-specific reason; the generic blocked
                    # projection would lose that recovery route behind a
                    # broad ``needs_input`` card.
                    if task.status is WorkBoardStatus.running:
                        await self._pause_repo_repair_for_operator(
                            task,
                            attempt,
                            projection,
                            reason="review_repo_repair_proposal",
                        )
                    recovered.append(job_id)
                    continue

                if (
                    _text(task.capability_id) == "guardian-routine.v1"
                    and status == "blocked"
                    and _text(projection.get("failure_reason"))
                    in {"awaiting_publication_preview", "awaiting_publication_approval"}
                ):
                    # The durable routine is paused for a human decision. The
                    # card must say Blocked and release its finite board lease
                    # while preserving the same open attempt/run binding for
                    # the explicit same-card recovery action.
                    await self._pause_routine_for_operator(
                        task,
                        attempt,
                        projection,
                        reason=_text(projection.get("failure_reason")),
                    )
                    recovered.append(job_id)
                    continue

                if status in {"awaiting_approval", "blocked", "failed", "cancelled", "degraded"}:
                    from src.runtime_plugins.board_worker_turns import BOARD_WORKER_REFUSALS
                    reason = _stable_reason_code(_text(projection.get("failure_reason")) or status)
                    kind = "needs_input" if status == "awaiting_approval" else (
                        "unknown_effect" if status in {"unknown_external_effect", "cost_liability"} else "transient"
                    )
                    if (status == "blocked" and _text(task.capability_id) in _BOARD_DRAFT_CAPABILITIES
                            and _text(projection.get("failure_reason")) == "stale_lease_requires_reconciliation"
                            and not _job_has_unsafe_effects(projection.get("effects"))):
                        # The draft's worker died with nothing unresolved: as retryable as an expired deadline.
                        reason = "transient"
                    blocked_ref = {"job_id": job_id, "status": "blocked", "reason_code": reason}
                    if reason in BOARD_WORKER_REFUSALS:
                        # The same card as a refusal on the first dispatch (#1144).
                        kind = "capability"
                        blocked_ref.update(recovery_action="retry_after_prerequisite",
                                           error_code=_refused_draft_detail(projection))
                    await self._project(
                        task,
                        attempt,
                        board_revision=task.task_revision,
                        status=WorkBoardStatus.blocked,
                        outcome=reason,
                        block_kind=kind,
                        block_reason=reason,
                        result_refs=[blocked_ref],
                        lease_owner=attempt.lease_owner or self.runner_id,
                    )
                    recovered.append(job_id)
                    continue

                if status == "succeeded":
                    proof = self._workflow_readback(projection, job_id)
                    if proof is not None:
                        if task.capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
                            await self._verify_cpu_completion(task, attempt, inputs, projection, proof)
                        target = WorkBoardStatus.review if task.requires_review else WorkBoardStatus.done
                        await self._project(
                            task,
                            attempt,
                            board_revision=task.task_revision,
                            status=target,
                            outcome="verified",
                            proof=proof,
                            result_refs=[{"job_id": job_id, "workflow_run_id": job_id, "status": "succeeded", "verified": True}],
                            lease_owner=attempt.lease_owner or self.runner_id,
                        )
                    else:
                        await self._project(
                            task,
                            attempt,
                            board_revision=task.task_revision,
                            status=WorkBoardStatus.blocked,
                            outcome="verified_readback_missing",
                            block_kind="transient",
                            block_reason="Durable run succeeded but independent readback is missing",
                            result_refs=[{"job_id": job_id, "status": "blocked", "reason_code": "verified_readback_missing", "recovery_action": "operator_retry"}],
                            lease_owner=attempt.lease_owner or self.runner_id,
                        )
                    recovered.append(job_id)
            except Exception as exc:
                logger.info("linked work-board run %s requires recovery: %s", job_id, type(exc).__name__)
                # Two managed dispatchers may observe the same queued linked
                # root before one of their fenced claims wins.  The loser
                # must not project the shared board attempt while the winner
                # owns the durable lease: doing so would turn the winner's
                # later terminal projection into ``task_not_running`` and
                # leave the loser waiting on a false recovery path.  Re-read
                # both authorities before attempting any board mutation.
                try:
                    latest = await self.jobs.get_job(job_id)
                    latest_lease = latest.get("lease") if isinstance(latest, Mapping) else None
                    latest_owner = _text(latest_lease.get("owner")) if isinstance(latest_lease, Mapping) else ""
                    expected_owner = _text(attempt.lease_owner) or self.runner_id
                    latest_revision = latest.get("revision") if isinstance(latest, Mapping) else None
                    latest_fence = latest_lease.get("fencing_token") if isinstance(latest_lease, Mapping) else None
                    # A same-owner CAS loser is benign only when the durable
                    # revision/fence moved beyond the adopted snapshot.  A
                    # stale lease/error with the same owner and unchanged
                    # fence still belongs to this reconciliation pass and
                    # must reach the fail-closed board projection below.
                    cas_advanced = (
                        _status(latest) == "running"
                        and latest_owner
                        and snapshot_revision is not None
                        and latest_revision is not None
                        and (
                            latest_owner != expected_owner
                            or latest_revision != snapshot_revision
                            or latest_fence != snapshot_fence
                        )
                    )
                    if cas_advanced:
                        recovered.append(job_id)
                        continue
                    if snapshot_revision is None or snapshot_fence is None or not snapshot_owner:
                        # A malformed durable snapshot cannot participate in
                        # the revision/fence CAS comparison.  It is already
                        # fail-closed input, so retain the exact linked pair
                        # for the fenced blocking projection below.  Complete
                        # snapshots still take the fresh DB read, including
                        # same-owner stale-lease cases.
                        current_pair = (task, attempt)
                    else:
                        async with self.session_provider() as recovery_db:
                            current_pair = (
                                await recovery_db.execute(
                                    select(WorkBoardTask, WorkBoardAttempt)
                                    .join(WorkBoardAttempt, col(WorkBoardAttempt.task_id) == col(WorkBoardTask.task_id))
                                    .where(
                                        WorkBoardTask.task_id == task.task_id,
                                        WorkBoardAttempt.attempt_id == attempt.attempt_id,
                                    )
                                )
                            ).first()
                    if current_pair is None:
                        recovered.append(job_id)
                        continue
                    current_task, current_attempt = current_pair
                    if (
                        current_task.status is not WorkBoardStatus.running
                        or int(current_task.task_revision) != int(task.task_revision)
                        or int(current_attempt.fencing_token) != int(attempt.fencing_token)
                        or _text(current_attempt.lease_owner) != _text(attempt.lease_owner)
                        or current_attempt.ended_at is not None
                    ):
                        recovered.append(job_id)
                        continue
                except Exception:
                    # A failed authority re-read cannot justify a mutation.
                    # Leave the exact linked root for the next bounded pass;
                    # never replace an uncertain owner with a guessed block.
                    recovered.append(job_id)
                    continue
                try:
                    await self._project(
                        task,
                        attempt,
                        board_revision=task.task_revision,
                        status=WorkBoardStatus.blocked,
                        outcome="unknown_effect",
                        block_kind="unknown_effect",
                        block_reason="reconcile_admission_binding",
                        result_refs=[{"job_id": job_id, "status": "unknown", "recovery_action": "reconcile_admission_binding"}],
                        lease_owner=attempt.lease_owner or self.runner_id,
                    )
                    recovered.append(job_id)
                except Exception:
                    logger.exception("failed to project linked work-board run %s", job_id)
        return recovered

    @staticmethod
    def _workflow_readback(projection: Mapping[str, Any], job_id: str) -> dict[str, Any] | None:
        """Extract only an explicit, run-bound independent readback receipt.

        Durable workflow summaries and generic ``verified`` result fields are
        execution output.  They cannot establish the independent readback
        contract required before a board task enters Review or Done.
        """
        safe_job_id = _text(job_id)
        projection_run_id = _text(projection.get("run_identity"))
        # The durable job projection is the authoritative run binding for its
        # effect ledger.  GoalSnapshot/readback effects are persisted without
        # repeating this identity on every effect, so the outer identity is
        # mandatory and must match the board attempt's linked run.
        if not safe_job_id or projection_run_id != safe_job_id:
            return None
        safe_id = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
        sha256 = re.compile(r"^[0-9a-f]{64}$")
        effects = _as_list(projection.get("effects"))
        for effect in effects:
            if not isinstance(effect, Mapping):
                continue
            # A workflow summary is execution output, not an independent
            # readback.  It must never authorize a board Review/Done state
            # merely because the generic runtime marked it verified.
            if _text(effect.get("effect_type")) == "workflow_output":
                continue
            details = _as_mapping(effect.get("details"))
            if details.get("never_contacted") is True:
                # Positive absence closes its call intent; it cannot prove
                # the task's intended output or authorize Review/Done.
                continue
            # Fixed GitHub recovery also appends observation-only receipts.
            # Their private artifact digest is not the canonical semantic
            # effect proof used by the protected adoption receipt. Select the
            # actual verified publication effect; the repository independently
            # rechecks the persisted server READ-revision envelope.
            if projection.get("job_kind") == "github_followthrough_v1" and (
                effect.get("effect_type") != "github_publication" or details.get("verified") is not True
            ):
                continue
            # ``receipt_kind`` is the typed proof discriminator.  Details or
            # result booleans are intentionally ignored.
            if _text(effect.get("receipt_kind")) != "readback":
                continue
            if _status(effect.get("status")) not in {"succeeded", "read_back", "reconciled"}:
                continue
            effect_run_id = _text(effect.get("workflow_run_id")) or _text(details.get("workflow_run_id"))
            if effect_run_id and effect_run_id != safe_job_id:
                continue
            digest = (
                _text(effect.get("content_sha256"))
                or _text(effect.get("target_digest"))
                or _text(details.get("content_sha256"))
            ).lower()
            if not sha256.fullmatch(digest):
                continue
            readback_id = _text(effect.get("readback_id")) or _text(details.get("readback_id"))
            artifact_id = _text(effect.get("artifact_id")) or _text(details.get("artifact_id"))
            if readback_id and not safe_id.fullmatch(readback_id):
                continue
            if artifact_id and not safe_id.fullmatch(artifact_id):
                continue
            if not readback_id and artifact_id:
                readback_id = artifact_id
            if not readback_id:
                continue
            verified_at = _text(effect.get("verified_at")) or _text(details.get("verified_at"))
            if not verified_at or len(verified_at) > 64 or "\n" in verified_at or "\r" in verified_at:
                continue
            proof = {
                "source": "workflow_run",
                "receipt_kind": "readback",
                "status": "succeeded",
                "verified": True,
                "workflow_run_id": safe_job_id,
                "content_sha256": digest,
                "readback_id": readback_id,
                "verified_at": verified_at,
            }
            if artifact_id:
                proof["artifact_id"] = artifact_id
            for key in ("verifier_id", "verification_id"):
                value = _text(effect.get(key)) or _text(details.get(key))
                if value and safe_id.fullmatch(value):
                    proof[key] = value
            effect_id = _text(effect.get("effect_id"))
            if effect_id:
                proof["effect_id_digest"] = hashlib.sha256(effect_id.encode("utf-8")).hexdigest()[:16]
            return proof
        return None

    async def reconcile_pending_attempts(self, *, now: datetime | None = None) -> list[str]:
        """Adopt exact pending admissions after a process restart."""

        recovered: list[str] = []
        async with self.session_provider() as db:
            pending = await self.repository.list_pending_attempts(db, limit=DISPATCH_PASS_LIMIT)
        for attempt in pending:
            async with self.session_provider() as db:
                task = (
                    await db.execute(select(WorkBoardTask).where(WorkBoardTask.task_id == attempt.task_id))
                ).scalar_one_or_none()
            if task is None:
                continue
            if task.capability_id == 'inference.near-text.v1' and attempt.cancel_requested_at is None:
                worker=self._active_worker_tasks.get((task.task_id,attempt.attempt_id))
                if worker is not None and not worker.done():
                    continue
            try:
                if _text(task.capability_id) != GOAL_SNAPSHOT_CAPABILITY:
                    admission = await self._lookup_direct_admission(task, attempt)
                    if admission is None:
                        raise DurableJobError("admission_binding_not_proven")
                    job_id = _text(admission.get("job_id"))
                    if not job_id:
                        raise DurableJobIdempotencyConflict("pending adapter binding has no durable run identity")
                    unresolved = _status(admission) in {"unknown_external_effect", "cost_liability"} or any(
                        isinstance(row, Mapping)
                        and _status(row.get("status")) in {"unknown", "intent", "dispatched"}
                        for row in (_as_list(admission.get("effects")))
                    )
                    if unresolved:
                        raise DurableJobError("unknown_effect_requires_reconciliation")
                    async with self.session_provider() as db:
                        await self.repository.link_attempt_workflow_run(
                            db,
                            task.task_id,
                            attempt.attempt_id,
                            workflow_run_id=job_id,
                            expected_revision=task.task_revision,
                            board_fence=attempt.fencing_token,
                            lease_owner=attempt.lease_owner or self.runner_id,
                            workflow_projection=admission,
                            expected_identity=self._canonical_identity_from_projection(
                                task,
                                attempt,
                                _resolve_parse_typed_input(task),
                                admission,
                            ),
                            actor_principal_id=self.runner_id,
                            actor_session_id=self.runner_session,
                        )
                    recovered.append(job_id)
                    continue
                spec, _inputs, expected_job_id, _owner, _runtime = self._build_spec(
                    task,
                    attempt,
                    runtime_seconds=await self._effective_runtime(task),
                )
                lookup = getattr(self.jobs, "get_by_idempotency_binding", None)
                admission = None
                if lookup is not None:
                    admission = await lookup(
                        owner_principal_id=spec.identity.owner_principal_id,
                        goal_id=spec.goal_id,
                        goal_revision=spec.goal_revision,
                        idempotency_scope=spec.identity.idempotency_scope,
                        idempotency_key=spec.identity.idempotency_key,
                        expected_job_id=expected_job_id,
                        owner_kind=spec.identity.owner_kind,
                        service_id=spec.service_id,
                        session_id=spec.session_id,
                        operator_session_id=spec.operator_session_id,
                        job_kind=spec.identity.job_kind,
                        capability_version=spec.identity.capability_version,
                        input_digest=_safe_digest(spec.inputs),
                        authority_digest=_safe_digest(spec.declared_authority),
                        run_fingerprint=spec.run_fingerprint,
                    )
                else:
                    raise DurableJobError("admission_binding_lookup_unavailable")
                if admission is None:
                    # A lookup miss cannot distinguish a pre-admission refusal
                    # from a commit that is still in flight.  Keep the pending
                    # claim and expose a reconciliation action; only an
                    # adapter-specific, effect-free refusal may close it.
                    raise DurableJobError("admission_binding_not_proven")
                if _text(admission.get("job_id")) != expected_job_id:
                    raise DurableJobIdempotencyConflict("pending admission identity mismatch")
                # A persisted uncertain/cost-liable run is a recovery stop. It
                # must not be relinked and replayed as a fresh capability.
                effect_rows = admission.get("effects") if isinstance(admission, Mapping) else None
                unresolved = _status(admission) in {
                    "unknown_external_effect",
                    "cost_liability",
                } or any(
                    isinstance(row, Mapping)
                    and _status(row.get("status")) in {"unknown", "intent", "dispatched"}
                    for row in (effect_rows if isinstance(effect_rows, list) else [])
                )
                if unresolved:
                    raise DurableJobError("unknown_effect_requires_reconciliation")
                async with self.session_provider() as db:
                    linked = await self.repository.link_attempt_workflow_run(
                        db,
                        task.task_id,
                        attempt.attempt_id,
                        workflow_run_id=expected_job_id,
                        expected_revision=task.task_revision,
                        board_fence=attempt.fencing_token,
                        lease_owner=attempt.lease_owner or self.runner_id,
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
                recovered.append(expected_job_id)
                # Execution is deliberately left to the normal pass after the
                # immutable link is restored; this avoids replaying an effect
                # while the admission status is still being inspected.
                _ = linked
            except Exception as exc:
                logger.warning(
                    "pending board attempt %s reconciliation failed: %s: %s",
                    attempt.attempt_id,
                    type(exc).__name__,
                    _safe_error_code(exc),
                )
                try:
                    claim = BoardDispatchClaim(task, attempt, None)  # type: ignore[arg-type]
                    await self._project_blocked(claim, "unknown_effect", type(exc).__name__)
                except Exception:
                    logger.exception("pending board attempt %s needs manual recovery", attempt.attempt_id)
        return recovered

    async def _lookup_direct_admission(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
    ) -> Mapping[str, Any] | None:
        lookup = getattr(self.jobs, "get_by_idempotency_binding", None)
        if lookup is None:
            raise DurableJobError("admission_binding_lookup_unavailable")
        inputs = _resolve_parse_typed_input(task)
        _response, admission, _expected = await self._canonical_direct_admission(
            task,
            attempt,
            inputs,
            runtime_seconds=await self._effective_runtime(task),
        )
        return admission


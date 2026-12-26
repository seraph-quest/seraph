"""Dispatch pass orchestration, parent handoffs, retry/unblock validation, and cancellation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Mapping, NoReturn, cast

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
from src.guardian.goal_snapshot_to_file import CAPABILITY_ID as GOAL_SNAPSHOT_CAPABILITY
from src.runtime_plugins.lifecycle import LifecycleBlocked
from src.utils.clock import get_clock
from src.work_board.authored_packages import is_authored, is_tool_package
from src.work_board.contracts import PROCEDURE_LEAF_SCOPE
from src.work_board.dispatcher_contracts import (
    DEFAULT_RUNTIME_SECONDS,
    DISPATCH_ADMISSION_LIMIT,
    DISPATCH_PASS_LIMIT,
    DISPATCHER_PRINCIPAL,
    DISPATCHER_SERVICE,
    DISPATCHER_SESSION,
    MAX_ATTEMPTS_PER_TASK,
    MAX_PARENT_HANDOFF_CONTEXT_BYTES,
    MAX_RUNNING_TASKS,
    REGISTERED_CAPABILITIES,
    TypedInputError,
    _BOARD_DRAFT_CAPABILITIES,
    _GOAL_SNAPSHOT_PREFLIGHT_ERRORS,
    _SAFE_HANDOFF_ATTEMPT_ID,
    _SHA256,
    _TYPED_INPUT_FAILURE_CODES,
    _WorkBoardDispatcherBase,
    _as_list,
    _as_mapping,
    _board_attempt_uuid,
    _browser_cleanup_receipt_proven,
    _dispatcher_cls,
    _github_approval_block_projection,
    _google_seam_refusal_code,
    _google_source_admission,
    _google_source_seam,
    _lease,
    _load_json_mapping,
    _mapping_field,
    _now,
    _preflight_recovery_action,
    _refused_draft_detail,
    _repair_approval_resume_recovery_ready,
    _resolve_approval_repository,
    _resolve_authenticate_session,
    _resolve_expire_inbox_items,
    _resolve_parse_typed_input,
    _resolve_repair_inbox_dispositions,
    _resolve_require_dispatch_active,
    _safe_digest,
    _safe_error_code,
    _stable_reason_code,
    _status,
    _text,
    holds_goal_slot,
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
    _terminal_remote_settlement_effect,
)

logger = logging.getLogger("src.work_board.dispatcher")


class DispatcherLifecycleMixin(_WorkBoardDispatcherBase):
    """Managed dispatch pass, retry/unblock guards, cancellation, and adapter cleanup."""

    async def _expire_review_windows(self, *, now: datetime, limit: int = 100) -> int:
        """Sweep a bounded set of expired reviews through the review kernel."""
        from src.work_board import review as review_service

        async with self.session_provider() as db:
            rows = list(
                (
                    await db.execute(
                        select(
                            WorkBoardTask.task_id,
                            WorkBoardTask.owner_principal_id,
                            WorkBoardTask.owner_session_id,
                        )
                        .where(
                            WorkBoardTask.status == WorkBoardStatus.review,
                            col(WorkBoardTask.review_expires_at).is_not(None),
                            col(WorkBoardTask.review_expires_at) <= now,
                        )
                        .order_by(col(WorkBoardTask.review_expires_at).asc(), col(WorkBoardTask.creation_sequence).asc())
                        .limit(max(1, min(int(limit), 100)))
                    )
                ).all()
            )
        expired = 0
        for task_id, owner_principal_id, owner_session_id in rows:
            # Each expiry transition owns its transaction. A stale revision
            # caused by a reviewer winning the race must not roll back prior
            # expiries or prevent later rows in this bounded sweep.
            async with self.session_provider() as db:
                try:
                    mutation = await review_service.expire_review(
                        db,
                        WorkBoardOwner(
                            principal_id=owner_principal_id,
                            session_id=owner_session_id,
                        ),
                        task_id,
                        repository=self.repository,
                    )
                except BoardRevisionConflict:
                    await db.rollback()
                    logger.info("work board review expiry lost a concurrent revision race for task %s", task_id)
                    continue
                expired += int(mutation is not None)
        return expired

    async def _lifecycle_step(self) -> None:
        """#1025: each mutating step of a managed pass starts under the live dispatch epoch.

        A step already inside its own transaction when the owner row moves
        finishes at E; the next step refuses with ``composition_dependency_changed``.
        Outside a lifecycle tick (tests, manual calls) this is a no-op.
        """
        from src.runtime_plugins.lifecycle import assert_tick_fence, current_tick
        if current_tick() is None:
            return
        async with self.session_provider() as db:
            await assert_tick_fence(db)

    async def run_pass(self) -> dict[str, Any]:
        from src.runtime_plugins.lifecycle import fenced_step
        observed_at = self.now()
        # #1025: every maintenance step checks the live dispatch epoch at its
        # start and, through ``fenced_step``, again inside each of its own
        # write transactions before they commit. The claim step's writes are
        # fenced by ``promote/claim/block`` themselves.
        await self._lifecycle_step()
        try:
            with fenced_step():
                inbox_expired = await _resolve_expire_inbox_items()(limit=20)
                inbox_repaired = await _resolve_repair_inbox_dispositions()(limit=20)
        except LifecycleBlocked:
            raise
        except Exception:
            # Inbox projection repair is bounded optional reconciliation. A
            # board dispatch pass must remain available when its DB write is
            # temporarily unavailable; the next managed tick retries it.
            logger.exception("guardian inbox repair pass failed")
            inbox_expired = 0
            inbox_repaired = 0
        await self._lifecycle_step()
        with fenced_step():
            expired_reviews = await self._expire_review_windows(now=observed_at)
        await self._lifecycle_step()
        with fenced_step():
            await self.recover_expired_near_finance(now=observed_at)
        await self._lifecycle_step()
        with fenced_step():
            reconciled = await self.reconcile_pending_attempts(now=observed_at)
        await self._lifecycle_step()
        with fenced_step():
            linked_reconciled = await self.reconcile_linked_attempts(now=observed_at)
        await self._lifecycle_step()
        try:
            with fenced_step():
                await self._recover_linked_pipelines()
        except LifecycleBlocked:
            raise
        except Exception:
            logger.warning("bounded linked pipeline recovery unavailable")
        source = getattr(self.general_tasks, "repository_source_service", None)
        if source is not None and getattr(source, "jobs", None) is self.jobs:
            # Expired repository originals release their workspace lane on the
            # managed tick, including after restart, without an operator session.
            try:
                from src.workflows.repo_repair_stop import close_expired_repository_roots
                await self._lifecycle_step()
                with fenced_step():
                    await close_expired_repository_roots(source, self.jobs)
            except LifecycleBlocked:
                raise
            except Exception:
                logger.warning("expired repository original closure unavailable")
        await self._lifecycle_step()
        async with self.session_provider() as db:
            candidates = await self.repository.list_dispatch_candidates(
                db,
                now=observed_at,
                limit=DISPATCH_PASS_LIMIT,
            )

        receipt: dict[str, Any] = {
            "status": "completed",
            "considered": len(candidates),
            "promoted": 0,
            "claimed": 0,
            "admitted": 0,
            "completed": 0,
            "blocked": expired_reviews + len(reconciled) + len(linked_reconciled),
            "reconciled": len(reconciled) + len(linked_reconciled),
            "inbox_repaired": inbox_repaired,
            "inbox_expired": inbox_expired,
            "task_ids": [],
            "wait_reasons": [],
        }
        admissions = 0
        for candidate in candidates:
            if admissions >= DISPATCH_ADMISSION_LIMIT:
                break
            task = candidate
            readiness_error, readiness_reason = await self._readiness(task)
            if task.status is WorkBoardStatus.todo:
                async with self.session_provider() as db:
                    mutation = await self.repository.promote_task_ready(
                        db,
                        task.task_id,
                        expected_revision=task.task_revision,
                        actor_principal_id=self.runner_id,
                        actor_session_id=self.runner_session,
                        readiness_error=readiness_error,
                        readiness_reason=readiness_reason,
                        now=observed_at,
                    )
                if mutation is None:
                    continue
                if mutation.task.status is WorkBoardStatus.blocked:
                    receipt["blocked"] += 1
                    continue
                receipt["promoted"] += 1
                task = mutation.task
            if readiness_error:
                # A Ready row can be left behind by a configuration/input
                # change between passes.  Close that gate before claim so no
                # execution attempt is counted for a pre-admission denial.
                if task.status is WorkBoardStatus.ready:
                    # ADR-035 route blocks keep their stable code (rendered by
                    # the cockpit), like GoalSnapshot gates keep their text.
                    from src.model_fabric.retirement import ROUTE_BLOCK_REASONS
                    keep_reason = (readiness_error in _GOAL_SNAPSHOT_PREFLIGHT_ERRORS
                        or readiness_error in ROUTE_BLOCK_REASONS)
                    block_kind = (
                        "capability"
                        if keep_reason
                        else _stable_reason_code(readiness_error, fallback="capability")
                    )
                    block_reason = (
                        readiness_reason or readiness_error
                        if keep_reason
                        else _stable_reason_code(readiness_error, fallback="capability")
                    )
                    async with self.session_provider() as db:
                        await self.repository.block_ready_task(
                            db,
                            task.task_id,
                            expected_revision=task.task_revision,
                            block_kind=block_kind,
                            block_reason=block_reason,
                            actor_principal_id=self.runner_id,
                            actor_session_id=self.runner_session,
                            now=observed_at,
                        )
                    receipt["blocked"] += 1
                continue
            if task.status is not WorkBoardStatus.ready:
                continue
            browser_lane = None
            if _text(getattr(task, "capability_id", None)) == "browser.public-task.v1":
                # The lane is a resource admission guard, so acquire it before
                # claiming the board row.  A busy lane leaves the Ready row
                # untouched for the next managed pass and cannot consume an
                # attempt or durable job slot.
                from src.browser.task_lane import BrowserTaskLaneError, try_acquire_browser_task_lane

                try:
                    browser_lane = try_acquire_browser_task_lane(settings.workspace_dir)
                except BrowserTaskLaneError:
                    # A lane identity/permission/filesystem failure is a
                    # bounded capability wait. Do not claim or mutate the
                    # Ready row; expose one safe recovery reason on this pass
                    # so the operator can restore the managed workspace lane.
                    receipt["wait_reasons"].append(
                        {
                            "task_id": task.task_id,
                            "reason_code": "browser_lane_unavailable",
                            "recovery_action": "restore_browser_lane",
                        }
                    )
                    continue
                if browser_lane is None:
                    continue
            async with self.session_provider() as db:
                try:
                    claim = await self.repository.claim_ready_task(
                        db,
                        task.task_id,
                        expected_revision=task.task_revision,
                        lease_owner=self.runner_id,
                        lease_seconds=await self._effective_runtime(task),
                        now=observed_at,
                        actor_principal_id=self.runner_id,
                        actor_session_id=self.runner_session,
                    )
                except Exception:
                    if browser_lane is not None:
                        browser_lane.release()
                    raise
            if claim is None:
                if browser_lane is not None:
                    browser_lane.release()
                continue
            try:
                current_handoffs = await self._parent_handoff_context(claim.task)
                captured_handoffs = self._attempt_parent_handoffs(claim.attempt)
                if _safe_digest(current_handoffs) != _safe_digest(captured_handoffs):
                    raise TypedInputError(
                        "handoff_binding_stale",
                        "The verified parent handoff changed after the fenced claim",
                    )
                claim = replace(claim, parent_handoffs=tuple(captured_handoffs))
                # The candidate readiness result was advisory.  Re-read the
                # authenticated owner session and every provider-free
                # capability/authority prerequisite after the atomic claim and
                # immediately before any durable job admission.  A revoked
                # session or disabled lane must spend no durable effect.
                try:
                    post_claim_error, post_claim_reason = await self._post_claim_readiness(claim)
                except Exception as exc:
                    # A failed live recheck is itself a failed admission
                    # prerequisite.  Convert unexpected read failures into a
                    # typed denial so the fenced attempt is reconciled below
                    # instead of leaving a claimed lease behind.
                    raise TypedInputError(
                        _safe_error_code(exc),
                        "The post-claim authority check is unavailable",
                    ) from exc
                if post_claim_error:
                    raise TypedInputError(
                        post_claim_error,
                        post_claim_reason or post_claim_error,
                    )
            except TypedInputError as exc:
                # The board lease was claimed atomically, but the dependency
                # proof or live authority changed before durable job admission.
                # Close this proved-absent attempt and keep the task
                # recoverable.
                await self._close_unadmitted_or_block(
                    claim,
                    exc.code,
                    retryable_input=True,
                )
                if browser_lane is not None:
                    browser_lane.release()
                receipt["blocked"] += 1
                continue
            except Exception:
                if browser_lane is not None:
                    browser_lane.release()
                raise
            receipt["claimed"] += 1
            admissions += 1
            receipt["task_ids"].append(claim.task.task_id)
            if browser_lane is None:
                # Preserve the narrow test/adapter seam used by existing
                # non-browser capabilities; only the browser path receives a
                # resource lease argument.
                outcome = await self._admit_execute_project(claim)
            else:
                outcome = await self._admit_execute_project(claim, browser_lane=browser_lane)
            receipt["admitted"] += int(outcome.get("admitted", False))
            receipt["completed"] += int(outcome.get("completed", False))
            receipt["blocked"] += int(outcome.get("blocked", False))
        return receipt

    async def _parent_handoff_context(self, task: WorkBoardTask) -> list[dict[str, Any]]:
        """Load exact safe handoffs for every blocking parent before admission."""

        async with self.session_provider() as db:
            links = list(
                (
                    await db.execute(
                        select(WorkBoardLink).where(
                            WorkBoardLink.child_task_id == task.task_id
                        )
                    )
                ).scalars().all()
            )
            if not links:
                return []
            principal_id = _text(getattr(task, "owner_principal_id", None))
            session_id = _text(getattr(task, "owner_session_id", None))
            if not principal_id or not session_id:
                raise TypedInputError(
                    "handoff_owner_unavailable",
                    "The dependent task has no current owner binding",
                )
            owner = WorkBoardOwner(principal_id=principal_id, session_id=session_id)
            if any(
                link.owner_principal_id != owner.principal_id
                or link.owner_session_id != owner.session_id
                for link in links
            ):
                raise TypedInputError(
                    "handoff_owner_mismatch",
                    "A dependency link does not match the dependent task owner",
                )
            from src.work_board.review import parent_handoffs

            rows = await parent_handoffs(db, owner, task)
        if len(rows) != len(links) or any(
            not isinstance(row, Mapping)
            or row.get("status") != "verified"
            for row in rows
        ):
            raise TypedInputError(
                "handoff_materialization_required",
                "A blocking parent no longer has a current verified handoff",
            )
        safe_rows: list[dict[str, Any]] = []
        allowed = {
            "handoff_id",
            "schema_version",
            "parent_task_id",
            "child_task_id",
            "source_attempt_id",
            "status",
            "summary",
            "artifact_refs",
            "result_refs",
            "verification_receipt",
            "source_task_revision",
            "risks",
        }
        for row in rows:
            safe_rows.append({key: row[key] for key in allowed if key in row})
        safe_rows.sort(key=lambda row: (str(row.get("parent_task_id") or ""), str(row.get("handoff_id") or "")))
        encoded = json.dumps(safe_rows, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_PARENT_HANDOFF_CONTEXT_BYTES:
            raise TypedInputError(
                "handoff_context_too_large",
                "The verified parent handoff context exceeds the bounded input limit",
            )
        return safe_rows

    @staticmethod
    def _attempt_parent_handoffs(attempt: WorkBoardAttempt) -> list[dict[str, Any]]:
        """Read the exact safe context captured with this immutable attempt."""

        try:
            value = json.loads(getattr(attempt, "parent_handoff_context_json", "[]") or "[]")
        except (TypeError, ValueError) as exc:
            raise TypedInputError("handoff_binding_invalid", "The persisted parent handoff is malformed") from exc
        if not isinstance(value, list):
            raise TypedInputError("handoff_binding_invalid", "The persisted parent handoff is malformed")
        encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > MAX_PARENT_HANDOFF_CONTEXT_BYTES:
            raise TypedInputError("handoff_context_too_large", "The persisted parent handoff exceeds its bounded limit")
        if not value:
            if getattr(attempt, "parent_handoff_digest", None):
                raise TypedInputError("handoff_binding_invalid", "The empty parent handoff has an unexpected digest")
            return []
        if _safe_digest(value) != _text(getattr(attempt, "parent_handoff_digest", None)):
            raise TypedInputError("handoff_binding_invalid", "The persisted parent handoff digest does not match")
        allowed = {
            "handoff_id",
            "schema_version",
            "parent_task_id",
            "child_task_id",
            "source_attempt_id",
            "status",
            "summary",
            "artifact_refs",
            "result_refs",
            "verification_receipt",
            "source_task_revision",
            "risks",
        }
        seen_parents: set[str] = set()
        for row in value:
            if not isinstance(row, Mapping) or set(row) - allowed:
                raise TypedInputError("handoff_binding_invalid", "The persisted parent handoff contains unsafe fields")
            parent_id = _text(row.get("parent_task_id"))
            source_attempt_id = row.get("source_attempt_id")
            if (
                not _text(row.get("handoff_id"))
                or row.get("schema_version") != "work_board_handoff.v1"
                or row.get("status") != "verified"
                or _text(row.get("child_task_id")) != str(attempt.task_id)
                or not parent_id
                or parent_id in seen_parents
                or not isinstance(source_attempt_id, str)
                or not _SAFE_HANDOFF_ATTEMPT_ID.fullmatch(source_attempt_id)
                or not isinstance(row.get("summary"), str)
                or not isinstance(row.get("verification_receipt"), Mapping)
                or row["verification_receipt"].get("status") != "verified"
                or not isinstance(row.get("artifact_refs"), list)
                or not isinstance(row.get("result_refs"), list)
            ):
                raise TypedInputError("handoff_binding_invalid", "The persisted parent handoff binding is incomplete")
            seen_parents.add(parent_id)
        return [dict(row) for row in value]

    async def validate_retry(
        self,
        owner: WorkBoardOwner,
        task_id: str,
        *,
        expected_revision: int,
    ) -> None:
        """Run live retry gates before the board projection is reopened.

        Repository retry is intentionally a small CAS kernel.  This method is
        the execution-plane preflight: it revalidates the owner session, goal,
        typed capability input, schedule, dependencies, and the capability's
        current grant/configuration without admitting a new run.  A failed
        gate leaves the task Blocked and exposes only a bounded recovery code.
        """

        async with self.session_provider() as db:
            detail = await self.repository.get_detail(db, owner, task_id)
            task = detail["task"]
            if task.capability_id == "work.document-compare.v1":
                await self.repository.require_generic_recovery_allowed(db, task)
            parent_ids = list(detail.get("parents") or [])
            if task.task_revision != int(expected_revision):
                raise BoardError("stale_revision", "The task changed before retry preflight", status_code=409)
            if task.status is not WorkBoardStatus.blocked:
                raise BoardError("illegal_transition", "Only blocked tasks can be retried", status_code=409)
            parent_statuses = []
            if parent_ids:
                parent_statuses = list(
                    (
                        await db.execute(
                            select(WorkBoardTask.status).where(
                                col(WorkBoardTask.task_id).in_(parent_ids),
                                WorkBoardTask.owner_principal_id == owner.principal_id,
                                WorkBoardTask.owner_session_id == owner.session_id,
                            )
                        )
                    ).scalars().all()
                )

        def gate_error(code: str, message: str) -> NoReturn:
            raise BoardError(
                "retry_prerequisite",
                message,
                status_code=409,
                reason_code=_stable_reason_code(code, fallback="capability"),
                recovery_action=_preflight_recovery_action(code),
            )

        readiness_error, readiness_reason = await self._readiness(task)
        if readiness_error:
            gate_error(readiness_error, readiness_reason or "A current retry prerequisite is unavailable")
        if task.scheduled_at is not None and _utc_datetime(task.scheduled_at) > _utc_datetime(self.now()):
            gate_error("scheduled_not_due", "The task schedule has not reached its retry eligibility time")
        if any(status is not WorkBoardStatus.done for status in parent_statuses):
            gate_error("dependency_unfinished", "Every blocking parent must be Done before retry")
        try:
            inputs = _resolve_parse_typed_input(task)
        except TypedInputError as exc:
            gate_error(exc.code, "The task typed input is not currently executable")

        capability = _text(task.capability_id)
        try:
            if capability == "guardian.research-watch.v1":
                from src.guardian.source_watch import _goal_admission, source_watch_service

                watch = await source_watch_service.get_watch(
                    _text(inputs["watch_id"]),
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                )
                if not isinstance(watch, Mapping) or _text(watch.get("state")) != "active":
                    gate_error("watch_not_active", "The source watch is not currently active")
                if int(watch.get("plan_revision") or 0) != int(inputs["expected_plan_revision"]):
                    gate_error("watch_plan_revision_stale", "The source watch plan revision changed")
                async with self.session_provider() as db:
                    source_goal = (
                        await db.execute(select(Goal).where(Goal.id == task.goal_id))
                    ).scalar_one_or_none()
                if source_goal is None:
                    gate_error("goal_not_found", "The source watch goal is unavailable")
                admitted, admission_reason, _budget = _goal_admission(source_goal)
                if not admitted:
                    gate_error(admission_reason, "The source watch consent or budget is not currently admitted")
            elif capability == "engineering.repo-change.v1":
                from src.api.workflows import (
                    RepoSandboxError,
                    RootlessDockerRepoSandbox,
                    _resolve_repo_change_candidate,
                    authenticate_repo_change_operator,
                )

                await authenticate_repo_change_operator(
                    task.owner_session_id,
                    owner_principal_id=task.owner_principal_id,
                )
                preflight = RootlessDockerRepoSandbox().preflight()
                if not preflight.ok:
                    gate_error(_text(preflight.reason) or "repo_isolation_unavailable", "The repository isolation prerequisite is unavailable")
                await _resolve_repo_change_candidate(
                    candidate_id=_text(inputs["candidate_id"]),
                    goal_id=task.goal_id,
                    goal_revision=task.goal_revision,
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                    evidence_refs=list(inputs.get("evidence_refs") or []),
                )
            elif capability == "work.github-followthrough.v1":
                from src.extensions.github_followthrough import GitHubFollowthroughService

                connection = await GitHubFollowthroughService().get_connection(task.owner_principal_id)
                if _text(connection.get("mode")) != "active":
                    gate_error("github_connection_not_active", "The GitHub connection is not currently active")
                if not bool(connection.get("credential_configured")):
                    gate_error("credential_not_configured", "The GitHub credential is not currently configured")
                if int(connection.get("revision") or 0) != int(inputs["connection_revision"]):
                    gate_error("connection_revision_stale", "The GitHub connection revision changed")
                try:
                    operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
                except AuthFailure as exc:
                    gate_error(exc.code, "The GitHub owner session is no longer valid")
                from src.extensions.github_consent import require_followthrough_consent
                await require_followthrough_consent(principal=task.owner_principal_id,
                    root=task.owner_session_id, action=inputs["action"],
                    repository=connection["repository"], revision=inputs["connection_revision"])
            elif capability == "guardian-routine.v1":
                from src.workflows.routines import routine_service

                routine = await routine_service.read(
                    _text(inputs["routine_id"]),
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                )
                if not isinstance(routine, Mapping) or _text(routine.get("state")) != "active":
                    gate_error("routine_not_active", "The reusable procedure is not currently active")
                if int(routine.get("revision") or 0) != int(inputs["expected_routine_revision"]):
                    gate_error("routine_revision_stale", "The reusable procedure revision changed")
                versions = _as_list(routine.get("versions"))
                selected = next(
                    (
                        version
                        for version in versions
                        if isinstance(version, Mapping)
                        and int(version.get("version") or 0) == int(inputs["version"])
                    ),
                    None,
                )
                package = _as_mapping(routine.get("package"))
                if selected is None or not _text(selected.get("installed_package_digest")):
                    gate_error("routine_version_not_installed", "The selected routine version is not installed")
                if _text(package.get("status")) != "active" or _text(package.get("digest")) != _text(selected.get("installed_package_digest")):
                    gate_error("package_review_required", "The routine package review is not current")
                external_code, external_reason = await self._routine_external_preflight(task, selected)
                if external_code:
                    gate_error(external_code, external_reason or "The procedure's GitHub prerequisite is unavailable")
                from src.guardian.source_watch import source_watch_service

                watch = await source_watch_service.get_watch(
                    _text(inputs["source_watch_id"]),
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                )
                if (
                    not isinstance(watch, Mapping)
                    or int(watch.get("plan_revision") or 0) != int(inputs["expected_watch_revision"])
                ):
                    gate_error("watch_plan_revision_stale", "The routine source watch revision changed")
        except BoardError:
            raise
        except Exception as exc:
            gate_error(_safe_error_code(exc), "A current capability prerequisite is unavailable")

    async def release_refused_draft(self, owner: WorkBoardOwner, task_id: str) -> None:
        """Close the root of a refused Board draft so its retry can be admitted (#1144).

        A blocked or failed root stays outstanding and holds the Goal's slot, so the
        next attempt would be denied. A mail draft or meeting brief makes no external
        change: a refused root, or one whose worker died, is cancelled when its
        ledger has nothing unresolved. A refused draft whose root
        is in any other state is not proven closed, so its retry is refused.
        """
        from src.runtime_plugins.board_worker_turns import BOARD_WORKER_REFUSALS
        async with self.session_provider() as db:
            task = await self.repository.get_task(db, owner, task_id)
            refused = task.block_reason in BOARD_WORKER_REFUSALS
            if (task.status is not WorkBoardStatus.blocked
                    or _text(task.capability_id) not in _BOARD_DRAFT_CAPABILITIES
                    or task.idempotency_scope in {"communication-source", PROCEDURE_LEAF_SCOPE}
                    or not (refused or task.block_kind == "transient")):
                return
            job_id = await db.scalar(select(WorkBoardAttempt.workflow_run_id).where(
                WorkBoardAttempt.task_id == task_id).order_by(col(WorkBoardAttempt.created_at).desc()).limit(1))
        current = await self.jobs.get_job(job_id) if job_id else None
        if not isinstance(current, Mapping) or _status(current) == "cancelled":
            return
        code = _text(current.get("failure_reason"))
        if (_status(current) in {"blocked", "failed"} and not _job_has_unsafe_effects(current.get("effects"))
                and code in {*BOARD_WORKER_REFUSALS, "deadline_expired", "stale_lease_requires_reconciliation"}):
            try:
                current = await self.jobs.transition_job(
                    job_id, "cancelled", expected_state=_status(current),
                    expected_revision=int(current.get("revision") or 0),
                    reason=code, result={"memory_status": "no_learning", "refused": code},
                    result_summary="Board draft closed by the operator's retry")
            except DurableJobError as exc:
                raise BoardError("attempt_reconcile_required",
                                 "The earlier attempt changed during the retry; refresh the task",
                                 status_code=409) from exc
            if _status(current) == "cancelled":
                return
        if refused:
            raise BoardError("attempt_reconcile_required",
                             "The refused attempt is not closed yet, so it cannot be retried", status_code=409)

    async def validate_unblock(
        self,
        owner: WorkBoardOwner,
        task_id: str,
        *,
        expected_revision: int,
    ) -> None:
        """Validate the live gates before exposing or applying manual unblock.

        The repository owns the transition CAS. This preflight keeps a stale
        owner session, goal revision, or Review evidence from making an
        ``unblock`` control look usable after the projection was cached.
        Ready capability and schedule gates are recomputed at mutation time; a
        failed gate restores Todo, which remains non-dispatchable until the
        scheduler admits it again.
        """

        def gate_error(code: str, message: str) -> NoReturn:
            raise BoardError(
                "unblock_prerequisite",
                message,
                status_code=409,
                reason_code=_stable_reason_code(code, fallback="restore_prerequisite"),
                recovery_action="restore_prerequisite",
            )

        async with self.session_provider() as db:
            detail = await self.repository.get_detail(db, owner, task_id)
            task = detail["task"]
            attempts = list(detail.get("attempts") or [])
            if task.task_revision != int(expected_revision):
                raise BoardError(
                    "stale_revision",
                    "The task changed before unblock preflight",
                    status_code=409,
                )
            from src.work_board.review import _is_handoff_reconciliation_block

            is_handoff_recovery = _is_handoff_reconciliation_block(
                task.block_kind,
                task.block_reason,
            )
            if task.status is not WorkBoardStatus.blocked or not (
                task.block_kind == "operator" or is_handoff_recovery
            ):
                raise BoardError(
                    "typed_reconcile_required",
                    "Only an operator block or verified handoff recovery can use generic unblock",
                    status_code=409,
                    reason_code="typed_reconcile_required",
                    recovery_action="restore_prerequisite",
                )
            if any(attempt.ended_at is None for attempt in attempts):
                raise BoardError(
                    "attempt_reconcile_required",
                    "An active or pending attempt requires typed recovery before unblock",
                    status_code=409,
                    reason_code="reconcile_admission_binding",
                    recovery_action="reconcile_admission_binding",
                )
            source = _text(task.block_source_status)
            if source not in {
                WorkBoardStatus.triage.value,
                WorkBoardStatus.todo.value,
                WorkBoardStatus.ready.value,
                WorkBoardStatus.review.value,
            }:
                raise BoardError(
                    "invalid_recovery_target",
                    "The operator block has no safe prior board phase",
                    status_code=409,
                    reason_code="restore_prerequisite",
                    recovery_action="restore_prerequisite",
                )

        try:
            operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
        except AuthFailure as exc:
            if not (
                settings.deployment_environment == "test"
                and settings.operator_auth_allow_unauthenticated_tests
                and task.owner_session_id == "test-auth-bypass"
                and task.owner_principal_id == "operator:test-bypass"
            ):
                gate_error(exc.code, "The task owner session is no longer valid")
            operator = None
        if operator is not None and str(operator.principal.principal_id) != str(task.owner_principal_id):
            gate_error("goal_owner_unbound", "The task owner session belongs to another principal")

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
            if source == WorkBoardStatus.review.value:
                try:
                    # Keep dispatcher visibility and repository mutation
                    # authority on the same immutable, attempt-bound Review
                    # evidence rule.
                    await self.repository._validate_review_recovery(db, task)
                except BoardError as exc:
                    gate_error(
                        exc.code,
                        "The Review phase has no required named reviewer"
                        if exc.code == "reviewer_required"
                        else exc.message,
                    )
        if goal is None:
            gate_error("goal_revision_stale", "The task goal is missing, stale, or no longer owner-bound")
        goal_status = _text(getattr(goal, "status", None))
        if goal_status and goal_status not in {"active", "draft"}:
            gate_error("goal_not_admitted", "The task goal is not currently executable")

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
        """Persist cancellation, clean up the adapter, then reconcile safely."""

        async with self.session_provider() as db:
            detail = await self.repository.get_detail(db, owner, task_id)
        task = detail["task"]
        if task.task_revision != int(expected_revision):
            raise BoardError("stale_revision", "The task changed before cancellation", status_code=409)
        if task.capability_id == "agent.task.v1":
            # Cancellation uses its fixed authority-reducing compiler, never
            # an execution lease or the generic no-process cleanup adapter.
            latest = detail["attempts"][0] if detail["attempts"] else None
            if latest is None or not latest.workflow_run_id:
                raise BoardError("admission_reconcile_required", "The original task admission must be reconciled before cancellation", status_code=409)
            source = self.general_tasks.repository_source_service if self.general_tasks is not None else None
            if source is not None:
                from src.workflows.repo_repair_stop import repository_stop_for_parent
                try:
                    stopped = await repository_stop_for_parent(source, self.jobs,
                        parent_id=latest.workflow_run_id, general_task_service=self.general_tasks,
                        owner=owner, request_stop=True)
                except Exception as exc:
                    raise BoardError("repository_stop_blocked", "Inspect the original repository stop evidence", status_code=409) from exc
                if stopped is not None:
                    return stopped["projection"]
            try:
                cancelled = await self.jobs.cancel_general_task_native_parent(latest.workflow_run_id,
                    operator_owner=owner, expected_task_revision=expected_revision,
                    authority_commit=authority_commit)
            except BoardError:
                raise
            except Exception as exc:
                raise BoardError("general_task_cancel_blocked", "Refresh the original cancellation state; missing or changed evidence requires reconciliation", status_code=409) from exc
            if self.general_tasks is not None:
                try:
                    await self.general_tasks.observe_native_cancellation(self.jobs, latest.workflow_run_id)
                except Exception as exc:
                    logger.info("native cancellation retains original recovery: %s", type(exc).__name__)
            async with self.session_provider() as db:
                current_task = await self.repository.get_task(db, owner, task_id)
                current_attempt = await db.get(WorkBoardAttempt, cancelled["attempt"].attempt_id)
                if current_attempt is None or current_attempt.workflow_run_id != latest.workflow_run_id:
                    raise BoardError("general_task_cancel_blocked", "Inspect the original cancellation binding", status_code=409)
                from src.workflows.general_task_guard import read_general_task_native_cancel
                try:
                    read_general_task_native_cancel(await self.jobs._fetch(db, latest.workflow_run_id), current_task, current_attempt)
                except Exception as exc:
                    raise BoardError("general_task_cancel_blocked", "Refresh the original cancellation state; changed evidence requires reconciliation", status_code=409) from exc
                event = cancelled["event"]
                if event is None:
                    replay_detail = await self.repository.get_detail(db, owner, task_id)
                    cancel_key = f"work-board-cancel:{task_id}:{current_attempt.attempt_id}"
                    event = next((item for item in replay_detail.get("events", [])
                        if item.kind == "attempt.cancel_requested"
                        and _load_json_mapping(item.metadata_json).get("cancel_key") == cancel_key), None)
                    if event is None:
                        raise BoardError("general_task_cancel_blocked", "The original cancellation action receipt is unavailable", status_code=409)
            return BoardAttemptProjection(current_task, current_attempt, event)
        latest = detail["attempts"][0] if detail["attempts"] else None
        if (latest is not None and task.status is WorkBoardStatus.blocked and holds_goal_slot(task, latest)
                and intent_guard is None and authority_commit is None):
            return await self._close_blocked_run(owner, task, latest, reason=reason)
        if task.status is not WorkBoardStatus.running:
            raise BoardError("illegal_transition", "Only a running task can be cancelled", status_code=409)
        active = next((attempt for attempt in detail["attempts"] if attempt.ended_at is None), None)
        if active is None:
            raise BoardError("attempt_not_found", "The running task has no active attempt", status_code=409)
        job_id = _text(active.workflow_run_id)
        if not job_id:
            raise BoardError(
                "admission_reconcile_required",
                "Cancellation waits for the pending admission binding to be reconciled",
                status_code=409,
            )

        if task.capability_id == "engineering.repo-repair.v1" and self.general_tasks is not None:
            source = self.general_tasks.repository_source_service
            if source is not None:
                from src.workflows.repo_repair_source import repository_source_root
                async with self.session_provider() as db:
                    source_owned = await repository_source_root(db, job_id=job_id, owner=owner)
                if source_owned:
                    from src.workflows.repo_repair_stop import stop_repository_root
                    try:
                        stopped = await stop_repository_root(source, self.jobs, job_id=job_id,
                            owner=owner, general_task_service=self.general_tasks)
                    except Exception as exc:
                        raise BoardError("repository_stop_blocked", "Inspect the original repository stop evidence", status_code=409) from exc
                    return stopped["repository_projection"]

        # Validate the complete immutable binding before recording intent.  A
        # caller must never cancel a run merely because it guessed its ID.
        inputs = _resolve_parse_typed_input(task)
        projection = await self.jobs.get_job(job_id)
        if not isinstance(projection, Mapping):
            raise BoardError("workflow_run_not_found", "The linked durable run is unavailable", status_code=409)
        binding_job_id = await self._lookup_linked_binding(task, active, inputs)
        if binding_job_id != job_id:
            raise BoardError("workflow_identity_conflict", "The durable run binding does not match this attempt")
        if _text(task.capability_id) == "browser.public-task.v1":
            expected_identity = self._persisted_browser_identity(task, active, inputs, projection)
        elif _text(task.capability_id) == GOAL_SNAPSHOT_CAPABILITY:
            expected_identity = self._expected_identity_for_task(
                task,
                active,
                inputs,
                projection,
                runtime_seconds=await self._effective_runtime(task),
            )
        else:
            expected_identity = self._canonical_identity_from_projection(
                task,
                active,
                inputs,
                projection,
            )
        async with self.session_provider() as db:
            await self.repository.validate_attempt_binding(
                db,
                owner,
                task.task_id,
                active.attempt_id,
                workflow_run_id=job_id,
                board_fence=active.fencing_token,
                lease_owner=active.lease_owner or self.runner_id,
                workflow_projection=projection,
                expected_identity=expected_identity,
            )
            intent = await self.repository.request_cancel(
                db,
                owner,
                task.task_id,
                expected_revision=task.task_revision,
                attempt_id=active.attempt_id,
                board_fence=active.fencing_token,
                lease_owner=active.lease_owner or self.runner_id,
                actor_principal_id=self.runner_id,
                actor_session_id=self.runner_session,
                intent_guard=intent_guard,
            )
        task = intent.task

        if intent.idempotent_replay:
            # The durable cancel intent/event is already present.  A repeated
            # click with the fresh task revision must be a read-only replay;
            # running cleanup/projection again could append a second board
            # event or advance the task revision while the first recovery is
            # still in flight.  Startup reconciliation owns any unfinished
            # adapter cleanup.
            async with self.session_provider() as db:
                detail = await self.repository.get_detail(db, owner, task_id)
            replay_attempt = next(
                (
                    item
                    for item in detail.get("attempts", [])
                    if item.attempt_id == active.attempt_id
                ),
                active,
            )
            replay_event = next(
                (
                    item
                    for item in reversed(detail.get("events", []))
                    if item.kind == "attempt.cancel_requested"
                ),
                intent.event,
            )
            return BoardAttemptProjection(
                task=detail["task"],
                attempt=replay_attempt,
                event=replay_event,
            )

        cleanup_receipts, receipts, cleanup_proven, checkpoint_proven = await self._stop_attempt_tree(
            task, active, inputs, projection, reason=reason, reason_code="operator_cancelled")
        root = await self.jobs.get_job(job_id)
        return await self._project_cancel_result(
            task,
            active,
            root,
            [*cleanup_receipts, *receipts],
            cleanup_proven=cleanup_proven and checkpoint_proven,
        )

    async def blocked_run_closable(self, task: WorkBoardTask, attempt: WorkBoardAttempt | None) -> bool:
        """Whether a blocked card's run has stopped with nothing unresolved anywhere in its tree."""

        runs = await self._stopped_run_tree(task, attempt)
        return runs is not None

    async def _stopped_run_tree(
        self, task: WorkBoardTask, attempt: WorkBoardAttempt | None,
    ) -> list[WorkflowRunState] | None:
        """The card's run and its descendants, or None while any of them is active or unresolved.

        A run still marked running has stopped once its worker's lease ended: no worker
        can write to it any more, and nothing else recovers it behind an ended attempt.
        """

        if attempt is None or not holds_goal_slot(task, attempt):
            return None
        root_id = _text(attempt.workflow_run_id)
        async with self.session_provider() as db:
            runs = list((await db.execute(select(WorkflowRunState).where(or_(
                col(WorkflowRunState.run_identity) == root_id,
                col(WorkflowRunState.root_run_identity) == root_id,
                col(WorkflowRunState.parent_run_identity) == root_id,
            )).execution_options(populate_existing=True))).scalars())
        root = next((run for run in runs if run.run_identity == root_id), None)
        if (root is None or root.status not in {"blocked", "failed", "running"} or root.goal_id != task.goal_id
                or root.owner_principal_id != task.owner_principal_id):
            return None
        for run in runs:
            lease_ended = run.status == "running" and (
                run.lease_expires_at is None or _utc_datetime(run.lease_expires_at) <= _utc_datetime(self.now()))
            try:
                effects = json.loads(run.effect_receipts_json or "[]")
            except ValueError:
                return None
            if (not (lease_ended or run.status in {"succeeded", "degraded", "cancelled", "blocked", "failed"})
                    or _job_has_unsafe_effects(effects)):
                return None
        return runs

    async def _close_blocked_run(
        self, owner: WorkBoardOwner, task: WorkBoardTask, attempt: WorkBoardAttempt, *, reason: str,
    ) -> BoardAttemptProjection:
        """The operator's cancel for a run that already stopped: close its tree and free the Goal's slot."""

        unresolved = BoardError("attempt_reconcile_required",
                                "This run is still active or has an unresolved effect, so it cannot be closed",
                                status_code=409)
        runs = await self._stopped_run_tree(task, attempt)
        if runs is None:
            raise unresolved
        abandoned = [run.run_identity for run in runs if run.status == "running"]
        if abandoned:
            # The existing stale-run recovery settles each one, and keeps anything unresolved as unresolved.
            try:
                for job_id in abandoned:
                    await self.jobs.recover_stale_job(job_id, now=self.now(), goal_may_have_changed=True)
            except (DurableJobError, InferenceAccountingError) as exc:
                raise unresolved from exc
            if await self._stopped_run_tree(task, attempt) is None:
                raise unresolved
        await self.jobs.cancel_job_tree(_text(attempt.workflow_run_id), reason=reason[:128])
        if _status(await self.jobs.get_job(_text(attempt.workflow_run_id))) != "cancelled":
            raise unresolved
        async with self.session_provider() as db:
            closed = await self.repository.close_blocked_run(db, owner, task.task_id,
                expected_revision=task.task_revision, attempt_id=attempt.attempt_id)
        return BoardAttemptProjection(closed.task, attempt, closed.event)

    def _expected_identity_for_task(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        projection: Mapping[str, Any],
        *,
        runtime_seconds: int = DEFAULT_RUNTIME_SECONDS,
    ) -> dict[str, Any]:
        if _text(task.capability_id) == GOAL_SNAPSHOT_CAPABILITY:
            spec, _inputs, expected_job_id, _owner, _runtime = self._build_spec(
                task,
                attempt,
                runtime_seconds=runtime_seconds,
            )
            return {
                "job_id": expected_job_id,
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
            }
        return _dispatcher_cls()._direct_expected_identity(task, attempt, inputs, projection)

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
        """The one stop sequence shared by operator cancel and the #1025 lifecycle drain.

        Checkpoint the cancel intent into the authoritative durable run, run the
        capability cleanup hook, then cancel the durable tree. Returns
        ``(hook_receipts, tree_receipts, cleanup_proven, checkpoint_proven)``;
        callers then read the root back and require the tree readback.
        """
        job_id = _text(active.workflow_run_id)
        # Mirror the board intent into the authoritative durable run before
        # adapter cleanup.  A crash after this checkpoint is replayed from the
        # persisted attempt binding and cannot silently relaunch work.
        checkpoint_proven = True
        lease = _as_mapping(projection.get("lease"))
        raw_lease_fence = lease.get("fencing_token")
        if _status(projection) == "running" and _text(lease.get("owner")) and raw_lease_fence is not None:
            try:
                await self.jobs.record_checkpoint(
                    job_id,
                    checkpoint_id="cancel_requested",
                    state={"phase": "cancel_requested", "reason_code": reason_code},
                    owner=_text(lease.get("owner")),
                    fencing_token=int(raw_lease_fence),
                    expected_revision=projection.get("revision"),
                )
            except Exception:
                # The adapter/root readback below remains authoritative.  A
                # failed checkpoint is treated as an unproven cleanup path.
                logger.info("durable cancel intent checkpoint requires reconciliation for %s", job_id)
                checkpoint_proven = False

        cleanup_receipts, cleanup_proven = await self._cleanup_adapter(
            task,
            active,
            inputs,
            projection,
            reason=reason,
        )
        # The common tree cleanup is still required after adapter-specific
        # hooks: descendants are authoritative durable jobs and are cancelled
        # before their root.  It is idempotent for a hook that already ended
        # the root.
        try:
            receipts = await self.jobs.cancel_job_tree(job_id, reason=reason[:128])
        except Exception:
            receipts = []
            cleanup_proven = False
        return cleanup_receipts, receipts, cleanup_proven, checkpoint_proven

    async def drain_attempt_past_bound(self, task_id: str, attempt_id: str, *,
                                       reason: str = "dispatch_drain_timeout") -> dict[str, Any]:
        """#1025: stop one attempt still live past the lifecycle drain bound.

        The attempt goes through the operator cancel's own stop sequence
        (``_stop_attempt_tree``: cancel-intent checkpoint, capability cleanup
        hook, ``cancel_job_tree``) and its readback (``_cancel_tree_readback``
        of the re-read root and every returned descendant). The result is
        ``cleanup_proven`` only when the checkpoint and hook are proven, the
        tree readback passes, the root is not in an uncertain external-effect
        state and the process-local worker is no longer alive; otherwise it is
        ``unknown`` and the caller must not flip the owner. The board attempt
        itself is left to its existing lease recovery and reconciliation.
        """
        key = (task_id, attempt_id)
        worker = self._active_worker_tasks.get(key)
        receipts: list[dict[str, Any]] = []
        proven = False
        job_id = ""
        try:
            async with self.session_provider() as db:
                task = await db.get(WorkBoardTask, task_id)
                attempt = await db.get(WorkBoardAttempt, attempt_id)
            job_id = _text(getattr(attempt, "workflow_run_id", None))
            if task is not None and attempt is not None and job_id:
                try:
                    inputs = _resolve_parse_typed_input(task)
                except Exception:
                    inputs = {}
                projection = await self.jobs.get_job(job_id)
                if not isinstance(projection, Mapping):
                    projection = {}
                # The operator cancel's own sequence: checkpoint, hook, tree cancel ...
                hook_receipts, tree_receipts, hook_proven, checkpoint_proven = await self._stop_attempt_tree(
                    task, attempt, inputs, projection, reason=reason, reason_code=reason[:64])
                receipts.extend([*hook_receipts, *tree_receipts])
                # ... then its readback: the root and every returned descendant are
                # re-read; an uncertain external effect or live row is never "cancelled".
                root = await self.jobs.get_job(job_id)
                tree_proven = await self._cancel_tree_readback(job_id, root, [*hook_receipts, *tree_receipts])
                proven = bool(hook_proven and checkpoint_proven and tree_proven
                              and _status(root) not in UNCERTAIN_EXTERNAL_EFFECT_STATUSES)
        except Exception:
            logger.warning("drain cleanup for %s/%s unavailable", task_id, attempt_id, exc_info=True)
            proven = False
        if worker is not None and not worker.done() and worker is not asyncio.current_task():
            # An unadmitted attempt (no durable run yet) or a hook that left the
            # worker running: cancel it and wait, bounded, never release it early.
            worker.cancel()
            try:
                await get_clock().wait_for(asyncio.shield(worker), timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            if not job_id:
                proven = worker.done()
        alive = worker is not None and not worker.done()
        status = "cancelled" if proven and not alive else "unknown"
        return {"task_id": task_id, "attempt_id": attempt_id, "job_id": job_id or None, "status": status,
                "cleanup_proven": bool(proven and not alive), "worker_alive": alive,
                "receipts": [{"job_id": item.get("job_id"), "status": item.get("status")}
                             for item in receipts if isinstance(item, Mapping)]}

    async def _cleanup_adapter(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        projection: Mapping[str, Any],
        *,
        reason: str,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Invoke the existing capability cleanup hook with its own fences."""

        capability = _text(task.capability_id)
        receipts: list[dict[str, Any]] = []
        try:
            if capability == "work.document-compare.v1":
                worker = self._active_worker_tasks.get((task.task_id, attempt.attempt_id))
                if worker is not None and worker is not asyncio.current_task() and not worker.done():
                    worker.cancel()
                    try:
                        await get_clock().wait_for(asyncio.shield(worker),timeout=5)
                    except asyncio.CancelledError:pass
                    except asyncio.TimeoutError:return receipts,False
                from src.work_board.document_compare_native import cleanup_proven, reconcile_reap
                latest = await self.jobs.get_job(_text(attempt.workflow_run_id))
                proven = isinstance(latest,Mapping) and cleanup_proven(task,attempt,latest)
                if proven:
                    latest = await reconcile_reap(self.jobs,task,attempt)
                receipts.append({"job_id":attempt.workflow_run_id,"status":"cancelled" if proven else "unknown",
                    "reason_code":"document_parser_reaped" if proven else "document_parser_quiescence_unknown"})
                return receipts,bool(proven)
            if is_tool_package(capability):
                worker = self._active_worker_tasks.get((task.task_id, attempt.attempt_id))
                if worker is not None and worker is not asyncio.current_task() and not worker.done():
                    worker.cancel()
                    try:
                        await get_clock().wait_for(asyncio.shield(worker), timeout=5)
                    except asyncio.CancelledError:
                        pass
                    except asyncio.TimeoutError:
                        return receipts, False
                from src.work_board.tool_package_native import cleanup_proven
                latest = await self.jobs.get_job(_text(attempt.workflow_run_id))
                proven = isinstance(latest, Mapping) and cleanup_proven(task, attempt, latest)
                receipts.append({"job_id":attempt.workflow_run_id,"status":"cancelled" if proven else "unknown",
                    "reason_code":"tool_package_reaped" if proven else "tool_package_cleanup_unproven"})
                return receipts, bool(proven)
            if capability in {"browser.public-task.v1", "work.evidence-dossier.v1", "work.local-evidence-report.v1", "memory.opportunity-preference.v1", "inference.near-text.v1"}:
                worker = self._active_worker_tasks.get((task.task_id, attempt.attempt_id))
                if worker is not None and worker is not asyncio.current_task() and not worker.done():
                    worker.cancel()
                    try:
                        await get_clock().wait_for(asyncio.shield(worker), timeout=5)
                    except asyncio.CancelledError:
                        pass
                    except asyncio.TimeoutError:
                        return receipts, False
                latest = await self.jobs.get_job(_text(attempt.workflow_run_id))
                if capability == "browser.public-task.v1":
                    return receipts, isinstance(latest, Mapping) and _browser_cleanup_receipt_proven(latest)
                # A missing process-local worker with a running durable lease
                # after restart is uncertain until that exact lease settles.
                return receipts, bool(worker is not None and worker.done()) or _status(latest) in {"accepted", "queued", "succeeded", "cancelled", "blocked", "failed"}
            if capability == GOAL_SNAPSHOT_CAPABILITY:
                worker = self._active_worker_tasks.get((task.task_id, attempt.attempt_id))
                if worker is not None and worker is not asyncio.current_task() and not worker.done():
                    worker.cancel()
                    try:
                        await worker
                    except asyncio.CancelledError:
                        pass
                return receipts, True
            if capability == "guardian.research-watch.v1":
                from src.guardian.source_watch import source_watch_service

                watch = await source_watch_service.get_watch(
                    _text(inputs["watch_id"]),
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                )
                if not isinstance(watch, Mapping):
                    return receipts, False
                if int(watch.get("plan_revision") or 0) != int(inputs["expected_plan_revision"]):
                    receipts.append({"job_id": attempt.workflow_run_id, "status": "unknown", "reason_code": "goal_revision_stale"})
                    return receipts, False
                result = await source_watch_service.cancel_watch_job(
                    watch_id=_text(inputs["watch_id"]),
                    job_id=_text(attempt.workflow_run_id),
                    expected_plan_revision=int(watch.get("plan_revision") or 0),
                    expected_fencing_token=int(watch.get("active_job_fence") or 0),
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                )
                receipts.append({"job_id": attempt.workflow_run_id, "status": _status(result), "reason_code": "cancelled"})
                return receipts, _status(result) == "cancelled"
            if capability == "engineering.repo-change.v1":
                from src.api.workflows import (
                    authenticate_repo_change_operator,
                    cancel_repo_change_for_authenticated_operator,
                )

                operator = await authenticate_repo_change_operator(
                    task.owner_session_id,
                    owner_principal_id=task.owner_principal_id,
                )
                result = await cancel_repo_change_for_authenticated_operator(
                    _text(attempt.workflow_run_id),
                    operator=operator,
                    reason=reason,
                )
                result_status = _status(result)
                proven = result_status == "cancelled"
                receipts.append(
                    {
                        "job_id": attempt.workflow_run_id,
                        "status": "cancelled" if proven else "unknown",
                        "reason_code": "operator_cancelled" if proven else "cleanup_unproven",
                    }
                )
                return receipts, proven
            if capability == "engineering.repo-repair.v1":
                # Repair execution uses the same authenticated owner/session
                # boundary as the HTTP workflow route.  The route helper
                # forwards the original dispatch attempt/fence recorded in
                # the durable checkpoint; this board cancellation lease is
                # only the current ownership/revocation check.
                from src.api.workflows import (
                    authenticate_repo_change_operator,
                    cancel_repo_change_for_authenticated_operator,
                )

                operator = await authenticate_repo_change_operator(
                    task.owner_session_id,
                    owner_principal_id=task.owner_principal_id,
                )
                result = await cancel_repo_change_for_authenticated_operator(
                    _text(attempt.workflow_run_id),
                    operator=operator,
                    reason=reason,
                )
                result_status = _status(result)
                cleanup = result.get("cleanup") if isinstance(result, Mapping) else None
                proven = result_status == "cancelled" and (
                    not isinstance(cleanup, Mapping)
                    or cleanup.get("cleanup_proven") is True
                )
                receipts.append(
                    {
                        "job_id": attempt.workflow_run_id,
                        "status": "cancelled" if proven else "unknown",
                        "reason_code": "operator_cancelled" if proven else "cleanup_unproven",
                    }
                )
                return receipts, proven
            if capability == "work.github-followthrough.v1":
                from src.extensions.github_followthrough import GitHubFollowthroughService

                result = await GitHubFollowthroughService().cancel(
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                    job_id=_text(attempt.workflow_run_id),
                )
                receipts.append({"job_id": attempt.workflow_run_id, "status": _status(result), "reason_code": "cancelled"})
                return receipts, _status(result) in {"cancelled", "succeeded"}
            if capability == "guardian-routine.v1":
                from src.workflows.routines import routine_service

                routine_results = await routine_service.cancel_invocation_job_tree(
                    _text(attempt.workflow_run_id),
                    routine_id=_text(inputs["routine_id"]),
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                    reason=reason[:128],
                )
                # The routine helper returns every root/descendant projection.
                # A non-empty list alone is not proof of cleanup: a child can
                # remain running or carry an unresolved effect.  Preserve only
                # safe projections and let the common tree readback perform its
                # independent second check.
                if not isinstance(routine_results, list) or not routine_results:
                    return receipts, False
                proven = True
                for item in routine_results:
                    if not isinstance(item, Mapping):
                        proven = False
                        continue
                    item_status = _status(item)
                    item_effects = _as_list(item.get("effects"))
                    unresolved = item_status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES or any(
                        isinstance(effect, Mapping)
                        and _status(effect.get("status")) in {
                            "unknown",
                            "intent",
                            "dispatched",
                            "unknown_external_effect",
                            "cost_liability",
                        }
                        for effect in item_effects
                    )
                    if item_status not in {"cancelled", "failed", "succeeded", "degraded"} or unresolved:
                        proven = False
                    receipts.append(
                        {
                            "job_id": _text(item.get("job_id") or item.get("run_identity")),
                            "workflow_run_id": _text(item.get("run_identity") or item.get("job_id")),
                            "status": item_status if item_status in {"cancelled", "failed", "succeeded", "degraded"} else "unknown",
                            "reason_code": "operator_cancelled" if item_status == "cancelled" else "cleanup_unproven",
                        }
                    )
                return receipts, proven
        except Exception as exc:
            logger.info("work-board adapter cleanup requires reconciliation: %s", type(exc).__name__)
            receipts.append({"job_id": attempt.workflow_run_id, "status": "unknown", "reason_code": "cleanup_unproven"})
            return receipts, False
        # Every registered capability must have an explicit cleanup branch.
        # Falling through is a fail-closed unknown outcome.
        return receipts, False

    async def _project_cancel_result(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        root: Mapping[str, Any] | None,
        receipts: list[Mapping[str, Any]],
        *,
        cleanup_proven: bool,
    ) -> BoardAttemptProjection:
        job_id = _text(attempt.workflow_run_id)
        root_status = _status(root)
        tree_proven = await self._cancel_tree_readback(
            job_id,
            root,
            receipts,
        )
        unknown = not cleanup_proven or not tree_proven or root_status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES
        safe_receipts = [
            {
                "job_id": _text(item.get("job_id") or item.get("run_identity")) or job_id,
                "workflow_run_id": _text(item.get("run_identity") or item.get("job_id")) or job_id,
                "status": _status(item) if _status(item) in {"cancelled", "succeeded", "failed", "blocked", "unknown", "unknown_external_effect", "cost_liability", "intent", "dispatched"} else "unknown",
                "reason_code": "reconcile_external_effect" if unknown else "operator_cancelled",
                "readback_status": "unknown" if unknown else "not_applicable",
                "verification_status": "reconciliation_required" if unknown else "cancelled",
            }
            for item in receipts
            if isinstance(item, Mapping)
        ]
        if root_status == "succeeded":
            proof = self._workflow_readback(root or {}, job_id)
            if proof is not None and not unknown:
                status = WorkBoardStatus.review if task.requires_review else WorkBoardStatus.done
                outcome = "verified"
                block_kind = None
                block_reason = None
            else:
                status = WorkBoardStatus.blocked
                outcome = "verified_readback_missing"
                block_kind = "unknown_effect" if unknown else "transient"
                block_reason = "reconcile_external_effect" if unknown else "verified_readback_missing"
                proof = None
        else:
            status = WorkBoardStatus.blocked
            outcome = "unknown_external_effect" if unknown else "cancelled"
            block_kind = "unknown_effect" if unknown else "cancelled"
            block_reason = "reconcile_external_effect" if unknown else "cancelled"
            proof = None
        async with self.session_provider() as db:
            return await self.repository.project_attempt(
                db,
                task.task_id,
                attempt.attempt_id,
                expected_revision=task.task_revision,
                board_fence=attempt.fencing_token,
                lease_owner=attempt.lease_owner or self.runner_id,
                status=status,
                outcome=outcome,
                verified_readback=proof,
                block_kind=block_kind,
                block_reason=block_reason,
                result_refs=safe_receipts or [{"job_id": job_id, "status": "unknown", "reason_code": block_kind or "operator_cancelled"}],
                receipt_refs=safe_receipts,
                actor_principal_id=self.runner_id,
                actor_session_id=self.runner_session,
            )

    async def _cancel_tree_readback(
        self,
        root_job_id: str,
        root: Mapping[str, Any] | None,
        receipts: list[Mapping[str, Any]],
    ) -> bool:
        """Read every returned root/descendant projection before board close."""

        root_status = _status(root)
        root_verified = root_status == "succeeded" and self._workflow_readback(root or {}, root_job_id) is not None
        identifiers: list[str] = [root_job_id]
        for receipt in receipts:
            if not isinstance(receipt, Mapping):
                return False
            identifier = _text(receipt.get("job_id") or receipt.get("run_identity"))
            if identifier and identifier not in identifiers:
                identifiers.append(identifier)
        projections: list[Mapping[str, Any]] = []
        for identifier in identifiers:
            projection = root if identifier == root_job_id and isinstance(root, Mapping) else await self.jobs.get_job(identifier)
            if not isinstance(projection, Mapping):
                return False
            projections.append(projection)
        for index, projection in enumerate(projections):
            status = _status(projection)
            effects = _as_list(projection.get("effects"))
            if status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES or any(
                isinstance(effect, Mapping)
                and _status(effect.get("status")) in {"unknown", "intent", "dispatched", "unknown_external_effect", "cost_liability"}
                for effect in effects
            ):
                return False
            if status in {"accepted", "queued", "running", "awaiting_approval", "paused"}:
                return False
            if index > 0 and status in {"succeeded", "degraded"} and not root_verified:
                return False
        return bool(root_verified or root_status in {"cancelled", "failed", "blocked"})


"""WorkBoard journey resolution, preview/create, and source proof mixin."""

from __future__ import annotations

import uuid

from datetime import datetime
from typing import Any, Mapping, TYPE_CHECKING

from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select

from src.db import engine as db_engine
from src.db.models import (
    GuardianDecisionPacket,
    GuardianRoutine,
    GuardianRoutineVersion,
    WorkBoardAttempt,
    WorkBoardLink,
    WorkBoardRoutineBinding,
    WorkBoardStatus,
    WorkBoardTask,
)
from src.extensions.github_followthrough import (
    GitHubFollowthroughError,
    JOB_KIND as GITHUB_FOLLOWTHROUGH_JOB_KIND,
    _operation_id,
)
from src.tools.filesystem_tool import _write_workspace_text_bounded
from src.work_board.contracts import WorkBoardOwner, WorkBoardTaskCreate
from src.work_board.repository import BoardError, WorkBoardRepository
from src.workflows.job_runtime import UNRESOLVED_EFFECT_STATUSES
from src.workflows.routine_contracts import (
    RoutineError,
    RoutineFromBoardCreateRequest,
    RoutineFromBoardPreviewRequest,
    RoutineFromRunRequest,
    RoutineInvokeRequest,
)
from src.workflows.routines_helpers import (
    _as_mapping,
    BOARD_ROUTINE_NAMESPACE,
    ROUTINE_CAPABILITY_VERSION,
    ROUTINE_DEADLINE_SECONDS,
    _bind_board_attempt_readbacks,
    _bind_board_task_artifacts,
    _bind_guardian_packet_artifacts,
    _board_invocation_input_descriptor,
    _dump,
    _load,
    _now,
    _owner_matches,
    _preview_bucket,
    _preview_expiry,
    _read_board_invocation_input,
    _safe_board_evidence_refs,
    _safe_board_id,
    _safe_invocation_uuid,
    _safe_routine_provenance,
    _same_revision,
    _sha,
    _strict_board_evidence_refs,
)

if TYPE_CHECKING:
    from src.workflows.routines_helpers import _RoutineServiceHost as _RoutineSelf


class RoutineBoardMixin:
    """RoutineBoardMixin methods for RoutineService."""

    @staticmethod
    def _board_job_has_unresolved_effect(job: Mapping[str, Any] | None) -> bool:
        if not isinstance(job, Mapping):
            return True
        if str(job.get("status") or "") in {
            *UNRESOLVED_EFFECT_STATUSES,
            "unknown_external_effect",
            "cost_liability",
        }:
            return True
        for effect in job.get("effects", []) or []:
            if not isinstance(effect, Mapping):
                continue
            if str(effect.get("status") or "") in {
                *UNRESOLVED_EFFECT_STATUSES,
                "unknown",
                "unknown_external_effect",
                "cost_liability",
            }:
                return True
        return False

    async def _resolve_board_journey(
        self: _RoutineSelf,
        req: RoutineFromBoardPreviewRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Resolve and verify the two immutable Done board receipts."""
        from src.workflows import routines as _r

        source_task_id = _safe_board_id(req.source_task_id, field="source_task_id")
        action_task_id = _safe_board_id(req.action_task_id, field="action_task_id")
        if source_task_id == action_task_id:
            raise RoutineError("board_journey_tasks_must_be_distinct", status_code=422)

        async with db_engine.get_session() as db:
            rows = (
                await db.execute(
                    select(WorkBoardTask).where(
                        col(WorkBoardTask.task_id).in_([source_task_id, action_task_id]),
                        WorkBoardTask.owner_principal_id == owner_principal_id,
                        WorkBoardTask.owner_session_id == owner_session_id,
                    )
                )
            ).scalars().all()
            by_id = {str(row.task_id): row for row in rows}
            source_task = by_id.get(source_task_id)
            action_task = by_id.get(action_task_id)
            if source_task is None or action_task is None:
                raise RoutineError("board_journey_task_not_owned", status_code=404)
            if source_task.status != WorkBoardStatus.done or action_task.status != WorkBoardStatus.done:
                raise RoutineError("board_journey_tasks_not_done")
            if source_task.task_revision != int(req.expected_source_revision):
                raise RoutineError("source_task_revision_stale")
            if action_task.task_revision != int(req.expected_action_revision):
                raise RoutineError("action_task_revision_stale")
            if source_task.capability_id != "guardian.research-watch.v1":
                raise RoutineError("source_task_capability_mismatch")
            if action_task.capability_id != "work.github-followthrough.v1":
                raise RoutineError("action_task_capability_mismatch")
            if source_task.goal_id != action_task.goal_id or source_task.goal_revision != action_task.goal_revision:
                raise RoutineError("board_journey_goal_binding_mismatch")
            links = (
                await db.execute(
                    select(WorkBoardLink).where(
                        WorkBoardLink.owner_principal_id == owner_principal_id,
                        WorkBoardLink.owner_session_id == owner_session_id,
                        WorkBoardLink.parent_task_id == source_task_id,
                        WorkBoardLink.child_task_id == action_task_id,
                    )
                )
            ).scalars().all()
            if len(links) != 1:
                raise RoutineError("board_journey_link_missing_or_ambiguous")
            source_attempts = (
                await db.execute(
                    select(WorkBoardAttempt)
                    .where(
                        WorkBoardAttempt.task_id == source_task_id,
                        col(WorkBoardAttempt.ended_at).is_not(None),
                    )
                    .order_by(col(WorkBoardAttempt.ended_at).desc(), col(WorkBoardAttempt.attempt_id).desc())
                )
            ).scalars().all()
            action_attempts = (
                await db.execute(
                    select(WorkBoardAttempt)
                    .where(
                        WorkBoardAttempt.task_id == action_task_id,
                        col(WorkBoardAttempt.ended_at).is_not(None),
                    )
                    .order_by(col(WorkBoardAttempt.ended_at).desc(), col(WorkBoardAttempt.attempt_id).desc())
                )
            ).scalars().all()
            if not source_attempts or not action_attempts:
                raise RoutineError("board_journey_attempt_missing")
            source_attempt = source_attempts[0]
            action_attempt = action_attempts[0]
            source_job_id = str(source_attempt.workflow_run_id or "").strip()
            action_job_id = str(action_attempt.workflow_run_id or "").strip()
            if not source_job_id or not action_job_id:
                raise RoutineError("board_journey_workflow_link_missing")
            packets = (
                await db.execute(
                    select(GuardianDecisionPacket).where(
                        GuardianDecisionPacket.run_identity == source_job_id,
                    )
                )
            ).scalars().all()
            if len(packets) != 1:
                raise RoutineError("source_packet_missing_or_ambiguous")
            packet = packets[0]
            source_task_artifact_refs = _strict_board_evidence_refs(
                source_task.artifact_refs_json,
                kind="artifact",
            )
            action_task_artifact_refs = _strict_board_evidence_refs(
                action_task.artifact_refs_json,
                kind="artifact",
            )
            source_attempt_receipt_refs = _strict_board_evidence_refs(
                source_attempt.receipt_refs_json,
                kind="readback",
                expected_workflow_run_id=source_job_id,
            )
            action_attempt_receipt_refs = _strict_board_evidence_refs(
                action_attempt.receipt_refs_json,
                kind="readback",
                expected_workflow_run_id=action_job_id,
            )
            if not all(
                (
                    source_task_artifact_refs,
                    source_attempt_receipt_refs,
                    action_attempt_receipt_refs,
                )
            ):
                raise RoutineError("board_journey_evidence_missing")
            source_refs: dict[str, Any] = {
                "source_task_id": source_task_id,
                "source_attempt_id": str(source_attempt.attempt_id),
                "source_task_revision": int(source_task.task_revision),
                "source_watch_job_id": source_job_id,
                "source_packet_id": str(packet.id),
                "action_task_id": action_task_id,
                "action_attempt_id": str(action_attempt.attempt_id),
                "action_task_revision": int(action_task.task_revision),
                "source_m3_job_id": action_job_id,
                "goal_id": str(source_task.goal_id),
                "goal_revision": int(source_task.goal_revision),
                "source_task_artifact_refs": source_task_artifact_refs,
                "action_task_artifact_refs": action_task_artifact_refs,
                "source_attempt_receipt_refs": source_attempt_receipt_refs,
                "action_attempt_receipt_refs": action_attempt_receipt_refs,
            }

        source_job = await _r.durable_job_repository.get_job(source_refs["source_watch_job_id"])
        action_job = await _r.durable_job_repository.get_job(source_refs["source_m3_job_id"])
        if not _r._verified_readback(source_job) or not _r._verified_readback(action_job):
            raise RoutineError("board_journey_runs_not_verified")
        source_refs["source_task_artifact_refs"] = _bind_guardian_packet_artifacts(
        source_refs["source_task_artifact_refs"],
        packet,
        source_job,
        workflow_run_id=source_refs["source_watch_job_id"],
    )
        # External follow-through tasks may have no stored workspace artifact:
        # their durable target readback is the action evidence. Preserve any
        # task artifact refs when present, while requiring and binding the
        # action attempt's readback below in every case.
        if source_refs["action_task_artifact_refs"]:
            source_refs["action_task_artifact_refs"] = _bind_board_task_artifacts(
                source_refs["action_task_artifact_refs"],
                action_job,
                workflow_run_id=source_refs["source_m3_job_id"],
            )
        source_refs["source_attempt_receipt_refs"] = _bind_board_attempt_readbacks(
            source_refs["source_attempt_receipt_refs"],
            source_job,
            workflow_run_id=source_refs["source_watch_job_id"],
        )
        source_refs["action_attempt_receipt_refs"] = _bind_board_attempt_readbacks(
            source_refs["action_attempt_receipt_refs"],
            action_job,
            workflow_run_id=source_refs["source_m3_job_id"],
        )
        if self._board_job_has_unresolved_effect(source_job) or self._board_job_has_unresolved_effect(action_job):
            raise RoutineError("board_journey_unknown_effect")
        outcome_values = {
            str(packet.memory_status or "").strip(),
            str((source_job.get("result") or {}).get("learning") if isinstance(source_job, Mapping) and isinstance(source_job.get("result"), Mapping) else "").strip(),
            str((source_job.get("result") or {}).get("memory_status") if isinstance(source_job, Mapping) and isinstance(source_job.get("result"), Mapping) else "").strip(),
            str((action_job.get("result") or {}).get("learning") if isinstance(action_job, Mapping) and isinstance(action_job.get("result"), Mapping) else "").strip(),
            str((action_job.get("result") or {}).get("memory_status") if isinstance(action_job, Mapping) and isinstance(action_job.get("result"), Mapping) else "").strip(),
        }
        if not outcome_values.intersection({"accepted", "no_learning"}):
            raise RoutineError("board_journey_learning_outcome_missing")

        source_request = RoutineFromRunRequest(
            source_watch_job_id=source_refs["source_watch_job_id"],
            source_packet_id=source_refs["source_packet_id"],
            source_m3_job_id=source_refs["source_m3_job_id"],
            name=req.name,
        )
        provenance, verified_packet = await self._source_proof(
            source_watch_job_id=source_request.source_watch_job_id,
            source_packet_id=source_request.source_packet_id,
            source_m3_job_id=source_request.source_m3_job_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        if str(verified_packet.id) != source_refs["source_packet_id"]:
            raise RoutineError("source_packet_identity_changed")
        return {
            "request": source_request,
            "source_refs": source_refs,
            "provenance": provenance,
            "packet": verified_packet,
        }

    @staticmethod
    def _board_preview_digest(
        *,
        source_refs: Mapping[str, Any],
        owner_principal_id: str,
        owner_session_id: str,
        idempotency_key: str,
        name: str,
        expiry: datetime,
    ) -> str:
        return _sha(
            _dump(
                {
                    "schema_version": "seraph.work-board-routine-preview.v1",
                    "owner_principal_id": owner_principal_id,
                    "owner_session_id": owner_session_id,
                    "idempotency_key": idempotency_key,
                    "name": name.strip(),
                    "source_refs": dict(source_refs),
                    "expires_at": expiry.isoformat(),
                }
            )
        )

    @classmethod
    def _board_preview_response(
        cls,
        resolved: Mapping[str, Any],
        req: RoutineFromBoardPreviewRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        bucket: int,
    ) -> dict[str, Any]:
        expiry = _preview_expiry(bucket)
        source_refs = dict(resolved["source_refs"])
        digest = cls._board_preview_digest(
            source_refs=source_refs,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            idempotency_key=req.idempotency_key,
            name=req.name,
            expiry=expiry,
        )
        return {
            "preview_digest": digest,
            "source_refs": source_refs,
            "version_plan": {
                "version": 1,
                "steps": ["guardian_watch_run", "github_followthrough"],
                "workflow": "owner_bound_fixed_guardian_routine",
            },
            "typed_parameters": {
                "goal_id": source_refs["goal_id"],
                "goal_revision": source_refs["goal_revision"],
                "source_watch_id": resolved["provenance"].get("source_watch_id"),
                "source_watch_revision": resolved["provenance"].get("plan_revision"),
                "invocation_uuid": "fresh_uuid_per_invocation",
            },
            "permissions": {
                "capability_id": ROUTINE_CAPABILITY_VERSION,
                "external_mutation": "fresh_operator_grant_required",
                "package_review": "current_active_digest_required",
                "shell_or_arbitrary_connector": False,
            },
            "limits": {
                "runtime_seconds": ROUTINE_DEADLINE_SECONDS,
                "attempts": 1,
                "remote_inference": False,
            },
            "verifier": {
                "source": "independent_workflow_readback",
                "required": True,
                "unknown_effect": "blocked",
            },
            "expires_at": expiry.isoformat(),
            "safe_summary": f"Fixed guardian watch and reviewed GitHub follow-through for goal {source_refs['goal_id']}",
        }

    @classmethod
    def _preview_digest_matches(
        cls,
        resolved: Mapping[str, Any],
        req: RoutineFromBoardCreateRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        observed = now or _now()
        current_bucket = _preview_bucket(observed)
        for bucket in range(current_bucket, current_bucket - 16, -1):
            preview = cls._board_preview_response(
                resolved,
                req,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                bucket=bucket,
            )
            if preview["preview_digest"] == req.preview_digest.lower():
                expiry = datetime.fromisoformat(preview["expires_at"])
                if expiry <= observed:
                    raise RoutineError("routine_preview_expired")
                return preview
        raise RoutineError("routine_preview_digest_mismatch")

    @staticmethod
    def _board_binding_source_matches(
        binding: WorkBoardRoutineBinding,
        provenance: Mapping[str, Any],
        *,
        preview_digest: str,
        deterministic_routine_id: str,
    ) -> bool:
        """Check the immutable source identity before linking a recovered row.

        A pending binding is the durable handoff between the preview request
        and the existing routine lifecycle.  Recovery must therefore compare
        every source identity that was present at preview time; a routine ID
        alone is insufficient if a process stopped between the routine write
        and the binding update.
        """

        expected = {
            "preview_digest": str(preview_digest).lower(),
            "deterministic_routine_id": str(deterministic_routine_id),
            "source_task_id": str(binding.source_task_id),
            "action_task_id": str(binding.action_task_id),
        }
        for key, value in expected.items():
            if str(provenance.get(key) or "") != value:
                return False
        # The preview digest covers the complete source_refs object.  These
        # identities must still be present in the persisted version before a
        # pending binding can be reconciled after restart.
        action_artifact_refs = provenance.get("action_task_artifact_refs")
        action_artifacts_valid = not action_artifact_refs or bool(
            _safe_board_evidence_refs(action_artifact_refs)
        )
        return all(
            str(provenance.get(key) or "").strip()
            for key in (
                "source_watch_job_id",
                "source_packet_id",
                "source_m3_job_id",
                "source_attempt_id",
                "action_attempt_id",
            )
        ) and all(
            (
                _safe_board_evidence_refs(provenance.get("source_task_artifact_refs")),
                action_artifacts_valid,
                _safe_board_evidence_refs(
                    provenance.get("source_attempt_receipt_refs"),
                    expected_workflow_run_id=str(provenance.get("source_watch_job_id") or ""),
                ),
                _safe_board_evidence_refs(
                    provenance.get("action_attempt_receipt_refs"),
                    expected_workflow_run_id=str(provenance.get("source_m3_job_id") or ""),
                ),
            )
        )

    async def _board_install_job_is_bound(
        self: _RoutineSelf,
        binding: WorkBoardRoutineBinding,
        routine: GuardianRoutine,
        version: GuardianRoutineVersion,
        provenance: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        """Verify the durable install job that belongs to a recovered routine."""
        from src.workflows import routines as _r

        install_job_id = str(binding.install_job_id or f"routine-install:{routine.id}:v1")
        job = await _r.durable_job_repository.get_job(install_job_id)
        if not isinstance(job, Mapping):
            return None
        if str(job.get("job_kind") or "") != "routine_install":
            return None
        if str(job.get("job_id") or install_job_id) != install_job_id:
            return None
        owner = _as_mapping(job.get("owner"))
        authority = _as_mapping(job.get("declared_authority"))
        if (
            str(owner.get("principal_id") or "") != str(binding.owner_principal_id)
            or str(job.get("operator_session_id") or job.get("session_id") or authority.get("session_id") or "")
            != str(binding.owner_session_id)
        ):
            return None
        if str(authority.get("routine_id") or "") != str(routine.id):
            return None
        try:
            authority_version = int(authority.get("routine_version") or 0)
        except (TypeError, ValueError):
            return None
        if authority_version != 1:
            return None
        if str(authority.get("source_packet_id") or "") != str(provenance.get("source_packet_id") or ""):
            return None
        if str(authority.get("source_m3_job_id") or "") != str(provenance.get("source_m3_job_id") or ""):
            return None
        allowed_states = {
            "accepted",
            "queued",
            "running",
            "awaiting_approval",
            "succeeded",
            "degraded",
        }
        if str(job.get("status") or "") not in allowed_states:
            return None
        return job

    @staticmethod
    def _is_board_binding_recovery_error(code: str) -> bool:
        """Return whether a failed readback makes a binding unrecoverable.

        These failures are identity/readback failures, rather than transient
        operator input errors.  A retry must therefore leave a durable
        blocked projection instead of attempting ``from_run`` again.
        """

        return code in {
            "routine_not_found",
            "routine_version_not_found",
            "routine_binding_identity_conflict",
            "routine_binding_provenance_mismatch",
            "routine_binding_install_unknown",
        }

    async def _persist_board_binding_blocked(
        self: _RoutineSelf,
        binding: WorkBoardRoutineBinding,
        *,
        reason: str,
    ) -> None:
        """Persist a failed pending/prepared readback as a safe block.

        The revision check keeps a concurrent successful reconciliation from
        being downgraded by a stale recovery request.  A row that changed
        underneath this call is left for the newer owner of the reconciliation
        decision to read back.
        """

        async with db_engine.get_session() as db:
            row = (
                await db.execute(
                    select(WorkBoardRoutineBinding).where(
                        WorkBoardRoutineBinding.binding_id == binding.binding_id,
                        WorkBoardRoutineBinding.owner_principal_id == binding.owner_principal_id,
                        WorkBoardRoutineBinding.owner_session_id == binding.owner_session_id,
                    )
                )
            ).scalars().first()
            if row is None:
                return
            if int(row.revision or 1) != int(binding.revision or 1):
                return
            if row.state not in {"pending", "prepared"}:
                return
            row.state = "blocked"
            row.recovery_reason = str(reason)[:256]
            row.updated_at = _now()
            row.revision = int(row.revision or 1) + 1
            await db.flush()

    async def _persist_board_binding_prepared(
        self: _RoutineSelf,
        binding: WorkBoardRoutineBinding,
        prepared: Mapping[str, Any],
    ) -> None:
        """Complete the binding link after verified routine/job readback."""

        async with db_engine.get_session() as db:
            row = (
                await db.execute(
                    select(WorkBoardRoutineBinding).where(
                        WorkBoardRoutineBinding.binding_id == binding.binding_id,
                        WorkBoardRoutineBinding.owner_principal_id == binding.owner_principal_id,
                        WorkBoardRoutineBinding.owner_session_id == binding.owner_session_id,
                    )
                )
            ).scalars().first()
            if row is None:
                raise RoutineError("routine_binding_missing_after_recovery", status_code=500)
            if int(row.revision or 1) != int(binding.revision or 1):
                raise RoutineError("routine_binding_recovery_race")
            if row.state == "prepared":
                return
            if row.state not in {"pending", "blocked"}:
                raise RoutineError("routine_binding_recovery_required")
            row.routine_id = str(prepared["routine_id"])
            row.install_job_id = str(prepared["install_job_id"])
            row.state = "prepared"
            row.recovery_reason = None
            row.updated_at = _now()
            row.revision = int(row.revision or 1) + 1
            await db.flush()

    async def _read_board_binding(
        self: _RoutineSelf,
        binding: WorkBoardRoutineBinding,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Return a safe prepared binding after restart reconciliation."""

        if (
            str(binding.owner_principal_id) != str(owner_principal_id)
            or str(binding.owner_session_id) != str(owner_session_id)
        ):
            raise RoutineError("routine_binding_owner_mismatch", status_code=403)
        routine_id = str(binding.routine_id or binding.deterministic_routine_id or "")
        if routine_id != str(binding.deterministic_routine_id):
            raise RoutineError("routine_binding_identity_conflict")
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        version = await self._version(routine_id, 1)
        provenance = _load(version.source_provenance_json, {})
        if not isinstance(provenance, Mapping) or not self._board_binding_source_matches(
            binding,
            provenance,
            preview_digest=binding.preview_digest,
            deterministic_routine_id=binding.deterministic_routine_id,
        ):
            raise RoutineError("routine_binding_provenance_mismatch")
        install_job = await self._board_install_job_is_bound(binding, routine, version, provenance)
        if install_job is None:
            raise RoutineError("routine_binding_install_unknown")
        install_authority = install_job.get("declared_authority")
        approval_id = None
        if isinstance(install_authority, Mapping):
            candidate_approval_id = str(install_authority.get("approval_id") or "").strip()
            if candidate_approval_id:
                approval_id = candidate_approval_id
        return {
            "routine_id": routine.id,
            "state": "prepared",
            "status": "prepared",
            "revision": int(binding.revision or 1),
            "version": 1,
            "install_job_id": str(binding.install_job_id or f"routine-install:{routine.id}:v1"),
            "approval_id": approval_id,
            "preview_digest": binding.preview_digest,
            "binding_id": binding.binding_id,
        }

    async def preview_from_board(
        self: _RoutineSelf,
        req: RoutineFromBoardPreviewRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Build a non-persistent procedure proposal from two verified tasks."""

        if not req.name.strip() or not req.idempotency_key.strip():
            raise RoutineError("routine_preview_input_invalid", status_code=422)
        resolved = await self._resolve_board_journey(
            req,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        return self._board_preview_response(
            resolved,
            req,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            bucket=_preview_bucket(),
        )

    async def create_from_board(
        self: _RoutineSelf,
        req: RoutineFromBoardCreateRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Persist one deterministic binding, then enter the existing routine lifecycle.

        The binding is committed before ``from_run`` is called.  If the process
        dies after the routine transaction commits, a retry can link the exact
        deterministic routine and install job. A blocked retry may call
        ``from_run`` again, but that method verifies and reuses only the same
        deterministic routine/version/job binding.
        """

        preview_digest = req.preview_digest.lower()
        existing: WorkBoardRoutineBinding | None = None
        async with db_engine.get_session() as db:
            existing = (
                await db.execute(
                    select(WorkBoardRoutineBinding).where(
                        WorkBoardRoutineBinding.owner_principal_id == owner_principal_id,
                        WorkBoardRoutineBinding.owner_session_id == owner_session_id,
                        WorkBoardRoutineBinding.idempotency_key == req.idempotency_key,
                    )
                )
            ).scalars().first()
            if existing is not None:
                db.expunge(existing)
        if existing is not None:
            if str(existing.preview_digest).lower() != preview_digest:
                raise RoutineError("routine_preview_conflict")
            # The idempotency row is a replay handle, not a source of truth.
            # Continue through the live resolver below before returning a
            # prepared receipt so task ownership, revisions, evidence,
            # packet identity, and request name are revalidated after a
            # restart.  Name and task identity are available on the binding;
            # reject an altered request before resolver errors can obscure the
            # typed idempotency conflict.
            if (
                str(existing.source_task_id or "") != str(req.source_task_id)
                or str(existing.action_task_id or "") != str(req.action_task_id)
                or str(existing.routine_name or "").strip() != req.name.strip()
            ):
                raise RoutineError("routine_preview_conflict")

        try:
            resolved = await self._resolve_board_journey(
                RoutineFromBoardPreviewRequest.model_validate(req.model_dump(exclude={"preview_digest"})),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        except RoutineError as exc:
            # A caller that reuses an idempotency key with a changed revision
            # or source request must receive a typed conflict.  The resolver
            # has still run, so a live source/evidence change cannot silently
            # return the old prepared receipt.
            if existing is not None and exc.code in {
                "source_task_revision_stale",
                "action_task_revision_stale",
                "routine_preview_digest_mismatch",
            }:
                raise RoutineError("routine_preview_conflict") from exc
            raise
        try:
            preview = self._preview_digest_matches(
                resolved,
                req,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        except RoutineError as exc:
            if existing is not None and exc.code in {
                "routine_preview_digest_mismatch",
                "routine_preview_expired",
            }:
                raise RoutineError("routine_preview_conflict") from exc
            raise
        source_refs = dict(resolved["source_refs"])
        if existing is not None:
            # A pending/blocked row is never reused with a new source proof.
            # Its digest and source task identities are immutable; a changed
            # preview must be a new operator idempotency key.
            if str(existing.preview_digest).lower() != str(preview["preview_digest"]).lower():
                raise RoutineError("routine_preview_conflict")
            deterministic_id = str(existing.deterministic_routine_id)
            provenance_extra = {
                "preview_digest": preview["preview_digest"],
                "deterministic_routine_id": deterministic_id,
                **source_refs,
            }
            if existing.state == "blocked":
                try:
                    prepared = await self._read_board_binding(
                        existing,
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                    )
                except RoutineError as read_error:
                    if not self._is_board_binding_recovery_error(read_error.code):
                        raise
                    try:
                        # from_run verifies any deterministic rows left by the
                        # interrupted first attempt before it reuses them. Its
                        # durable install binding is idempotent by routine ID.
                        await self.from_run(
                            resolved["request"],
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                            routine_id=deterministic_id,
                            provenance_extra=provenance_extra,
                        )
                        prepared = await self._read_board_binding(
                            existing,
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                        )
                    except Exception as recovery_error:
                        raise RoutineError("routine_binding_recovery_required") from recovery_error
                await self._persist_board_binding_prepared(existing, prepared)
                async with db_engine.get_session() as db:
                    recovered_binding = (
                        await db.execute(
                            select(WorkBoardRoutineBinding).where(
                                WorkBoardRoutineBinding.binding_id == existing.binding_id,
                                WorkBoardRoutineBinding.owner_principal_id == owner_principal_id,
                                WorkBoardRoutineBinding.owner_session_id == owner_session_id,
                            )
                        )
                    ).scalars().first()
                    if recovered_binding is None:
                        raise RoutineError("routine_binding_missing_after_recovery", status_code=500)
                    db.expunge(recovered_binding)
                return await self._read_board_binding(
                    recovered_binding,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
            # A restart may have committed the routine but not the binding
            # update.  Reconcile it by identity and return the same result.
            try:
                prepared = await self._read_board_binding(
                    existing,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
            except RoutineError as exc:
                if not self._is_board_binding_recovery_error(exc.code):
                    raise
                await self._persist_board_binding_blocked(existing, reason=exc.code)
                raise RoutineError("routine_binding_recovery_required") from exc
            await self._persist_board_binding_prepared(existing, prepared)
            return prepared
        binding_id = uuid.uuid4().hex
        deterministic_id = uuid.uuid5(BOARD_ROUTINE_NAMESPACE, binding_id).hex
        binding = WorkBoardRoutineBinding(
            binding_id=binding_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            idempotency_key=req.idempotency_key,
            preview_digest=str(preview["preview_digest"]),
            source_task_id=str(source_refs["source_task_id"]),
            action_task_id=str(source_refs["action_task_id"]),
            routine_name=req.name.strip(),
            deterministic_routine_id=deterministic_id,
            state="pending",
            revision=1,
        )
        try:
            async with db_engine.get_session() as db:
                db.add(binding)
                await db.flush()
                db.expunge(binding)
        except IntegrityError as exc:
            # A concurrent creator owns the canonical idempotency row.  Read
            # it back and return only if its digest is the same.
            async with db_engine.get_session() as db:
                winner = (
                    await db.execute(
                        select(WorkBoardRoutineBinding).where(
                            WorkBoardRoutineBinding.owner_principal_id == owner_principal_id,
                            WorkBoardRoutineBinding.owner_session_id == owner_session_id,
                            WorkBoardRoutineBinding.idempotency_key == req.idempotency_key,
                        )
                    )
                ).scalars().first()
                if winner is None:
                    raise RoutineError("routine_binding_persist_failed") from exc
                db.expunge(winner)
            if str(winner.preview_digest).lower() != preview_digest:
                raise RoutineError("routine_preview_conflict") from exc
            if (
                str(winner.source_task_id or "") != str(req.source_task_id)
                or str(winner.action_task_id or "") != str(req.action_task_id)
                or str(winner.routine_name or "").strip() != req.name.strip()
            ):
                raise RoutineError("routine_preview_conflict") from exc
            if winner.state == "prepared" and winner.routine_id:
                return await self._read_board_binding(
                    winner,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
            raise RoutineError("routine_binding_recovery_required") from exc

        provenance_extra = {
            "preview_digest": preview["preview_digest"],
            "deterministic_routine_id": deterministic_id,
            **source_refs,
        }
        try:
            created = await self.from_run(
                resolved["request"],
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                routine_id=deterministic_id,
                provenance_extra=provenance_extra,
            )
        except Exception as exc:
            async with db_engine.get_session() as db:
                row = (
                    await db.execute(
                        select(WorkBoardRoutineBinding).where(
                            WorkBoardRoutineBinding.binding_id == binding_id,
                            WorkBoardRoutineBinding.owner_principal_id == owner_principal_id,
                            WorkBoardRoutineBinding.owner_session_id == owner_session_id,
                        )
                    )
                ).scalars().first()
                if row is not None:
                    row.state = "blocked"
                    row.recovery_reason = "routine_creation_failed"
                    row.updated_at = _now()
                    row.revision = int(row.revision or 1) + 1
            raise
        install_job_id = str(created.get("install_job_id") or f"routine-install:{deterministic_id}:v1")
        async with db_engine.get_session() as db:
            row = (
                await db.execute(
                    select(WorkBoardRoutineBinding).where(
                        WorkBoardRoutineBinding.binding_id == binding_id,
                        WorkBoardRoutineBinding.owner_principal_id == owner_principal_id,
                        WorkBoardRoutineBinding.owner_session_id == owner_session_id,
                    )
                )
            ).scalars().first()
            if row is None:
                raise RoutineError("routine_binding_missing_after_create", status_code=500)
            row.routine_id = deterministic_id
            row.install_job_id = install_job_id
            row.state = "prepared"
            row.recovery_reason = None
            row.updated_at = _now()
            row.revision = int(row.revision or 1) + 1
            await db.flush()
            db.expunge(row)
        # Read back from the canonical rows, validating the durable install
        # identity before exposing a prepared state to the operator.
        return await self._read_board_binding(
            row,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )

    async def _replay_existing_board_invocation(
        self: _RoutineSelf,
        *,
        routine_id: str,
        req: RoutineInvokeRequest,
        invocation_uuid: str,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any] | None:
        """Return an existing safe board receipt before current authority checks.

        A lost HTTP response must remain recoverable even if the routine, goal,
        or source watch has since become stale.  The owner/session-scoped task
        row and its immutable typed-input artifact are the only authority for
        this recovery path.  A new request still follows the normal authority
        checks in ``invoke``.
        """

        envelope, _encoded, typed_digest, relative_path, typed_reference = _board_invocation_input_descriptor(
            routine_id=routine_id,
            req=req,
            invocation_uuid=invocation_uuid,
        )
        async with db_engine.get_session() as db:
            existing = (
                await db.execute(
                    select(WorkBoardTask).where(
                        WorkBoardTask.owner_principal_id == owner_principal_id,
                        WorkBoardTask.owner_session_id == owner_session_id,
                        WorkBoardTask.idempotency_scope == "guardian-routine-invocation",
                        WorkBoardTask.idempotency_key == invocation_uuid,
                    )
                )
            ).scalars().first()
            if existing is None:
                return None
            try:
                exact_binding = (
                    existing.capability_id == ROUTINE_CAPABILITY_VERSION
                    and existing.goal_id == req.goal_id
                    and int(existing.goal_revision) == int(req.expected_goal_revision)
                    and existing.typed_input_digest == typed_digest
                    and existing.typed_input_ref == typed_reference
                )
            except (TypeError, ValueError):
                exact_binding = False
            if not exact_binding:
                raise RoutineError("routine_invocation_idempotency_conflict")
            existing_task_id = existing.task_id
            existing_task_revision = int(existing.task_revision)

        try:
            _read_board_invocation_input(
                relative_path=relative_path,
                expected_digest=typed_digest,
                expected_envelope=envelope,
            )
        except RoutineError as exc:
            if exc.code == "routine_invocation_input_unavailable":
                raise
            raise RoutineError("routine_invocation_idempotency_conflict") from exc
        return {
            "status": "queued",
            "task_id": existing_task_id,
            "task_revision": existing_task_revision,
            "deduped": True,
            "preview": {
                "routine_id": routine_id,
                "routine_revision": req.expected_routine_revision,
                "version": req.version,
                "goal_id": req.goal_id,
                "goal_revision": req.expected_goal_revision,
                "source_watch_id": req.source_watch_id,
                "source_watch_revision": req.expected_watch_revision,
                "steps": ["guardian_watch_run", "github_followthrough"],
            },
        }

    async def _create_board_invocation_task(
        self: _RoutineSelf,
        *,
        routine: GuardianRoutine,
        version: GuardianRoutineVersion,
        req: RoutineInvokeRequest,
        owner_principal_id: str,
        owner_session_id: str,
        provenance: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Create the one canonical Todo task for a direct routine invocation.

        The dispatcher owns durable admission and execution.  This route only
        writes a typed, immutable board intent; a later M2 pass claims it and
        calls ``invoke`` again with ``work_board_task_id`` set.
        """
        from src.workflows import routines as _r

        invocation_uuid = _safe_invocation_uuid(req.invocation_uuid)
        envelope, encoded, typed_digest, relative_path, typed_reference = _board_invocation_input_descriptor(
            routine_id=routine.id,
            req=req,
            invocation_uuid=invocation_uuid,
        )
        # The UUID is the idempotency key, while the digest is the immutable
        # content identity.  Including both prevents two racing requests that
        # reuse a UUID with different inputs from overwriting the winning
        # task's typed-input artifact before the unique board insert settles.
        owner = WorkBoardOwner(
            principal_id=owner_principal_id,
            session_id=owner_session_id,
        )
        repository = WorkBoardRepository()

        async with db_engine.get_session() as db:
            existing = (
                await db.execute(
                    select(WorkBoardTask).where(
                        WorkBoardTask.owner_principal_id == owner_principal_id,
                        WorkBoardTask.owner_session_id == owner_session_id,
                        WorkBoardTask.idempotency_scope == "guardian-routine-invocation",
                        WorkBoardTask.idempotency_key == invocation_uuid,
                    )
                )
            ).scalars().first()
            if existing is not None:
                if (
                    existing.capability_id != ROUTINE_CAPABILITY_VERSION
                    or existing.goal_id != req.goal_id
                    or int(existing.goal_revision) != int(req.expected_goal_revision)
                    or existing.typed_input_digest != typed_digest
                    or existing.typed_input_ref != typed_reference
                ):
                    raise RoutineError("routine_invocation_idempotency_conflict")
                _read_board_invocation_input(
                    relative_path=relative_path,
                    expected_digest=typed_digest,
                    expected_envelope=envelope,
                )
                return {
                    "status": "queued",
                    "task_id": existing.task_id,
                    "task_revision": int(existing.task_revision),
                    "deduped": True,
                    "preview": {
                        "routine_id": routine.id,
                        "routine_revision": routine.revision,
                        "version": req.version,
                        "goal_id": req.goal_id,
                        "goal_revision": req.expected_goal_revision,
                        "source_watch_id": req.source_watch_id,
                        "source_watch_revision": req.expected_watch_revision,
                        "package_digest": version.installed_package_digest,
                        "steps": ["guardian_watch_run", "github_followthrough"],
                    },
                }

            # The generated path is inside the canonical workspace and the
            # descriptor-relative writer rejects symlink components.  It is
            # written before the task row so a task never advertises a typed
            # input that has not been durably materialized.
            try:
                _write_workspace_text_bounded(
                    _r._safe_resolve(relative_path),
                    encoded,
                    max_bytes=64 * 1024,
                    create_parents=True,
                )
            except (OSError, ValueError) as exc:
                raise RoutineError("routine_invocation_input_unavailable", str(exc), status_code=503) from exc
            _read_board_invocation_input(
                relative_path=relative_path,
                expected_digest=typed_digest,
                expected_envelope=envelope,
            )
            source_provenance_refs = {
                key: _safe_board_id(value, field=key)
                for key, value in {
                    "source_task_id": provenance.get("source_task_id"),
                    "source_attempt_id": provenance.get("source_attempt_id"),
                    "action_task_id": provenance.get("action_task_id"),
                    "action_attempt_id": provenance.get("action_attempt_id"),
                    "source_watch_job_id": provenance.get("source_watch_job_id"),
                    "source_packet_id": provenance.get("source_packet_id"),
                    "source_m3_job_id": provenance.get("source_m3_job_id"),
                }.items()
                if str(value or "").strip()
            }
            provenance_body = "; ".join(
                f"{key}={value}" for key, value in sorted(source_provenance_refs.items())
            )
            request = WorkBoardTaskCreate(
                title=f"Run routine: {routine.name}",
                body=(
                    "Operator-approved reusable procedure invocation awaiting governed dispatch. "
                    f"Source journey references: {provenance_body}"
                ),
                goal_id=req.goal_id,
                goal_revision=req.expected_goal_revision,
                status=WorkBoardStatus.todo,
                capability_id=ROUTINE_CAPABILITY_VERSION,
                typed_input_ref=typed_reference,
                typed_input_digest=typed_digest,
                priority=50,
                idempotency_scope="guardian-routine-invocation",
                idempotency_key=invocation_uuid,
            )
            try:
                mutation = await repository.create_task(
                    db,
                    owner,
                    request,
                    origin_session_id=owner_session_id,
                )
            except BoardError as exc:
                raise RoutineError(exc.code, exc.message, status_code=exc.status_code) from exc
            task = mutation.task
            return {
                "status": "queued",
                "task_id": task.task_id,
                "task_revision": int(task.task_revision),
                "deduped": bool(mutation.idempotent_replay),
                "preview": {
                    "routine_id": routine.id,
                    "routine_revision": routine.revision,
                    "version": req.version,
                    "goal_id": req.goal_id,
                    "goal_revision": req.expected_goal_revision,
                    "source_watch_id": req.source_watch_id,
                    "source_watch_revision": req.expected_watch_revision,
                    "package_digest": version.installed_package_digest,
                    "steps": ["guardian_watch_run", "github_followthrough"],
                    "source_provenance": _safe_routine_provenance(provenance),
                },
            }

    async def _source_proof(
        self: _RoutineSelf,
        *,
        source_watch_job_id: str,
        source_packet_id: str,
        source_m3_job_id: str,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> tuple[dict[str, Any], GuardianDecisionPacket]:
        from src.workflows import routines as _r
        source_watch = await _r.durable_job_repository.get_job(source_watch_job_id)
        m3_job = await _r.durable_job_repository.get_job(source_m3_job_id)
        if not isinstance(source_watch, Mapping) or str(source_watch.get("job_kind") or "") != "guardian_source_watch":
            raise RoutineError("source_watch_job_kind_mismatch")
        if not isinstance(m3_job, Mapping) or str(m3_job.get("job_kind") or "") != GITHUB_FOLLOWTHROUGH_JOB_KIND:
            raise RoutineError("source_m3_job_kind_mismatch")
        if not _r._verified_readback(source_watch) or not _r._verified_readback(m3_job):
            raise RoutineError("source_runs_not_verified")
        # Both source jobs are part of the proof.  Accepting one owner match
        # would let a caller combine another operator's observation with its
        # own publication receipt.
        if not _owner_matches(source_watch, owner_principal_id, owner_session_id) or not _owner_matches(m3_job, owner_principal_id, owner_session_id):
            raise RoutineError("routine_owner_mismatch", status_code=404)
        async with db_engine.get_session() as db:
            packet = (
                await db.execute(select(GuardianDecisionPacket).where(GuardianDecisionPacket.id == source_packet_id))
            ).scalars().first()
            if packet is None:
                raise RoutineError("source_packet_not_found", status_code=404)
            db.expunge(packet)
        if packet.run_identity != source_watch_job_id or packet.status != "succeeded" or packet.verification_status != "passed":
            raise RoutineError("source_packet_not_verified")
        watch = await _r.source_watch_service.get_watch(
            packet.source_watch_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        if (
            watch is None
            or watch.get("goal_id") != packet.goal_id
            or str(watch.get("owner_principal_id") or "") != str(owner_principal_id)
            or str(watch.get("owner_session_id") or "") != str(owner_session_id)
        ):
            raise RoutineError("source_watch_not_owned", status_code=404)
        if int(watch.get("goal_revision", 0)) != int(packet.goal_revision) or int(watch.get("plan_revision", 0)) != int(packet.plan_revision):
            raise RoutineError("source_watch_revision_stale")
        dossier_sha = str(packet.dossier_sha256 or _sha(packet.proposal_text))
        if str(packet.dossier_artifact_id or "").strip() == "":
            raise RoutineError("source_dossier_artifact_missing")
        dossier_path = str(packet.dossier_path or "").strip()
        if not dossier_path:
            raise RoutineError("source_dossier_artifact_missing")
        try:
            resolved_dossier = _r._safe_resolve(dossier_path)
            dossier_text, truncated = _r._read_workspace_text_bounded(resolved_dossier, max_bytes=72 * 1024)
        except (OSError, ValueError) as exc:
            raise RoutineError("source_dossier_artifact_unreadable") from exc
        if truncated or _sha(dossier_text) != dossier_sha:
            raise RoutineError("source_dossier_digest_mismatch")
        # The prepared M3 artifact is the immutable input authority. Durable
        # result projections intentionally redact the full publication body,
        # so routine proof must read the exact prepared payload and bind every
        # source identity before accepting a reusable destination.
        try:
            prepared = await _r.GitHubFollowthroughService()._read_prepared(m3_job)
        except (GitHubFollowthroughError, OSError, ValueError, TypeError) as exc:
            raise RoutineError("source_m3_input_binding_missing") from exc
        if (
            str(prepared.job_id) != str(source_m3_job_id)
            or str(prepared.owner_principal_id) != str(owner_principal_id)
            or str(prepared.owner_session_id) != str(owner_session_id)
            or str(prepared.dossier_artifact_id) != str(packet.dossier_artifact_id)
            or str(prepared.dossier_sha256) != dossier_sha
            or str(prepared.source_watch_id) != str(packet.source_watch_id)
            or str(prepared.goal_id) != str(packet.goal_id)
            or not _same_revision(prepared.goal_revision, packet.goal_revision)
            or not _same_revision(prepared.plan_revision, packet.plan_revision)
        ):
            raise RoutineError("source_m3_dossier_binding_missing")
        m3_authority = (
            _as_mapping(m3_job.get("declared_authority"))
        )
        routine_binding = m3_authority.get("routine_binding")
        expected_m3_inputs = {
            "operation_id": str(prepared.operation_id),
            "repository": prepared.repository,
            "connection_id": prepared.connection_id,
            "connection_revision": int(prepared.connection_revision),
            "action": prepared.action,
            "issue_number": prepared.issue_number,
            "title_sha256": _sha(prepared.title or ""),
            "body_sha256": _sha(prepared.body),
            "dossier_artifact_id": prepared.dossier_artifact_id,
            "dossier_sha256": prepared.dossier_sha256,
            "source_watch_id": prepared.source_watch_id,
            "goal_id": prepared.goal_id,
            "goal_revision": int(prepared.goal_revision),
            "plan_revision": int(prepared.plan_revision),
        }
        if routine_binding is not None:
            expected_binding_fields = {
                "routine_id",
                "routine_revision",
                "routine_version",
                "package_digest",
                "parent_invocation_job_id",
                "publication_child_job_id",
                "invocation_uuid",
                "owner_principal_id",
                "owner_session_id",
                "goal_id",
                "goal_revision",
                "source_watch_id",
                "connection_id",
                "connection_revision",
                "repository",
                "action",
                "operation_uuid",
            }
            if not isinstance(routine_binding, Mapping) or set(routine_binding) != expected_binding_fields:
                raise RoutineError("source_m3_routine_binding_invalid")
            try:
                binding_goal_revision = int(routine_binding["goal_revision"])
                binding_connection_revision = int(routine_binding["connection_revision"])
                binding_operation_id = _operation_id(
                    owner_principal_id,
                    uuid.UUID(str(routine_binding["operation_uuid"])),
                )
            except (TypeError, ValueError, OverflowError) as exc:
                raise RoutineError("source_m3_routine_binding_invalid") from exc
            if (
                str(routine_binding.get("owner_principal_id") or "") != str(owner_principal_id)
                or str(routine_binding.get("owner_session_id") or "") != str(owner_session_id)
                or str(routine_binding.get("goal_id") or "") != str(prepared.goal_id)
                or binding_goal_revision != int(prepared.goal_revision)
                or str(routine_binding.get("source_watch_id") or "") != str(prepared.source_watch_id)
                or str(routine_binding.get("connection_id") or "") != str(prepared.connection_id)
                or binding_connection_revision != int(prepared.connection_revision)
                or str(routine_binding.get("repository") or "") != str(prepared.repository)
                or str(routine_binding.get("action") or "") != str(prepared.action)
                or str(binding_operation_id) != str(prepared.operation_id)
            ):
                raise RoutineError("source_m3_routine_binding_mismatch")
            expected_m3_inputs["routine_binding"] = dict(routine_binding)
        handoff_digest = str(m3_authority.get("parent_handoff_digest") or "").strip()
        if handoff_digest:
            if len(handoff_digest) != 64 or any(ch not in "0123456789abcdef" for ch in handoff_digest):
                raise RoutineError("source_m3_handoff_digest_invalid")
            expected_m3_inputs["parent_handoff_digest"] = handoff_digest
        expected_m3_input_digest = _sha(_dump(expected_m3_inputs))
        if str(m3_job.get("input_digest") or "") != expected_m3_input_digest:
            raise RoutineError("source_m3_input_digest_mismatch")
        if (
            str(m3_authority.get("source_watch_id") or "") != str(packet.source_watch_id)
            or str(m3_authority.get("dossier_artifact_id") or "") != str(packet.dossier_artifact_id)
            or str(m3_authority.get("dossier_sha256") or "") != dossier_sha
        ):
            raise RoutineError("source_m3_authority_binding_missing")
        fixed_repository = str(prepared.repository).strip()
        fixed_action = str(prepared.action).strip()
        # A create_issue operation has no pre-existing issue number. Keep a
        # typed target marker so later invocations cannot retarget the action.
        fixed_target = str(
            prepared.issue_number if prepared.issue_number is not None else ("create_issue" if fixed_action == "create_issue" else "")
        ).strip()
        if not fixed_repository or fixed_action not in {"create_issue", "create_comment"} or not fixed_target:
            raise RoutineError("source_m3_destination_binding_missing")
        provenance = {
            "source_watch_job_id": source_watch_job_id,
            "source_packet_id": source_packet_id,
            "source_m3_job_id": source_m3_job_id,
            "source_watch_id": packet.source_watch_id,
            "goal_id": packet.goal_id,
            "goal_revision": packet.goal_revision,
            "plan_revision": packet.plan_revision,
            "dossier_artifact_id": packet.dossier_artifact_id,
            "dossier_sha256": dossier_sha,
            "m3_result_digest": m3_job.get("result", {}).get("digest") if isinstance(m3_job.get("result"), Mapping) else None,
            "source_repository": fixed_repository,
            "source_action": fixed_action,
            "source_target": fixed_target,
        }
        return provenance, packet

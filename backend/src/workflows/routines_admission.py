"""Durable job admission, checkpoints, adoption, and cancellation mixin."""

from __future__ import annotations

import uuid

from datetime import timedelta
from typing import Any, AsyncIterator, Mapping, TYPE_CHECKING

from sqlmodel import col, select

from src.approval.repository import _approval_expiry, fingerprint_tool_call
from src.db import engine as db_engine
from src.db.models import WorkflowRunState
from src.extensions.github_followthrough import (
    GitHubFollowthroughError,
    JOB_KIND as GITHUB_FOLLOWTHROUGH_JOB_KIND,
    ROUTINE_BINDING_KEYS,
    ROUTINE_PUBLICATION_CHILD_JOB_KIND,
    _operation_id,
)
from src.workflows.job_runtime import DurableJobIdentity, DurableJobSpec, _serialize
from src.workflows.routine_contracts import RoutineError
from src.workflows.routine_steps import RoutineStepContext
from src.workflows.routines_helpers import (
    _as_mapping,
    APPROVAL_TTL_SECONDS,
    ROUTINE_CAPABILITY_VERSION,
    ROUTINE_DEADLINE_SECONDS,
    _SAFE_APPROVAL_CLEANUP_OUTCOMES,
    _bounded_runtime_seconds,
    _child_job_id,
    _dump,
    _expected_publication_job_id,
    _job_checkpoint,
    _load,
    _now,
    _publication_binding_checkpoint,
    _remaining_runtime_seconds,
    _routine_approval_scope,
    _sha,
)

if TYPE_CHECKING:
    from src.workflows.routines_helpers import _RoutineServiceHost as _RoutineSelf


class RoutineAdmissionMixin:
    """RoutineAdmissionMixin methods for RoutineService."""

    async def _admit_user_job(
        self: _RoutineSelf,
        *,
        job_id: str,
        job_kind: str,
        idempotency_key: str,
        inputs: Mapping[str, Any],
        authority: Mapping[str, Any],
        owner_principal_id: str,
        owner_session_id: str,
        goal_id: str,
        goal_revision: int,
        plan_revision: int | None,
        candidate_id: str | None,
        work_board_idempotency_key: str | None = None,
        runtime_seconds: int = ROUTINE_DEADLINE_SECONDS,
        capability_version: str = ROUTINE_CAPABILITY_VERSION,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        runtime_seconds = _bounded_runtime_seconds(runtime_seconds)
        admitted = await _r.durable_job_repository.admit_job(
            DurableJobSpec(
                identity=DurableJobIdentity(
                    job_id=job_id,
                    owner_kind="user",
                    owner_principal_id=owner_principal_id,
                    job_kind=job_kind,
                    capability_version=capability_version,
                    idempotency_scope=("work-board-attempt" if work_board_idempotency_key else job_kind),
                    idempotency_key=(work_board_idempotency_key or idempotency_key),
                ),
                inputs=dict(inputs),
                session_id=owner_session_id,
                operator_session_id=owner_session_id,
                goal_id=goal_id,
                goal_revision=goal_revision,
                plan_revision=plan_revision,
                candidate_id=candidate_id,
                priority=50,
                declared_authority=dict(authority),
                deadline_at=_now() + timedelta(seconds=runtime_seconds),
                # Routine parents acquire one claim for the initial approval,
                # one for the verified watch step, one for publication
                # preparation, and one for the separately approved
                # publication/readback step. Install jobs need only the
                # approval claim and one installation claim. These are
                # explicit guarded phases of one routine invocation, not
                # automatic retries.
                max_attempts=(4 if job_kind == "routine_invocation" else 2),
                service_id=None,
                budget_microusd=0,
            )
        )
        if admitted.get("status") == "accepted":
            admitted = await _r.durable_job_repository.queue_job(
                job_id,
                expected_revision=admitted.get("revision"),
                expected_fencing_token=int(admitted.get("fencing_token") or 0),
            )
        if admitted.get("status") == "queued":
            admitted = await _r.durable_job_repository.claim_job(
                job_id,
                owner=f"routine:{job_id}",
                expected_revision=admitted.get("revision"),
                expected_fencing_token=(admitted.get("lease") or {}).get(
                    "fencing_token", admitted.get("fencing_token")
                ),
                lease_seconds=runtime_seconds,
            )
        return admitted

    async def _admit_child_job(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        *,
        child_id: str,
        step_id: str,
        inputs: Mapping[str, Any],
        authority: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Admit one fixed child under the currently leased routine parent.

        ``parent_fencing_token`` is part of the canonical durable runtime
        contract.  Every child state write is therefore rejected once the
        parent lease is lost or the parent is paused/recovered by another
        worker.  The helper has no generic tool or argument dispatch surface.
        """
        from src.workflows import routines as _r

        parent_id = str(parent.get("job_id") or "")
        parent_lease = _as_mapping(parent.get("lease"))
        parent_fence = int(parent_lease.get("fencing_token") or 0)
        parent_owner = _as_mapping(parent.get("owner"))
        owner_principal_id = str(parent_owner.get("principal_id") or "")
        session_id = str(parent.get("session_id") or parent.get("operator_session_id") or "")
        if not parent_id or parent.get("status") != "running" or parent_fence <= 0:
            raise RoutineError("routine_parent_lease_required")
        if not owner_principal_id or not session_id:
            raise RoutineError("routine_parent_owner_missing")
        parent_authority = _as_mapping(parent.get("declared_authority"))
        routine_id = str(authority.get("routine_id") or parent_authority.get("routine_id") or "")
        try:
            routine_revision = int(authority.get("routine_revision") or parent_authority.get("routine_revision") or 0)
        except (TypeError, ValueError) as exc:
            raise RoutineError("routine_revision_binding_invalid") from exc
        if not routine_id or routine_revision <= 0:
            raise RoutineError("routine_child_routine_binding_missing")
        # This read is deliberately inside the admission helper, immediately
        # before the durable child CAS.  pause/revoke flips the routine row
        # first, so a post-CAS child cannot appear after cancellation begins.
        await self._require_active_routine(
            routine_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=session_id,
            expected_revision=routine_revision,
        )
        child_authority = {
            **dict(authority),
            "routine_id": routine_id,
            "routine_revision": routine_revision,
            "principal": owner_principal_id,
            "owner_kind": "user",
            "session_id": session_id,
            "parent_job_id": parent_id,
            "parent_fencing_token": parent_fence,
            "step_id": step_id,
            "routine_invocation_job_id": parent_id,
            "capability_id": ROUTINE_CAPABILITY_VERSION,
            "budget_microusd": 0,
        }
        existing = await _r.durable_job_repository.get_job(child_id)
        child_lease_seconds = _remaining_runtime_seconds(parent)
        if existing is not None:
            if (
                existing.get("parent_job_id") != parent_id
                or str(existing.get("job_kind") or "") != f"routine_{step_id}_child"
            ):
                raise RoutineError("routine_child_binding_conflict")
            if int(existing.get("parent_fencing_token") or 0) != parent_fence:
                # A blocked/terminal child is an immutable historical receipt
                # after parent recovery acquires a new fence.  It may be read
                # for idempotent recovery, but it must never be written under
                # the new parent lease.  A live child with an old fence is a
                # hard conflict and cannot be resumed.
                if existing.get("status") in {
                    "blocked",
                    "awaiting_approval",
                    "succeeded",
                    "degraded",
                    "cancelled",
                    "unknown_external_effect",
                    "cost_liability",
                    "failed",
                }:
                    return existing
                raise RoutineError("routine_child_parent_fence_stale")
            if existing.get("status") == "accepted":
                existing = await _r.durable_job_repository.queue_job(child_id, expected_revision=existing.get("revision"))
            if existing.get("status") == "queued":
                existing = await _r.durable_job_repository.claim_job(
                    child_id,
                    owner=f"routine-child:{child_id}",
                    expected_revision=existing.get("revision"),
                    expected_fencing_token=(existing.get("lease") or {}).get("fencing_token"),
                    lease_seconds=child_lease_seconds,
                )
            return existing
        parent_deadline = parent.get("deadline_at")
        admitted = await _r.durable_job_repository.admit_job(
            DurableJobSpec(
                identity=DurableJobIdentity(
                    job_id=child_id,
                    owner_kind="user",
                    owner_principal_id=owner_principal_id,
                    job_kind=f"routine_{step_id}_child",
                    capability_version=ROUTINE_CAPABILITY_VERSION,
                    idempotency_scope="guardian-routine-child",
                    idempotency_key=f"{parent_id}:{step_id}",
                ),
                inputs=dict(inputs),
                session_id=session_id,
                operator_session_id=session_id,
                parent_job_id=parent_id,
                parent_fencing_token=parent_fence,
                goal_id=parent.get("goal_id"),
                goal_revision=parent.get("goal_revision"),
                plan_revision=parent.get("plan_revision"),
                priority=int(parent.get("priority") or 50),
                declared_authority=child_authority,
                deadline_at=parent_deadline or (_now() + timedelta(seconds=child_lease_seconds)),
                max_attempts=1,
                budget_microusd=0,
                run_fingerprint=_sha(_dump({"parent": parent_id, "step": step_id, "inputs": dict(inputs)})),
            )
        )
        if admitted.get("status") == "accepted":
            queued = await _r.durable_job_repository.queue_job(child_id, expected_revision=admitted.get("revision"))
            admitted = await _r.durable_job_repository.claim_job(
                child_id,
                owner=f"routine-child:{child_id}",
                expected_revision=queued.get("revision"),
                expected_fencing_token=(queued.get("lease") or {}).get("fencing_token"),
                lease_seconds=child_lease_seconds,
            )
        try:
            await self._require_active_routine(
                routine_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=session_id,
                expected_revision=routine_revision,
            )
        except RoutineError:
            current_child = await _r.durable_job_repository.get_job(child_id) or admitted
            child_lease = _as_mapping(current_child.get("lease"))
            if current_child.get("status") in {"running", "queued", "accepted"}:
                try:
                    await _r.durable_job_repository.cancel_job(
                        child_id,
                        owner=str(child_lease.get("owner") or "") or None,
                        fencing_token=int(child_lease.get("fencing_token") or 0) or None,
                        expected_revision=current_child.get("revision"),
                        reason="routine_state_changed_before_child_start",
                    )
                except Exception:
                    pass
            raise
        return admitted

    async def _record_child_checkpoint(
        self: _RoutineSelf,
        child: Mapping[str, Any],
        *,
        checkpoint_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        lease = _as_mapping(child.get("lease"))
        return await _r.durable_job_repository.record_checkpoint(
            str(child["job_id"]),
            checkpoint_id=checkpoint_id,
            state={"step_id": (child.get("declared_authority") or {}).get("step_id"), **dict(payload)},
            checkpoint_payload=dict(payload),
            safe=True,
            owner=str(lease.get("owner") or ""),
            fencing_token=int(lease.get("fencing_token") or 0),
            expected_revision=int(child.get("revision") or 0),
        )

    async def _persist_adopted_publication_checkpoints(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        child: Mapping[str, Any],
        *,
        publication_child_id: str,
        m3_job_id: str,
        m3_job: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Promote an M3 admission adopted after a crash to canonical proof.

        ``adoption_pending`` is deliberately written before the external
        prepare boundary.  Once the deterministic M3 job exists, recovery must
        persist both sides of the binding before returning a preview so later
        board reads never have to infer the M3 job from an incomplete fence.
        """
        from src.workflows import routines as _r

        current_parent = await _r.durable_job_repository.get_job(str(parent["job_id"])) or dict(parent)
        if current_parent.get("status") != "running":
            raise RoutineError("routine_parent_not_recoverable")
        parent_lease = _as_mapping(current_parent.get("lease"))
        child_current = await _r.durable_job_repository.get_job(publication_child_id) or dict(child)
        child_parent_fence = int(child_current.get("parent_fencing_token") or 0)
        current_parent_fence = int(parent_lease.get("fencing_token") or 0)
        if child_parent_fence != current_parent_fence or child_current.get("status") == "blocked":
            owner = _as_mapping(current_parent.get("owner"))
            return await self._adopt_recovered_publication_child(
                current_parent,
                child_current,
                publication_child_id=publication_child_id,
                m3_job_id=m3_job_id,
                m3_job=m3_job,
                owner_principal_id=str(owner.get("principal_id") or ""),
                owner_session_id=str(
                    current_parent.get("operator_session_id")
                    or current_parent.get("session_id")
                    or ""
                ),
            )
        declared = _as_mapping(m3_job.get("declared_authority"))
        approval_id = str(
            m3_job.get("approval_id")
            or declared.get("approval_id")
            or ""
        ) or None
        m3_status = str(m3_job.get("status") or "")
        child_authority = (
            _as_mapping(child_current.get("declared_authority"))
        )
        prepared_payload = {
            "m3_job_id": m3_job_id,
            "approval_id": approval_id,
            "status": m3_status,
            "publication_operation_uuid": child_authority.get("publication_operation_uuid"),
            "recovery": "adopted_child_checkpoint",
        }
        prepared_child = await self._record_child_checkpoint(
            child_current,
            checkpoint_id="routine-child:prepared",
            payload=prepared_payload,
        )
        parent_checkpoint = await _r.durable_job_repository.record_checkpoint(
            str(current_parent["job_id"]),
            checkpoint_id="routine:publication_child_recorded",
            state={
                "step_id": "github_followthrough",
                "child_job_id": publication_child_id,
                "m3_job_id": m3_job_id,
            },
            checkpoint_payload={
                "step_id": "github_followthrough",
                "child_job_id": publication_child_id,
                "m3_job_id": m3_job_id,
                "approval_id": approval_id,
                "status": m3_status,
                "publication_operation_uuid": child_authority.get("publication_operation_uuid"),
                "recovery": "adopted_child_checkpoint",
            },
            safe=True,
            owner=str(parent_lease.get("owner") or ""),
            fencing_token=int(parent_lease.get("fencing_token") or 0),
            expected_revision=current_parent.get("revision"),
        )
        refreshed_parent = await _r.durable_job_repository.get_job(str(current_parent["job_id"])) or parent_checkpoint
        return refreshed_parent, prepared_child

    async def _adopt_recovered_publication_child(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        child: Mapping[str, Any],
        *,
        publication_child_id: str,
        m3_job_id: str,
        m3_job: Mapping[str, Any],
        owner_principal_id: str,
        owner_session_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Adopt only the deterministic, approval-held M3 child after takeover."""
        from src.workflows import routines as _r

        parent_id = str(parent.get("job_id") or "")
        parent_authority = (
            _as_mapping(parent.get("declared_authority"))
        )
        child_authority = (
            _as_mapping(child.get("declared_authority"))
        )
        invocation_uuid = str(parent_authority.get("invocation_uuid") or "")
        if not parent_id or not invocation_uuid:
            raise RoutineError("routine_publication_binding_missing")
        try:
            operation_uuid = str(
                uuid.uuid5(uuid.UUID(invocation_uuid), "seraph:guardian-routine:publication")
            )
            expected_m3_job_id = _expected_publication_job_id(owner_principal_id, operation_uuid)
            routine_revision = int(parent_authority.get("routine_revision") or 0)
            routine_version = int(parent_authority.get("routine_version") or 0)
            goal_revision = int(parent.get("goal_revision") or 0)
            connection_revision = int(parent_authority.get("github_connection_revision") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RoutineError("routine_publication_binding_invalid") from exc
        if (
            routine_revision <= 0
            or routine_version <= 0
            or goal_revision <= 0
            or connection_revision <= 0
            or expected_m3_job_id != m3_job_id
            or publication_child_id != _child_job_id(invocation_uuid, "publication")
        ):
            raise RoutineError("routine_publication_binding_conflict")
        binding_checkpoint = _publication_binding_checkpoint(child)
        if (
            not binding_checkpoint
            or str(binding_checkpoint.get("m3_job_id") or "") != m3_job_id
            or str(child_authority.get("m3_job_id") or "") != m3_job_id
            or str(child_authority.get("publication_operation_uuid") or "") != operation_uuid
        ):
            raise RoutineError("routine_publication_provenance_missing")

        await self._require_active_routine(
            str(parent_authority.get("routine_id") or ""),
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            expected_revision=routine_revision,
        )
        await self._require_active_package_binding(
            str(parent_authority.get("routine_id") or ""),
            version=parent_authority.get("routine_version"),
            expected_digest=str(parent_authority.get("package_digest") or ""),
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )

        expected_binding = {
            "routine_id": str(parent_authority.get("routine_id") or ""),
            "routine_revision": routine_revision,
            "routine_version": routine_version,
            "package_digest": str(parent_authority.get("package_digest") or ""),
            "parent_invocation_job_id": parent_id,
            "publication_child_job_id": publication_child_id,
            "invocation_uuid": invocation_uuid,
            "owner_principal_id": owner_principal_id,
            "owner_session_id": owner_session_id,
            "goal_id": str(parent.get("goal_id") or ""),
            "goal_revision": goal_revision,
            "source_watch_id": str(parent_authority.get("source_watch_id") or ""),
            "connection_id": str(parent_authority.get("github_connection_id") or ""),
            "connection_revision": connection_revision,
            "repository": str(parent_authority.get("github_repository") or ""),
            "action": str(parent_authority.get("github_action") or ""),
            "operation_uuid": operation_uuid,
        }
        m3_authority = (
            _as_mapping(m3_job.get("declared_authority"))
        )
        persisted_binding = m3_authority.get("routine_binding")
        if (
            m3_job.get("job_id") != m3_job_id
            or m3_job.get("job_kind") != GITHUB_FOLLOWTHROUGH_JOB_KIND
            or m3_job.get("status") not in {"awaiting_approval", "queued"}
            or not isinstance(persisted_binding, Mapping)
            or dict(persisted_binding) != expected_binding
        ):
            raise RoutineError("routine_publication_m3_not_approval_held")
        try:
            prepared = await _r.GitHubFollowthroughService()._read_prepared(m3_job)
        except (GitHubFollowthroughError, OSError, ValueError, TypeError) as exc:
            raise RoutineError("routine_publication_m3_binding_invalid") from exc
        try:
            expected_operation_id = _operation_id(
                owner_principal_id,
                uuid.UUID(operation_uuid),
            )
        except (TypeError, ValueError, AttributeError, OverflowError) as exc:
            raise RoutineError("routine_publication_m3_binding_invalid") from exc
        if (
            str(prepared.job_id) != m3_job_id
            or str(prepared.operation_id) != str(expected_operation_id)
            or str(prepared.owner_principal_id) != owner_principal_id
            or str(prepared.owner_session_id) != owner_session_id
            or str(prepared.goal_id) != expected_binding["goal_id"]
            or int(prepared.goal_revision) != goal_revision
            or str(prepared.source_watch_id) != expected_binding["source_watch_id"]
            or str(prepared.connection_id) != expected_binding["connection_id"]
            or int(prepared.connection_revision) != connection_revision
            or str(prepared.repository) != expected_binding["repository"]
            or str(prepared.action) != expected_binding["action"]
        ):
            raise RoutineError("routine_publication_m3_binding_invalid")
        approval_id = str(m3_authority.get("approval_id") or "")
        if not approval_id:
            raise RoutineError("routine_publication_approval_missing")
        parent_lease = _as_mapping(parent.get("lease"))
        child_parent_fence = int(child.get("parent_fencing_token") or 0)
        try:
            return await _r.durable_job_repository.adopt_routine_publication_child(
                parent_id,
                publication_child_id,
                parent_owner=str(parent_lease.get("owner") or ""),
                parent_fencing_token=int(parent_lease.get("fencing_token") or 0),
                expected_parent_revision=int(parent.get("revision") or 0),
                expected_child_parent_fencing_token=child_parent_fence,
                expected_child_revision=int(child.get("revision") or 0),
                m3_job_id=m3_job_id,
                approval_id=approval_id,
                expected_m3_binding=expected_binding,
            )
        except Exception as exc:
            raise RoutineError("routine_publication_adoption_requires_reconciliation", str(exc)) from exc

    async def _settle_child(
        self: _RoutineSelf,
        child: Mapping[str, Any],
        *,
        result: Mapping[str, Any],
        status: str,
        reason: str,
    ) -> dict[str, Any]:
        """Record a child result before changing its durable state."""
        from src.workflows import routines as _r

        current = await _r.durable_job_repository.get_job(str(child["job_id"])) or dict(child)
        if current.get("status") != "running":
            return current
        lease = _as_mapping(current.get("lease"))
        owner = str(lease.get("owner") or "")
        fence = int(lease.get("fencing_token") or 0)
        revision = int(current.get("revision") or 0)
        safe_result = {
            key: result.get(key)
            for key in ("status", "reason_code", "packet_id", "job_id", "approval_id", "m1_job_id")
            if result.get(key) is not None
        }
        digest = _sha(_dump({"status": status, "reason": reason, **safe_result}))
        effect = await _r.durable_job_repository.record_effect(
            str(child["job_id"]),
            effect_type="guardian_routine_child",
            target_path=f"routine-child:{child['job_id']}",
            target_digest=digest,
            status="succeeded" if status in {"succeeded", "degraded"} else "blocked",
            details={"step_id": (current.get("declared_authority") or {}).get("step_id"), "reason": reason, **safe_result},
            owner=owner,
            fencing_token=fence,
            expected_revision=revision,
        )
        revision = int(effect.get("revision") or revision)
        if status in {"succeeded", "degraded"}:
            readback = await _r.durable_job_repository.record_readback(
                str(child["job_id"]),
                target_path=f"routine-child:{child['job_id']}",
                effect_id=(effect.get("receipt") or {}).get("effect_id"),
                effect_type="guardian_routine_child",
                target_digest=digest,
                status="succeeded",
                details={"verified": True, "reason": reason, **safe_result},
                owner=owner,
                fencing_token=fence,
                expected_revision=revision,
            )
            revision = int(readback.get("revision") or revision)
        return await _r.durable_job_repository.transition_job(
            str(child["job_id"]),
            status,
            owner=owner,
            fencing_token=fence,
            expected_revision=revision,
            reason=reason,
            result={"step_id": (current.get("declared_authority") or {}).get("step_id"), **safe_result, "learning": "no_learning"},
            result_summary=reason,
        )

    async def _owned_child(
        self: _RoutineSelf,
        child_job_id: str,
        *,
        step_id: str,
        context: RoutineStepContext,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        child = await _r.durable_job_repository.get_job(child_job_id)
        if child is None:
            raise RoutineError("routine_child_not_found", status_code=404)
        authority = _as_mapping(child.get("declared_authority"))
        lease = _as_mapping(child.get("lease"))
        owner = _as_mapping(child.get("owner"))
        if (
            str(authority.get("step_id") or "") != step_id
            or str(authority.get("routine_invocation_job_id") or "") != str(authority.get("parent_job_id") or "")
            or not str(context.runtime_job_id or "").strip()
            or str(authority.get("parent_job_id") or "") != str(context.runtime_job_id)
            or str(owner.get("principal_id") or "") != context.principal_id
            or str(child.get("session_id") or "") != context.session_id
            or str(lease.get("owner") or "") != context.lease_owner
            or int(lease.get("fencing_token") or 0) != int(context.fencing_token)
            or child.get("status") != "running"
        ):
            raise RoutineError("routine_child_lease_or_step_invalid")
        # The child lease alone is insufficient: a worker can retain it after
        # the routine parent has been recovered.  Read the canonical parent
        # immediately before the capability call and require the immutable
        # child binding to name that parent's current live fence.
        parent = await _r.durable_job_repository.get_job(str(context.runtime_job_id))
        parent_lease = _as_mapping(parent.get("lease")) if isinstance(parent, Mapping) else {}
        if (
            not isinstance(parent, Mapping)
            or parent.get("status") != "running"
            or int(child.get("parent_fencing_token") or 0) <= 0
            or int(child.get("parent_fencing_token") or 0) != int(parent_lease.get("fencing_token") or 0)
        ):
            raise RoutineError("routine_child_parent_fence_stale")
        routine_id = str(authority.get("routine_id") or "")
        routine_revision = int(authority.get("routine_revision") or 0)
        if routine_id and routine_revision:
            await self._require_active_routine(
                routine_id,
                owner_principal_id=context.principal_id,
                owner_session_id=context.session_id,
                expected_revision=routine_revision,
            )
        return child

    async def _hold_approval(self: _RoutineSelf, job: Mapping[str, Any], *, tool_name: str, summary: str, owner_principal_id: str, owner_session_id: str) -> str:
        from src.workflows import routines as _r
        approval_scope = _routine_approval_scope(job, tool_name)
        fingerprint = fingerprint_tool_call(
            tool_name,
            {"job_id": job.get("job_id"), "authority_digest": job.get("authority_digest")},
            approval_context=approval_scope,
        )
        details = {
            "approval_operator_principal_id": owner_principal_id,
            "approval_owner_principal_id": owner_principal_id,
            "approval_owner_operator_session_id": owner_session_id,
            "operator_principal_id": owner_principal_id,
            "operator_session_id": owner_session_id,
            "approval_conversation_id": owner_session_id,
            "durable_job_id": job.get("job_id"),
            "durable_owner_kind": "user",
            "durable_owner_principal_id": owner_principal_id,
            "durable_service_id": None,
            "durable_authority_digest": job.get("authority_digest"),
            "durable_goal_id": job.get("goal_id"),
            "durable_goal_revision": job.get("goal_revision"),
            "durable_plan_revision": job.get("plan_revision"),
            "durable_capability_version": job.get("capability_version"),
            "durable_budget_digest": job.get("budget_digest"),
            "candidate_id": job.get("candidate_id"),
            "approval_expires_at": (_now() + timedelta(seconds=APPROVAL_TTL_SECONDS)).timestamp(),
            "authority_scope": dict(approval_scope),
            "approval_scope": approval_scope,
            "approval_context": approval_scope,
        }
        approval = await _r.approval_repository.get_or_create_pending(
            session_id=owner_session_id,
            tool_name=tool_name,
            risk_level="high",
            summary=summary,
            fingerprint=fingerprint,
            details=details,
        )
        lease = _as_mapping(job.get("lease"))
        bound = await _r.durable_job_repository.bind_approval_id(
            str(job["job_id"]),
            approval.id,
            owner=str(lease.get("owner") or ""),
            fencing_token=int(lease.get("fencing_token") or 0),
            expected_revision=int(job.get("revision") or 0),
        )
        approval_expiry = _approval_expiry(approval.expires_at)
        await _r.approval_repository.update_pending_details(
            approval.id,
            owner_principal_id=owner_principal_id,
            operator_session_id=owner_session_id,
            updates={
                "durable_authority_digest": bound.get("authority_digest"),
                "authority_digest": bound.get("authority_digest"),
                "approval_expires_at": approval_expiry.timestamp() if approval_expiry is not None else None,
            },
        )
        bound_lease = _as_mapping(bound.get("lease"))
        await _r.durable_job_repository.transition_job(
            str(job["job_id"]),
            "awaiting_approval",
            owner=str(bound_lease.get("owner") or ""),
            fencing_token=int(bound_lease.get("fencing_token") or 0),
            expected_revision=int(bound.get("revision") or 0),
            reason="routine_approval_required",
        )
        return str(approval.id)

    async def _cancel_m3_job_safely(
        self: _RoutineSelf,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        m3_job_id: str,
    ) -> dict[str, Any]:
        """Ask M3 to cancel its reservation and return a visible receipt.

        M4 cannot claim a successful pause/revoke while M3 still owns an
        approval or dispatch reservation.  Cancellation errors are therefore
        returned as a bounded operator action instead of being swallowed.
        """
        from src.workflows import routines as _r

        if not owner_principal_id or not owner_session_id or not m3_job_id:
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": "m3_child_binding_missing",
                "operator_action": "reconcile_or_cancel",
            }
        try:
            result = await _r.GitHubFollowthroughService().cancel(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                job_id=m3_job_id,
            )
        except Exception as exc:
            # M3 deliberately keeps unknown or in-flight effects for its
            # reconciliation path.  M4 must never overwrite that receipt.
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": type(exc).__name__,
                "operator_action": "reconcile_or_cancel",
            }
        status = str(result.get("status") or "blocked") if isinstance(result, Mapping) else "blocked"
        # The adapter may return ``cancelled`` after preserving an intent or
        # dispatched effect.  That is an unresolved external liability, not a
        # safe child cancellation.  Re-read the canonical M3 row and its
        # effect ledger before allowing M4 to settle its wrapper.
        try:
            canonical = await _r.durable_job_repository.get_job(m3_job_id)
        except Exception as exc:
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": type(exc).__name__,
                "m3_job_id": m3_job_id,
                "operator_action": "reconcile_or_cancel",
            }
        if not isinstance(canonical, Mapping):
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": "m3_job_missing_after_cancel",
                "m3_job_id": m3_job_id,
                "operator_action": "reconcile_or_cancel",
            }
        reported_cleanup = (
            str(result.get("approval_cleanup") or "")
            if isinstance(result, Mapping)
            else ""
        )
        if reported_cleanup and reported_cleanup not in _SAFE_APPROVAL_CLEANUP_OUTCOMES:
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": f"m3_approval_cleanup_{reported_cleanup}",
                "m3_job_id": m3_job_id,
                "operator_action": "reconcile_or_cancel",
            }
        m3_authority = canonical.get("declared_authority")
        m3_authority = m3_authority if isinstance(m3_authority, Mapping) else {}
        approval_id = str(m3_authority.get("approval_id") or "")
        canonical_status_for_approval = str(canonical.get("status") or status)
        if approval_id and canonical_status_for_approval in {"cancelled", "succeeded"}:
            try:
                approval = await _r.approval_repository.get(approval_id)
            except Exception as exc:
                return {
                    "ok": False,
                    "status": "blocked",
                    "reason_code": "m3_approval_cleanup_unavailable",
                    "m3_job_id": m3_job_id,
                    "operator_action": "reconcile_or_cancel",
                    "error": type(exc).__name__,
                }
            approval_status = str(getattr(approval, "status", "") or "") if approval is not None else "missing"
            if approval_status == "pending" or (
                approval_status not in _SAFE_APPROVAL_CLEANUP_OUTCOMES
            ):
                return {
                    "ok": False,
                    "status": "blocked",
                    "reason_code": (
                        "m3_approval_still_pending"
                        if approval_status == "pending"
                        else "m3_approval_cleanup_unknown"
                    ),
                    "m3_job_id": m3_job_id,
                    "operator_action": "reconcile_or_cancel",
                }
        canonical_status = str(canonical.get("status") or status)
        effects = [item for item in canonical.get("effects") or [] if isinstance(item, Mapping)]
        unresolved_external = any(
            item.get("effect_type") == "github_publication"
            and item.get("status") in {"intent", "dispatched", "unknown"}
            for item in effects
        )
        release_pending = (
            isinstance(result, Mapping)
            and isinstance(result.get("connection_release"), Mapping)
            and result["connection_release"].get("status") == "pending"
        )
        if unresolved_external or release_pending or canonical_status in {
            "unknown_external_effect",
            "cost_liability",
        }:
            return {
                "ok": False,
                "status": canonical_status,
                "reason_code": "m3_external_effect_unresolved",
                "m3_job_id": m3_job_id,
                "operator_action": "reconcile_or_cancel",
            }
        if canonical_status in {"cancelled", "succeeded"}:
            return {"ok": True, "status": canonical_status, "m3_job_id": m3_job_id}
        return {
            "ok": False,
            "status": canonical_status,
            "reason_code": "m3_cancel_not_settled",
            "m3_job_id": m3_job_id,
            "operator_action": "reconcile_or_cancel",
        }

    async def _cancel_adoption_pending_publication_child_safely(
        self: _RoutineSelf,
        child: Mapping[str, Any],
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Fence an adoption-pending wrapper before routine pause/revoke.

        The wrapper child is admitted before M3 and the two rows are
        intentionally separate.  When the deterministic M3 row is absent,
        cancel the exact wrapper child first, then re-read the deterministic
        identity and compensate if admission won that interleaving.  A caller
        may settle the routine only after both durable rows prove a no-effect
        terminal state.
        """
        from src.workflows import routines as _r

        child_id = str(child.get("job_id") or "")
        checkpoint = _job_checkpoint(child, "routine-child:adoption_pending") or {}
        if (
            not child_id
            or str(checkpoint.get("status") or "") != "prepare_pending"
            or list(child.get("effects") or [])
        ):
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": "routine_publication_adoption_not_pre_admission",
                "operator_action": "reconcile_or_cancel",
                "child_job_id": child_id or None,
            }

        authority = child.get("declared_authority")
        authority = authority if isinstance(authority, Mapping) else {}
        m3_job_id = str(
            checkpoint.get("m3_job_id")
            or authority.get("m3_job_id")
            or ""
        )
        operation_uuid = str(
            checkpoint.get("publication_operation_uuid")
            or checkpoint.get("operation_uuid")
            or authority.get("publication_operation_uuid")
            or authority.get("operation_uuid")
            or ""
        )
        if not m3_job_id and operation_uuid:
            try:
                m3_job_id = _expected_publication_job_id(owner_principal_id, operation_uuid)
            except (TypeError, ValueError, AttributeError, OverflowError):
                m3_job_id = ""
        if not m3_job_id:
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": "routine_publication_m3_binding_missing",
                "operator_action": "reconcile_or_cancel",
                "child_job_id": child_id,
            }

        # A persisted M3 row always wins over the pre-admission assumption.
        # Route it through the canonical adapter so approval/connection
        # reservations and unknown effects retain their own receipts.
        try:
            existing_m3 = await _r.durable_job_repository.get_job(m3_job_id)
        except Exception as exc:
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": type(exc).__name__,
                "child_job_id": child_id,
                "m3_job_id": m3_job_id,
                "operator_action": "reconcile_or_cancel",
            }
        if existing_m3 is not None:
            cancellation = await self._cancel_m3_job_safely(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                m3_job_id=m3_job_id,
            )
            return {
                **dict(cancellation),
                "child_job_id": child_id,
                "m3_job_id": m3_job_id,
                "child_already_cancelled": False,
            }

        child_status = str(child.get("status") or "")
        lease = _as_mapping(child.get("lease"))
        if child_status in {"accepted", "queued", "running", "awaiting_approval", "blocked"}:
            try:
                await _r.durable_job_repository.cancel_job(
                    child_id,
                    owner=str(lease.get("owner") or "") if child_status == "running" else None,
                    fencing_token=int(lease.get("fencing_token") or 0) if child_status == "running" else None,
                    expected_revision=child.get("revision"),
                    reason="routine_publication_prepare_cancelled",
                )
            except Exception:
                # The reread below distinguishes a competing successful CAS
                # from a child that remains live and needs reconciliation.
                pass

        try:
            settled_child = await _r.durable_job_repository.get_job(child_id)
            raced_m3 = await _r.durable_job_repository.get_job(m3_job_id)
        except Exception as exc:
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": type(exc).__name__,
                "child_job_id": child_id,
                "m3_job_id": m3_job_id,
                "operator_action": "reconcile_or_cancel",
            }
        if not isinstance(settled_child, Mapping) or str(settled_child.get("status") or "") != "cancelled":
            return {
                "ok": False,
                "status": "blocked",
                "reason_code": "routine_publication_child_cancel_unsettled",
                "child_job_id": child_id,
                "m3_job_id": m3_job_id,
                "operator_action": "reconcile_or_cancel",
            }
        if raced_m3 is not None:
            cancellation = await self._cancel_m3_job_safely(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                m3_job_id=m3_job_id,
            )
            if not cancellation.get("ok"):
                return {
                    **dict(cancellation),
                    "child_job_id": child_id,
                    "m3_job_id": m3_job_id,
                    "child_already_cancelled": True,
                }
            # The adapter has re-read M3 after cancellation.  Keep the
            # wrapper result only if that canonical read proved settled.
            return {
                "ok": True,
                "status": cancellation.get("status") or "cancelled",
                "child_job_id": child_id,
                "m3_job_id": m3_job_id,
                "child_already_cancelled": True,
            }
        return {
            "ok": True,
            "status": "cancelled",
            "child_job_id": child_id,
            "m3_job_id": m3_job_id,
            "child_already_cancelled": True,
            "pre_admission": True,
        }

    async def _cancel_stale_child(
        self: _RoutineSelf,
        child: Mapping[str, Any],
        *,
        parent: Mapping[str, Any],
        step_id: str,
        reason_code: str = "routine_child_parent_fence_stale",
        operator_action: str = "restart_routine_invocation",
        cancel_external: bool = True,
    ) -> dict[str, Any]:
        """Stop a child whose parent fence is no longer authoritative.

        Child transitions other than cancellation are parent-fenced by the
        durable runtime.  Cancellation is intentionally the one terminal
        escape hatch, so an old worker cannot keep a stale child live.  M3 is
        asked to settle first; its canonical effect receipt remains the
        authority when an external publication may already exist.
        """
        from src.workflows import routines as _r

        child_id = str(child.get("job_id") or "")
        owner = _as_mapping(child.get("owner"))
        lease = _as_mapping(child.get("lease"))
        m3_job_id = ""
        m3_cancellation: dict[str, Any] | None = None
        m1_job_id = ""
        m1_cancellation: dict[str, Any] | None = None
        if step_id == "github_followthrough":
            binding = _publication_binding_checkpoint(child) or {}
            m3_job_id = str(binding.get("m3_job_id") or "")
            if m3_job_id and cancel_external:
                child_authority = _as_mapping(child.get("declared_authority"))
                m3_cancellation = await self._cancel_m3_job_safely(
                    owner_principal_id=str(owner.get("principal_id") or ""),
                    owner_session_id=str(
                        child.get("operator_session_id")
                        or child.get("session_id")
                        or child_authority.get("session_id")
                        or ""
                    ),
                    m3_job_id=m3_job_id,
                )
        elif step_id == "guardian_watch_run" and cancel_external:
            # M1 owns the source-watch fence and its durable occurrence.  A
            # stale M4 wrapper must release that reservation before it is
            # cancelled; otherwise a paused/revoked routine can strand an
            # active watch and allow a later scheduler occurrence to race it.
            child_authority = _as_mapping(child.get("declared_authority"))
            dispatch = _job_checkpoint(child, "routine-child:dispatch_started") or {}
            m1_job_id = str(dispatch.get("m1_job_id") or "")
            if not m1_job_id:
                for effect in child.get("effects", []) or []:
                    details = effect.get("details") if isinstance(effect, Mapping) else None
                    if isinstance(details, Mapping) and details.get("m1_job_id"):
                        m1_job_id = str(details.get("m1_job_id"))
                        break
            watch_id = str(child_authority.get("source_watch_id") or "")
            if not m1_job_id and watch_id and child_id:
                # M1 derives its occurrence from the M4 child ID. This closes
                # the crash window between M1 admission and the child receipt
                # that records the returned M1 ID.
                m1_job_id = f"source-watch:{watch_id}:{child_id}"
            owner_principal_id = str(owner.get("principal_id") or "")
            owner_session_id = str(
                child.get("operator_session_id")
                or child.get("session_id")
                or child_authority.get("session_id")
                or ""
            )
            if m1_job_id and watch_id:
                try:
                    watch = await _r.source_watch_service.get_watch(
                        watch_id,
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                    )
                    m1_job = await _r.durable_job_repository.get_job(m1_job_id)
                    m1_status = str(m1_job.get("status") or "") if isinstance(m1_job, Mapping) else ""
                    if m1_status in {"accepted", "queued", "running", "awaiting_approval", "blocked"}:
                        if not isinstance(watch, Mapping):
                            raise RuntimeError("source_watch_missing")
                        active_fence = int(watch.get("active_job_fence") or 0)
                        if active_fence <= 0 or str(watch.get("active_job_id") or "") != m1_job_id:
                            raise RuntimeError("source_watch_execution_fence_stale")
                        m1_cancellation = await _r.source_watch_service.cancel_watch_job(
                            watch_id=watch_id,
                            job_id=m1_job_id,
                            expected_plan_revision=int(watch.get("plan_revision") or 0),
                            expected_fencing_token=active_fence,
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                        )
                        if str(m1_cancellation.get("status") or "") != "cancelled":
                            m1_cancellation = {
                                "ok": False,
                                "status": str(m1_cancellation.get("status") or "blocked"),
                                "reason_code": "m1_cancel_not_settled",
                                "operator_action": "recover_or_cancel",
                            }
                        else:
                            m1_cancellation = {"ok": True, **dict(m1_cancellation)}
                    elif m1_status in {"unknown_external_effect", "cost_liability"}:
                        m1_cancellation = {
                            "ok": False,
                            "status": m1_status,
                            "reason_code": "m1_external_effect_unresolved",
                            "operator_action": "recover_or_cancel",
                        }
                    elif isinstance(watch, Mapping) and str(watch.get("active_job_id") or "") == m1_job_id:
                        raise RuntimeError("source_watch_job_missing")
                except Exception as exc:
                    m1_cancellation = {
                        "ok": False,
                        "status": "blocked",
                        "reason_code": type(exc).__name__,
                        "operator_action": "recover_or_cancel",
                    }

        child_result: Mapping[str, Any] | None = None
        status = str(child.get("status") or "")
        external_cancellation = (
            m3_cancellation
            if m3_cancellation and not m3_cancellation.get("ok")
            else m1_cancellation
            if m1_cancellation and not m1_cancellation.get("ok")
            else None
        )
        if external_cancellation is None and status in {"accepted", "queued", "running", "awaiting_approval", "blocked"} and child_id:
            try:
                child_result = await _r.durable_job_repository.cancel_job(
                    child_id,
                    owner=str(lease.get("owner") or "") or None,
                    fencing_token=int(lease.get("fencing_token") or 0) or None,
                    expected_revision=child.get("revision"),
                    reason=reason_code,
                )
            except Exception as exc:
                child_result = None
                return {
                    "status": "blocked",
                    "job_id": parent.get("job_id"),
                    "child_job_id": child_id,
                    "m3_job_id": m3_job_id or None,
                    "reason_code": "routine_stale_child_cancel_failed",
                    "recovery": "reconcile_or_cancel",
                    "operator_action": "reconcile_or_cancel",
                    "cancel_error": type(exc).__name__,
                    "operator_visible": True,
                    "learning": "no_learning",
                }

        m3_unresolved = bool(m3_cancellation and not m3_cancellation.get("ok"))
        m1_unresolved = bool(m1_cancellation and not m1_cancellation.get("ok"))
        external_unresolved = m3_unresolved or m1_unresolved
        result_status = str(child_result.get("status") or "cancelled") if child_result else status or "cancelled"
        recovery = "reconcile_or_cancel" if m3_unresolved else "recover_or_cancel" if m1_unresolved else operator_action
        outcome = {
            "status": "blocked" if external_unresolved else result_status,
            "job_id": parent.get("job_id"),
            "child_job_id": child_id,
            "child_status": result_status,
            "m3_job_id": m3_job_id or None,
            "m1_job_id": m1_job_id or None,
            "reason_code": (
                str(m3_cancellation.get("reason_code") or "m3_external_effect_unresolved")
                if m3_unresolved and m3_cancellation
                else str(m1_cancellation.get("reason_code") or "m1_watch_effect_unresolved")
                if m1_unresolved and m1_cancellation
                else reason_code
            ),
            "recovery": recovery,
            "operator_action": recovery,
            "operator_visible": True,
            "learning": "no_learning",
        }
        latest = await _r.durable_job_repository.get_job(str(parent.get("job_id") or "")) or dict(parent)
        if latest.get("status") == "running":
            parent_lease = _as_mapping(latest.get("lease"))
            try:
                await _r.durable_job_repository.transition_job(
                    str(parent["job_id"]),
                    "blocked",
                    owner=str(parent_lease.get("owner") or "") or None,
                    fencing_token=int(parent_lease.get("fencing_token") or 0) or None,
                    expected_revision=latest.get("revision"),
                    reason=str(outcome["reason_code"]),
                    result={
                        "child_job_id": child_id,
                        "m3_job_id": m3_job_id or None,
                        "recovery": recovery,
                        "operator_action": recovery,
                        "learning": "no_learning",
                    },
                    result_summary="stale routine child was stopped; operator recovery is required",
                )
            except Exception:
                # The current parent receipt is still returned below.  A
                # competing recovery owns the canonical transition and will
                # expose its own fence result to the operator.
                pass
        return outcome

    async def _list_routine_jobs(
        self: _RoutineSelf,
        routine_id: str,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> AsyncIterator[dict[str, Any]]:
        """Read every typed routine job for one persisted owner/session.

        ``DurableJobRepository.list_jobs`` intentionally caps operator pages at
        100. Pause/revoke is a fencing operation, so it must use a scoped
        durable query that cannot silently leave the 101st child live.
        """

        if not owner_principal_id or not owner_session_id:
            return
        page_size = 100
        offset = 0
        while True:
            async with db_engine.get_session() as db:
                rows = (
                    await db.execute(
                        select(WorkflowRunState)
                        .where(
                            WorkflowRunState.record_schema_version >= 2,
                            WorkflowRunState.owner_principal_id == owner_principal_id,
                            WorkflowRunState.operator_session_id == owner_session_id,
                            col(WorkflowRunState.job_kind).like("routine_%"),
                        )
                        .order_by(col(WorkflowRunState.updated_at).desc(), col(WorkflowRunState.run_identity).desc())
                        .offset(offset)
                        .limit(page_size)
                    )
                ).scalars().all()
                if not rows:
                    return
                page_jobs: list[dict[str, Any]] = []
                for row in rows:
                    authority = _load(row.declared_authority_json, {})
                    if not isinstance(authority, Mapping) or str(authority.get("routine_id") or "") != routine_id:
                        continue
                    db.expunge(row)
                    page_jobs.append(_serialize(row))
                page_complete = len(rows) < page_size
            for job in page_jobs:
                yield job
            if page_complete:
                return
            offset += len(rows)

    async def _cancel_pending_jobs(
        self: _RoutineSelf,
        routine_id: str,
        *,
        reason: str,
        owner_principal_id: str | None = None,
        owner_session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Cancel still-admissible children and return any unsettled receipts."""
        from src.workflows import routines as _r

        async def _job_stream() -> AsyncIterator[dict[str, Any]]:
            if owner_principal_id and owner_session_id:
                async for job in self._list_routine_jobs(
                    routine_id,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                ):
                    yield job
                return
            # Keep an explicit compatibility path for old internal callers;
            # pause/revoke and rollback always provide both persisted owner
            # bindings and therefore use the paged scoped query above.
            for job in await _r.durable_job_repository.list_jobs(limit=100):
                yield job

        # Snapshot the complete scoped set before mutating any row.  Cancelling
        # a job changes ``updated_at`` and therefore changes the offset based
        # query used by ``_list_routine_jobs``; streaming and mutating in the
        # same pass can skip every other child after the first page.
        jobs = [job async for job in _job_stream()]
        failures: list[dict[str, Any]] = []
        parent_jobs: list[dict[str, Any]] = []
        for job in jobs:
            authority = _as_mapping(job.get("declared_authority"))
            if str(authority.get("routine_id") or "") != routine_id:
                continue
            child_job_id = str(job.get("job_id") or "")
            step_id = str(authority.get("step_id") or "")
            if str(job.get("job_kind") or "") == "routine_invocation" and not step_id:
                # Defer the parent until every child cancellation is known.
                # A failed M3 cancellation must leave the parent visibly
                # recoverable rather than making a terminal success/cancel
                # receipt hide the unresolved external reservation.
                parent_jobs.append(job)
                continue
            status = str(job.get("status") or "")
            if status in {"succeeded", "degraded", "cancelled"}:
                # A settled wrapper proves its owned child boundary is
                # complete. Revoke must not attempt to cancel an already
                # verified M3 publication (or a completed source-watch run).
                continue
            m3_cancel_failed = False
            child_already_cancelled = False
            m3_job_id = ""
            # The M3 job owns the external approval/connection reservation.
            # A routine pause/revoke must ask that service to cancel its
            # recorded child; an M4 metadata transition alone would leave a
            # live publication approval behind.
            if step_id == "github_followthrough":
                child_owner = str((job.get("owner") or {}).get("principal_id") or "")
                child_session = str(
                    job.get("operator_session_id")
                    or job.get("session_id")
                    or authority.get("session_id")
                    or ""
                )
                adoption_pending = _job_checkpoint(job, "routine-child:adoption_pending") or {}
                prepared = _job_checkpoint(job, "routine-child:prepared") or {}
                if not prepared and str(adoption_pending.get("status") or "") == "prepare_pending":
                    cancellation = await self._cancel_adoption_pending_publication_child_safely(
                        job,
                        owner_principal_id=child_owner,
                        owner_session_id=child_session,
                    )
                    child_already_cancelled = bool(cancellation.get("child_already_cancelled"))
                else:
                    prepared = prepared or adoption_pending
                    m3_job_id = str(prepared.get("m3_job_id") or authority.get("m3_job_id") or "")
                    m3_job = await _r.durable_job_repository.get_job(m3_job_id) if m3_job_id else None
                    if m3_job and m3_job.get("status") == "succeeded" and _r._verified_readback(m3_job):
                        # Recovery may complete M3 immediately before the M4
                        # wrapper is settled. Revoke can cancel that stale
                        # wrapper, but it must preserve the verified external
                        # outcome and never ask the publication service to
                        # cancel an already completed effect.
                        cancellation = {"ok": True, "m3_job_id": m3_job_id}
                    else:
                        cancellation = await self._cancel_m3_job_safely(
                            owner_principal_id=child_owner,
                            owner_session_id=child_session,
                            m3_job_id=m3_job_id,
                        )
                if not cancellation.get("ok"):
                    m3_cancel_failed = True
                    failures.append(
                        {
                            "job_id": child_job_id,
                            "step_id": step_id,
                            "m3_job_id": cancellation.get("m3_job_id") or m3_job_id or None,
                            "status": cancellation.get("status") or "blocked",
                            "reason_code": cancellation.get("reason_code") or "m3_cancel_failed",
                            "operator_action": cancellation.get("operator_action") or "reconcile_or_cancel",
                        }
                    )
            # Leave the M4 child in its durable pending/blocked state while
            # M3 still owns an unresolved reservation. Cancelling only the
            # wrapper would hide the operator action needed at the canonical
            # external-effect boundary.
            if m3_cancel_failed:
                continue
            if step_id == "guardian_watch_run":
                # M1 owns the watch fence and its approval-held job. Revoke
                # must release that canonical reservation before the child is
                # cancelled, otherwise a paused routine can strand a watch.
                m1_cancel_failed = False
                dispatch = _job_checkpoint(job, "routine-child:dispatch_started") or {}
                m1_job_id = str(dispatch.get("m1_job_id") or "")
                if not m1_job_id:
                    for effect in job.get("effects", []) or []:
                        details = effect.get("details") if isinstance(effect, Mapping) else None
                        if isinstance(details, Mapping) and details.get("m1_job_id"):
                            m1_job_id = str(details.get("m1_job_id"))
                            break
                watch_id = str(authority.get("source_watch_id") or "")
                if not m1_job_id and watch_id and child_job_id:
                    m1_job_id = f"source-watch:{watch_id}:{child_job_id}"
                if m1_job_id and watch_id:
                    try:
                        watch = await _r.source_watch_service.get_watch(
                            watch_id,
                            owner_principal_id=owner_principal_id or str(job.get("owner", {}).get("principal_id") or ""),
                            owner_session_id=owner_session_id or str(job.get("operator_session_id") or job.get("session_id") or authority.get("session_id") or ""),
                        )
                        m1_job = await _r.durable_job_repository.get_job(m1_job_id)
                        m1_status = str(m1_job.get("status") or "") if isinstance(m1_job, Mapping) else ""
                        if m1_status in {
                            "accepted", "queued", "running", "awaiting_approval", "blocked"
                        }:
                            if not isinstance(watch, Mapping):
                                raise RuntimeError("source_watch_missing")
                            active_fence = int(watch.get("active_job_fence") or 0)
                            if active_fence <= 0 or str(watch.get("active_job_id") or "") != m1_job_id:
                                raise RuntimeError("source_watch_execution_fence_stale")
                            await _r.source_watch_service.cancel_watch_job(
                                watch_id=watch_id,
                                job_id=m1_job_id,
                                expected_plan_revision=int(watch.get("plan_revision") or 0),
                                expected_fencing_token=active_fence,
                                owner_principal_id=owner_principal_id or str(job.get("owner", {}).get("principal_id") or ""),
                                owner_session_id=owner_session_id or str(job.get("operator_session_id") or job.get("session_id") or authority.get("session_id") or ""),
                            )
                        elif isinstance(watch, Mapping) and str(watch.get("active_job_id") or "") == m1_job_id:
                            raise RuntimeError("source_watch_job_missing")
                    except Exception as exc:
                        # Keep the child and M1 receipts for the explicit
                        # recovery route if a concurrent worker owns the fence.
                        m1_cancel_failed = True
                        failures.append(
                            {
                                "job_id": child_job_id,
                                "step_id": step_id,
                                "status": "blocked",
                                "reason_code": type(exc).__name__,
                                "operator_action": "recover_or_cancel",
                            }
                        )
                if m1_cancel_failed:
                    continue
            if child_already_cancelled:
                continue
            if status not in {"accepted", "queued", "running", "awaiting_approval", "blocked"}:
                continue
            lease = _as_mapping(job.get("lease"))
            try:
                await _r.durable_job_repository.cancel_job(
                    child_job_id,
                    owner=str(lease.get("owner") or "") if status == "running" else None,
                    fencing_token=int(lease.get("fencing_token") or 0) if status == "running" else None,
                    expected_revision=int(job.get("revision") or 0),
                    reason=reason,
                )
            except Exception as exc:
                # A concurrent claim or an uncertain effect is left for the
                # canonical runtime recovery path rather than being overwritten.
                failures.append(
                    {
                        "job_id": child_job_id,
                        "step_id": step_id,
                        "status": "blocked",
                        "reason_code": type(exc).__name__,
                        "operator_action": "reconcile_or_cancel" if step_id == "github_followthrough" else "recover_or_cancel",
                    }
                )
        for parent in parent_jobs:
            parent_id = str(parent.get("job_id") or "")
            parent_status = str(parent.get("status") or "")
            if parent_status not in {"accepted", "queued", "running", "awaiting_approval", "blocked"}:
                continue
            lease = _as_mapping(parent.get("lease"))
            if failures:
                if parent_status == "blocked":
                    continue
                try:
                    await _r.durable_job_repository.transition_job(
                        parent_id,
                        "blocked",
                        owner=str(lease.get("owner") or "") if parent_status == "running" else None,
                        fencing_token=int(lease.get("fencing_token") or 0) if parent_status == "running" else None,
                        expected_revision=int(parent.get("revision") or 0),
                        reason="routine_child_cancellation_incomplete",
                        result={"recovery": "reconcile_or_cancel", "operator_action": "reconcile_or_cancel", "learning": "no_learning"},
                        result_summary="routine child cancellation is incomplete; reconcile before resuming",
                    )
                except Exception as exc:
                    failures.append(
                        {
                            "job_id": parent_id,
                            "step_id": "routine_invocation",
                            "status": "blocked",
                            "reason_code": type(exc).__name__,
                            "operator_action": "reconcile_or_cancel",
                        }
                    )
                continue
            try:
                await _r.durable_job_repository.cancel_job(
                    parent_id,
                    owner=str(lease.get("owner") or "") if parent_status == "running" else None,
                    fencing_token=int(lease.get("fencing_token") or 0) if parent_status == "running" else None,
                    expected_revision=int(parent.get("revision") or 0),
                    reason=reason,
                )
            except Exception as exc:
                failures.append(
                    {
                        "job_id": parent_id,
                        "step_id": "routine_invocation",
                        "status": "blocked",
                        "reason_code": type(exc).__name__,
                        "operator_action": "recover_or_cancel",
                    }
                )
        return failures

    async def _invocation_publication_cancel_binding(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        *,
        invocation_job_id: str,
        routine_id: str,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any] | None:
        """Resolve the one publication job owned by this invocation.

        The GitHub publication is deliberately admitted as a separate M3 job,
        so ``cancel_job_tree`` cannot discover it through the durable parent
        links.  This resolver uses only the invocation's durable checkpoint,
        deterministic child identity, and M3's exact routine binding.  It
        never scans other jobs or accepts a job id supplied by the caller.
        ``None`` means that this invocation has not admitted a publication
        child; a mapping with ``ok=False`` is a binding failure that must keep
        the invocation recoverable.
        """
        from src.workflows import routines as _r

        authority = _as_mapping(parent.get("declared_authority"))
        parent_checkpoint = _job_checkpoint(parent, "routine:publication_child_recorded") or {}
        recorded_child_id = str(parent_checkpoint.get("child_job_id") or "")
        recorded_m3_job_id = str(parent_checkpoint.get("m3_job_id") or "")
        invocation_uuid = str(authority.get("invocation_uuid") or "")
        derived_child_id = ""
        derived_m3_job_id = ""
        derived_operation_uuid = ""
        if invocation_uuid:
            try:
                parsed_invocation_uuid = uuid.UUID(invocation_uuid)
                invocation_uuid = str(parsed_invocation_uuid)
                derived_child_id = _child_job_id(invocation_uuid, "publication")
                derived_operation_uuid = str(
                    uuid.uuid5(parsed_invocation_uuid, "seraph:guardian-routine:publication")
                )
                derived_m3_job_id = _expected_publication_job_id(
                    owner_principal_id,
                    derived_operation_uuid,
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                return {
                    "ok": False,
                    "reason_code": "routine_publication_binding_invalid",
                    "child_job_id": recorded_child_id or None,
                    "m3_job_id": recorded_m3_job_id or None,
                }
        if recorded_child_id and derived_child_id and recorded_child_id != derived_child_id:
            return {
                "ok": False,
                "reason_code": "routine_publication_binding_conflict",
                "child_job_id": recorded_child_id,
                "m3_job_id": recorded_m3_job_id or None,
            }
        child_job_id = recorded_child_id or derived_child_id
        if not child_job_id:
            # No invocation UUID and no persisted publication checkpoint means
            # this invocation never crossed the publication admission boundary.
            return None

        child = await _r.durable_job_repository.get_job(child_job_id)
        explicit_publication_binding = bool(recorded_child_id or recorded_m3_job_id)
        if child is None:
            # A crash can occur after M3 admission but before the M4 child row
            # is visible.  In that case the deterministic M3 identity is still
            # safe to inspect; a missing M3 row proves there is nothing to
            # cancel only when no checkpoint already recorded an admission.
            m3_candidate = recorded_m3_job_id or derived_m3_job_id
            if not m3_candidate:
                return {
                    "ok": False,
                    "reason_code": "routine_publication_child_missing",
                    "child_job_id": child_job_id,
                    "m3_job_id": None,
                } if explicit_publication_binding else None
            m3_job = await _r.durable_job_repository.get_job(m3_candidate)
            if m3_job is None:
                if explicit_publication_binding:
                    return {
                        "ok": False,
                        "reason_code": "routine_publication_m3_missing",
                        "child_job_id": child_job_id,
                        "m3_job_id": m3_candidate,
                    }
                return None
            child_authority: Mapping[str, Any] = {}
            child_checkpoint: Mapping[str, Any] = {}
            m3_job_id = m3_candidate
        else:
            child_authority = _as_mapping(child.get("declared_authority"))
            child_checkpoint = _publication_binding_checkpoint(child) or {}
            child_checkpoint_id = ""
            for checkpoint in reversed(child.get("checkpoints", []) or []):
                if not isinstance(checkpoint, Mapping) or checkpoint.get("checkpoint_id") not in {
                    "routine-child:adoption_pending",
                    "routine-child:prepared",
                }:
                    continue
                child_checkpoint_id = str(checkpoint.get("checkpoint_id") or "")
                break
            child_m3_job_id = str(child_authority.get("m3_job_id") or "")
            checkpoint_m3_job_id = str(child_checkpoint.get("m3_job_id") or "")
            m3_ids = {
                value
                for value in (
                    recorded_m3_job_id,
                    child_m3_job_id,
                    checkpoint_m3_job_id,
                    derived_m3_job_id,
                )
                if value
            }
            if len(m3_ids) > 1:
                return {
                    "ok": False,
                    "reason_code": "routine_publication_binding_conflict",
                    "child_job_id": child_job_id,
                    "m3_job_id": recorded_m3_job_id or child_m3_job_id or checkpoint_m3_job_id or None,
                }
            m3_job_id = next(iter(m3_ids), "")
            if not m3_job_id:
                return {
                    "ok": False,
                    "reason_code": "routine_publication_binding_missing",
                    "child_job_id": child_job_id,
                    "m3_job_id": None,
                }
            if (
                str(child.get("job_kind") or "") != ROUTINE_PUBLICATION_CHILD_JOB_KIND
                or str(child.get("parent_job_id") or "") != invocation_job_id
                or str(
                    (_as_mapping(child.get("owner"))).get("principal_id")
                    or ""
                )
                != owner_principal_id
                or str(child.get("operator_session_id") or child.get("session_id") or "") != owner_session_id
                or str(child_authority.get("routine_id") or "") != routine_id
                or str(child_authority.get("parent_job_id") or "") != invocation_job_id
                or str(child_authority.get("routine_invocation_job_id") or "") != invocation_job_id
                or str(child_authority.get("step_id") or "") != "github_followthrough"
                or (child_m3_job_id and child_m3_job_id != m3_job_id)
                or (
                    child_checkpoint
                    and str(child_checkpoint.get("m3_job_id") or "") != m3_job_id
                )
            ):
                return {
                    "ok": False,
                    "reason_code": "routine_publication_binding_conflict",
                    "child_job_id": child_job_id,
                    "m3_job_id": m3_job_id,
                }
            child_operation_uuid = str(child_authority.get("publication_operation_uuid") or child_checkpoint.get("publication_operation_uuid") or "")
            if derived_operation_uuid and child_operation_uuid and child_operation_uuid != derived_operation_uuid:
                return {
                    "ok": False,
                    "reason_code": "routine_publication_binding_conflict",
                    "child_job_id": child_job_id,
                    "m3_job_id": m3_job_id,
                }
            if not invocation_uuid and child_operation_uuid:
                derived_operation_uuid = child_operation_uuid
            m3_job = await _r.durable_job_repository.get_job(m3_job_id)
            if m3_job is None:
                # ``adoption_pending`` is written before the M3 prepare
                # boundary.  A missing deterministic M3 row at this exact
                # checkpoint can therefore be a harmless pre-admission
                # crash, but only after the M4 child itself is fenced and
                # durably settled.  Re-read the deterministic row after that
                # CAS to compensate for a concurrent prepare that won the
                # admission race.
                pre_admission = (
                    child_checkpoint_id == "routine-child:adoption_pending"
                    and str(child_checkpoint.get("status") or "") == "prepare_pending"
                    and not list(child.get("effects") or [])
                )
                if not pre_admission:
                    return {
                        "ok": False,
                        "reason_code": "routine_publication_m3_missing",
                        "child_job_id": child_job_id,
                        "m3_job_id": m3_job_id,
                    }
                child_status = str(child.get("status") or "")
                child_lease = _as_mapping(child.get("lease"))
                if child_status in {"accepted", "queued", "running", "awaiting_approval", "blocked"}:
                    try:
                        await _r.durable_job_repository.cancel_job(
                            child_job_id,
                            owner=str(child_lease.get("owner") or "") if child_status == "running" else None,
                            fencing_token=int(child_lease.get("fencing_token") or 0) if child_status == "running" else None,
                            expected_revision=child.get("revision"),
                            reason="routine_publication_prepare_cancelled",
                        )
                    except Exception:
                        # Re-read below. A competing worker may have won the
                        # child CAS, which is safe only if the receipt proves
                        # the same settled state.
                        pass
                settled_child = await _r.durable_job_repository.get_job(child_job_id)
                raced_m3 = await _r.durable_job_repository.get_job(m3_job_id)
                if raced_m3 is None:
                    if (
                        isinstance(settled_child, Mapping)
                        and str(settled_child.get("status") or "") == "cancelled"
                        and not list(settled_child.get("effects") or [])
                    ):
                        return {
                            "ok": True,
                            "child_job_id": child_job_id,
                            "m3_job_id": None,
                            "pre_admission": True,
                        }
                    return {
                        "ok": False,
                        "reason_code": "routine_publication_child_cancel_unsettled",
                        "child_job_id": child_job_id,
                        "m3_job_id": m3_job_id,
                    }
                if not isinstance(settled_child, Mapping) or str(settled_child.get("status") or "") != "cancelled":
                    return {
                        "ok": False,
                        "reason_code": "routine_publication_child_cancel_unsettled",
                        "child_job_id": child_job_id,
                        "m3_job_id": m3_job_id,
                    }
                child = settled_child
                child_authority = _as_mapping(child.get("declared_authority"))
                child_checkpoint = _publication_binding_checkpoint(child) or child_checkpoint
                m3_job = raced_m3

        m3_authority = _as_mapping(m3_job.get("declared_authority")) if isinstance(m3_job, Mapping) else {}
        m3_binding = m3_authority.get("routine_binding")
        if (
            not isinstance(m3_job, Mapping)
            or str(m3_job.get("job_id") or "") != m3_job_id
            or str(m3_job.get("job_kind") or "") != GITHUB_FOLLOWTHROUGH_JOB_KIND
            or not isinstance(m3_binding, Mapping)
            or set(m3_binding) != set(ROUTINE_BINDING_KEYS)
        ):
            return {
                "ok": False,
                "reason_code": "routine_publication_binding_invalid",
                "child_job_id": child_job_id,
                "m3_job_id": m3_job_id,
            }

        m3_owner = _as_mapping(m3_job.get("owner"))
        m3_session = str(
            m3_authority.get("session_id")
            or m3_job.get("operator_session_id")
            or m3_job.get("session_id")
            or ""
        )
        if (
            str(m3_owner.get("principal_id") or "") != owner_principal_id
            or m3_session != owner_session_id
        ):
            return {
                "ok": False,
                "reason_code": "routine_invocation_owner_mismatch",
                "child_job_id": child_job_id,
                "m3_job_id": m3_job_id,
            }

        expected_binding: dict[str, Any] = {
            "routine_id": routine_id,
            "parent_invocation_job_id": invocation_job_id,
            "publication_child_job_id": child_job_id,
            "owner_principal_id": owner_principal_id,
            "owner_session_id": owner_session_id,
        }
        if invocation_uuid:
            expected_binding["invocation_uuid"] = invocation_uuid
        if derived_operation_uuid:
            expected_binding["operation_uuid"] = derived_operation_uuid
        for key in (
            "routine_revision",
            "routine_version",
            "package_digest",
            "goal_id",
            "goal_revision",
            "source_watch_id",
            "connection_id",
            "connection_revision",
            "repository",
            "action",
        ):
            value = authority.get(key)
            if value not in (None, ""):
                expected_binding[key] = value
        for key in (
            "routine_revision",
            "routine_version",
            "package_digest",
            "source_watch_id",
            "connection_id",
            "connection_revision",
            "repository",
            "action",
        ):
            value = child_authority.get(key)
            if value not in (None, "") and key not in expected_binding:
                expected_binding[key] = value
        if "goal_id" not in expected_binding and parent.get("goal_id") not in (None, ""):
            expected_binding["goal_id"] = parent.get("goal_id")
        if "goal_revision" not in expected_binding and parent.get("goal_revision") not in (None, ""):
            expected_binding["goal_revision"] = parent.get("goal_revision")

        def _binding_equal(key: str, actual: Any, expected: Any) -> bool:
            if key in {"routine_revision", "routine_version", "goal_revision", "connection_revision"}:
                try:
                    return int(actual) == int(expected)
                except (TypeError, ValueError, OverflowError):
                    return False
            return str(actual or "") == str(expected or "")

        if any(
            not _binding_equal(key, m3_binding.get(key), expected)
            for key, expected in expected_binding.items()
        ):
            return {
                "ok": False,
                "reason_code": "routine_publication_binding_conflict",
                "child_job_id": child_job_id,
                "m3_job_id": m3_job_id,
            }
        return {
            "ok": True,
            "child_job_id": child_job_id,
            "m3_job_id": m3_job_id,
            "m3_job": dict(m3_job),
        }

    async def _block_invocation_cancellation(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        *,
        child_job_id: str | None,
        m3_job_id: str | None,
        reason_code: str,
    ) -> dict[str, Any]:
        """Keep an invocation recoverable when its separate M3 cannot settle."""
        from src.workflows import routines as _r

        parent_id = str(parent.get("job_id") or "")
        current = await _r.durable_job_repository.get_job(parent_id) or dict(parent)
        status = str(current.get("status") or "blocked")
        if status in {"accepted", "queued", "running", "awaiting_approval"}:
            lease = _as_mapping(current.get("lease"))
            kwargs: dict[str, Any] = {
                "expected_revision": current.get("revision"),
                "reason": reason_code,
                "result": {
                    "child_job_id": child_job_id,
                    "m3_job_id": m3_job_id,
                    "recovery": "reconcile_or_cancel",
                    "operator_action": "reconcile_or_cancel",
                    "learning": "no_learning",
                },
                "result_summary": "publication cancellation requires external reconciliation",
            }
            if status == "running":
                kwargs.update(
                    owner=str(lease.get("owner") or "") or None,
                    fencing_token=int(lease.get("fencing_token") or 0) or None,
                )
            try:
                await _r.durable_job_repository.transition_job(parent_id, "blocked", **kwargs)
            except Exception:
                # A competing recovery may have won the same CAS.  The
                # authoritative projection is read below and returned.
                pass
            current = await _r.durable_job_repository.get_job(parent_id) or current
            status = str(current.get("status") or status)
        return {
            "job_id": parent_id,
            "step_id": "github_followthrough",
            "child_job_id": child_job_id,
            "m3_job_id": m3_job_id,
            "status": status,
            "reason_code": reason_code,
            "recovery": "reconcile_or_cancel",
            "operator_action": "reconcile_or_cancel",
            "operator_visible": True,
            "learning": "no_learning",
        }

    async def cancel_invocation_job_tree(
        self: _RoutineSelf,
        invocation_job_id: str,
        *,
        routine_id: str,
        owner_principal_id: str,
        owner_session_id: str,
        reason: str,
    ) -> list[dict[str, Any]]:
        """Cancel only one board-selected invocation and its descendants.

        The routine-wide pause/revoke helper intentionally remains separate;
        a board task may cancel one invocation without changing the routine's
        future activation state.
        """
        from src.workflows import routines as _r

        job = await _r.durable_job_repository.get_job(invocation_job_id)
        if not isinstance(job, Mapping):
            raise RoutineError("routine_invocation_not_found")
        if str(job.get("job_kind") or "") != "routine_invocation":
            raise RoutineError("routine_invocation_binding_mismatch")
        owner = _as_mapping(job.get("owner"))
        authority = _as_mapping(job.get("declared_authority"))
        persisted_session = str(authority.get("session_id") or job.get("operator_session_id") or job.get("session_id") or "")
        if str(owner.get("principal_id") or "") != str(owner_principal_id) or persisted_session != str(owner_session_id):
            raise RoutineError("routine_invocation_owner_mismatch")
        if str(authority.get("routine_id") or "") != str(routine_id):
            raise RoutineError("routine_invocation_binding_mismatch")

        publication = await self._invocation_publication_cancel_binding(
            job,
            invocation_job_id=invocation_job_id,
            routine_id=routine_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        if publication and not publication.get("ok"):
            return [
                await self._block_invocation_cancellation(
                    job,
                    child_job_id=publication.get("child_job_id"),
                    m3_job_id=publication.get("m3_job_id"),
                    reason_code=str(publication.get("reason_code") or "routine_publication_binding_invalid"),
                )
            ]
        if publication and publication.get("m3_job_id"):
            m3_cancellation = await self._cancel_m3_job_safely(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                m3_job_id=str(publication["m3_job_id"]),
            )
            # Only a canonical ``cancelled`` M3 receipt proves that no
            # external effect remains.  ``succeeded`` is intentionally not a
            # safe cancellation outcome: it records an external effect that
            # the operator must reconcile before the invocation can settle.
            if not m3_cancellation.get("ok") or str(m3_cancellation.get("status") or "") != "cancelled":
                reason_code = str(
                    m3_cancellation.get("reason_code")
                    or "m3_external_effect_unresolved"
                )
                return [
                    await self._block_invocation_cancellation(
                        job,
                        child_job_id=str(publication["child_job_id"]),
                        m3_job_id=str(publication["m3_job_id"]),
                        reason_code=reason_code,
                    )
                ]
        return await _r.durable_job_repository.cancel_job_tree(
            invocation_job_id,
            reason=str(reason)[:128],
        )

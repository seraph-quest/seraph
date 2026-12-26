"""Routine creation, versioning, staging, reconciliation, and install mixin."""

from __future__ import annotations

import shutil
import uuid

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, TYPE_CHECKING, cast

from sqlalchemy import text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select

from config.settings import settings
from src.db import engine as db_engine
from src.db.models import GuardianRoutine, GuardianRoutineVersion, WorkflowRunState
from src.workflows.job_runtime import UNRESOLVED_EFFECT_STATUSES
from src.workflows.routine_contracts import (
    RoutineActivateRequest,
    RoutineError,
    RoutineFromRunRequest,
    RoutineInstallRequest,
    RoutineVersionRequest,
)
from src.workflows.routine_templates import render_runbook, render_workflow
from src.workflows.routines_helpers import (
    _as_mapping,
    _as_list,
    ROUTINE_CAPABILITY_VERSION,
    ROUTINE_DEADLINE_SECONDS,
    ROUTINE_INSTALL_TOOL,
    ROUTINE_PACK_RUNBOOK_REFERENCE,
    _cleanup_install_staging_root,
    _dump,
    _load,
    _now,
    _restore_install_files,
    _routine_pack_token,
    _safe_routine_provenance,
    _sha,
    _snapshot_install_files,
    _staged_install_entries,
)

if TYPE_CHECKING:
    from src.workflows.routines_helpers import _RoutineServiceHost as _RoutineSelf


class RoutineInstallMixin:
    """RoutineInstallMixin methods for RoutineService."""

    async def _persist_or_verify_board_preparation(
        self: _RoutineSelf,
        routine: GuardianRoutine,
        version: GuardianRoutineVersion,
    ) -> tuple[GuardianRoutine, GuardianRoutineVersion]:
        """Complete an exact interrupted board preparation without duplicating it."""

        for _attempt in range(2):
            try:
                async with db_engine.get_session() as db:
                    stored_routine = (
                        await db.execute(select(GuardianRoutine).where(GuardianRoutine.id == routine.id))
                    ).scalars().first()
                    stored_version = (
                        await db.execute(
                            select(GuardianRoutineVersion).where(
                                GuardianRoutineVersion.routine_id == routine.id,
                                GuardianRoutineVersion.version == version.version,
                            )
                        )
                    ).scalars().first()
                    if stored_routine is None and stored_version is None:
                        db.add(routine)
                        db.add(version)
                        await db.flush()
                        stored_routine = routine
                        stored_version = version
                    elif stored_routine is None:
                        raise RoutineError("routine_creation_binding_conflict")
                    elif (
                        str(stored_routine.owner_principal_id or "") != str(routine.owner_principal_id)
                        or str(stored_routine.owner_session_id or "") != str(routine.owner_session_id)
                        or str(stored_routine.name or "") != str(routine.name)
                        or str(stored_routine.state or "") != "prepared"
                        or int(stored_routine.revision or 0) != 1
                        or stored_routine.current_version is not None
                    ):
                        raise RoutineError("routine_creation_binding_conflict")
                    elif stored_version is None:
                        db.add(version)
                        await db.flush()
                        stored_version = version
                    elif (
                        stored_version.source_provenance_json != version.source_provenance_json
                        or stored_version.workflow_sha256 != version.workflow_sha256
                        or stored_version.workflow_bytes != version.workflow_bytes
                        or stored_version.runbook_sha256 != version.runbook_sha256
                        or stored_version.runbook_bytes != version.runbook_bytes
                        or stored_version.source_repository != version.source_repository
                        or stored_version.source_action != version.source_action
                        or stored_version.source_issue_number != version.source_issue_number
                    ):
                        raise RoutineError("routine_creation_binding_conflict")
                    db.expunge(stored_routine)
                    db.expunge(stored_version)
                    return stored_routine, stored_version
            except IntegrityError:
                # Another retry may have committed the exact deterministic
                # rows between our read and insert. Re-read once and verify
                # every field before reusing them.
                continue
        raise RoutineError("routine_creation_binding_conflict")

    async def from_run(
        self: _RoutineSelf,
        req: RoutineFromRunRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        routine_id: str | None = None,
        provenance_extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        provenance, packet = await self._source_proof(
            source_watch_job_id=req.source_watch_job_id,
            source_packet_id=req.source_packet_id,
            source_m3_job_id=req.source_m3_job_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        # Generate the definitive routine id once; the template must carry it.
        # Board-derived procedures supply a server-generated deterministic ID;
        # the legacy /from-run route retains its historical random ID.
        routine_id = str(routine_id or uuid.uuid4().hex).strip()
        try:
            if len(routine_id) != 32:
                raise ValueError
            uuid.UUID(hex=routine_id)
        except (ValueError, AttributeError, TypeError) as exc:
            raise RoutineError("routine_id_invalid", status_code=422) from exc
        if provenance_extra:
            safe_extra = _safe_routine_provenance(dict(provenance_extra))
            provenance = {**provenance, **safe_extra}
            provenance = _safe_routine_provenance(provenance)
        workflow = render_workflow(routine_id=routine_id, version=1, name=req.name)
        runbook = render_runbook(routine_id=routine_id, version=1, name=req.name)
        check = _r.validate_generated_files(workflow=workflow, runbook=runbook, routine_id=routine_id, version=1)
        if not check["valid"]:
            raise RoutineError("routine_template_invalid", status_code=500)
        version = GuardianRoutineVersion(
            routine_id=routine_id,
            version=1,
            source_provenance_json=_dump(provenance),
            workflow_bytes=workflow,
            workflow_sha256=_sha(workflow),
            runbook_bytes=runbook,
            runbook_sha256=_sha(runbook),
            source_repository=str(provenance.get("source_repository") or "") or None,
            source_action=str(provenance.get("source_action") or "") or None,
            source_issue_number=(
                int(provenance["source_target"])
                if str(provenance.get("source_action") or "") == "create_comment"
                and str(provenance.get("source_target") or "").isdigit()
                else None
            ),
        )
        routine = GuardianRoutine(
            id=routine_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            name=req.name.strip(),
            state="prepared",
            revision=1,
            current_version=None,
        )
        routine, version = await self._persist_or_verify_board_preparation(routine, version)
        job_id = f"routine-install:{routine_id}:v1"
        authority = {
            "principal": owner_principal_id,
            "owner_kind": "user",
            "session_id": owner_session_id,
            "goal_owner_principal_id": owner_principal_id,
            "goal_owner_session_id": owner_session_id,
            "routine_id": routine_id,
            "routine_version": 1,
            "workflow_sha256": version.workflow_sha256,
            "runbook_sha256": version.runbook_sha256,
            "source_provenance_sha256": _sha(version.source_provenance_json),
            "source_repository": version.source_repository,
            "source_action": version.source_action,
            "source_target": provenance.get("source_target"),
            "source_packet_id": provenance.get("source_packet_id"),
            "source_dossier_sha256": provenance.get("dossier_sha256"),
            "source_m3_job_id": provenance.get("source_m3_job_id"),
            "capability_id": ROUTINE_CAPABILITY_VERSION,
            "budget_microusd": 0,
        }
        job = await self._admit_user_job(
            job_id=job_id,
            job_kind="routine_install",
            idempotency_key=f"{routine_id}:1",
            inputs={"routine_id": routine_id, "version": 1},
            authority=authority,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            goal_id=packet.goal_id,
            goal_revision=packet.goal_revision,
            plan_revision=packet.plan_revision,
            candidate_id=None,
        )
        if job.get("status") == "running":
            approval_id = await self._hold_approval(
                job,
                tool_name=ROUTINE_INSTALL_TOOL,
                summary=f"Install reviewed guardian routine {routine_id} version 1",
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        elif job.get("status") == "awaiting_approval":
            install_authority = _as_mapping(job.get("declared_authority"))
            approval_id = str(install_authority.get("approval_id") or "")
            if not approval_id:
                raise RoutineError("routine_install_approval_missing")
        else:
            raise RoutineError("routine_install_job_not_recoverable")
        return {
            "status": "prepared",
            "routine": {"id": routine_id, "revision": 1, "state": "prepared", "current_version": None, "name": req.name.strip()},
            "version": self._version_json(version),
            "preview": {"workflow": workflow, "runbook": runbook, "workflow_sha256": version.workflow_sha256, "runbook_sha256": version.runbook_sha256},
            "approval_id": approval_id,
            "install_job_id": job_id,
        }

    async def add_version(self: _RoutineSelf, routine_id: str, req: RoutineVersionRequest, *, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if routine.revision != req.expected_routine_revision:
            raise RoutineError("routine_revision_stale")
        provenance, packet = await self._source_proof(
            source_watch_job_id=req.source_watch_job_id,
            source_packet_id=req.source_packet_id,
            source_m3_job_id=req.source_m3_job_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        async with db_engine.get_session() as db:
            current = (
                await db.execute(select(GuardianRoutineVersion).where(GuardianRoutineVersion.routine_id == routine_id).order_by(col(GuardianRoutineVersion.version).desc()))
            ).scalars().first()
            next_version = int(current.version if current else 0) + 1
            workflow = render_workflow(routine_id=routine_id, version=next_version, name=req.name)
            runbook = render_runbook(routine_id=routine_id, version=next_version, name=req.name)
            row = GuardianRoutineVersion(
                routine_id=routine_id,
                version=next_version,
                source_provenance_json=_dump(provenance),
                workflow_bytes=workflow,
                workflow_sha256=_sha(workflow),
                runbook_bytes=runbook,
                runbook_sha256=_sha(runbook),
                source_repository=str(provenance.get("source_repository") or "") or None,
                source_action=str(provenance.get("source_action") or "") or None,
                source_issue_number=(
                    int(provenance["source_target"])
                    if str(provenance.get("source_action") or "") == "create_comment"
                    and str(provenance.get("source_target") or "").isdigit()
                    else None
                ),
            )
            result = await db.execute(
                update(GuardianRoutine)
                .where(
                    col(GuardianRoutine.id) == routine_id,
                    col(GuardianRoutine.owner_principal_id) == owner_principal_id,
                    col(GuardianRoutine.owner_session_id) == owner_session_id,
                    col(GuardianRoutine.revision) == routine.revision,
                    col(GuardianRoutine.state) != "revoked",
                )
                .values(revision=GuardianRoutine.revision + 1, name=req.name.strip(), updated_at=_now())
            )
            if cast(CursorResult[Any], result).rowcount != 1:
                raise RoutineError("routine_revision_stale")
            db.add(row)
            await db.flush()
            db.expunge(row)
        job_id = f"routine-install:{routine_id}:v{next_version}"
        authority = {
            "principal": owner_principal_id,
            "owner_kind": "user",
            "session_id": owner_session_id,
            "goal_owner_principal_id": owner_principal_id,
            "goal_owner_session_id": owner_session_id,
            "routine_id": routine_id,
            "routine_version": next_version,
            "workflow_sha256": row.workflow_sha256,
            "runbook_sha256": row.runbook_sha256,
            "source_provenance_sha256": _sha(row.source_provenance_json),
            "source_repository": row.source_repository,
            "source_action": row.source_action,
            "source_target": provenance.get("source_target"),
            "source_packet_id": provenance.get("source_packet_id"),
            "source_dossier_sha256": provenance.get("dossier_sha256"),
            "source_m3_job_id": provenance.get("source_m3_job_id"),
            "capability_id": ROUTINE_CAPABILITY_VERSION,
            "budget_microusd": 0,
        }
        job = await self._admit_user_job(
            job_id=job_id,
            job_kind="routine_install",
            idempotency_key=f"{routine_id}:{next_version}",
            inputs={"routine_id": routine_id, "version": next_version},
            authority=authority,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            goal_id=packet.goal_id,
            goal_revision=packet.goal_revision,
            plan_revision=packet.plan_revision,
            candidate_id=None,
        )
        approval_id = await self._hold_approval(
            job,
            tool_name=ROUTINE_INSTALL_TOOL,
            summary=f"Install reviewed guardian routine {routine_id} version {next_version}",
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        return {"status": "prepared", "routine_id": routine_id, "version": self._version_json(row), "preview": {"workflow": workflow, "runbook": runbook}, "approval_id": approval_id, "install_job_id": job_id}

    async def _revalidate_install_selection(
        self: _RoutineSelf,
        job: Mapping[str, Any],
        *,
        routine_id: str,
        version_number: int,
        expected_routine_revision: int,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> tuple[GuardianRoutine, GuardianRoutineVersion]:
        """Re-read the canonical routine/package binding at an install fence."""

        current_routine = await self._routine(routine_id, owner_principal_id)
        current_version = await self._version(routine_id, int(version_number))
        self._assert_install_selection(
            job,
            current_routine,
            current_version,
            routine_id=routine_id,
            version_number=version_number,
            expected_routine_revision=expected_routine_revision,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        return current_routine, current_version

    def _assert_install_selection(
        self: _RoutineSelf,
        job: Mapping[str, Any],
        current_routine: GuardianRoutine,
        current_version: GuardianRoutineVersion,
        *,
        routine_id: str,
        version_number: int,
        expected_routine_revision: int,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> None:
        """Validate one already-loaded install selection.

        The same predicate is used by the normal approval reread and by the
        immediate DB transaction that serializes package writes with
        pause/revoke. Keeping it in one helper prevents the locked path from
        silently accepting a weaker binding.
        """

        self._require_routine_owner_session(current_routine, owner_session_id)
        if str(current_routine.owner_principal_id or "") != str(owner_principal_id or ""):
            raise RoutineError("routine_owner_mismatch", status_code=403)
        if str(current_routine.state or "") == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if str(current_routine.state or "") not in {
            "prepared",
            "installed",
            "active",
            "paused",
        }:
            raise RoutineError("routine_install_state_stale")
        if int(current_routine.revision or 0) != int(expected_routine_revision):
            raise RoutineError("routine_revision_stale")
        if int(current_version.version) != int(version_number):
            raise RoutineError("routine_install_binding_stale")
        if str(current_version.routine_id or "") != str(routine_id):
            raise RoutineError("routine_install_binding_stale")
        authority = job.get("declared_authority")
        authority = authority if isinstance(authority, Mapping) else {}
        try:
            authority_version = int(authority.get("routine_version") or 0)
        except (TypeError, ValueError, OverflowError):
            authority_version = 0
        if (
            str(authority.get("routine_id") or "") != str(routine_id)
            or authority_version != int(version_number)
            or str(authority.get("workflow_sha256") or "")
            != str(current_version.workflow_sha256 or "")
            or str(authority.get("runbook_sha256") or "")
            != str(current_version.runbook_sha256 or "")
            or str(authority.get("source_provenance_sha256") or "")
            != _sha(current_version.source_provenance_json)
        ):
            raise RoutineError("routine_install_binding_stale")
        if current_version.installed_package_digest:
            raise RoutineError("routine_install_package_already_bound")

    @staticmethod
    def _assert_install_job_lease(
        durable_job: WorkflowRunState,
        claimed_job: Mapping[str, Any],
    ) -> None:
        """Require the durable install claim before changing the selector.

        The approval/claim response is a projection that can become stale
        while the installer is preparing local bytes.  The canonical job row
        is therefore re-read inside the same writer transaction as the
        routine selector update.  A reclaimed or expired fence cannot commit
        an installed package even when its caller retained an old claim.
        """

        if str(getattr(durable_job, "status", "") or "") != "running":
            raise RoutineError("routine_install_job_fence_stale")
        claimed_lease = claimed_job.get("lease")
        claimed_lease = claimed_lease if isinstance(claimed_lease, Mapping) else {}
        claimed_owner = str(claimed_lease.get("owner") or "")
        try:
            claimed_fence = int(claimed_lease.get("fencing_token") or 0)
            durable_fence = int(getattr(durable_job, "fencing_token", 0) or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RoutineError("routine_install_job_fence_stale") from exc
        if (
            not claimed_owner
            or claimed_fence <= 0
            or str(getattr(durable_job, "lease_owner", "") or "") != claimed_owner
            or durable_fence != claimed_fence
        ):
            raise RoutineError("routine_install_job_fence_stale")
        expires_at = getattr(durable_job, "lease_expires_at", None)
        if isinstance(expires_at, str) and expires_at.strip():
            try:
                expires_at = datetime.fromisoformat(expires_at.strip().replace("Z", "+00:00"))
            except ValueError as exc:
                raise RoutineError("routine_install_job_fence_stale") from exc
        if not isinstance(expires_at, datetime):
            raise RoutineError("routine_install_job_fence_stale")
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= _now():
            raise RoutineError("routine_install_job_fence_stale")

    async def _resume_approval(
        self: _RoutineSelf,
        job: Mapping[str, Any],
        approval_id: str,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        routine_id: str | None = None,
        version_number: int | None = None,
        expected_routine_revision: int | None = None,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        approval = await _r.approval_repository.get(approval_id)
        if approval is None or approval.status != "approved":
            raise RoutineError("approval_not_current")
        if (
            str(getattr(approval, "owner_principal_id", None) or "") != str(owner_principal_id or "")
            or str(getattr(approval, "operator_session_id", None) or "") != str(owner_session_id or "")
        ):
            raise RoutineError("approval_owner_session_mismatch", status_code=403)
        details = _load(approval.details_json, {})
        if not isinstance(details, Mapping) or str(details.get("durable_job_id") or "") != str(job.get("job_id")):
            raise RoutineError("approval_job_binding_mismatch")
        expires_at = float(details.get("approval_expires_at") or details.get("expires_at") or 0)
        if expires_at <= _now().timestamp():
            raise RoutineError("approval_expired")
        if (
            routine_id is not None
            and version_number is not None
            and expected_routine_revision is not None
        ):
            # This is the final canonical read before consuming approval. A
            # revoke or package selection change therefore cannot authorize
            # the install or enter its file-write phase.
            await self._revalidate_install_selection(
                job,
                routine_id=routine_id,
                version_number=version_number,
                expected_routine_revision=expected_routine_revision,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        receipt = {
            "status": "approved",
            "authenticated": True,
            "approval_id": approval_id,
            "operator_principal_id": owner_principal_id,
            "operator_session_id": owner_session_id,
            "owner_kind": "user",
            "owner_principal_id": owner_principal_id,
            "service_id": None,
            "authority_digest": job.get("authority_digest"),
            "goal_id": job.get("goal_id"),
            "goal_revision": job.get("goal_revision"),
            "plan_revision": job.get("plan_revision"),
            "capability_version": job.get("capability_version"),
            "budget_microusd": 0,
            "budget_digest": job.get("budget_digest"),
            "expires_at": expires_at,
        }
        return await _r.durable_job_repository.resume_approved_job(
            str(job["job_id"]),
            approval_receipt=receipt,
            approval_id=approval_id,
            authority_digest=str(job.get("authority_digest") or ""),
            goal_id=job.get("goal_id"),
            goal_revision=job.get("goal_revision"),
            plan_revision=job.get("plan_revision"),
            capability_version=str(job.get("capability_version") or ROUTINE_CAPABILITY_VERSION),
            owner_kind="user",
            owner_principal_id=owner_principal_id,
            service_id=None,
            budget_microusd=0,
            budget_digest=str(job.get("budget_digest") or ""),
            operator_principal_id=owner_principal_id,
            operator_session_id=owner_session_id,
            expires_at=expires_at,
            expected_revision=int(job.get("revision") or 0),
        )

    async def _record_install_receipts(
        self: _RoutineSelf,
        *,
        job_id: str,
        package_files: tuple[tuple[Path, str, str], ...],
        package_digest: str,
        owner: str,
        fencing_token: int,
        expected_revision: int,
    ) -> dict[str, Any]:
        """Fill missing local install receipts using stable identities."""
        from src.workflows import routines as _r

        current = await _r.durable_job_repository.get_job(job_id)
        if current is None:
            raise RoutineError("routine_install_job_missing")
        revision = int(current.get("revision") or expected_revision)
        artifacts = _as_list(current.get("artifacts"))
        effects = _as_list(current.get("effects"))
        for path, content, kind in package_files:
            target_path = str(path.relative_to(settings.workspace_dir))
            content_digest = _sha(content)
            matching_artifacts = [
                item
                for item in artifacts
                if isinstance(item, Mapping)
                and str(item.get("file_path") or "") == target_path
                and str(item.get("artifact_type") or "") == str(kind)
            ]
            if any(
                str(item.get("content_sha256") or "")
                and str(item.get("content_sha256")) != content_digest
                for item in matching_artifacts
            ):
                raise RoutineError("routine_install_artifact_conflict")
            if not any(
                str(item.get("content_sha256") or "") == content_digest
                for item in matching_artifacts
            ):
                current = await _r.durable_job_repository.record_artifact(
                    job_id,
                    file_path=target_path,
                    artifact_type=kind,
                    content=content,
                    owner=owner,
                    fencing_token=fencing_token,
                    expected_revision=revision,
                )
                revision = int(current.get("revision") or revision)
                artifacts = _as_list(current.get("artifacts"))

            expected_effect_id = (
                "routine-install:"
                + _sha(f"{job_id}|{target_path}|{kind}|{content_digest}")[:32]
            )
            matching_effects = [
                item
                for item in effects
                if isinstance(item, Mapping)
                and str(item.get("effect_type") or "") == "routine_install"
                and str(item.get("target_path") or "") == target_path
                and str(item.get("target_digest") or "") == content_digest
            ]
            unresolved = next(
                (
                    item
                    for item in matching_effects
                    if str(item.get("status") or "") in UNRESOLVED_EFFECT_STATUSES
                ),
                None,
            )
            if unresolved is not None:
                raise RoutineError("routine_install_effect_reconciliation_required")
            effect = next(
                (
                    item
                    for item in matching_effects
                    if str(item.get("status") or "") == "succeeded"
                ),
                None,
            )
            effect_id = str((effect or {}).get("effect_id") or expected_effect_id)
            if effect is None:
                current = await _r.durable_job_repository.record_effect(
                    job_id,
                    effect_type="routine_install",
                    effect_id=effect_id,
                    target_path=target_path,
                    target_digest=content_digest,
                    content_sha256=content_digest,
                    status="succeeded",
                    details={"verified": True, "package_digest": package_digest},
                    owner=owner,
                    fencing_token=fencing_token,
                    expected_revision=revision,
                )
                revision = int(current.get("revision") or revision)
                effects = _as_list(current.get("effects"))
                effect = next(
                    (
                        item
                        for item in effects
                        if isinstance(item, Mapping)
                        and str(item.get("effect_id") or "") == effect_id
                    ),
                    effect,
                )

            readback = next(
                (
                    item
                    for item in effects
                    if isinstance(item, Mapping)
                    and str(item.get("effect_id") or "") == effect_id
                    and str(item.get("receipt_kind") or "") == "readback"
                    and str(item.get("status") or "") == "succeeded"
                    and isinstance(item.get("details"), Mapping)
                    and item["details"].get("verified") is True
                ),
                None,
            )
            if readback is None:
                current = await _r.durable_job_repository.record_readback(
                    job_id,
                    target_path=target_path,
                    effect_id=effect_id,
                    effect_type="routine_install",
                    target_digest=content_digest,
                    content_sha256=content_digest,
                    status="succeeded",
                    details={"verified": True, "package_digest": package_digest},
                    owner=owner,
                    fencing_token=fencing_token,
                    expected_revision=revision,
                )
                revision = int(current.get("revision") or revision)
                effects = _as_list(current.get("effects"))
        return current

    async def _reconcile_committed_install(
        self: _RoutineSelf,
        routine: GuardianRoutine,
        version: GuardianRoutineVersion,
        *,
        job_id: str,
        job: Mapping[str, Any],
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any] | None:
        """Close the durable install receipt after the package commit.

        Package rows and the durable job live in separate stores.  A worker can
        die after the package transaction and before its terminal transition.
        Repeated install calls use the verified package readback as the proof
        for a narrow, idempotent local-finalization retry.
        """
        from src.workflows import routines as _r

        # The caller may still hold detached pre-commit ORM objects.  Reload
        # both records so a process failure immediately after the package
        # transaction can be reconciled in the same request as well as on a
        # later retry.
        try:
            latest_routine = await self._routine(str(routine.id), owner_principal_id)
            latest_version = await self._version(str(routine.id), int(version.version))
        except RoutineError:
            return None
        routine = latest_routine
        version = latest_version
        durable_authority = _as_mapping(job.get("declared_authority"))
        try:
            durable_version = int(durable_authority.get("routine_version") or 0)
        except (TypeError, ValueError):
            return None
        if (
            str(job.get("job_kind") or "") != "routine_install"
            or str(durable_authority.get("routine_id") or "") != str(routine.id)
            or durable_version != int(version.version)
        ):
            return None
        package_digest = str(version.installed_package_digest or "")
        if not package_digest or routine.state not in {"installed", "active", "paused"}:
            return None
        workflow_name = f"{_r.routine_slug(str(routine.id), int(version.version))}.md"
        runbook_name = f"{_r.routine_slug(str(routine.id), int(version.version))}.yaml"
        staging_root = _r._routine_install_staging_root(str(routine.id), int(version.version))
        result = {
            "package_digest": package_digest,
            "routine_id": str(routine.id),
            "version": int(version.version),
            "workflow_sha256": version.workflow_sha256,
            "runbook_sha256": version.runbook_sha256,
            "learning": "no_learning",
        }

        current = await _r.durable_job_repository.get_job(job_id) or dict(job)
        if current.get("status") == "succeeded":
            package = self._package_readback(
                owner_principal_id,
                owner_session_id,
                str(routine.id),
                int(version.version),
                package_digest,
            )
            if package.get("digest") != package_digest:
                return None
            _cleanup_install_staging_root(staging_root)
            return await self.read(
                str(routine.id),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        # Recover an expired worker fence before taking a new local-finalize
        # lease.  A live competing lease is deliberately left pending.
        if current.get("status") == "running":
            try:
                recovered = await _r.durable_job_repository.recover_stale_job(job_id)
            except Exception:
                # A targeted recovery failure is commonly the durable
                # repository reporting that another worker still owns a live
                # lease.  Re-reading the row is useful for a concurrent
                # terminal/block transition, but a still-running row must
                # never be treated as our lease for receipt writes.
                current = await _r.durable_job_repository.get_job(job_id) or current
                if current.get("status") == "running":
                    return None
            else:
                current = recovered
                # ``recover_stale_job`` must return a non-running row before
                # this reconciler can resume and claim a fresh fence.  A
                # running result is fail-closed even if a repository adapter
                # reports it as a no-op.
                if current.get("status") == "running":
                    return None
        if current.get("status") == "blocked":
            try:
                current = await _r.durable_job_repository.resume_job(
                    job_id,
                    expected_revision=current.get("revision"),
                    reason="routine_install_local_finalize_retry",
                )
            except Exception:
                current = await _r.durable_job_repository.get_job(job_id) or current
                if current.get("status") == "running":
                    return None
        if current.get("status") == "accepted":
            try:
                current = await _r.durable_job_repository.queue_job(
                    job_id,
                    expected_revision=current.get("revision"),
                    reason="routine_install_local_finalize_retry",
                )
            except Exception:
                current = await _r.durable_job_repository.get_job(job_id) or current
                if current.get("status") == "running":
                    return None
        claimed_reconciliation_lease = False
        if current.get("status") == "queued":
            try:
                current = await _r.durable_job_repository.claim_job(
                    job_id,
                    owner=f"routine:{job_id}:reconcile",
                    expected_revision=current.get("revision"),
                    expected_fencing_token=(current.get("lease") or {}).get("fencing_token"),
                    lease_seconds=ROUTINE_DEADLINE_SECONDS,
                )
                claimed_reconciliation_lease = current.get("status") == "running"
            except Exception:
                current = await _r.durable_job_repository.get_job(job_id) or current
                if current.get("status") == "running":
                    return None
        if current.get("status") == "succeeded":
            package = self._package_readback(
                owner_principal_id,
                owner_session_id,
                str(routine.id),
                int(version.version),
                package_digest,
            )
            if package.get("digest") != package_digest:
                return None
            _cleanup_install_staging_root(staging_root)
            return await self.read(
                str(routine.id),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        if current.get("status") != "running" or not claimed_reconciliation_lease:
            # Receipt writes require the fence returned by our own claim.  A
            # pre-existing running row belongs to a competing worker and is
            # deliberately left pending for that worker or later recovery.
            return None
        lease = _as_mapping(current.get("lease"))
        lease_owner = str(lease.get("owner") or "")
        fencing_token = int(lease.get("fencing_token") or 0)
        if not lease_owner or fencing_token <= 0:
            return None
        # Recovery must own the current durable install fence before it writes
        # any discoverable package files. The publisher rechecks this exact
        # claim under the same database lock as its filesystem writes.
        try:
            published = await self._publish_staged_install_under_routine_lock(
                job=current,
                routine_id=str(routine.id),
                version_number=int(version.version),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                staging_root=staging_root,
                package_digest=package_digest,
                workflow_name=workflow_name,
                runbook_name=runbook_name,
            )
        except Exception:
            return None
        package = self._package_readback(
            owner_principal_id,
            owner_session_id,
            str(routine.id),
            int(version.version),
            package_digest,
        )
        if package.get("digest") != package_digest:
            return None
        package_files = tuple(published.get("package_files") or ())
        if not package_files:
            return None
        try:
            current = await self._record_install_receipts(
                job_id=job_id,
                package_files=package_files,
                package_digest=package_digest,
                owner=lease_owner,
                fencing_token=fencing_token,
                expected_revision=int(current.get("revision") or 0),
            )
            raw_lease = current.get("lease")
            lease = raw_lease if isinstance(raw_lease, Mapping) else lease
            lease_owner = str(lease.get("owner") or lease_owner)
            fencing_token = int(lease.get("fencing_token") or fencing_token)
            settled = await _r.durable_job_repository.transition_job(
                job_id,
                "succeeded",
                owner=lease_owner,
                fencing_token=fencing_token,
                expected_revision=current.get("revision"),
                result=result,
                result_summary="routine package commit reconciled into its durable install receipt",
            )
        except Exception:
            # Keep the private staging tree and the canonical install selector
            # intact. A later retry can fill only the missing receipt(s).
            return None
        if settled.get("status") == "succeeded":
            _cleanup_install_staging_root(staging_root)
            return await self.read(
                str(routine.id),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        raise RoutineError(
            "routine_install_local_finalize_pending",
            "the package is committed, but its durable install receipt is still pending recovery",
        )

    async def recover_pending_installs(self: _RoutineSelf) -> list[dict[str, Any]]:
        """Recover or remove private install files left by a process crash.

        The installer writes only to ``ROUTINE_INSTALL_STAGING_ROOT`` while its
        canonical transaction is open.  A startup scan can therefore delete a
        staging tree when no installed digest was committed, or finish
        publication when the canonical version row proves that the commit won.
        Any database, path, or lifecycle ambiguity is retained and reported as
        blocked so recovery never guesses whether a procedure is executable.
        """
        from src.workflows import routines as _r

        entries = _staged_install_entries()
        if not entries:
            return []
        try:
            async with db_engine.get_session() as db:
                routine_rows = (await db.execute(select(GuardianRoutine))).scalars().all()
                version_rows = (await db.execute(select(GuardianRoutineVersion))).scalars().all()
                for row in (*routine_rows, *version_rows):
                    try:
                        db.expunge(row)
                    except Exception:
                        # The session uses expire_on_commit=False in the
                        # canonical engine. A test or alternate session may
                        # omit expunge; detached access is still safe below.
                        pass
        except Exception:
            # A failed canonical read is not evidence that the DB rows are
            # absent. Keep every staging tree for a later operator-visible
            # retry rather than deleting a possibly committed install.
            return [
                {
                    "status": "blocked",
                    "reason_code": "routine_install_recovery_db_unavailable",
                    "staging_count": len(entries),
                }
            ]

        routines_by_token: dict[str, GuardianRoutine] = {}
        for row in routine_rows:
            try:
                routines_by_token[_routine_pack_token(str(row.id))] = row
            except RoutineError:
                continue
        versions_by_key: dict[tuple[str, int], GuardianRoutineVersion] = {}
        for row in version_rows:
            try:
                versions_by_key[
                    (_routine_pack_token(str(row.routine_id)), int(row.version))
                ] = row
            except (RoutineError, TypeError, ValueError):
                continue

        receipts: list[dict[str, Any]] = []
        for token, version_number, staging_root in entries:
            routine = routines_by_token.get(token)
            version = versions_by_key.get((token, version_number))
            if routine is None or version is None:
                # No canonical selector/version exists. This can only be an
                # abandoned pre-admission tree after the successful DB read.
                _cleanup_install_staging_root(staging_root)
                receipts.append(
                    {
                        "status": "cleaned",
                        "reason_code": "routine_install_orphan_staging",
                        "routine_token": token,
                        "version": version_number,
                    }
                )
                continue

            installed_digest = str(version.installed_package_digest or "")
            if not installed_digest:
                # The DB transaction did not commit. Staged workflow/package
                # bytes are never in a discoverable extension root.
                _cleanup_install_staging_root(staging_root)
                receipts.append(
                    {
                        "status": "cleaned",
                        "reason_code": "routine_install_uncommitted_staging",
                        "routine_id": str(routine.id),
                        "version": version_number,
                    }
                )
                continue

            if (
                str(routine.state or "") not in {"installed", "active", "paused"}
                or int(routine.current_version or 0) != version_number
            ):
                receipts.append(
                    {
                        "status": "blocked",
                        "reason_code": "routine_install_lifecycle_mismatch",
                        "routine_id": str(routine.id),
                        "version": version_number,
                    }
                )
                continue

            job_id = f"routine-install:{routine.id}:v{version_number}"
            try:
                install_job = await _r.durable_job_repository.get_job(job_id)
            except Exception:
                install_job = None
            if install_job is None:
                receipts.append(
                    {
                        "status": "blocked",
                        "reason_code": "routine_install_job_missing",
                        "routine_id": str(routine.id),
                        "version": version_number,
                    }
                )
                continue
            reconciled = await self._reconcile_committed_install(
                routine,
                version,
                job_id=job_id,
                job=install_job,
                owner_principal_id=str(routine.owner_principal_id),
                owner_session_id=str(routine.owner_session_id),
            )
            if reconciled is not None:
                receipts.append(
                    {
                        "status": "recovered",
                        "reason_code": "routine_install_publication_reconciled",
                        "routine_id": str(routine.id),
                        "version": version_number,
                    }
                )
            else:
                receipts.append(
                    {
                        "status": "blocked",
                        "reason_code": "routine_install_publication_pending",
                        "routine_id": str(routine.id),
                        "version": version_number,
                    }
                )
        return receipts

    def _verified_public_install(
        self: _RoutineSelf,
        routine: GuardianRoutine,
        version: GuardianRoutineVersion,
        *,
        package_digest: str,
        workflow_name: str,
        runbook_name: str,
    ) -> dict[str, Any]:
        """Read back every discoverable install file without writing it."""
        from src.workflows import routines as _r

        workspace_root = _r.workspace_capability_package_root()
        workflow_path = workspace_root / "workflows" / workflow_name
        runbook_path = workspace_root / "runbooks" / runbook_name
        for path, content, expected_sha in (
            (workflow_path, version.workflow_bytes, version.workflow_sha256),
            (runbook_path, version.runbook_bytes, version.runbook_sha256),
        ):
            if path.is_symlink() or not path.is_file():
                raise RoutineError("routine_install_publication_missing")
            stored, truncated = _r._read_workspace_text_bounded(path, max_bytes=128 * 1024)
            if truncated or stored != content or _sha(stored) != expected_sha:
                raise RoutineError("routine_install_publication_mismatch")

        active = self._materialize_routine_package(
            str(routine.id),
            version,
            allow_create=False,
        )
        if str(active.get("digest") or "") != str(package_digest):
            raise RoutineError("routine_install_publication_mismatch")
        return {
            "package_digest": str(active["digest"]),
            "package_files": (
                (workflow_path, version.workflow_bytes, "routine_workflow"),
                (runbook_path, version.runbook_bytes, "routine_runbook"),
                (active["root"] / "manifest.yaml", str(active["manifest_content"]), "routine_pack_manifest"),
                (active["root"] / ROUTINE_PACK_RUNBOOK_REFERENCE, str(active["runbook_content"]), "routine_pack_runbook"),
            ),
        }

    async def _publish_staged_install_under_routine_lock(
        self: _RoutineSelf,
        *,
        job: Mapping[str, Any],
        routine_id: str,
        version_number: int,
        owner_principal_id: str,
        owner_session_id: str,
        staging_root: Path,
        package_digest: str,
        workflow_name: str,
        runbook_name: str,
    ) -> dict[str, Any]:
        """Publish under both the current install fence and routine writer lock."""
        from src.workflows import routines as _r

        async with db_engine.get_session() as db:
            bind = db.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            if dialect_name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            job_id = str(job.get("job_id") or "")
            if not job_id:
                raise RoutineError("routine_install_job_missing")
            job_statement = select(WorkflowRunState).where(
                WorkflowRunState.run_identity == job_id,
            )
            if dialect_name != "sqlite":
                job_statement = job_statement.with_for_update()
            durable_job = (await db.execute(job_statement)).scalars().first()
            if durable_job is None:
                raise RoutineError("routine_install_job_missing")
            self._assert_install_job_lease(durable_job, job)
            routine_statement = select(GuardianRoutine).where(
                GuardianRoutine.id == routine_id,
                GuardianRoutine.owner_principal_id == owner_principal_id,
                GuardianRoutine.owner_session_id == owner_session_id,
            )
            version_statement = select(GuardianRoutineVersion).where(
                GuardianRoutineVersion.routine_id == routine_id,
                GuardianRoutineVersion.version == int(version_number),
            )
            if dialect_name != "sqlite":
                routine_statement = routine_statement.with_for_update()
                version_statement = version_statement.with_for_update()
            routine = (await db.execute(routine_statement)).scalars().first()
            version = (await db.execute(version_statement)).scalars().first()
            if routine is None:
                raise RoutineError("routine_not_found", status_code=404)
            if version is None:
                raise RoutineError("routine_version_not_found", status_code=404)
            if str(routine.owner_principal_id or "") != str(owner_principal_id or ""):
                raise RoutineError("routine_owner_mismatch", status_code=403)
            self._require_routine_owner_session(routine, owner_session_id)
            if str(routine.state or "") not in {"installed", "active", "paused"}:
                raise RoutineError("routine_install_publication_stale")
            if int(routine.current_version or 0) != int(version_number):
                raise RoutineError("routine_install_publication_stale")
            if str(version.installed_package_digest or "") != str(package_digest):
                raise RoutineError("routine_install_publication_binding_stale")

            active_package = _r._routine_pack_root(routine_id, int(version_number))
            public_snapshot = _snapshot_install_files(
                [
                    _r.workspace_capability_package_root() / "manifest.yaml",
                    _r.workspace_capability_package_root() / "workflows" / workflow_name,
                    _r.workspace_capability_package_root() / "runbooks" / runbook_name,
                    active_package / "manifest.yaml",
                    active_package / ROUTINE_PACK_RUNBOOK_REFERENCE,
                ]
            )
            active_package_existed = active_package.exists()
            try:
                published = self._publish_staged_install(
                    routine,
                    version,
                    staging_root=staging_root,
                    package_digest=package_digest,
                    workflow_name=workflow_name,
                    runbook_name=runbook_name,
                )
            except Exception:
                preserve_active_package = False
                if (
                    not active_package_existed
                    and active_package.is_dir()
                    and not active_package.is_symlink()
                ):
                    try:
                        # ``replace`` below is atomic and intentionally moves
                        # the private package into the discoverable root. If
                        # verification fails after that move, put the exact
                        # package back under private staging so a retry can
                        # validate and publish it again. A process crash after
                        # the move is also safe: startup can verify the exact
                        # active package when staging is absent.
                        staged_package = staging_root / "package"
                        if not staged_package.exists():
                            staged_package.parent.mkdir(parents=True, exist_ok=True)
                            active_package.replace(staged_package)
                        else:
                            shutil.rmtree(active_package)
                    except OSError:
                        # Preserve the public package for startup readback if
                        # the filesystem cannot move it back. Deleting it
                        # would destroy the only durable copy and make a
                        # committed install unrecoverable.
                        preserve_active_package = not staged_package.exists()
                if preserve_active_package:
                    package_paths = {
                        active_package / "manifest.yaml",
                        active_package / ROUTINE_PACK_RUNBOOK_REFERENCE,
                    }
                    _restore_install_files(
                        {
                            path: original
                            for path, original in public_snapshot.items()
                            if path not in package_paths
                        }
                    )
                else:
                    # Move the package back into private staging before
                    # restoring the public snapshot. The snapshot records the
                    # active package files as absent; restoring it first would
                    # strip those files from the only intact package copy.
                    _restore_install_files(public_snapshot)
                raise
            # File publication can outlast a short lease. Recheck before the
            # transaction releases its lock so a stale installer cannot make
            # an unowned package discoverable.
            self._assert_install_job_lease(durable_job, job)
            return published

    def _publish_staged_install(
        self: _RoutineSelf,
        routine: GuardianRoutine,
        version: GuardianRoutineVersion,
        *,
        staging_root: Path,
        package_digest: str,
        workflow_name: str,
        runbook_name: str,
    ) -> dict[str, Any]:
        """Publish a committed private install into the discoverable roots."""
        from src.workflows import routines as _r

        if not staging_root.exists():
            # Older recovery records may have already removed the private
            # staging tree after publication. Reconcile only when every public
            # file still matches the canonical version and digest.
            return self._verified_public_install(
                routine,
                version,
                package_digest=package_digest,
                workflow_name=workflow_name,
                runbook_name=runbook_name,
            )
        if staging_root.is_symlink() or not staging_root.is_dir():
            raise RoutineError("routine_install_staging_missing")
        stage_workflow = staging_root / "workspace" / "workflows" / workflow_name
        stage_runbook = staging_root / "workspace" / "runbooks" / runbook_name
        for path, content, expected_sha in (
            (stage_workflow, version.workflow_bytes, version.workflow_sha256),
            (stage_runbook, version.runbook_bytes, version.runbook_sha256),
        ):
            if path.is_symlink() or not path.is_file():
                raise RoutineError("routine_install_staging_missing")
            stored, truncated = _r._read_workspace_text_bounded(path, max_bytes=128 * 1024)
            if truncated or stored != content or _sha(stored) != expected_sha:
                raise RoutineError("routine_install_staging_mismatch")
        stage_package = staging_root / "package"
        active_package = _r._routine_pack_root(str(routine.id), int(version.version))
        if stage_package.is_symlink():
            raise RoutineError("routine_install_staging_missing")
        if not stage_package.exists():
            # ``replace`` is atomic, so a process can die after moving the
            # private package into its discoverable root while leaving the
            # staging workspace and durable install job behind.  Validate
            # that exact active package against the canonical digest and
            # resume from its readback; never recreate or guess a package on
            # a missing-source path.
            if active_package.is_symlink() or not active_package.is_dir():
                raise RoutineError("routine_install_staging_missing")
            active = self._materialize_routine_package(
                str(routine.id),
                version,
                allow_create=False,
            )
            if str(active.get("digest") or "") != str(package_digest):
                raise RoutineError("routine_install_staging_mismatch")
            return self._verified_public_install(
                routine,
                version,
                package_digest=package_digest,
                workflow_name=workflow_name,
                runbook_name=runbook_name,
            )
        if not stage_package.is_dir():
            raise RoutineError("routine_install_staging_missing")
        staged = self._materialize_routine_package(
            str(routine.id),
            version,
            allow_create=False,
            root_override=stage_package,
        )
        if str(staged.get("digest") or "") != str(package_digest):
            raise RoutineError("routine_install_staging_mismatch")

        # Validate every private byte before publishing any discoverable
        # workflow or package entry. A crash before the canonical DB commit
        # therefore cannot leave a partial active procedure behind.
        workflow_path = _r.save_workspace_contribution(
            "workflows",
            file_name=workflow_name,
            content=version.workflow_bytes,
        )
        runbook_path = _r.save_workspace_contribution(
            "runbooks",
            file_name=runbook_name,
            content=version.runbook_bytes,
        )
        if active_package.exists():
            if active_package.is_symlink() or not active_package.is_dir():
                raise RoutineError("routine_package_mutation_detected", status_code=409)
            existing = self._materialize_routine_package(
                str(routine.id),
                version,
                allow_create=False,
            )
            if str(existing.get("digest") or "") != str(package_digest):
                raise RoutineError("routine_package_mutation_detected", status_code=409)
        else:
            active_package.parent.mkdir(parents=True, exist_ok=True)
            stage_package.replace(active_package)
        # Keep the staging tree until durable artifact/effect/readback receipts
        # and the terminal job transition succeed. A crash in that interval can
        # then verify or republish the exact public bytes without guessing.
        return self._verified_public_install(
            routine,
            version,
            package_digest=package_digest,
            workflow_name=workflow_name,
            runbook_name=runbook_name,
        )

    async def _install_package_under_routine_lock(
        self: _RoutineSelf,
        *,
        job: Mapping[str, Any],
        routine_id: str,
        version_number: int,
        expected_routine_revision: int,
        owner_principal_id: str,
        owner_session_id: str,
        workflow_name: str,
        runbook_name: str,
    ) -> dict[str, Any]:
        """Write and commit one package while fencing pause/revoke.

        SQLite's immediate writer transaction and a server database's row
        locks cover the canonical selector read, bounded local package writes,
        and installed-state CAS.  Pause/revoke therefore either wins before
        this section (and no file is written) or waits until the package
        commit is durable. Durable job receipts are intentionally recorded
        by the caller after this transaction releases its lock.
        """
        from src.workflows import routines as _r

        staging_root = _r._routine_install_staging_root(routine_id, int(version_number))
        package_root = staging_root / "package"
        workflow_target = staging_root / "workspace" / "workflows" / workflow_name
        runbook_target = staging_root / "workspace" / "runbooks" / runbook_name
        file_snapshot = _snapshot_install_files(
            [
                workflow_target,
                runbook_target,
                package_root / "manifest.yaml",
                package_root / ROUTINE_PACK_RUNBOOK_REFERENCE,
            ]
        )
        committed = False
        try:
            async with db_engine.get_session() as db:
                bind = db.get_bind()
                dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
                if dialect_name == "sqlite":
                    # A deferred transaction would allow pause/revoke to
                    # commit after our read but before the first local write.
                    await db.execute(text("BEGIN IMMEDIATE"))

                routine_statement = select(GuardianRoutine).where(
                    GuardianRoutine.id == routine_id,
                    GuardianRoutine.owner_principal_id == owner_principal_id,
                    GuardianRoutine.owner_session_id == owner_session_id,
                )
                version_statement = select(GuardianRoutineVersion).where(
                    GuardianRoutineVersion.routine_id == routine_id,
                    GuardianRoutineVersion.version == int(version_number),
                )
                if dialect_name != "sqlite":
                    routine_statement = routine_statement.with_for_update()
                    version_statement = version_statement.with_for_update()
                routine = (await db.execute(routine_statement)).scalars().first()
                version = (await db.execute(version_statement)).scalars().first()
                if routine is None:
                    raise RoutineError("routine_not_found", status_code=404)
                if version is None:
                    raise RoutineError("routine_version_not_found", status_code=404)
                job_id = str(job.get("job_id") or "")
                if not job_id:
                    raise RoutineError("routine_install_job_missing")
                job_statement = select(WorkflowRunState).where(
                    WorkflowRunState.run_identity == job_id,
                )
                if dialect_name != "sqlite":
                    job_statement = job_statement.with_for_update()
                durable_job = (await db.execute(job_statement)).scalars().first()
                if durable_job is None:
                    raise RoutineError("routine_install_job_missing")
                self._assert_install_job_lease(durable_job, job)
                self._assert_install_selection(
                    job,
                    routine,
                    version,
                    routine_id=routine_id,
                    version_number=int(version_number),
                    expected_routine_revision=expected_routine_revision,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )

                _r._create_once_workspace_text(workflow_target, version.workflow_bytes)
                _r._create_once_workspace_text(runbook_target, version.runbook_bytes)
                workflow_path = workflow_target
                runbook_path = runbook_target
                for path, content, expected_sha in (
                    (workflow_path, version.workflow_bytes, version.workflow_sha256),
                    (runbook_path, version.runbook_bytes, version.runbook_sha256),
                ):
                    stored, truncated = _r._read_workspace_text_bounded(
                        path,
                        max_bytes=128 * 1024,
                    )
                    if truncated or stored != content or _sha(stored) != expected_sha:
                        raise RoutineError("routine_install_readback_mismatch")
                # v2 versions carry a fixed template-specific package schema;
                # v1 keeps the legacy two-step guardian validation.  The
                # install fence already verified the immutable version, so
                # choose the validator from that persisted provenance rather
                # than silently applying the v1 parser to a v2 package.
                provenance = _load(version.source_provenance_json, {})
                template_id = (
                    str(provenance.get("template_id") or "")
                    if isinstance(provenance, Mapping)
                    and provenance.get("schema_version") == 2
                    else None
                )
                validation = _r.validate_generated_files(
                    workflow=version.workflow_bytes,
                    runbook=version.runbook_bytes,
                    routine_id=routine_id,
                    version=version.version,
                    template_id=template_id,
                )
                if not validation.get("valid"):
                    raise RoutineError("routine_install_parse_failed")

                materialized = self._materialize_routine_package(
                    routine_id,
                    version,
                    allow_create=True,
                    root_override=package_root,
                )
                package_digest = str(materialized["digest"])
                package_files = (
                    (
                        workflow_path,
                        version.workflow_bytes,
                        "routine_workflow",
                    ),
                    (
                        runbook_path,
                        version.runbook_bytes,
                        "routine_runbook",
                    ),
                    (
                        materialized["root"] / "manifest.yaml",
                        str(materialized["manifest_content"]),
                        "routine_pack_manifest",
                    ),
                    (
                        materialized["root"] / ROUTINE_PACK_RUNBOOK_REFERENCE,
                        str(materialized["runbook_content"]),
                        "routine_pack_runbook",
                    ),
                )
                # The local materialization above can take enough time for a
                # lease to expire.  Recheck the same locked row immediately
                # before the canonical selector update so an expired worker
                # cannot commit an install that it no longer owns.
                self._assert_install_job_lease(durable_job, job)
                version_update = await db.execute(
                    update(GuardianRoutineVersion)
                    .where(
                        col(GuardianRoutineVersion.id) == version.id,
                        col(GuardianRoutineVersion.installed_package_digest).is_(None),
                    )
                    .values(
                        installed_package_digest=package_digest,
                        installed_at=_now(),
                    )
                )
                routine_update = await db.execute(
                    update(GuardianRoutine)
                    .where(
                        col(GuardianRoutine.id) == routine_id,
                        col(GuardianRoutine.owner_principal_id) == owner_principal_id,
                        col(GuardianRoutine.owner_session_id) == owner_session_id,
                        col(GuardianRoutine.revision) == int(expected_routine_revision),
                        col(GuardianRoutine.state) != "revoked",
                    )
                    .values(
                        state="installed",
                        current_version=version.version,
                        revision=GuardianRoutine.revision + 1,
                        updated_at=_now(),
                    )
                )
                if cast(CursorResult[Any], version_update).rowcount != 1 or cast(CursorResult[Any], routine_update).rowcount != 1:
                    raise RoutineError("routine_install_revision_stale")
            committed = True
            return {
                "routine": routine,
                "version": version,
                "package_digest": package_digest,
                "package_files": package_files,
                "staging_root": staging_root,
            }
        except Exception:
            if not committed:
                _restore_install_files(file_snapshot)
            raise

    async def install(self: _RoutineSelf, routine_id: str, req: RoutineInstallRequest, *, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        from src.workflows import routines as _r
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        version = await self._version(routine_id, req.version)
        provenance = _load(version.source_provenance_json, {})
        job_id = f"routine-install:{routine_id}:v{version.version}"
        job = await _r.durable_job_repository.get_job(job_id)
        if job is None:
            raise RoutineError("routine_install_job_missing")
        if routine.revision != req.expected_routine_revision:
            # A crash after the package transaction committed increments the
            # routine revision before the durable install terminal transition.
            # Replaying the original request must still reach the proof-bound
            # reconciliation path; no approval-held or uncommitted job may
            # bypass the normal revision CAS.
            if job.get("status") != "awaiting_approval":
                reconciled = await self._reconcile_committed_install(
                    routine,
                    version,
                    job_id=job_id,
                    job=job,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
                if reconciled is not None:
                    return reconciled
            raise RoutineError("routine_revision_stale")
        if job.get("status") != "awaiting_approval":
            reconciled = await self._reconcile_committed_install(
                routine,
                version,
                job_id=job_id,
                job=job,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
            if reconciled is not None:
                return reconciled
            raise RoutineError("routine_install_not_awaiting_approval")
        queued = await self._resume_approval(
            job,
            req.approval_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            routine_id=routine_id,
            version_number=int(version.version),
            expected_routine_revision=req.expected_routine_revision,
        )
        claimed = await _r.durable_job_repository.claim_job(
            job_id,
            owner=f"routine:{job_id}",
            expected_revision=queued.get("revision"),
            expected_fencing_token=(queued.get("lease") or {}).get("fencing_token"),
            lease_seconds=ROUTINE_DEADLINE_SECONDS,
        )
        lease = claimed.get("lease") or {}
        owner = str(lease.get("owner") or "")
        fence = int(lease.get("fencing_token") or 0)
        revision = int(claimed.get("revision") or 0)
        workflow_name = f"{_r.routine_slug(routine_id, version.version)}.md"
        runbook_name = f"{_r.routine_slug(routine_id, version.version)}.yaml"
        committed = False
        try:
            # The approval resume and claim are separate durable operations.
            # This next section acquires the canonical routine writer lock
            # before any local package write.  It either observes a winning
            # pause/revoke and writes nothing, or commits the installed
            # selector before pause/revoke can change its revision.
            installation = await self._install_package_under_routine_lock(
                job=claimed,
                routine_id=routine_id,
                version_number=int(version.version),
                expected_routine_revision=req.expected_routine_revision,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                workflow_name=workflow_name,
                runbook_name=runbook_name,
            )
            routine = installation["routine"]
            version = installation["version"]
            package_digest = str(installation["package_digest"])
            committed = True
            published = await self._publish_staged_install_under_routine_lock(
                job=claimed,
                routine_id=routine_id,
                version_number=int(version.version),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                staging_root=installation["staging_root"],
                package_digest=package_digest,
                workflow_name=workflow_name,
                runbook_name=runbook_name,
            )
            package_digest = str(published["package_digest"])
            package_files = tuple(published["package_files"])
            # The canonical routine/version commit has completed and its DB
            # lock has been released.  Durable artifact/effect/readback
            # receipts are deliberately written afterward; committed-install
            # recovery closes a crash between these two durable boundaries.
            receipt_job = await self._record_install_receipts(
                job_id=job_id,
                package_files=package_files,
                package_digest=package_digest,
                owner=owner,
                fencing_token=fence,
                expected_revision=revision,
            )
            revision = int(receipt_job.get("revision") or revision)
            await _r.durable_job_repository.transition_job(
                job_id,
                "succeeded",
                owner=owner,
                fencing_token=fence,
                expected_revision=revision,
                result={"package_digest": package_digest, "routine_id": routine_id, "version": version.version, "workflow_sha256": version.workflow_sha256, "runbook_sha256": version.runbook_sha256, "learning": "no_learning"},
                result_summary="routine files installed, parsed, hashed, and read back",
            )
            _cleanup_install_staging_root(installation["staging_root"])
            return await self.read(routine_id, owner_principal_id=owner_principal_id, owner_session_id=owner_session_id)
        except Exception as exc:
            if committed:
                # The package transaction is authoritative. Retry the local
                # terminal receipt instead of projecting an installed routine
                # while its install job remains running.
                try:
                    reconciled = await self._reconcile_committed_install(
                        routine,
                        version,
                        job_id=job_id,
                        job=claimed,
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                    )
                except RoutineError:
                    raise
                if reconciled is not None:
                    return reconciled
            current = await _r.durable_job_repository.get_job(job_id)
            if current and current.get("status") == "running":
                # The canonical selector commit is authoritative once it has
                # returned.  A receipt failure therefore enters the explicit
                # local-finalization recovery state; marking this job failed
                # would make startup recovery skip the committed package and
                # strand its artifact/effect/readback receipts.
                current_lease = _as_mapping(current.get("lease"))
                try:
                    await _r.durable_job_repository.transition_job(
                        job_id,
                        "blocked",
                        owner=str(current_lease.get("owner") or "") or None,
                        fencing_token=int(current_lease.get("fencing_token") or 0) or None,
                        expected_revision=current.get("revision"),
                        reason="routine_install_local_finalize_pending",
                        result={"recovery": "reconcile_committed_install", "learning": "no_learning"},
                        result_summary="package commit succeeded; durable install receipts require local recovery",
                    )
                except Exception:
                    # A competing recovery owns the current fence.  Leave the
                    # canonical row untouched for that worker to reconcile.
                    pass
            raise RoutineError("routine_install_local_finalize_pending", str(exc)) from exc

    async def activate(self: _RoutineSelf, routine_id: str, req: RoutineActivateRequest, *, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if str(routine.owner_session_id or "") != str(owner_session_id or ""):
            raise RoutineError("routine_owner_session_mismatch", status_code=403)
        if routine.revision != req.expected_routine_revision:
            raise RoutineError("routine_revision_stale")
        version = await self._version(routine_id, req.version)
        if not version.installed_package_digest:
            raise RoutineError("routine_version_not_installed")
        package = self._package_readback(
            owner_principal_id,
            owner_session_id,
            routine_id,
            int(req.version),
            version.installed_package_digest,
        )
        if package.get("status") != "active" or package.get("digest") != version.installed_package_digest:
            raise RoutineError("package_review_required")
        async with db_engine.get_session() as db:
            result = await db.execute(update(GuardianRoutine).where(col(GuardianRoutine.id) == routine_id, col(GuardianRoutine.owner_principal_id) == owner_principal_id, col(GuardianRoutine.owner_session_id) == owner_session_id, col(GuardianRoutine.revision) == req.expected_routine_revision, col(GuardianRoutine.state) != "revoked").values(state="active", current_version=req.version, revision=GuardianRoutine.revision + 1, updated_at=_now()))
            if cast(CursorResult[Any], result).rowcount != 1:
                raise RoutineError("routine_revision_stale")
        return await self.read(routine_id, owner_principal_id=owner_principal_id, owner_session_id=owner_session_id)

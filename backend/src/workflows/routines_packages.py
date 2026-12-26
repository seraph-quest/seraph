"""Procedure v2 delegation, routine reads, and package governance mixin."""

from __future__ import annotations

import yaml  # type: ignore[import-untyped]

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, cast

from sqlmodel import col, select

from src.db import engine as db_engine
from src.db.models import (
    Goal,
    GuardianRoutine,
    GuardianRoutineVersion,
    ProcedureV2Binding,
    WorkBoardAttempt,
    WorkBoardStatus,
    WorkBoardTask,
)
from src.extensions.capability_pack import (
    CapabilityPackLifecycle,
    capability_pack_digest,
    parse_capability_pack_manifest,
    validate_capability_pack_path,
)
from src.workflows.procedure_contracts import (
    ROUTINE_V2_CAPABILITY_VERSION,
    get_procedure_template,
    plan_digest,
    validate_procedure_plan,
)
from src.workflows.procedure_service import (
    ProcedureV2CreateRequest,
    ProcedureV2InvokeRequest,
    ProcedureV2PreviewRequest,
    ProcedureV2ScheduleRequest,
    ProcedureV2Service,
    V2InvocationDescriptor,
    _plan_step_input_digests,
    _proof_digest,
    _validated_immutable_step_inputs,
)
from src.workflows.routine_contracts import (
    RoutineError,
    RoutinePackageActivationRequest,
    RoutinePackageDecisionRequest,
)
from src.workflows.routines_helpers import (
    ROUTINE_INSTALL_TOOL,
    ROUTINE_PACK_INPUTS,
    ROUTINE_PACK_RUNBOOK_REFERENCE,
    ROUTINE_PACK_STEP_CONTRACT,
    _dump,
    _load,
    _now,
    _routine_pack_id,
    _routine_pack_manifest_payload,
    _routine_pack_runbook_payload,
    _safe_routine_provenance,
    _utc,
    _validate_routine_pack_runbook,
)

if TYPE_CHECKING:
    from src.workflows.routines import RoutineService


class RoutinePackagesMixin:
    """RoutinePackagesMixin methods for RoutineService."""

    async def _v2_install_approval_projection(
        self,
        *,
        job_id: str,
        job: Mapping[str, Any] | None,
        owner_principal_id: str,
        owner_session_id: str,
        routine_id: str,
        version: int,
    ) -> dict[str, Any]:
        """Project one v2 install approval from its canonical bound row.

        The durable install job is the locator, but its embedded approval id
        is not sufficient proof for a public projection.  Require the job's
        immutable owner/session/routine binding and then re-read the canonical
        ApprovalRequest with the same owner/session and durable job id.  A
        missing or mismatched row is deliberately indistinguishable from a
        missing approval so an operator cannot use another session's receipt.
        Expiry is evaluated against current UTC time without mutating the
        approval row; the existing approval lifecycle remains the authority
        for decisions and consumption.
        """
        from src.workflows import routines as _r

        def text_value(value: Any) -> str:
            return str(value or "").strip()

        def missing(*, recovery_action: str = "create_fresh_preview") -> dict[str, Any]:
            return {
                "approval_id": None,
                "install_approval_status": "missing",
                "install_approval_expires_at": None,
                "install_recovery_action": recovery_action,
            }

        expected_job_id = str(job_id or "").strip()
        if not expected_job_id or not isinstance(job, Mapping):
            return missing()
        if str(job.get("job_id") or "").strip() != expected_job_id:
            return missing()
        authority = job.get("declared_authority")
        if not isinstance(authority, Mapping):
            return missing()
        if (
            str(authority.get("principal") or "").strip() != str(owner_principal_id).strip()
            or str(authority.get("owner_kind") or "").strip() != "user"
            or str(authority.get("session_id") or "").strip() != str(owner_session_id).strip()
            or str(authority.get("routine_id") or "").strip() != str(routine_id).strip()
        ):
            return missing()
        try:
            authority_version = int(authority.get("routine_version") or 0)
        except (TypeError, ValueError, OverflowError):
            return missing()
        if authority_version != int(version):
            return missing()
        approval_id = text_value(authority.get("approval_id"))
        if not approval_id:
            return missing()

        approval = await _r.approval_repository.get(approval_id)
        if approval is None:
            return missing()
        if (
            text_value(getattr(approval, "id", None)) != approval_id
            or text_value(getattr(approval, "session_id", None)) != str(owner_session_id).strip()
            or text_value(getattr(approval, "owner_principal_id", None)) != str(owner_principal_id).strip()
            or text_value(getattr(approval, "operator_session_id", None)) != str(owner_session_id).strip()
            or text_value(getattr(approval, "tool_name", None)) != ROUTINE_INSTALL_TOOL
        ):
            return missing()
        details = _load(getattr(approval, "details_json", None), {})
        if not isinstance(details, Mapping):
            return missing()
        if (
            text_value(details.get("approval_id")) != approval_id
            or text_value(details.get("durable_approval_id")) != approval_id
            or text_value(details.get("durable_job_id")) != expected_job_id
            or text_value(details.get("durable_owner_kind")) != "user"
            or text_value(details.get("durable_owner_principal_id")) != str(owner_principal_id).strip()
            or text_value(details.get("approval_owner_operator_session_id")) != str(owner_session_id).strip()
        ):
            return missing()

        status = text_value(getattr(approval, "status", None)).lower()
        if status not in {"pending", "approved", "denied", "expired", "consumed"}:
            return missing()
        expires_at_value = getattr(approval, "expires_at", None)
        expires_at = _utc(expires_at_value) if isinstance(expires_at_value, datetime) else None
        if status in {"pending", "approved"} and (expires_at is None or expires_at <= _now()):
            if expires_at is None:
                return missing()
            status = "expired"
        recovery_action: str | None = None
        if status in {"expired", "denied", "missing"}:
            recovery_action = "create_fresh_preview"
        elif status == "consumed":
            # A consumed approval may correspond to an install whose final
            # receipt has not reached this projection yet.  Keep that receipt
            # addressable so the existing lifecycle can reconcile it; never
            # mint a second approval here.
            recovery_action = "reconcile_install_receipt"
        return {
            "approval_id": approval_id,
            "install_approval_status": status,
            "install_approval_expires_at": expires_at.isoformat().replace("+00:00", "Z") if expires_at else None,
            "install_recovery_action": recovery_action,
        }

    def _procedure_v2(self) -> ProcedureV2Service:
        """Return the narrow schema-2 service behind the routines surface."""

        return ProcedureV2Service(cast("RoutineService", self))

    async def preview_from_tasks(
        self,
        req: ProcedureV2PreviewRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        return await self._procedure_v2().preview_from_tasks(
            req,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )

    async def create_from_tasks(
        self,
        req: ProcedureV2CreateRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> tuple[dict[str, Any], int]:
        return await self._procedure_v2().create_from_tasks(
            req,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )

    async def invoke_v2(
        self,
        routine_id: str,
        req: ProcedureV2InvokeRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> tuple[dict[str, Any], int]:
        return await self._procedure_v2().invoke_v2(
            routine_id,
            req,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )

    async def schedule_v2(
        self,
        routine_id: str,
        req: ProcedureV2ScheduleRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> tuple[dict[str, Any], int]:
        return await self._procedure_v2().schedule_v2(
            routine_id,
            req,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )

    async def resolve_v2_version(
        self,
        routine_id: str,
        version: int,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ):
        return await self._procedure_v2().resolve_v2_version(
            routine_id,
            version,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )

    async def validate_v2_invocation_authority(
        self,
        routine_id: str,
        version_number: int,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        goal_id: str,
        expected_goal_revision: int,
        parameters: Mapping[str, Any],
        invocation_uuid: str,
    ) -> V2InvocationDescriptor:
        return await self._procedure_v2().validate_v2_invocation_authority(
            routine_id,
            version_number,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            goal_id=goal_id,
            expected_goal_revision=expected_goal_revision,
            parameters=parameters,
            invocation_uuid=invocation_uuid,
        )

    async def _routine(self, routine_id: str, owner_principal_id: str) -> GuardianRoutine:
        async with db_engine.get_session() as db:
            row = (
                await db.execute(
                    select(GuardianRoutine).where(
                        GuardianRoutine.id == routine_id,
                        GuardianRoutine.owner_principal_id == owner_principal_id,
                    )
                )
            ).scalars().first()
            if row is None:
                raise RoutineError("routine_not_found", status_code=404)
            db.expunge(row)
            return row

    @staticmethod
    def _require_routine_owner_session(routine: GuardianRoutine, owner_session_id: str) -> None:
        if str(routine.owner_session_id or "") != str(owner_session_id or ""):
            raise RoutineError("routine_owner_session_mismatch", status_code=403)

    async def _require_active_routine(
        self,
        routine_id: str,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        expected_revision: int,
    ) -> GuardianRoutine:
        """Re-read the canonical routine before any child admission/recovery."""

        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal", status_code=409)
        if routine.state != "active" or int(routine.revision or 0) != int(expected_revision):
            raise RoutineError("routine_not_active_or_stale")
        return routine

    async def _require_active_package_binding(
        self,
        routine_id: str,
        *,
        version: Any,
        expected_digest: str,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Revalidate the exact selected package before a durable resume.

        Routine and package lifecycle state are separate records.  An approval
        can therefore outlive a package revoke, quarantine, or on-disk
        mutation.  Every approval/recovery boundary must re-read the selected
        version and its active lifecycle pointer before it can consume that
        approval or dispatch a child.
        """

        try:
            selected_version = int(version)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RoutineError("routine_version_binding_invalid") from exc
        digest = str(expected_digest or "")
        if selected_version <= 0 or not digest:
            raise RoutineError("routine_version_not_installed")
        selected = await self._version(routine_id, selected_version)
        installed_digest = str(selected.installed_package_digest or "")
        if not installed_digest:
            raise RoutineError("routine_version_not_installed")
        if installed_digest != digest:
            raise RoutineError("package_review_required")
        package = self._package_readback(
            owner_principal_id,
            owner_session_id,
            routine_id,
            selected_version,
            digest,
        )
        if package.get("status") != "active" or package.get("digest") != digest:
            raise RoutineError("package_review_required")
        return package

    async def _version(self, routine_id: str, version: int) -> GuardianRoutineVersion:
        async with db_engine.get_session() as db:
            row = (
                await db.execute(
                    select(GuardianRoutineVersion).where(
                        GuardianRoutineVersion.routine_id == routine_id,
                        GuardianRoutineVersion.version == version,
                    )
                )
            ).scalars().first()
            if row is None:
                raise RoutineError("routine_version_not_found", status_code=404)
            db.expunge(row)
            return row

    @staticmethod
    def _version_json(version: GuardianRoutineVersion) -> dict[str, Any]:
        return {
            "id": version.id,
            "routine_id": version.routine_id,
            "version": version.version,
            "workflow_sha256": version.workflow_sha256,
            "runbook_sha256": version.runbook_sha256,
            "installed_package_digest": version.installed_package_digest,
            "source_provenance": _safe_routine_provenance(_load(version.source_provenance_json, {})),
            "source_repository": version.source_repository,
            "source_action": version.source_action,
            "source_issue_number": version.source_issue_number,
            "created_at": version.created_at.isoformat(),
            "installed_at": version.installed_at.isoformat() if version.installed_at else None,
        }

    async def read(self, routine_id: str, *, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        from src.workflows import routines as _r
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        async with db_engine.get_session() as db:
            versions = (
                await db.execute(
                    select(GuardianRoutineVersion)
                    .where(GuardianRoutineVersion.routine_id == routine.id)
                    .order_by(col(GuardianRoutineVersion.version))
                )
            ).scalars().all()
            procedure_bindings = (
                await db.execute(
                    select(ProcedureV2Binding).where(
                        ProcedureV2Binding.owner_principal_id == owner_principal_id,
                        ProcedureV2Binding.owner_session_id == owner_session_id,
                        ProcedureV2Binding.deterministic_routine_id == routine.id,
                    )
                )
            ).scalars().all()
            for item in versions:
                db.expunge(item)
            for pb in procedure_bindings:
                db.expunge(pb)
        binding_by_version_id = {
            str(item.version_id): item for item in procedure_bindings if item.version_id
        }
        version_payloads: list[dict[str, Any]] = []
        package_by_version: dict[int, dict[str, Any]] = {}
        for item in versions:
            package = self._package_readback(
                owner_principal_id,
                owner_session_id,
                str(routine.id),
                int(item.version),
                item.installed_package_digest,
            )
            if (
                not item.installed_package_digest
                and package.get("status") == "blocked"
                and package.get("reason") == "routine_package_unavailable"
            ):
                package = {"status": "not_installed", "digest": None, "review_id": None}
            package_by_version[int(item.version)] = package
            payload = self._version_json(item)
            payload["package"] = package
            provenance = _load(item.source_provenance_json, {})
            if isinstance(provenance, Mapping) and provenance.get("schema_version") == 2:
                binding = binding_by_version_id.get(str(item.id))
                install_job_id = f"routine-install:{routine.id}:v{int(item.version)}"
                install_job = await _r.durable_job_repository.get_job(install_job_id)
                install_approval = await self._v2_install_approval_projection(
                    job_id=install_job_id,
                    job=install_job if isinstance(install_job, Mapping) else None,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    routine_id=str(routine.id),
                    version=int(item.version),
                )
                payload.update(
                    {
                        "schema_version": 2,
                        "template_id": str(provenance.get("template_id") or ""),
                        "plan_digest": str(provenance.get("plan_digest") or ""),
                        "source_proof_digest": str(provenance.get("source_proof_digest") or ""),
                        "source_refs": provenance.get("source_refs") if isinstance(provenance.get("source_refs"), list) else [],
                        "parameter_schema": provenance.get("parameter_schema") if isinstance(provenance.get("parameter_schema"), list) else [],
                        "procedure_binding": {
                            "binding_id": binding.binding_id if binding else None,
                            "state": binding.state if binding else "prepared",
                            "revision": int(binding.revision) if binding else None,
                            "preview_digest": binding.preview_digest if binding else provenance.get("preview_digest"),
                            "preview_expires_at": (
                                _utc(binding.preview_expires_at).isoformat().replace("+00:00", "Z")
                                if binding
                                else provenance.get("preview_expires_at")
                            ),
                            "install_job_id": install_job_id,
                            **install_approval,
                        },
                    }
                )
            version_payloads.append(payload)
        package = package_by_version.get(
            int(routine.current_version or 0),
            {"status": "not_installed", "digest": None, "review_id": None},
        )
        return {
            "id": routine.id,
            "owner_principal_id": routine.owner_principal_id,
            "state": routine.state,
            "revision": routine.revision,
            "current_version": routine.current_version,
            "name": routine.name,
            "versions": version_payloads,
            "package": package,
        }

    async def list(self, *, owner_principal_id: str, owner_session_id: str) -> list[dict[str, Any]]:
        async with db_engine.get_session() as db:
            rows = (
                await db.execute(
                    select(GuardianRoutine)
                    .where(GuardianRoutine.owner_principal_id == owner_principal_id)
                    .where(GuardianRoutine.owner_session_id == owner_session_id)
                    .order_by(col(GuardianRoutine.updated_at).desc())
                )
            ).scalars().all()
            ids = [row.id for row in rows]
            for row in rows:
                db.expunge(row)
        result = []
        for routine_id in ids:
            result.append(await self.read(routine_id, owner_principal_id=owner_principal_id, owner_session_id=owner_session_id))
        return result

    def _materialize_routine_package(
        self,
        routine_id: str,
        version: GuardianRoutineVersion,
        *,
        allow_create: bool,
        root_override: Path | None = None,
    ) -> dict[str, Any]:
        """Create or verify one immutable v2 package from persisted routine data."""
        from src.workflows import routines as _r

        if str(version.routine_id) != str(routine_id):
            raise RoutineError("routine_package_version_binding_invalid", status_code=409)
        using_override = root_override is not None
        root = Path(root_override) if root_override is not None else _r._routine_pack_root(routine_id, int(version.version))
        provenance = _load(version.source_provenance_json, {})
        manifest_payload = _routine_pack_manifest_payload(
            routine_id=routine_id,
            version=int(version.version),
            provenance=provenance if isinstance(provenance, Mapping) else None,
        )
        manifest_content = yaml.safe_dump(manifest_payload, sort_keys=True, allow_unicode=False)
        runbook_payload = _routine_pack_runbook_payload(
            routine_id=routine_id,
            version=version,
            provenance=provenance if isinstance(provenance, Mapping) else {},
        )
        runbook_content = yaml.safe_dump(runbook_payload, sort_keys=True, allow_unicode=False)
        expected_files = {
            "manifest.yaml": manifest_content,
            ROUTINE_PACK_RUNBOOK_REFERENCE: runbook_content,
        }
        if root.exists() and not root.is_dir():
            raise RoutineError("routine_package_mutation_detected", status_code=409)
        if version.installed_package_digest and not root.exists():
            raise RoutineError("routine_package_mutation_detected", status_code=409)
        if not root.exists():
            if not allow_create:
                raise RoutineError("routine_package_unavailable", status_code=409)
            root.mkdir(parents=True, exist_ok=True)
        # Re-resolve after creating parents so an existing symlink cannot turn
        # a later member write into an out-of-workspace mutation.  Staged
        # installs deliberately keep their private root here; resolving back
        # to the discoverable package root would expose files before the
        # canonical selector transaction commits.
        if not using_override:
            root = _r._routine_pack_root(routine_id, int(version.version))
        if root.is_symlink() or not root.is_dir():
            raise RoutineError("routine_package_mutation_detected", status_code=409)
        for relative, content in expected_files.items():
            path = root / relative
            if not path.exists() and version.installed_package_digest:
                raise RoutineError("routine_package_mutation_detected", status_code=409)
            if not path.exists() and not allow_create:
                raise RoutineError("routine_package_unavailable", status_code=409)
            _r._create_once_workspace_text(path, content)
        for path in root.rglob("*"):
            if path.is_symlink() or (path.is_file() and path.relative_to(root).as_posix() not in expected_files):
                raise RoutineError("routine_package_mutation_detected", status_code=409)
        try:
            manifest = parse_capability_pack_manifest(
                manifest_content,
                source=str(root / "manifest.yaml"),
            )
            if manifest.id != _routine_pack_id(routine_id, int(version.version)):
                raise RoutineError("routine_package_manifest_binding_invalid", status_code=409)
            validation = validate_capability_pack_path(root, manifest)
            if not validation.get("ok"):
                raise RoutineError("routine_package_validation_failed", status_code=409)
            _validate_routine_pack_runbook(
                runbook_content,
                routine_id=routine_id,
                version=version,
            )
            stored_manifest, manifest_truncated = _r._read_workspace_text_bounded(
                root / "manifest.yaml",
                max_bytes=256 * 1024,
            )
            stored_runbook, runbook_truncated = _r._read_workspace_text_bounded(
                root / ROUTINE_PACK_RUNBOOK_REFERENCE,
                max_bytes=256 * 1024,
            )
            if (
                manifest_truncated
                or runbook_truncated
                or stored_manifest != manifest_content
                or stored_runbook != runbook_content
            ):
                raise RoutineError("routine_package_mutation_detected", status_code=409)
            digest = capability_pack_digest(root)
        except RoutineError:
            raise
        except Exception as exc:
            raise RoutineError("routine_package_validation_failed", status_code=409) from exc
        return {
            "root": root,
            "pack_id": manifest.id,
            "manifest": manifest,
            "manifest_payload": manifest.model_dump(mode="json"),
            "manifest_content": manifest_content,
            "runbook_content": runbook_content,
            "digest": digest,
        }

    def _package_readback(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        routine_id: str | None = None,
        version: int | None = None,
        expected_digest: str | None = None,
    ) -> dict[str, Any]:
        """Read the exact per-version package and its owner-bound lifecycle pointer."""
        from src.workflows import routines as _r

        if routine_id is None or version is None:
            return {"status": "blocked", "reason": "routine_package_version_required"}
        try:
            package_root = _r._routine_pack_root(routine_id, int(version))
            if not package_root.is_dir():
                return {"status": "blocked", "reason": "routine_package_unavailable"}
            manifest_path = package_root / "manifest.yaml"
            manifest_text, manifest_truncated = _r._read_workspace_text_bounded(manifest_path, max_bytes=256 * 1024)
            manifest = parse_capability_pack_manifest(manifest_text, source=str(manifest_path))
            if manifest.id != _routine_pack_id(routine_id, int(version)):
                return {"status": "blocked", "reason": "routine_package_manifest_binding_invalid"}
            validation = validate_capability_pack_path(package_root, manifest)
            if not validation.get("ok") or manifest_truncated:
                return {"status": "blocked", "reason": "routine_package_mutation_detected"}
            runbook_path = package_root / ROUTINE_PACK_RUNBOOK_REFERENCE
            runbook_text, runbook_truncated = _r._read_workspace_text_bounded(runbook_path, max_bytes=256 * 1024)
            try:
                runbook_payload = yaml.safe_load(runbook_text)
            except yaml.YAMLError:
                runbook_payload = None
            procedure_payload = runbook_payload.get("procedure") if isinstance(runbook_payload, Mapping) else None
            common_runbook_shape = (
                not runbook_truncated
                and isinstance(runbook_payload, Mapping)
                and set(runbook_payload)
                == {"id", "title", "summary", "starter_pack", "inputs", "procedure", "bindings"}
                and runbook_payload.get("id")
                == f"runbook:{_routine_pack_id(routine_id, int(version))}"
                and isinstance(procedure_payload, Mapping)
            )
            v1_runbook_valid = (
                common_runbook_shape
                and isinstance(runbook_payload, Mapping)
                and isinstance(procedure_payload, Mapping)
                and runbook_payload.get("starter_pack") == "seraph.guardian-routine.v1"
                and runbook_payload.get("inputs") == ROUTINE_PACK_INPUTS
                and procedure_payload.get("steps") == [dict(step) for step in ROUTINE_PACK_STEP_CONTRACT]
            )
            v2_runbook_valid = False
            if (
                common_runbook_shape
                and isinstance(runbook_payload, Mapping)
                and isinstance(procedure_payload, Mapping)
                and procedure_payload.get("schema_version") == 2
            ):
                template_id = str(procedure_payload.get("template_id") or "")
                try:
                    spec = get_procedure_template(template_id)
                    v2_plan = validate_procedure_plan(
                        {
                            "schema_version": 2,
                            "template_id": template_id,
                            "steps": [
                                {
                                    "step_id": step.step_id,
                                    "capability_id": step.capability_id,
                                    "capability_version": step.capability_version,
                                    "typed_input_ref": "server-owned-ref",
                                    "typed_input_digest": "0" * 64,
                                }
                                for step in spec.steps
                            ],
                            "parameters": [
                                {"name": name, "kind": kind, "required": required}
                                for name, kind, required in spec.parameters
                            ],
                            "verifier": "leaf_readbacks",
                            "limits": {"max_steps": 2, "max_total_seconds": 300},
                        }
                    )
                    plan_digest_value = procedure_payload.get("plan_digest")
                    v2_runbook_valid = (
                        runbook_payload.get("starter_pack") == "seraph.guardian-routine.v2"
                        and runbook_payload.get("inputs")
                        == {"routine_invocation_job_id": {"type": "string", "required": True}}
                        and procedure_payload.get("capability_id") == ROUTINE_V2_CAPABILITY_VERSION
                        and procedure_payload.get("steps")
                        == [
                            {
                                "id": step.step_id,
                                "capability_id": step.capability_id,
                                "capability_version": step.capability_version,
                            }
                            for step in spec.steps
                        ]
                        and isinstance(plan_digest_value, str)
                        and len(plan_digest_value) == 64
                        and v2_plan.template_id == template_id
                    )
                except Exception:
                    v2_runbook_valid = False
            if not (v1_runbook_valid or v2_runbook_valid):
                return {"status": "blocked", "reason": "routine_package_runbook_contract_invalid"}
            lifecycle = CapabilityPackLifecycle()
            status = lifecycle.status(
                manifest.id,
                owner_principal_id=owner_principal_id,
                session_id=owner_session_id,
            )
            active = status.get("active") if isinstance(status, Mapping) else None
            digest = capability_pack_digest(package_root)
            if expected_digest and digest != str(expected_digest):
                return {"status": "blocked", "reason": "routine_package_mutation_detected", "digest": digest}
            available = status.get("available_versions", []) if isinstance(status, Mapping) else []
            reviewed = next(
                (
                    item
                    for item in available
                    if isinstance(item, Mapping) and item.get("digest") == digest
                ),
                None,
            )
            return {
                "pack_id": manifest.id,
                "status": str(
                    active.get("status")
                    if isinstance(active, Mapping)
                    else ("reviewed" if isinstance(reviewed, Mapping) else "not_reviewed")
                ),
                "digest": digest,
                "review_id": (
                    active.get("review_id")
                    if isinstance(active, Mapping)
                    else (reviewed.get("review_id") if isinstance(reviewed, Mapping) else None)
                ),
                "authority_digest": manifest.authority_digest,
                "version": manifest.version,
            }
        except RoutineError as exc:
            return {"status": "blocked", "reason": exc.code}
        except Exception as exc:
            return {"status": "blocked", "reason": type(exc).__name__}

    async def _assert_routine_source_current(
        self,
        version: GuardianRoutineVersion,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Revalidate source goal/provenance before a package review mutation."""
        from src.workflows import routines as _r

        raw_provenance = _load(version.source_provenance_json, {})
        if (
            isinstance(raw_provenance, Mapping)
            and type(raw_provenance.get("schema_version")) is int
            and raw_provenance.get("schema_version") == 2
        ):
            return await self._assert_v2_routine_source_current(
                version,
                raw_provenance,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )

        provenance = _safe_routine_provenance(raw_provenance if isinstance(raw_provenance, Mapping) else {})
        goal_id = str(provenance.get("goal_id") or "").strip()
        try:
            goal_revision = int(provenance.get("goal_revision") or 0)
        except (TypeError, ValueError):
            goal_revision = 0
        try:
            plan_revision = int(provenance.get("plan_revision") or 0)
        except (TypeError, ValueError):
            plan_revision = 0
        if not goal_id or goal_revision < 1 or plan_revision < 1:
            raise RoutineError("routine_source_goal_stale")
        async with db_engine.get_session() as db:
            goal = (
                await db.execute(
                    select(Goal).where(
                        Goal.id == goal_id,
                        Goal.owner_principal_id == owner_principal_id,
                        Goal.owner_session_id == owner_session_id,
                    )
                )
            ).scalars().first()
            if (
                goal is None
                or int(goal.revision or 0) != goal_revision
                or str(getattr(goal.status, "value", goal.status) or "") != "active"
            ):
                raise RoutineError("routine_source_goal_stale")
            task_specs = (
                ("source", provenance.get("source_task_id"), provenance.get("source_task_revision"), provenance.get("source_attempt_id")),
                ("action", provenance.get("action_task_id"), provenance.get("action_task_revision"), provenance.get("action_attempt_id")),
            )
            for label, task_id, task_revision, attempt_id in task_specs:
                if not task_id:
                    continue
                task = (
                    await db.execute(
                        select(WorkBoardTask).where(
                            WorkBoardTask.task_id == str(task_id),
                            WorkBoardTask.owner_principal_id == owner_principal_id,
                            WorkBoardTask.owner_session_id == owner_session_id,
                        )
                    )
                ).scalars().first()
                if (
                    task is None
                    or str(getattr(task.status, "value", task.status) or "") != WorkBoardStatus.done.value
                    or int(task.goal_revision or 0) != goal_revision
                    or (task_revision is not None and int(task.task_revision or 0) != int(task_revision))
                ):
                    raise RoutineError(f"routine_source_{label}_task_stale")
                if attempt_id:
                    attempt = (
                        await db.execute(
                            select(WorkBoardAttempt).where(
                                WorkBoardAttempt.task_id == task.task_id,
                                WorkBoardAttempt.attempt_id == str(attempt_id),
                            )
                        )
                    ).scalars().first()
                    if attempt is None or attempt.ended_at is None:
                        raise RoutineError(f"routine_source_{label}_attempt_stale")
        source_watch_id = str(provenance.get("source_watch_id") or "").strip()
        if source_watch_id:
            watch = await _r.source_watch_service.get_watch(
                source_watch_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
            if (
                not isinstance(watch, Mapping)
                or str(watch.get("goal_id") or "") != goal_id
                or int(watch.get("goal_revision") or 0) != goal_revision
                or int(watch.get("plan_revision") or 0) != plan_revision
            ):
                raise RoutineError("routine_source_watch_stale")
        return provenance

    async def _assert_v2_routine_source_current(
        self,
        version: GuardianRoutineVersion,
        raw_provenance: Mapping[str, Any],
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Revalidate immutable v2 source proof without applying the v1 shape.

        A v2 version has no legacy ``plan_revision`` or top-level source task
        fields.  Re-resolve its persisted source references through the native
        procedure verifier, then check the exact persisted plan/proof digests
        before deriving the current goal lineage for the package lifecycle.
        """

        template_id = raw_provenance.get("template_id")
        source_refs = raw_provenance.get("source_refs")
        if not isinstance(template_id, str) or not template_id.strip() or not isinstance(source_refs, list):
            raise RoutineError("routine_source_proof_stale")
        if not source_refs or len(source_refs) > 2 or any(not isinstance(item, Mapping) for item in source_refs):
            raise RoutineError("routine_source_proof_stale")

        try:
            source_tasks = [
                {
                    "task_id": str(item["task_id"]),
                    "expected_revision": item["task_revision"],
                }
                for item in source_refs
            ]
            request = ProcedureV2PreviewRequest.model_validate(
                {
                    "template_id": template_id,
                    "source_tasks": source_tasks,
                    "name": "routine-source-revalidation",
                    "idempotency_key": f"routine-source-revalidation:{version.id}",
                }
            )
            resolved = await self._procedure_v2()._resolve_sources(
                request,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                copy_browser_inputs=False,
            )
            plan = validate_procedure_plan(raw_provenance.get("plan") or {})
            _validated_immutable_step_inputs(
                raw_provenance.get("immutable_step_inputs"),
                resolved["spec"],
                expected_step_input_digests=_plan_step_input_digests(plan),
            )
            expected_plan_digest = plan_digest(plan)
            if str(raw_provenance.get("plan_digest") or "").lower() != expected_plan_digest:
                raise RoutineError("routine_source_proof_stale")
            if plan_digest(resolved["plan"]) != expected_plan_digest:
                raise RoutineError("routine_source_proof_stale")
            if str(resolved["spec"].template_id) != template_id:
                raise RoutineError("routine_source_proof_stale")
            if _dump(resolved["source_refs"]) != _dump(source_refs):
                raise RoutineError("routine_source_proof_stale")
            if str(raw_provenance.get("source_proof_digest") or "").lower() != _proof_digest(
                resolved["source_refs"], plan.model_dump(mode="json")
            ):
                raise RoutineError("routine_source_proof_stale")
            expected_capability_versions = [
                step.capability_version for step in resolved["spec"].steps
            ]
            if raw_provenance.get("capability_versions") != expected_capability_versions:
                raise RoutineError("routine_source_proof_stale")
        except RoutineError:
            raise
        except Exception as exc:
            raise RoutineError("routine_source_proof_stale") from exc

        goal_id = str(resolved.get("goal_id") or "").strip()
        try:
            goal_revision = int(resolved.get("goal_revision") or 0)
        except (TypeError, ValueError, OverflowError):
            goal_revision = 0
        if not goal_id or goal_revision < 1:
            raise RoutineError("routine_source_goal_stale")
        async with db_engine.get_session() as db:
            goal = (
                await db.execute(
                    select(Goal).where(
                        Goal.id == goal_id,
                        Goal.owner_principal_id == owner_principal_id,
                        Goal.owner_session_id == owner_session_id,
                    )
                )
            ).scalars().first()
            if (
                goal is None
                or int(goal.revision or 0) != goal_revision
                or str(getattr(goal.status, "value", goal.status) or "") != "active"
            ):
                raise RoutineError("routine_source_goal_stale")

        provenance = _safe_routine_provenance(raw_provenance)
        provenance["schema_version"] = 2
        provenance["goal_id"] = goal_id
        provenance["goal_revision"] = goal_revision
        return provenance

    @staticmethod
    def _package_goal_id(provenance: Mapping[str, Any]) -> str:
        goal_id = str(provenance.get("goal_id") or "").strip()
        if not goal_id:
            raise RoutineError("routine_source_goal_stale")
        return goal_id

    def _package_status_for_materialized(
        self,
        materialized: Mapping[str, Any],
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        lifecycle = CapabilityPackLifecycle()
        status = lifecycle.status(
            str(materialized["pack_id"]),
            owner_principal_id=owner_principal_id,
            session_id=owner_session_id,
        )
        if not isinstance(status, Mapping):
            raise RoutineError("routine_package_status_unavailable", status_code=503)
        return dict(status)

    async def package_preview(
        self,
        routine_id: str,
        version_number: int,
        *,
        expected_routine_revision: int,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if routine.revision != expected_routine_revision:
            raise RoutineError("routine_revision_stale")
        version = await self._version(routine_id, version_number)
        materialized = self._materialize_routine_package(routine_id, version, allow_create=True)
        if version.installed_package_digest and version.installed_package_digest != materialized["digest"]:
            raise RoutineError("routine_package_mutation_detected")
        status = self._package_status_for_materialized(
            materialized,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        active = status.get("active") if isinstance(status.get("active"), Mapping) else None
        reviewed = next(
            (
                item
                for item in status.get("available_versions", [])
                if isinstance(item, Mapping) and item.get("digest") == materialized["digest"]
            ),
            None,
        )
        return {
            "routine_id": routine_id,
            "version": int(version.version),
            "pack_id": materialized["pack_id"],
            "digest": materialized["digest"],
            "installed_package_digest": version.installed_package_digest,
            "review_id": active.get("review_id") if active else (reviewed.get("review_id") if reviewed else None),
            "status": active.get("status") if active else ("reviewed" if reviewed else "not_reviewed"),
            "manifest": materialized["manifest_payload"],
            "runbook": yaml.safe_load(str(materialized["runbook_content"])),
        }

    async def export_procedure(
        self,
        routine_id: str,
        version_number: int,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        """Export the exact installed, digest-verified declarative procedure.

        The exported record contains only the server-owned capability-pack
        manifest and fixed runbook contract. It deliberately omits invocation
        approvals, credentials, session grants, and private source bodies.
        """

        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        version = await self._version(routine_id, version_number)
        if not version.installed_package_digest:
            raise RoutineError("routine_version_not_installed")
        materialized = self._materialize_routine_package(routine_id, version, allow_create=False)
        if materialized["digest"] != version.installed_package_digest:
            raise RoutineError("routine_package_mutation_detected", status_code=409)
        runbook = yaml.safe_load(str(materialized["runbook_content"]))
        if not isinstance(runbook, Mapping):
            raise RoutineError("routine_package_runbook_invalid", status_code=409)
        return {
            "schema_version": 1,
            "kind": "seraph.reviewed_procedure.v1",
            "pack_id": str(materialized["pack_id"]),
            "version": int(version.version),
            "package_digest": str(materialized["digest"]),
            "manifest": dict(materialized["manifest_payload"]),
            "runbook": dict(runbook),
        }

    async def review_package(
        self,
        routine_id: str,
        version_number: int,
        *,
        expected_routine_revision: int,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if routine.revision != expected_routine_revision:
            raise RoutineError("routine_revision_stale")
        version = await self._version(routine_id, version_number)
        if not version.installed_package_digest:
            raise RoutineError("routine_version_not_installed")
        provenance = await self._assert_routine_source_current(
            version,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        materialized = self._materialize_routine_package(routine_id, version, allow_create=False)
        if materialized["digest"] != version.installed_package_digest:
            raise RoutineError("routine_package_mutation_detected")
        try:
            result = CapabilityPackLifecycle().review(
                materialized["manifest"],
                root_path=materialized["root"],
                goal_id=self._package_goal_id(provenance),
                reviewed_by=owner_principal_id,
                authority_expansion_approved=False,
            )
        except Exception as exc:
            raise RoutineError("routine_package_review_failed", status_code=409) from exc
        return {
            "routine_id": routine_id,
            "version": int(version.version),
            "pack_id": materialized["pack_id"],
            "digest": materialized["digest"],
            "review": result.get("review"),
            "receipt": result.get("receipt"),
        }

    async def prepare_package_approval(
        self,
        routine_id: str,
        version_number: int,
        *,
        expected_routine_revision: int,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if routine.revision != expected_routine_revision:
            raise RoutineError("routine_revision_stale")
        version = await self._version(routine_id, version_number)
        if not version.installed_package_digest:
            raise RoutineError("routine_version_not_installed")
        provenance = await self._assert_routine_source_current(
            version,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        materialized = self._materialize_routine_package(routine_id, version, allow_create=False)
        if materialized["digest"] != version.installed_package_digest:
            raise RoutineError("routine_package_mutation_detected")
        status = self._package_status_for_materialized(
            materialized,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        reviewed = next(
            (
                item
                for item in status.get("available_versions", [])
                if isinstance(item, Mapping) and item.get("digest") == materialized["digest"]
            ),
            None,
        )
        review_id = str(reviewed.get("review_id") or "") if isinstance(reviewed, Mapping) else ""
        if not review_id:
            raise RoutineError("package_review_required")
        try:
            result = CapabilityPackLifecycle().prepare_operator_approval(
                materialized["pack_id"],
                action="activate",
                goal_id=self._package_goal_id(provenance),
                digest=materialized["digest"],
                version=str(materialized["manifest"].version),
                owner_principal_id=owner_principal_id,
                session_id=owner_session_id,
                content_digest=materialized["digest"],
                authority_digest=materialized["manifest"].authority_digest,
            )
        except Exception as exc:
            raise RoutineError("routine_package_approval_prepare_failed", status_code=409) from exc
        return {
            "routine_id": routine_id,
            "version": int(version.version),
            "pack_id": materialized["pack_id"],
            "digest": materialized["digest"],
            "review_id": review_id,
            "approval": result.get("approval"),
            "receipt": result.get("receipt"),
        }

    async def decide_package_approval(
        self,
        routine_id: str,
        version_number: int,
        approval_id: str,
        req: RoutinePackageDecisionRequest,
        *,
        expected_routine_revision: int,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if routine.revision != expected_routine_revision:
            raise RoutineError("routine_revision_stale")
        version = await self._version(routine_id, version_number)
        if not version.installed_package_digest:
            raise RoutineError("routine_version_not_installed")
        provenance = await self._assert_routine_source_current(
            version,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        materialized = self._materialize_routine_package(routine_id, version, allow_create=False)
        if materialized["digest"] != version.installed_package_digest:
            raise RoutineError("routine_package_mutation_detected")
        lifecycle = CapabilityPackLifecycle()
        try:
            approval = lifecycle.get_operator_approval(
                materialized["pack_id"],
                approval_id,
                owner_principal_id=owner_principal_id,
                session_id=owner_session_id,
            )
            if (
                approval.get("digest") != materialized["digest"]
                or approval.get("goal_id") != self._package_goal_id(provenance)
                or approval.get("version") != materialized["manifest"].version
            ):
                raise RoutineError("routine_package_approval_binding_invalid")
            result = lifecycle.resolve_operator_approval(
                materialized["pack_id"],
                approval_id,
                decision=req.decision,
                owner_principal_id=owner_principal_id,
                session_id=owner_session_id,
            )
        except RoutineError:
            raise
        except Exception as exc:
            raise RoutineError("routine_package_approval_decision_failed", status_code=409) from exc
        return {
            "routine_id": routine_id,
            "version": int(version.version),
            "pack_id": materialized["pack_id"],
            "digest": materialized["digest"],
            "approval": result.get("approval"),
            "receipt": result.get("receipt"),
        }

    async def activate_package(
        self,
        routine_id: str,
        version_number: int,
        req: RoutinePackageActivationRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        if routine.revision != req.expected_routine_revision:
            raise RoutineError("routine_revision_stale")
        version = await self._version(routine_id, version_number)
        if not version.installed_package_digest:
            raise RoutineError("routine_version_not_installed")
        provenance = await self._assert_routine_source_current(
            version,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        materialized = self._materialize_routine_package(routine_id, version, allow_create=False)
        if materialized["digest"] != version.installed_package_digest:
            raise RoutineError("routine_package_mutation_detected")
        status = self._package_status_for_materialized(
            materialized,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        reviewed = next(
            (
                item
                for item in status.get("available_versions", [])
                if isinstance(item, Mapping) and item.get("digest") == materialized["digest"]
            ),
            None,
        )
        review_id = str(reviewed.get("review_id") or "") if isinstance(reviewed, Mapping) else ""
        if not review_id:
            raise RoutineError("package_review_required")
        try:
            result = CapabilityPackLifecycle().activate(
                materialized["manifest"],
                root_path=materialized["root"],
                goal_id=self._package_goal_id(provenance),
                review_id=review_id,
                approval_id=req.approval_id,
                owner_principal_id=owner_principal_id,
                session_id=owner_session_id,
                content_digest=materialized["digest"],
                authority_digest=materialized["manifest"].authority_digest,
            )
        except Exception as exc:
            raise RoutineError("routine_package_activation_failed", status_code=409) from exc
        return {
            "routine_id": routine_id,
            "version": int(version.version),
            "pack_id": materialized["pack_id"],
            "digest": materialized["digest"],
            "status": result.get("status"),
            "pointer": result.get("pointer"),
            "receipt": result.get("receipt"),
        }

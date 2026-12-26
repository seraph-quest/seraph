"""Constants and pure helper functions for owner-bound guardian routines."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
import yaml  # type: ignore[import-untyped]

from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Mapping, Protocol

from sqlalchemy import text

from config.settings import settings
from src.db.models import (
    Goal,
    GuardianDecisionPacket,
    GuardianRoutine,
    GuardianRoutineVersion,
    WorkBoardRoutineBinding,
    WorkflowRunState,
)
from src.workflows.routine_contracts import (
    RoutineActivateRequest,
    RoutineError,
    RoutineExecuteRequest,
    RoutineFromBoardCreateRequest,
    RoutineFromBoardPreviewRequest,
    RoutineFromRunRequest,
    RoutineInstallRequest,
    RoutineInvokeRequest,
    RoutinePublicationRequest,
    RoutineRollbackRequest,
    RoutineVersionRequest,
)
from src.workflows.routine_steps import RoutineStepContext
from src.extensions.github_followthrough import _operation_id
from src.security.trust_contract import AuthorityGrant
from src.work_board.repository import _safe_receipt_refs, safe_sha256_digest, safe_workflow_run_id
from src.workflows.procedure_contracts import (
    ROUTINE_V2_CAPABILITY_VERSION,
    get_procedure_template,
    plan_digest,
    validate_procedure_plan,
)

if TYPE_CHECKING:
    class _RoutineServiceHost(Protocol):
        async def _routine(self, routine_id: str, owner_principal_id: str) -> GuardianRoutine:
            ...
        @staticmethod
        def _require_routine_owner_session(routine: GuardianRoutine, owner_session_id: str) -> None:
            ...
        async def _require_active_routine(
            self,
            routine_id: str,
            *,
            owner_principal_id: str,
            owner_session_id: str,
            expected_revision: int,
        ) -> GuardianRoutine:
            ...
        async def _require_active_package_binding(
            self,
            routine_id: str,
            *,
            version: Any,
            expected_digest: str,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any]:
            ...
        async def _version(self, routine_id: str, version: int) -> GuardianRoutineVersion:
            ...
        @staticmethod
        def _version_json(version: GuardianRoutineVersion) -> dict[str, Any]:
            ...
        async def read(self, routine_id: str, *, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
            ...
        def _materialize_routine_package(
            self,
            routine_id: str,
            version: GuardianRoutineVersion,
            *,
            allow_create: bool,
            root_override: Path | None = None,
        ) -> dict[str, Any]:
            ...
        def _package_readback(
            self,
            owner_principal_id: str,
            owner_session_id: str,
            routine_id: str | None = None,
            version: int | None = None,
            expected_digest: str | None = None,
        ) -> dict[str, Any]:
            ...
        @staticmethod
        def _board_job_has_unresolved_effect(job: Mapping[str, Any] | None) -> bool:
            ...
        async def _resolve_board_journey(
            self,
            req: RoutineFromBoardPreviewRequest,
            *,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any]:
            ...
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
            ...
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
            ...
        @staticmethod
        def _board_binding_source_matches(
            binding: WorkBoardRoutineBinding,
            provenance: Mapping[str, Any],
            *,
            preview_digest: str,
            deterministic_routine_id: str,
        ) -> bool:
            ...
        async def _board_install_job_is_bound(
            self,
            binding: WorkBoardRoutineBinding,
            routine: GuardianRoutine,
            version: GuardianRoutineVersion,
            provenance: Mapping[str, Any],
        ) -> Mapping[str, Any] | None:
            ...
        @staticmethod
        def _is_board_binding_recovery_error(code: str) -> bool:
            ...
        async def _persist_board_binding_blocked(
            self,
            binding: WorkBoardRoutineBinding,
            *,
            reason: str,
        ) -> None:
            ...
        async def _persist_board_binding_prepared(
            self,
            binding: WorkBoardRoutineBinding,
            prepared: Mapping[str, Any],
        ) -> None:
            ...
        async def _read_board_binding(
            self,
            binding: WorkBoardRoutineBinding,
            *,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any]:
            ...
        async def _replay_existing_board_invocation(
            self,
            *,
            routine_id: str,
            req: RoutineInvokeRequest,
            invocation_uuid: str,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any] | None:
            ...
        async def _create_board_invocation_task(
            self,
            *,
            routine: GuardianRoutine,
            version: GuardianRoutineVersion,
            req: RoutineInvokeRequest,
            owner_principal_id: str,
            owner_session_id: str,
            provenance: Mapping[str, Any],
        ) -> dict[str, Any]:
            ...
        async def _source_proof(
            self,
            *,
            source_watch_job_id: str,
            source_packet_id: str,
            source_m3_job_id: str,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> tuple[dict[str, Any], GuardianDecisionPacket]:
            ...
        async def _admit_user_job(
            self,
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
            ...
        async def _admit_child_job(
            self,
            parent: Mapping[str, Any],
            *,
            child_id: str,
            step_id: str,
            inputs: Mapping[str, Any],
            authority: Mapping[str, Any],
        ) -> dict[str, Any]:
            ...
        async def _record_child_checkpoint(
            self,
            child: Mapping[str, Any],
            *,
            checkpoint_id: str,
            payload: Mapping[str, Any],
        ) -> dict[str, Any]:
            ...
        async def _persist_adopted_publication_checkpoints(
            self,
            parent: Mapping[str, Any],
            child: Mapping[str, Any],
            *,
            publication_child_id: str,
            m3_job_id: str,
            m3_job: Mapping[str, Any],
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            ...
        async def _adopt_recovered_publication_child(
            self,
            parent: Mapping[str, Any],
            child: Mapping[str, Any],
            *,
            publication_child_id: str,
            m3_job_id: str,
            m3_job: Mapping[str, Any],
            owner_principal_id: str,
            owner_session_id: str,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            ...
        async def _settle_child(
            self,
            child: Mapping[str, Any],
            *,
            result: Mapping[str, Any],
            status: str,
            reason: str,
        ) -> dict[str, Any]:
            ...
        async def _owned_child(
            self,
            child_job_id: str,
            *,
            step_id: str,
            context: RoutineStepContext,
        ) -> dict[str, Any]:
            ...
        async def _hold_approval(self, job: Mapping[str, Any], *, tool_name: str, summary: str, owner_principal_id: str, owner_session_id: str) -> str:
            ...
        async def _cancel_m3_job_safely(
            self,
            *,
            owner_principal_id: str,
            owner_session_id: str,
            m3_job_id: str,
        ) -> dict[str, Any]:
            ...
        async def _cancel_adoption_pending_publication_child_safely(
            self,
            child: Mapping[str, Any],
            *,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any]:
            ...
        async def _cancel_stale_child(
            self,
            child: Mapping[str, Any],
            *,
            parent: Mapping[str, Any],
            step_id: str,
            reason_code: str = "routine_child_parent_fence_stale",
            operator_action: str = "restart_routine_invocation",
            cancel_external: bool = True,
        ) -> dict[str, Any]:
            ...
        def _list_routine_jobs(
            self,
            routine_id: str,
            *,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> AsyncIterator[dict[str, Any]]:
            ...
        async def _cancel_pending_jobs(
            self,
            routine_id: str,
            *,
            reason: str,
            owner_principal_id: str | None = None,
            owner_session_id: str | None = None,
        ) -> list[dict[str, Any]]:
            ...
        async def _invocation_publication_cancel_binding(
            self,
            parent: Mapping[str, Any],
            *,
            invocation_job_id: str,
            routine_id: str,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any] | None:
            ...
        async def _block_invocation_cancellation(
            self,
            parent: Mapping[str, Any],
            *,
            child_job_id: str | None,
            m3_job_id: str | None,
            reason_code: str,
        ) -> dict[str, Any]:
            ...
        async def _persist_or_verify_board_preparation(
            self,
            routine: GuardianRoutine,
            version: GuardianRoutineVersion,
        ) -> tuple[GuardianRoutine, GuardianRoutineVersion]:
            ...
        async def from_run(
            self,
            req: RoutineFromRunRequest,
            *,
            owner_principal_id: str,
            owner_session_id: str,
            routine_id: str | None = None,
            provenance_extra: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            ...
        async def _revalidate_install_selection(
            self,
            job: Mapping[str, Any],
            *,
            routine_id: str,
            version_number: int,
            expected_routine_revision: int,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> tuple[GuardianRoutine, GuardianRoutineVersion]:
            ...
        def _assert_install_selection(
            self,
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
            ...
        @staticmethod
        def _assert_install_job_lease(
            durable_job: WorkflowRunState,
            claimed_job: Mapping[str, Any],
        ) -> None:
            ...
        async def _resume_approval(
            self,
            job: Mapping[str, Any],
            approval_id: str,
            *,
            owner_principal_id: str,
            owner_session_id: str,
            routine_id: str | None = None,
            version_number: int | None = None,
            expected_routine_revision: int | None = None,
        ) -> dict[str, Any]:
            ...
        async def _record_install_receipts(
            self,
            *,
            job_id: str,
            package_files: tuple[tuple[Path, str, str], ...],
            package_digest: str,
            owner: str,
            fencing_token: int,
            expected_revision: int,
        ) -> dict[str, Any]:
            ...
        async def _reconcile_committed_install(
            self,
            routine: GuardianRoutine,
            version: GuardianRoutineVersion,
            *,
            job_id: str,
            job: Mapping[str, Any],
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any] | None:
            ...
        def _verified_public_install(
            self,
            routine: GuardianRoutine,
            version: GuardianRoutineVersion,
            *,
            package_digest: str,
            workflow_name: str,
            runbook_name: str,
        ) -> dict[str, Any]:
            ...
        async def _publish_staged_install_under_routine_lock(
            self,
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
            ...
        def _publish_staged_install(
            self,
            routine: GuardianRoutine,
            version: GuardianRoutineVersion,
            *,
            staging_root: Path,
            package_digest: str,
            workflow_name: str,
            runbook_name: str,
        ) -> dict[str, Any]:
            ...
        async def _install_package_under_routine_lock(
            self,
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
            ...
        async def execute_watch_step(self, job_id: str, *, context: Any) -> dict[str, Any]:
            ...
        async def execute_followthrough_step(self, job_id: str, *, context: Any) -> dict[str, Any]:
            ...
        async def _claim_parent_for_recovery(
            self,
            job: Mapping[str, Any],
            *,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any]:
            ...
        async def _reacquire_parent_after_child(
            self,
            previous: Mapping[str, Any],
            *,
            routine_id: str,
            owner_principal_id: str,
            owner_session_id: str,
        ) -> dict[str, Any] | None:
            ...
        async def _publication_adoptable(self, invocation_uuid: str) -> bool:
            ...
        async def _finalize_parent(
            self,
            parent: Mapping[str, Any],
            *,
            result: Mapping[str, Any],
            reason: str,
        ) -> dict[str, Any]:
            ...
        async def _block_parent_for_recovery_prerequisite(
            self,
            parent: Mapping[str, Any],
            *,
            reason_code: str,
            recovery_action: str = "restore_prerequisite",
        ) -> dict[str, Any]:
            ...
        async def _block_parent_for_publication_adoption(
            self,
            parent: Mapping[str, Any],
            *,
            reason_code: str,
            child_job_id: str,
            m3_job_id: str,
        ) -> dict[str, Any]:
            ...

def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


ROUTINE_CAPABILITY_VERSION = "guardian-routine.v1"
ROUTINE_SERVICE_ID = "guardian-routine"
ROUTINE_INSTALL_TOOL = "guardian:routine-install"
ROUTINE_INVOKE_TOOL = "guardian:routine-invoke"
ROUTINE_DEADLINE_SECONDS = 600
ROUTINE_MAX_RUNTIME_SECONDS = 900
APPROVAL_TTL_SECONDS = 5 * 60
_SAFE_APPROVAL_CLEANUP_OUTCOMES = frozenset(
    {"denied", "not_bound", "missing", "approved", "consumed", "expired"}
)
ROUTINE_PACK_SCHEMA_VERSION = 2
ROUTINE_PACK_ROOT = "extensions/routine-packs"
ROUTINE_INSTALL_STAGING_ROOT = "artifacts/routine-install-staging"
ROUTINE_PACK_CAPABILITY_ID = ROUTINE_CAPABILITY_VERSION
ROUTINE_PACK_RUNBOOK_REFERENCE = "runbooks/verified-guardian-procedure.yaml"
ROUTINE_PACK_INPUTS = {
    "goal_id": {"type": "string", "required": True},
    "goal_revision": {"type": "integer", "required": True},
    "source_watch_id": {"type": "string", "required": True},
    "source_watch_revision": {"type": "integer", "required": True},
    "source_task_id": {"type": "string", "required": False},
    "source_attempt_id": {"type": "string", "required": False},
    "action_task_id": {"type": "string", "required": False},
    "action_attempt_id": {"type": "string", "required": False},
    "artifact_digest_refs": {"type": "digest-reference-list", "required": False},
}
ROUTINE_PACK_STEP_CONTRACT = (
    {"id": "guardian_watch_run", "capability": "guardian_watch_run", "tool": "guardian_watch_run"},
    {"id": "github_followthrough", "capability": "github_followthrough", "tool": "github_followthrough"},
)
BOARD_ROUTINE_PREVIEW_TTL_SECONDS = 15 * 60
BOARD_ROUTINE_NAMESPACE = uuid.UUID("b8cc4b0b-09bc-5f2d-9f91-3f1a3f76a8d4")
BOARD_ROUTINE_INPUT_SCHEMA_VERSION = 1


def _routine_reason_code(exc: BaseException) -> str:
    """A child's blocked reason: the exception type, except the typed GitHub seam refusal (#1335)."""
    from src.runtime_plugins.github_seam import UNAVAILABLE_CODE
    return UNAVAILABLE_CODE if getattr(exc, "code", None) == UNAVAILABLE_CODE else type(exc).__name__


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime) -> datetime:
    """Normalize database timestamps without treating SQLite naive values as local time."""

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _bounded_runtime_seconds(value: Any) -> int:
    try:
        requested = int(value)
    except (TypeError, ValueError, OverflowError):
        requested = ROUTINE_DEADLINE_SECONDS
    return max(1, min(requested, ROUTINE_MAX_RUNTIME_SECONDS))


def _remaining_runtime_seconds(job: Mapping[str, Any]) -> int:
    """Bound a routine lease to the linked durable job's remaining deadline."""

    raw_deadline = job.get("deadline_at")
    deadline: datetime | None = None
    if isinstance(raw_deadline, datetime):
        deadline = raw_deadline
    elif isinstance(raw_deadline, str) and raw_deadline.strip():
        try:
            deadline = datetime.fromisoformat(raw_deadline.strip().replace("Z", "+00:00"))
        except ValueError:
            deadline = None
    if deadline is None:
        return ROUTINE_DEADLINE_SECONDS
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    remaining = int((deadline - _now()).total_seconds())
    if remaining <= 0:
        raise RoutineError("routine_runtime_deadline_expired", status_code=409)
    return _bounded_runtime_seconds(remaining)


def _routine_approval_scope(job: Mapping[str, Any], tool_name: str) -> dict[str, Any]:
    """Expose only the fixed routine authority that an operator is approving."""

    authority = _as_mapping(job.get("declared_authority"))
    goal_revision = int(job.get("goal_revision") or 0)
    routine_version = int(authority.get("routine_version") or 0)
    common: dict[str, Any] = {
        "capability_id": str(authority.get("capability_id") or ROUTINE_CAPABILITY_VERSION),
        "job_id": str(job.get("job_id") or ""),
        "goal_id": str(job.get("goal_id") or ""),
        "goal_revision": goal_revision,
        "routine_id": str(authority.get("routine_id") or ""),
        "routine_version": routine_version,
    }
    required: tuple[str, ...]
    if tool_name == ROUTINE_INSTALL_TOOL:
        if common["capability_id"] == ROUTINE_V2_CAPABILITY_VERSION:
            scope: dict[str, Any] = {
                "action": "install_reviewed_procedure_v2",
                **common,
                "template_id": str(authority.get("template_id") or ""),
                "plan_digest": str(authority.get("plan_digest") or ""),
                "source_proof_digest": str(authority.get("source_proof_digest") or ""),
                "workflow_sha256": str(authority.get("workflow_sha256") or ""),
                "runbook_sha256": str(authority.get("runbook_sha256") or ""),
            }
            required = (
                "job_id",
                "goal_id",
                "routine_id",
                "template_id",
                "plan_digest",
                "source_proof_digest",
                "workflow_sha256",
                "runbook_sha256",
            )
            if (
                any(not str(scope.get(key) or "").strip() for key in required)
                or goal_revision < 1
                or routine_version < 1
            ):
                raise RoutineError("routine_approval_scope_incomplete")
            return scope
        scope = {
            "action": "install_guardian_procedure",
            **common,
            "workflow_sha256": str(authority.get("workflow_sha256") or ""),
            "runbook_sha256": str(authority.get("runbook_sha256") or ""),
            "source_provenance_sha256": str(authority.get("source_provenance_sha256") or ""),
            "source_packet_id": str(authority.get("source_packet_id") or ""),
            "source_dossier_sha256": str(authority.get("source_dossier_sha256") or ""),
            "source_repository": str(authority.get("source_repository") or ""),
            "source_action": str(authority.get("source_action") or ""),
            "source_target": str(authority.get("source_target") or ""),
        }
        required = (
            "job_id",
            "goal_id",
            "routine_id",
            "workflow_sha256",
            "runbook_sha256",
            "source_provenance_sha256",
            "source_packet_id",
            "source_repository",
            "source_action",
            "source_target",
        )
        if any(not str(scope.get(key) or "").strip() for key in required) or goal_revision < 1 or routine_version < 1:
            raise RoutineError("routine_approval_scope_incomplete")
        return scope
    if tool_name == ROUTINE_INVOKE_TOOL:
        routine_revision = int(authority.get("routine_revision") or 0)
        source_watch_revision = int(authority.get("source_watch_revision") or 0)
        github_connection_revision = int(authority.get("github_connection_revision") or 0)
        scope = {
            "action": "run_guardian_procedure",
            **common,
            "routine_revision": routine_revision,
            "workflow_sha256": str(authority.get("workflow_sha256") or ""),
            "runbook_sha256": str(authority.get("runbook_sha256") or ""),
            "package_digest": str(authority.get("package_digest") or ""),
            "source_watch_id": str(authority.get("source_watch_id") or ""),
            "source_watch_revision": source_watch_revision,
            "github_connection_id": str(authority.get("github_connection_id") or ""),
            "github_connection_revision": github_connection_revision,
            "github_repository": str(authority.get("github_repository") or ""),
            "github_action": str(authority.get("github_action") or ""),
            "github_target": str(authority.get("github_target") or ""),
        }
        required = (
            "job_id",
            "goal_id",
            "routine_id",
            "workflow_sha256",
            "runbook_sha256",
            "package_digest",
            "source_watch_id",
            "github_connection_id",
            "github_repository",
            "github_action",
            "github_target",
        )
        if (
            any(not str(scope.get(key) or "").strip() for key in required)
            or goal_revision < 1
            or routine_version < 1
            or routine_revision < 1
            or source_watch_revision < 1
            or github_connection_revision < 1
        ):
            raise RoutineError("routine_approval_scope_incomplete")
        return scope
    raise RoutineError("routine_approval_tool_invalid", status_code=422)


def _operator_has_grant(operator: Any, grant: AuthorityGrant) -> bool:
    grants = {
        str(getattr(item, "value", item))
        for item in (getattr(getattr(operator, "principal", None), "grants", ()) or ())
    }
    return grant.value in grants


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def _load(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return fallback
    return result


def _sha(value: str | bytes) -> str:
    raw = value if isinstance(value, bytes) else value.encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _routine_pack_token(routine_id: str) -> str:
    """Return the server-owned, path-safe identity for a routine package."""

    candidate = str(routine_id or "").strip().replace("-", "").lower()
    try:
        if len(candidate) != 32:
            raise ValueError
        uuid.UUID(hex=candidate)
    except (ValueError, AttributeError, TypeError) as exc:
        raise RoutineError("routine_id_invalid", status_code=422) from exc
    return candidate


def _routine_pack_id(routine_id: str, version: int) -> str:
    """Derive a stable unique lifecycle ID for one immutable routine version."""

    if int(version) < 1:
        raise RoutineError("routine_version_invalid", status_code=422)
    return f"seraph.routine.{_routine_pack_token(routine_id)}.v{int(version)}"


def _routine_pack_root(routine_id: str, version: int) -> Path:
    """Derive the package root; callers cannot provide or override this path."""
    from src.workflows import routines as _r

    if int(version) < 1:
        raise RoutineError("routine_version_invalid", status_code=422)
    token = _routine_pack_token(routine_id)
    relative = f"{ROUTINE_PACK_ROOT}/{token}/v{int(version)}"
    try:
        root = _r._safe_resolve(relative)
    except (OSError, ValueError) as exc:
        raise RoutineError("routine_package_path_blocked", status_code=409) from exc
    return root


def _routine_install_staging_root(routine_id: str, version: int) -> Path:
    """Return the private, non-discoverable staging root for one install."""
    from src.workflows import routines as _r

    if int(version) < 1:
        raise RoutineError("routine_version_invalid", status_code=422)
    token = _routine_pack_token(routine_id)
    try:
        return _r._safe_resolve(f"{ROUTINE_INSTALL_STAGING_ROOT}/{token}/v{int(version)}")
    except (OSError, ValueError) as exc:
        raise RoutineError("routine_install_path_blocked", status_code=409) from exc


def _cleanup_install_staging_root(root: Path) -> None:
    """Remove only a server-derived staging tree, never a caller path."""

    if root.is_symlink() or not root.exists():
        return
    if not root.is_dir():
        return
    try:
        shutil.rmtree(root)
    except OSError:
        # Staging is outside the discoverable extension roots.  Leave an
        # unreadable residue for the next startup cleanup rather than deleting
        # through an unexpected filesystem entry.
        return


def _staged_install_entries() -> list[tuple[str, int, Path]]:
    """Enumerate only server-shaped private install staging trees.

    Invalid names, symlinks, and unreadable entries are deliberately omitted.
    The startup recovery therefore preserves anything it cannot prove was
    created by the routine installer.
    """
    from src.workflows import routines as _r

    try:
        root = _r._safe_resolve(ROUTINE_INSTALL_STAGING_ROOT)
    except (OSError, ValueError):
        return []
    if root.is_symlink() or not root.is_dir():
        return []
    try:
        routine_dirs = tuple(root.iterdir())
    except OSError:
        return []
    entries: list[tuple[str, int, Path]] = []
    for routine_dir in routine_dirs:
        if routine_dir.is_symlink() or not routine_dir.is_dir():
            continue
        try:
            token = _routine_pack_token(routine_dir.name)
        except RoutineError:
            continue
        try:
            version_dirs = tuple(routine_dir.iterdir())
        except OSError:
            continue
        for version_dir in version_dirs:
            if version_dir.is_symlink() or not version_dir.is_dir():
                continue
            raw_version = version_dir.name
            if not raw_version.startswith("v"):
                continue
            try:
                version = int(raw_version[1:])
            except (TypeError, ValueError):
                continue
            if version < 1 or raw_version != f"v{version}":
                continue
            entries.append((token, version, version_dir))
    return entries


def _routine_pack_runbook_payload(
    *,
    routine_id: str,
    version: GuardianRoutineVersion,
    provenance: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the package runbook for the persisted procedure schema.

    ``CapabilityPackManifest.schema_version == 2`` is the generic pack
    format.  The routine's procedure schema is selected from validated source
    provenance so a legacy guardian-routine.v1 version keeps its exact bytes.
    """

    safe_provenance = _safe_routine_provenance(provenance)
    if provenance.get("schema_version") == 2:
        try:
            template_id = str(provenance["template_id"])
            spec = get_procedure_template(template_id)
            plan = validate_procedure_plan(provenance["plan"])
        except Exception as exc:
            raise RoutineError("routine_package_procedure_invalid", status_code=409) from exc
        observed_plan_digest = str(provenance.get("plan_digest") or "").lower()
        if observed_plan_digest != plan_digest(plan):
            raise RoutineError("routine_package_procedure_digest_invalid", status_code=409)
        return {
            "id": f"runbook:{_routine_pack_id(routine_id, int(version.version))}",
            "title": "Seraph reviewed guardian procedure",
            "summary": "A reviewed, owner-bound fixed procedure definition.",
            "starter_pack": "seraph.guardian-routine.v2",
            "inputs": {
                "routine_invocation_job_id": {"type": "string", "required": True},
            },
            "procedure": {
                "schema_version": 2,
                "capability_id": ROUTINE_V2_CAPABILITY_VERSION,
                "template_id": spec.template_id,
                "steps": [
                    {
                        "id": step.step_id,
                        "capability_id": step.capability_id,
                        "capability_version": step.capability_version,
                    }
                    for step in spec.steps
                ],
                "plan_digest": observed_plan_digest,
            },
            "bindings": {
                "routine_id": _routine_pack_token(routine_id),
                "version": int(version.version),
                "workflow_sha256": str(version.workflow_sha256),
                "runbook_sha256": str(version.runbook_sha256),
                "source_provenance_sha256": _sha(_dump(safe_provenance)),
                "source_provenance": safe_provenance,
                "plan_digest": observed_plan_digest,
            },
        }
    artifact_refs: list[dict[str, Any]] = []
    for key in (
        "source_task_artifact_refs",
        "action_task_artifact_refs",
        "source_attempt_receipt_refs",
        "action_attempt_receipt_refs",
    ):
        value = safe_provenance.get(key)
        if isinstance(value, list):
            artifact_refs.extend(item for item in value if isinstance(item, dict))
    return {
        "id": f"runbook:{_routine_pack_id(routine_id, int(version.version))}",
        "title": "Seraph verified guardian procedure",
        "summary": "A reviewed, owner-bound guardian procedure definition with fixed local steps.",
        "starter_pack": "seraph.guardian-routine.v1",
        "inputs": dict(ROUTINE_PACK_INPUTS),
        "procedure": {
            "schema_version": 1,
            "capability_id": ROUTINE_PACK_CAPABILITY_ID,
            "steps": [dict(step) for step in ROUTINE_PACK_STEP_CONTRACT],
        },
        "bindings": {
            "routine_id": _routine_pack_token(routine_id),
            "version": int(version.version),
            "workflow_sha256": str(version.workflow_sha256),
            "legacy_runbook_sha256": str(version.runbook_sha256),
            "source_provenance_sha256": _sha(_dump(safe_provenance)),
            "source_provenance": safe_provenance,
            "typed_inputs": {
                "goal_id": safe_provenance.get("goal_id"),
                "goal_revision": safe_provenance.get("goal_revision"),
                "source_watch_id": safe_provenance.get("source_watch_id"),
                "source_watch_revision": safe_provenance.get("plan_revision"),
                "source_task_id": safe_provenance.get("source_task_id"),
                "source_attempt_id": safe_provenance.get("source_attempt_id"),
                "action_task_id": safe_provenance.get("action_task_id"),
                "action_attempt_id": safe_provenance.get("action_attempt_id"),
            },
            "artifact_digest_refs": artifact_refs,
        },
    }


def _routine_pack_manifest_payload(
    *, routine_id: str, version: int, provenance: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    pack_id = _routine_pack_id(routine_id, version)
    if isinstance(provenance, Mapping) and provenance.get("schema_version") == 2:
        try:
            spec = get_procedure_template(str(provenance.get("template_id") or ""))
            plan = validate_procedure_plan(provenance.get("plan") or {})
        except Exception as exc:
            raise RoutineError("routine_package_procedure_invalid", status_code=409) from exc
        if str(provenance.get("plan_digest") or "").lower() != plan_digest(plan):
            raise RoutineError("routine_package_procedure_digest_invalid", status_code=409)
        return {
            "schema_version": ROUTINE_PACK_SCHEMA_VERSION,
            "id": pack_id,
            "version": f"2.0.{int(version)}",
            "kind": "capability-pack",
            "publisher": {"name": "Seraph", "provenance": "local-reviewed"},
            "signature": {"state": "unsigned-local", "signer": None},
            "compatibility": {"seraph": ">=0"},
            "dependencies": [],
            "contributes": {
                "capabilities": list(spec.permissions),
                "skills": [],
                "workflows": [],
                "prompts": [],
                "sources": [],
                "reports": [],
                "evals": [],
                "runbooks": [ROUTINE_PACK_RUNBOOK_REFERENCE],
            },
            "authority": {
                "tools": [step.step_id for step in spec.steps],
                "filesystem": ["artifact_read", "artifact_write"],
                "network": False,
                "secrets": [],
                "approval": "always",
            },
            "resources": {
                "inference_priority": "approved_operator",
                "max_inference_cost_microusd": 0,
                "max_runtime_seconds": 300,
                "max_artifact_bytes": 10 * 1024 * 1024,
            },
            "data_policy": {
                "classes": ["private", "operator_context"]
                if spec.template_id == "selected-meeting-prep"
                else ["public"],
                "egress": [],
            },
            "policy_overlays": [],
            "lifecycle": {
                "hooks": {
                    "activate": "required",
                    "pause": "required",
                    "update": "required",
                    "revoke": "required",
                    "uninstall": "required",
                },
                "artifact_migration": "preserve",
                "revoke_running_jobs": "cancel_at_safe_checkpoint",
            },
            "display_name": f"Seraph reviewed procedure {spec.template_id} v{int(version)}",
            "summary": "Fixed reviewed procedure; fresh authority is required per invocation.",
        }
    return {
        "schema_version": ROUTINE_PACK_SCHEMA_VERSION,
        "id": pack_id,
        "version": f"1.0.{int(version)}",
        "kind": "capability-pack",
        "publisher": {"name": "Seraph", "provenance": "local-reviewed"},
        "signature": {"state": "unsigned-local", "signer": None},
        "compatibility": {"seraph": ">=0"},
        "dependencies": [],
        "contributes": {
            "capabilities": [ROUTINE_PACK_CAPABILITY_ID],
            "skills": [],
            "workflows": [],
            "prompts": [],
            "sources": [],
            "reports": [],
            "evals": [],
            "runbooks": [ROUTINE_PACK_RUNBOOK_REFERENCE],
        },
        "authority": {
            "tools": [],
            "filesystem": [],
            "network": False,
            "secrets": [],
            "approval": "always",
        },
        "resources": {
            "inference_priority": "approved_operator",
            "max_inference_cost_microusd": 0,
            "max_runtime_seconds": ROUTINE_DEADLINE_SECONDS,
            "max_artifact_bytes": 10 * 1024 * 1024,
        },
        "data_policy": {"classes": ["public"], "egress": []},
        "policy_overlays": [],
        "lifecycle": {
            "hooks": {
                "activate": "required",
                "pause": "required",
                "update": "required",
                "revoke": "required",
                "uninstall": "required",
            },
            "artifact_migration": "preserve",
            "revoke_running_jobs": "cancel_at_safe_checkpoint",
        },
        "display_name": f"Seraph guardian procedure v{int(version)}",
        "summary": "Local reviewed procedure definition; invocation authority is issued per goal.",
    }


def _validate_routine_pack_runbook(content: str, *, routine_id: str, version: GuardianRoutineVersion) -> dict[str, Any]:
    """Validate the package runbook selected by immutable source provenance."""

    try:
        payload = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise RoutineError("routine_package_runbook_invalid", status_code=409) from exc
    if not isinstance(payload, dict):
        raise RoutineError("routine_package_runbook_invalid", status_code=409)
    provenance = _load(version.source_provenance_json, {})
    if isinstance(provenance, Mapping) and provenance.get("schema_version") == 2:
        try:
            template_id = str(provenance.get("template_id") or "")
            spec = get_procedure_template(template_id)
            plan = validate_procedure_plan(provenance.get("plan") or {})
        except Exception as exc:
            raise RoutineError("routine_package_procedure_invalid", status_code=409) from exc
        expected_digest = plan_digest(plan)
        expected = {
            "id": f"runbook:{_routine_pack_id(routine_id, int(version.version))}",
            "title": "Seraph reviewed guardian procedure",
            "summary": "A reviewed, owner-bound fixed procedure definition.",
            "starter_pack": "seraph.guardian-routine.v2",
            "inputs": {
                "routine_invocation_job_id": {"type": "string", "required": True},
            },
            "procedure": {
                "schema_version": 2,
                "capability_id": ROUTINE_V2_CAPABILITY_VERSION,
                "template_id": template_id,
                "steps": [
                    {
                        "id": step.step_id,
                        "capability_id": step.capability_id,
                        "capability_version": step.capability_version,
                    }
                    for step in spec.steps
                ],
                "plan_digest": expected_digest,
            },
            "bindings": {
                "routine_id": _routine_pack_token(routine_id),
                "version": int(version.version),
                "workflow_sha256": str(version.workflow_sha256),
                "runbook_sha256": str(version.runbook_sha256),
                "source_provenance_sha256": _sha(_dump(_safe_routine_provenance(provenance))),
                "source_provenance": _safe_routine_provenance(provenance),
                "plan_digest": expected_digest,
            },
        }
        if payload != expected:
            raise RoutineError("routine_package_runbook_contract_invalid", status_code=409)
        return payload
    required = {"id", "title", "summary", "starter_pack", "inputs", "procedure", "bindings"}
    if (
        set(payload) != required
        or payload.get("starter_pack") != "seraph.guardian-routine.v1"
        or payload.get("id") != f"runbook:{_routine_pack_id(routine_id, int(version.version))}"
    ):
        raise RoutineError("routine_package_runbook_invalid", status_code=409)
    if payload.get("inputs") != ROUTINE_PACK_INPUTS:
        raise RoutineError("routine_package_runbook_contract_invalid", status_code=409)
    procedure = payload.get("procedure")
    if not isinstance(procedure, Mapping) or procedure.get("schema_version") != 1 or procedure.get("capability_id") != ROUTINE_PACK_CAPABILITY_ID:
        raise RoutineError("routine_package_runbook_contract_invalid", status_code=409)
    if procedure.get("steps") != [dict(step) for step in ROUTINE_PACK_STEP_CONTRACT]:
        raise RoutineError("routine_package_runbook_contract_invalid", status_code=409)
    bindings = payload.get("bindings")
    if not isinstance(bindings, Mapping):
        raise RoutineError("routine_package_runbook_binding_invalid", status_code=409)
    expected_provenance = _safe_routine_provenance(provenance)
    expected_bindings: dict[str, Any] = {
        "routine_id": _routine_pack_token(routine_id),
        "version": int(version.version),
        "workflow_sha256": str(version.workflow_sha256),
        "legacy_runbook_sha256": str(version.runbook_sha256),
        "source_provenance_sha256": _sha(_dump(expected_provenance)),
        "source_provenance": expected_provenance,
        "typed_inputs": {
            "goal_id": expected_provenance.get("goal_id"),
            "goal_revision": expected_provenance.get("goal_revision"),
            "source_watch_id": expected_provenance.get("source_watch_id"),
            "source_watch_revision": expected_provenance.get("plan_revision"),
            "source_task_id": expected_provenance.get("source_task_id"),
            "source_attempt_id": expected_provenance.get("source_attempt_id"),
            "action_task_id": expected_provenance.get("action_task_id"),
            "action_attempt_id": expected_provenance.get("action_attempt_id"),
        },
    }
    if any(bindings.get(key) != value for key, value in expected_bindings.items()):
        raise RoutineError("routine_package_runbook_binding_invalid", status_code=409)
    artifact_refs = bindings.get("artifact_digest_refs")
    expected_refs: list[dict[str, Any]] = []
    for key in ("source_task_artifact_refs", "action_task_artifact_refs", "source_attempt_receipt_refs", "action_attempt_receipt_refs"):
        value = expected_provenance.get(key)
        if isinstance(value, list):
            expected_refs.extend(item for item in value if isinstance(item, dict))
    if artifact_refs != expected_refs:
        raise RoutineError("routine_package_runbook_binding_invalid", status_code=409)
    return payload


def _create_once_workspace_text(path: Path, content: str) -> None:
    """Create one package member atomically and reject every mutation."""
    from src.workflows import routines as _r

    try:
        workspace = Path(settings.workspace_dir).resolve()
        relative = path.relative_to(workspace).as_posix()
        path = _r._safe_resolve(relative)
    except (OSError, ValueError) as exc:
        raise RoutineError("routine_package_path_blocked", status_code=409) from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        try:
            stored, truncated = _r._read_workspace_text_bounded(path, max_bytes=256 * 1024)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise RoutineError("routine_package_mutation_detected", status_code=409) from exc
        if truncated or stored != content:
            raise RoutineError("routine_package_mutation_detected", status_code=409)
        return
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    try:
        directory_descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except OSError as exc:
        raise RoutineError("routine_package_durability_failed", status_code=503) from exc


def _snapshot_install_files(paths: list[Path]) -> dict[Path, bytes | None]:
    """Capture only the bounded files an install may change.

    The canonical routine transaction deliberately spans these local writes.
    If its revision CAS fails, restore the exact pre-install bytes instead of
    leaving a package contribution that the SQL selector did not authorize.
    """

    snapshot: dict[Path, bytes | None] = {}
    for path in dict.fromkeys(paths):
        try:
            if path.is_symlink():
                raise RoutineError("routine_install_path_blocked", status_code=409)
            if path.exists():
                if not path.is_file():
                    raise RoutineError("routine_install_path_blocked", status_code=409)
                snapshot[path] = path.read_bytes()
            else:
                snapshot[path] = None
        except OSError as exc:
            raise RoutineError("routine_install_path_unavailable", status_code=503) from exc
    return snapshot


def _restore_install_files(snapshot: Mapping[Path, bytes | None]) -> None:
    """Best-effort rollback for files created by an uncommitted install."""

    for path, original in snapshot.items():
        try:
            if path.is_symlink():
                # Never unlink a replacement symlink during recovery.
                continue
            if original is None:
                if path.is_file():
                    path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original)
        except OSError:
            # The durable routine row is the authority.  A failed local
            # cleanup remains visible through the install failure/recovery
            # receipt and must not turn into an unsafe broad directory delete.
            continue


def _safe_board_id(value: Any, *, field: str, max_length: int = 256) -> str:
    candidate = str(value or "").strip()
    if not candidate or len(candidate) > max_length or any(
        character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-/"
        for character in candidate
    ):
        raise RoutineError("board_source_identifier_invalid", f"{field} is not a safe board identifier", status_code=422)
    return candidate


def _preview_bucket(timestamp: datetime | None = None) -> int:
    observed = timestamp or _now()
    return int(observed.timestamp()) // 60


def _preview_expiry(bucket: int) -> datetime:
    return datetime.fromtimestamp(
        (int(bucket) + BOARD_ROUTINE_PREVIEW_TTL_SECONDS // 60) * 60,
        tz=timezone.utc,
    )


def _safe_routine_provenance(value: Mapping[str, Any]) -> dict[str, Any]:
    """Return the allow-listed public provenance projection.

    Routine source proof is already content-free, but the read/export boundary
    must remain safe if a legacy or future producer adds a private field.
    """

    allowed = {
        "source_watch_job_id",
        "source_packet_id",
        "source_m3_job_id",
        "source_watch_id",
        "goal_id",
        "goal_revision",
        "plan_revision",
        "dossier_artifact_id",
        "dossier_sha256",
        "m3_result_digest",
        "source_repository",
        "source_action",
        "source_target",
        "preview_digest",
        "deterministic_routine_id",
        "source_task_id",
        "source_attempt_id",
        "action_task_id",
        "action_attempt_id",
        "source_task_revision",
        "action_task_revision",
        "source_packet_ids",
        "source_task_artifact_refs",
        "action_task_artifact_refs",
        "source_attempt_receipt_refs",
        "action_attempt_receipt_refs",
        # Reviewed procedure v2 provenance.  These fields are immutable
        # identifiers, digests, and the strict server-owned plan; no source
        # content, URL, credential, or caller authority is retained here.
        "schema_version",
        "template_id",
        "source_refs",
        "source_task_ids",
        "source_attempt_ids",
        "source_job_ids",
        "verified_artifact_ids_and_hashes",
        "capability_versions",
        "plan_digest",
        "parameter_schema",
        "plan",
        "source_proof_digest",
        "preview_expires_at",
        "version",
    }
    evidence_keys = {
        "source_task_artifact_refs",
        "action_task_artifact_refs",
        "source_attempt_receipt_refs",
        "action_attempt_receipt_refs",
    }
    result: dict[str, Any] = {}
    for key in allowed:
        if key not in value:
            continue
        item = value[key]
        if key in evidence_keys:
            bounded_refs = _safe_board_evidence_refs(item)
            if bounded_refs:
                result[key] = bounded_refs
            continue
        if key in {"plan", "parameter_schema"}:
            try:
                plan = validate_procedure_plan(item) if key == "plan" else item
                value_to_store = (
                    plan.model_dump(mode="json")
                    if key == "plan"
                    else [
                        {
                            "name": entry.get("name"),
                            "kind": entry.get("kind"),
                            "required": entry.get("required"),
                        }
                        for entry in item
                        if isinstance(entry, Mapping)
                    ]
                )
                if isinstance(value_to_store, (dict, list)):
                    result[key] = value_to_store
            except Exception:
                continue
            continue
        if key == "source_refs":
            if isinstance(item, list) and len(item) <= 2:
                safe_refs: list[dict[str, Any]] = []
                for entry in item:
                    if not isinstance(entry, Mapping):
                        continue
                    safe_entry = {
                        field: entry[field]
                        for field in (
                            "task_id",
                            "task_revision",
                            "attempt_id",
                            "job_id",
                            "artifact_ids_and_hashes",
                            "capability_id",
                            "capability_version",
                            "goal_id",
                            "goal_revision",
                        )
                        if field in entry
                    }
                    artifacts = safe_entry.get("artifact_ids_and_hashes")
                    if isinstance(artifacts, list) and len(artifacts) <= 20:
                        safe_entry["artifact_ids_and_hashes"] = [
                            {
                                "artifact_id": artifact.get("artifact_id"),
                                "sha256": artifact.get("sha256"),
                            }
                            for artifact in artifacts
                            if isinstance(artifact, Mapping)
                            and isinstance(artifact.get("artifact_id"), str)
                            and isinstance(artifact.get("sha256"), str)
                        ]
                    safe_refs.append(safe_entry)
                if len(safe_refs) == len(item):
                    result[key] = safe_refs
            continue
        if isinstance(item, (str, int, float, bool)) or item is None:
            result[key] = item
        elif isinstance(item, list) and len(item) <= 20 and all(
            isinstance(entry, (str, int, float, bool)) or entry is None for entry in item
        ):
            result[key] = item
    return result


def _safe_board_evidence_refs(
    value: Any,
    *,
    limit: int = 20,
    expected_workflow_run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Keep only bounded board artifact/readback IDs paired with SHA-256 data.

    The board repository already owns receipt validation and its allowed field
    vocabulary.  Reuse that projection, then narrow it further for routine
    provenance: paths, effect IDs, summaries, and arbitrary receipt fields are
    never copied into a reusable procedure's public source record.
    """

    decoded = _load(value, []) if isinstance(value, str) else value
    safe_refs = _safe_receipt_refs(decoded, limit=limit, preserve_effect_ids=False)
    allowed = {
        "artifact_id",
        "artifact_type",
        "receipt_kind",
        "readback_id",
        "verification_id",
        "workflow_run_id",
        "content_sha256",
        "target_digest",
        "status",
        "verified",
        "readback_status",
        "verification_status",
        "effect_id_digest",
    }
    identifier_keys = ("artifact_id", "readback_id", "verification_id", "workflow_run_id")
    digest_keys = ("content_sha256", "target_digest")
    result: list[dict[str, Any]] = []
    expected_run_id = safe_workflow_run_id(expected_workflow_run_id) if expected_workflow_run_id else None
    if expected_workflow_run_id and expected_run_id is None:
        return result
    for item in safe_refs:
        bounded = {key: item[key] for key in allowed if key in item}
        if expected_run_id:
            observed_run_id = str(bounded.get("workflow_run_id") or "").strip()
            if observed_run_id and observed_run_id != expected_run_id:
                continue
            bounded["workflow_run_id"] = expected_run_id
        if not any(str(bounded.get(key) or "").strip() for key in identifier_keys):
            continue
        if not any(str(bounded.get(key) or "").strip() for key in digest_keys):
            continue
        result.append(bounded)
        if len(result) >= limit:
            break
    return result


def _strict_board_evidence_refs(
    value: Any,
    *,
    kind: str,
    expected_workflow_run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Validate the board's persisted evidence before durable binding.

    ``_safe_board_evidence_refs`` is intentionally a projection helper: it
    drops fields it cannot safely expose.  A routine source binding cannot
    use that lossy behavior because a dropped status or run identity could
    turn a malformed board receipt into an apparently valid one.  This
    helper therefore rejects the complete entry when any required field is
    absent or malformed, while still returning only the existing safe
    receipt vocabulary.
    """

    decoded = _load(value, []) if isinstance(value, str) else value
    if not isinstance(decoded, list) or not decoded or len(decoded) > 20:
        return []
    expected_run = safe_workflow_run_id(expected_workflow_run_id) if expected_workflow_run_id else None
    if expected_workflow_run_id and expected_run is None:
        return []
    result: list[dict[str, Any]] = []
    for raw in decoded:
        if not isinstance(raw, Mapping):
            return []
        evidence_identifiers = (
            ("artifact_id",)
            if kind == "artifact"
            else ("readback_id", "verification_id")
        )
        # Attempts also retain safe job/status receipts beside the dedicated
        # readback proof. Ignore those non-evidence rows, but fail closed when
        # a row claiming to be evidence is incomplete or malformed.
        if not any(str(raw.get(key) or "").strip() for key in evidence_identifiers):
            continue
        safe = _safe_board_evidence_refs([raw])
        if len(safe) != 1:
            return []
        bounded = safe[0]
        raw_run = str(raw.get("workflow_run_id") or "").strip()
        if raw_run:
            if safe_workflow_run_id(raw_run) != raw_run:
                return []
            if expected_run and raw_run != expected_run:
                return []
        elif expected_run and kind == "readback":
            # Attempt receipts must carry their immutable run binding.  The
            # outer WorkBoardAttempt link is not a substitute for a missing
            # receipt field when the receipt is copied into provenance.
            return []
        if kind == "artifact":
            if not str(bounded.get("artifact_id") or "").strip():
                return []
            if not safe_sha256_digest(
                bounded.get("content_sha256") or bounded.get("target_digest")
            ):
                return []
            if "status" in raw and str(raw.get("status") or "").strip() != "succeeded":
                return []
            if "verified" in raw and raw.get("verified") is not True:
                return []
        elif kind == "readback":
            if not str(bounded.get("readback_id") or "").strip():
                return []
            if str(raw.get("status") or "").strip() != "succeeded":
                return []
            if not safe_sha256_digest(
                bounded.get("content_sha256") or bounded.get("target_digest")
            ):
                return []
            if "verified" in raw and raw.get("verified") is not True:
                return []
            if "readback_status" in raw and raw.get("readback_status") != "verified":
                return []
            if "verification_status" in raw and raw.get("verification_status") != "passed":
                return []
        else:
            return []
        if expected_run:
            bounded["workflow_run_id"] = expected_run
        result.append(bounded)
    return result


def _board_projection_run_id(job: Mapping[str, Any] | None) -> str | None:
    if not isinstance(job, Mapping):
        return None
    run_identity = str(job.get("run_identity") or "").strip()
    job_id = str(job.get("job_id") or "").strip()
    if run_identity and job_id and run_identity != job_id:
        return None
    return safe_workflow_run_id(run_identity or job_id)


def _board_canonical_digest(value: Mapping[str, Any]) -> str | None:
    details = _as_mapping(value.get("details"))
    return safe_sha256_digest(
        value.get("content_sha256")
        or value.get("target_digest")
        or details.get("content_sha256")
        or details.get("target_digest")
        or details.get("readback_digest")
    )


def _bind_board_task_artifacts(
    refs: list[dict[str, Any]],
    job: Mapping[str, Any] | None,
    *,
    workflow_run_id: str,
) -> list[dict[str, Any]]:
    """Bind task artifact IDs/digests to the exact durable run artifacts."""

    if (
        _board_projection_run_id(job) != workflow_run_id
        or not isinstance(job, Mapping)
        or str(job.get("status") or "") != "succeeded"
    ):
        raise RoutineError("board_journey_task_artifact_binding_mismatch")
    artifacts = job.get("artifacts")
    if not isinstance(artifacts, list):
        raise RoutineError("board_journey_task_artifact_binding_mismatch")
    bound: list[dict[str, Any]] = []
    for ref in refs:
        artifact_id = str(ref.get("artifact_id") or "").strip()
        expected_digest = safe_sha256_digest(ref.get("content_sha256") or ref.get("target_digest"))
        if not artifact_id or expected_digest is None:
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        ref_run_id = str(ref.get("workflow_run_id") or "").strip()
        if ref_run_id and ref_run_id != workflow_run_id:
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        matches = [
            item
            for item in artifacts
            if isinstance(item, Mapping) and str(item.get("artifact_id") or "").strip() == artifact_id
        ]
        if len(matches) != 1:
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        artifact = matches[0]
        artifact_run_id = str(
            artifact.get("workflow_run_id") or artifact.get("run_id") or artifact.get("job_id") or ""
        ).strip()
        if artifact_run_id and artifact_run_id != workflow_run_id:
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        artifact_digest = safe_sha256_digest(
            artifact.get("content_sha256") or artifact.get("target_digest")
        )
        if artifact_digest is None or artifact_digest != expected_digest:
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        artifact_status = str(artifact.get("status") or "").strip()
        if artifact_status and artifact_status not in {"succeeded", "recorded"}:
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        if "exists" in artifact and artifact.get("exists") is not True:
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        normalized = {
            "artifact_id": artifact_id,
            "workflow_run_id": workflow_run_id,
            "status": "succeeded",
            "content_sha256": artifact_digest,
        }
        artifact_type = str(artifact.get("artifact_type") or "").strip()
        if artifact_type:
            normalized["artifact_type"] = artifact_type
        bound.append(normalized)
    return bound


def _bind_guardian_packet_artifacts(
    refs: list[dict[str, Any]],
    packet: GuardianDecisionPacket,
    job: Mapping[str, Any] | None,
    *,
    workflow_run_id: str,
) -> list[dict[str, Any]]:
    """Bind source-watch task artifacts to its immutable verified packet."""

    if (
        str(packet.run_identity or "") != workflow_run_id
        or str(packet.status or "") != "succeeded"
        or str(packet.verification_status or "") != "passed"
        or _board_projection_run_id(job) != workflow_run_id
        or not isinstance(job, Mapping)
        or str(job.get("status") or "") != "succeeded"
    ):
        raise RoutineError("board_journey_task_artifact_binding_mismatch")
    canonical = {
        str(packet.dossier_artifact_id or ""): safe_sha256_digest(packet.dossier_sha256),
        str(packet.task_artifact_id or ""): safe_sha256_digest(packet.task_sha256),
    }
    if len(canonical) != 2 or "" in canonical or any(value is None for value in canonical.values()):
        raise RoutineError("board_journey_task_artifact_binding_mismatch")
    bound: list[dict[str, Any]] = []
    for ref in refs:
        artifact_id = str(ref.get("artifact_id") or "").strip()
        expected_digest = safe_sha256_digest(ref.get("content_sha256") or ref.get("target_digest"))
        ref_run_id = str(ref.get("workflow_run_id") or "").strip()
        if (
            artifact_id not in canonical
            or expected_digest is None
            or canonical[artifact_id] != expected_digest
            or (ref_run_id and ref_run_id != workflow_run_id)
        ):
            raise RoutineError("board_journey_task_artifact_binding_mismatch")
        normalized = {
            "artifact_id": artifact_id,
            "workflow_run_id": workflow_run_id,
            "status": "succeeded",
            "content_sha256": expected_digest,
        }
        artifact_type = str(ref.get("artifact_type") or "").strip()
        if artifact_type:
            normalized["artifact_type"] = artifact_type
        bound.append(normalized)
    return bound


def _bind_board_attempt_readbacks(
    refs: list[dict[str, Any]],
    job: Mapping[str, Any] | None,
    *,
    workflow_run_id: str,
) -> list[dict[str, Any]]:
    """Bind board readback IDs/digests to one canonical durable effect."""

    if (
        _board_projection_run_id(job) != workflow_run_id
        or not isinstance(job, Mapping)
        or str(job.get("status") or "") != "succeeded"
    ):
        raise RoutineError("board_journey_attempt_readback_binding_mismatch")
    effects = job.get("effects")
    if not isinstance(effects, list):
        raise RoutineError("board_journey_attempt_readback_binding_mismatch")
    bound: list[dict[str, Any]] = []
    for ref in refs:
        readback_id = str(ref.get("readback_id") or "").strip()
        expected_digest = safe_sha256_digest(ref.get("content_sha256") or ref.get("target_digest"))
        if not readback_id or expected_digest is None:
            raise RoutineError("board_journey_attempt_readback_binding_mismatch")
        matches: list[Mapping[str, Any]] = []
        for effect in effects:
            if not isinstance(effect, Mapping) or str(effect.get("receipt_kind") or "") != "readback":
                continue
            details = _as_mapping(effect.get("details"))
            canonical_readback_id = str(
                effect.get("readback_id") or details.get("readback_id") or ""
            ).strip()
            if canonical_readback_id == readback_id:
                matches.append(effect)
        if len(matches) != 1:
            raise RoutineError("board_journey_attempt_readback_binding_mismatch")
        effect = matches[0]
        details = _as_mapping(effect.get("details"))
        effect_run_id = str(effect.get("workflow_run_id") or details.get("workflow_run_id") or "").strip()
        if effect_run_id and effect_run_id != workflow_run_id:
            raise RoutineError("board_journey_attempt_readback_binding_mismatch")
        if str(effect.get("status") or "") != "succeeded" or effect.get("reconciled") is not True:
            raise RoutineError("board_journey_attempt_readback_binding_mismatch")
        canonical_digest = _board_canonical_digest(effect)
        if canonical_digest is None or canonical_digest != expected_digest:
            raise RoutineError("board_journey_attempt_readback_binding_mismatch")
        effect_id = str(effect.get("effect_id") or "").strip()
        expected_effect_digest = str(ref.get("effect_id_digest") or "").strip().lower()
        if expected_effect_digest and (
            not effect_id
            or hashlib.sha256(effect_id.encode("utf-8")).hexdigest()[:16] != expected_effect_digest
        ):
            raise RoutineError("board_journey_attempt_readback_binding_mismatch")
        bound_ref = {
            "readback_id": readback_id,
            "workflow_run_id": workflow_run_id,
            "status": "succeeded",
            "verified": True,
            "readback_status": "verified",
            "verification_status": "passed",
            "content_sha256": canonical_digest,
        }
        if expected_effect_digest:
            bound_ref["effect_id_digest"] = expected_effect_digest
        bound.append(bound_ref)
    return bound


def _same_revision(value: Any, expected: int) -> bool:
    try:
        return int(value) == int(expected)
    except (TypeError, ValueError, OverflowError):
        return False


def _verified_readback(job: Mapping[str, Any] | None) -> bool:
    if not isinstance(job, Mapping) or job.get("status") != "succeeded":
        return False
    for effect in job.get("effects", []):
        if not isinstance(effect, Mapping):
            continue
        if (
            effect.get("receipt_kind") == "readback"
            and effect.get("status") == "succeeded"
            and effect.get("reconciled") is True
        ):
            return True
    return False


def _owner_matches(job: Mapping[str, Any] | None, principal_id: str, session_id: str) -> bool:
    if not isinstance(job, Mapping):
        return False
    authority = job.get("declared_authority")
    if not isinstance(authority, Mapping):
        authority = {}
    owner = _as_mapping(job.get("owner"))
    owner_kind = str(owner.get("kind") or authority.get("owner_kind") or "")
    delegated_principal = str(
        authority.get("goal_owner_principal_id")
        or (owner.get("principal_id") if owner_kind == "user" else "")
        or ""
    )
    delegated_session = str(
        authority.get("goal_owner_session_id")
        or authority.get("session_id")
        or ""
    )
    persisted_sessions = {
        str(value)
        for value in (
            authority.get("session_id"),
            job.get("operator_session_id"),
            job.get("session_id"),
        )
        if str(value or "")
    }
    if owner_kind == "service" and (
        not authority.get("goal_owner_principal_id")
        or not authority.get("goal_owner_session_id")
    ):
        return False
    if owner_kind == "user" and str(owner.get("principal_id") or "") != str(principal_id):
        return False
    return bool(
        delegated_principal == str(principal_id)
        and delegated_session == str(session_id)
        and persisted_sessions
        and persisted_sessions == {str(session_id)}
    )


def _safe_invocation_uuid(value: str) -> str:
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise RoutineError("invocation_uuid_invalid", status_code=422) from exc
    return str(parsed)


def _board_invocation_input_descriptor(
    *,
    routine_id: str,
    req: RoutineInvokeRequest,
    invocation_uuid: str,
) -> tuple[dict[str, Any], str, str, str, str]:
    """Build the immutable typed-input identity for one board invocation."""

    envelope = {
        "schema_version": BOARD_ROUTINE_INPUT_SCHEMA_VERSION,
        "capability_id": ROUTINE_CAPABILITY_VERSION,
        "input": {
            "routine_id": routine_id,
            "version": int(req.version),
            "expected_routine_revision": int(req.expected_routine_revision),
            "goal_id": req.goal_id,
            "expected_goal_revision": int(req.expected_goal_revision),
            "source_watch_id": req.source_watch_id,
            "expected_watch_revision": int(req.expected_watch_revision),
        },
    }
    encoded = _dump(envelope)
    typed_digest = _sha(encoded)
    relative_path = f"artifacts/work-board/routine-inputs/{invocation_uuid}-{typed_digest}.json"
    return envelope, encoded, typed_digest, relative_path, f"workspace-json:{relative_path}"


def _read_board_invocation_input(
    *,
    relative_path: str,
    expected_digest: str,
    expected_envelope: Mapping[str, Any],
) -> None:
    """Verify the immutable board input bytes and their exact typed binding."""
    from src.workflows import routines as _r

    try:
        text, truncated = _r._read_workspace_text_bounded(
            _r._safe_resolve(relative_path),
            max_bytes=64 * 1024,
        )
    except (OSError, ValueError) as exc:
        raise RoutineError("routine_invocation_input_unavailable", str(exc), status_code=503) from exc
    if truncated or _sha(text) != expected_digest:
        raise RoutineError("routine_invocation_input_integrity", status_code=409)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise RoutineError("routine_invocation_input_integrity", status_code=409) from exc
    if parsed != dict(expected_envelope):
        raise RoutineError("routine_invocation_input_integrity", status_code=409)


def _child_job_id(invocation_uuid: str, step_id: str) -> str:
    """Return the stable UUIDv5 job identity for one fixed routine step."""

    namespace = uuid.UUID(invocation_uuid)
    child_uuid = uuid.uuid5(namespace, f"seraph:guardian-routine:{step_id}")
    return f"routine-child:{child_uuid.hex}"


def _job_checkpoint(job: Mapping[str, Any] | None, checkpoint_id: str) -> dict[str, Any] | None:
    if not isinstance(job, Mapping):
        return None
    for item in reversed(job.get("checkpoints", []) or []):
        if not isinstance(item, Mapping) or item.get("checkpoint_id") != checkpoint_id:
            continue
        payload = item.get("payload")
        return dict(payload) if isinstance(payload, Mapping) else dict(item)
    return None


def _job_checkpoint_any(
    job: Mapping[str, Any] | None,
    checkpoint_ids: tuple[str, ...],
) -> dict[str, Any] | None:
    """Return the newest checkpoint from a small, explicitly bound set."""

    if not isinstance(job, Mapping):
        return None
    wanted = set(checkpoint_ids)
    for item in reversed(job.get("checkpoints", []) or []):
        if not isinstance(item, Mapping) or item.get("checkpoint_id") not in wanted:
            continue
        payload = item.get("payload")
        return dict(payload) if isinstance(payload, Mapping) else dict(item)
    return None


def _publication_binding_checkpoint(job: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Read either the pre-prepare adoption fence or its finalized binding."""

    return _job_checkpoint_any(
        job,
        ("routine-child:adoption_pending", "routine-child:prepared"),
    )


def _expected_publication_job_id(owner_principal_id: str, operation_uuid: str) -> str:
    """Derive M3's deterministic job id before calling its prepare boundary."""

    return f"ghfollow_{_operation_id(owner_principal_id, uuid.UUID(operation_uuid)).hex}"

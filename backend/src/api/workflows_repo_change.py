"""Core repo-change sandbox, patch/artifact I/O, dispatch contract, and execution helpers."""

from collections.abc import Mapping
import asyncio
from datetime import (
    datetime,
    timezone,
)
import hashlib
import json
import errno
import os
import re
from pathlib import (
    Path,
    PurePosixPath,
)
import stat
from typing import Any
from fastapi import HTTPException
from sqlmodel import col, select
from config.settings import settings
from src.auth.service import (
    AuthFailure,
    AuthenticatedOperator,
    authenticate_session,
)
from src.db.engine import get_session
from src.db.models import (
    Goal,
    GuardianDecisionPacket,
    GuardianSourceWatch,
    RepoRepairProposal as RepoRepairProposalRow,
    RepoRepairSourcePacket as RepoRepairSourcePacketRow,
)
from src.execution.repo_sandbox import (
    RepoSandboxError,
    RepoSandboxLimits,
    RepoSandboxJob,
    build_repo_repair_executor,
    executor_posture_digest,
    limits_digest,
)
from src.goals.contracts import (
    GoalCandidateAction,
    GoalCandidateDecision,
    GoalOutcomeReceipt,
)
from src.guardian.goal_conditioned_loop import (
    _OUTCOME_EVENT,
    _outcome_receipt_details,
    _safe_evidence_refs,
)
from src.workflows.job_runtime import (
    DurableJobError,
    DurableJobLeaseError,
    DurableJobTransitionError,
)
from src.work_board.repository import BoardError

from src.api.workflows_projections import _WORKFLOW_SAFE_ARTIFACT_ID_RE

_REPO_CHANGE_JOB_KIND = "engineering.repo-change.v1"



_REPO_CHANGE_CAPABILITY_VERSION = "engineering.repo-change.v1"



_REPO_CHANGE_SERVICE_LEASE = "service:repo-change"



_REPO_CHANGE_RECOVERY_LEASE = "service:repo-change:recovery"



_REPO_CHANGE_APPROVAL_TTL_SECONDS = 5 * 60



_REPO_CHANGE_JOB_TTL_SECONDS = 10 * 60



def _build_repo_repair_executor_compat() -> Any:
    """Select repair executor while preserving direct legacy settings objects."""
    from src.api import workflows as _wf

    from src.execution.repo_sandbox import (
        _effective_repo_sandbox_settings,
        build_repo_repair_executor,
    )

    config = _effective_repo_sandbox_settings()
    selected = str(getattr(config, "executor_kind", "local") or "local")
    fields_set: Any = getattr(config, "model_fields_set", set())
    if (
        selected == "local"
        and "executor_kind" not in fields_set
        and str(getattr(config, "docker_socket", "") or "").strip()
        and str(getattr(config, "worker_image_digest", "") or "").strip()
    ):
        return _wf.RootlessDockerRepoSandbox(config=config)
    return build_repo_repair_executor(config=config)



def _build_repo_repair_executor_for_authority(authority: Mapping[str, Any] | None) -> Any:
    """Select the executor recorded by an approved repair authority.

    Legacy repo-change rows have no executor discriminator and retain the
    historical strict rootless adapter.  M4 rows must carry the complete
    server-built selector/posture binding; mutable settings are used only to
    obtain the current trusted socket/config after every selector and posture
    digest is compared with that persisted authority.
    """
    from src.api import workflows as _wf

    binding = dict(authority) if isinstance(authority, Mapping) else {}
    requested_kind = str(binding.get("executor_kind") or "").strip()
    if not requested_kind:
        return _wf.RootlessDockerRepoSandbox()
    if requested_kind not in {"local", "docker_rootless", "docker_rootful"}:
        raise RepoSandboxError("approved executor kind is invalid")
    from src.execution.repo_sandbox import _effective_repo_sandbox_settings

    config = _effective_repo_sandbox_settings()
    if str(getattr(config, "executor_kind", "") or "") != requested_kind:
        raise RepoSandboxError("approved executor kind changed")
    profile = str(getattr(config, "profile", "") or "")
    expected_profile = f"{requested_kind}:{profile}"
    if str(binding.get("executor_profile") or "") != expected_profile:
        raise RepoSandboxError("approved executor profile changed")
    if str(binding.get("sandbox_profile") or "") != profile:
        raise RepoSandboxError("approved sandbox profile changed")

    executor = _wf.build_repo_repair_executor(config=config)
    if str(getattr(executor, "kind", "") or "") != requested_kind:
        raise RepoSandboxError("approved executor selection is unavailable")
    if str(binding.get("sandbox_image_digest") or "") != str(
        getattr(config, "worker_image_digest", "") or ""
    ):
        raise RepoSandboxError("approved executor image changed")
    if str(binding.get("sandbox_limits_digest") or "") != limits_digest(executor.limits):  # type: ignore[attr-defined]
        raise RepoSandboxError("approved executor limits changed")
    socket_digest = hashlib.sha256(
        str(getattr(config, "docker_socket", "") or "").encode("utf-8")
    ).hexdigest()
    if str(binding.get("sandbox_socket_digest") or "") != socket_digest:
        raise RepoSandboxError("approved executor socket changed")
    posture = binding.get("executor_posture")
    posture_digest = str(binding.get("executor_posture_digest") or "")
    if (
        not isinstance(posture, Mapping)
        or str(posture.get("kind") or "") != requested_kind
        or str(posture.get("profile") or "") != profile
        or not posture_digest
        or posture_digest != executor_posture_digest(posture)
    ):
        raise RepoSandboxError("approved executor posture changed")
    return executor



def _preflight_approved_executor_for_cleanup(
    executor: Any,
    authority: Mapping[str, Any] | None,
) -> None:
    """Recheck a selected Docker posture before touching an existing worker.

    Cleanup/recovery may proceed after an operator disables the settings
    toggle, because the already-approved job still owns an exact worker. The
    probe therefore enables only this in-memory preflight copy; it never
    authorizes a new dispatch. Legacy rows without M4 executor metadata retain
    their historical rootless cleanup path.
    """
    from src.api import workflows as _wf

    binding = dict(authority) if isinstance(authority, Mapping) else {}
    if not binding.get("executor_kind"):
        return
    kind = str(getattr(executor, "kind", "") or "")
    if kind == "local":
        return
    config = getattr(executor, "config", None)
    if config is None or not hasattr(config, "model_copy"):
        raise RepoSandboxError("approved executor preflight configuration is unavailable")
    probe_config = config.model_copy(update={"enabled": True})
    probe = _wf.build_repo_repair_executor(config=probe_config)
    preflight = probe.preflight(binding)
    if not bool(getattr(preflight, "ok", False)):
        raise RepoSandboxError(
            str(getattr(preflight, "reason", None) or "approved executor posture unavailable")
        )
    if str(getattr(preflight, "executor_kind", "") or kind) != kind:
        raise RepoSandboxError("approved executor posture kind changed")
    posture = getattr(preflight, "posture", None)
    posture = dict(posture) if isinstance(posture, Mapping) else {}
    actual_digest = str(
        getattr(preflight, "posture_digest", None)
        or executor_posture_digest(posture)
        or ""
    )
    expected_digest = str(binding.get("executor_posture_digest") or "")
    if not expected_digest or actual_digest != expected_digest:
        raise RepoSandboxError("approved executor posture changed")



async def authenticate_repo_change_operator(
    owner_session_id: str,
    *,
    owner_principal_id: str | None = None,
) -> AuthenticatedOperator:
    """Resolve a live operator for server initiated repo-change dispatch.

    Board adapters use the same session validation as the HTTP route and never
    construct a synthetic ``Request`` object.  The optional principal check
    binds the task owner to the authenticated session before any preview or
    durable admission work begins.
    """

    try:
        operator = await authenticate_session(owner_session_id, touch=False)
    except AuthFailure as exc:
        raise HTTPException(status_code=403, detail={"code": exc.code}) from exc
    if owner_principal_id is not None and str(operator.principal.principal_id) != str(owner_principal_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_owner_mismatch"})
    return operator



def _repo_change_workspace_root() -> Path:
    return Path(settings.workspace_dir).expanduser().resolve()



def _repo_change_repository_ref_for_compare(value: str) -> str:
    """Canonicalize a repository reference without probing Docker or contents."""

    workspace = _repo_change_workspace_root()
    candidate = Path(str(value or "")).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.absolute()
    try:
        candidate.relative_to(workspace)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"code": "repo_change_idempotency_conflict", "fields": ["repository_path"]}) from exc
    try:
        resolved = candidate.resolve(strict=False)
        relative = resolved.relative_to(workspace)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail={"code": "repo_change_idempotency_conflict", "fields": ["repository_path"]}) from exc
    return relative.as_posix()



def _repo_change_safe_relative(value: str, *, field_name: str) -> str:
    text = str(value or "").strip()
    path = PurePosixPath(text)
    if not text or "\x00" in text or path.is_absolute() or ".." in path.parts:
        raise HTTPException(status_code=422, detail={"code": f"{field_name}_invalid"})
    normalized = path.as_posix()
    if normalized in {"", "."} or normalized.startswith("/"):
        raise HTTPException(status_code=422, detail={"code": f"{field_name}_invalid"})
    return normalized



def _repo_change_patch_candidates(artifact_id: str) -> tuple[str, ...]:
    """Return only server-owned patch locations for either proof kind.

    Guardian patches historically use an opaque artifact id.  Repository
    repair proposals persist a digest-addressed relative artifact reference so
    the proposal resolver can bind the bytes before execution.  Accepting the
    latter here keeps the sandbox execution helper shared without turning a
    caller supplied path into authority.
    """

    value = str(artifact_id or "").strip()
    if value.startswith("artifacts/repo-repair/patch/"):
        relative = PurePosixPath(value)
        name = relative.name
        if (
            len(relative.parts) != 4
            or relative.parts[:3] != ("artifacts", "repo-repair", "patch")
            or not re.fullmatch(r"repo-repair-[0-9a-f]{32}-[0-9a-f]{64}\.diff", name)
        ):
            raise HTTPException(status_code=422, detail={"code": "patch_artifact_id_invalid"})
        return (value,)
    if not _WORKFLOW_SAFE_ARTIFACT_ID_RE.fullmatch(value):
        raise HTTPException(status_code=422, detail={"code": "patch_artifact_id_invalid"})
    return (
        f"artifacts/repo-change/{value}.patch",
        f".seraph/repo-change/artifacts/{value}.patch",
    )



def _repo_change_open_workspace_file(
    relative_path: str,
    *,
    flags: int,
    mode: int = 0o600,
    create_parents: bool = False,
) -> int:
    """Open one workspace file through no-follow directory descriptors.

    Every ancestor is opened with ``O_NOFOLLOW`` and the final file is opened
    with the same flag.  Holding the directory descriptors across the final
    open prevents a workspace symlink swap from redirecting a patch read or
    result write after a lexical containment check.
    """

    relative = PurePosixPath(str(relative_path))
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise RepoSandboxError("repository artifact path is invalid")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow | cloexec
    root = _repo_change_workspace_root()
    try:
        parent_fd = os.open(root, directory_flags)
    except OSError as exc:
        raise RepoSandboxError("repository workspace root is unavailable") from exc
    try:
        for component in relative.parts[:-1]:
            if create_parents:
                try:
                    os.mkdir(component, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
            next_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        descriptor = os.open(
            relative.parts[-1],
            flags | nofollow | cloexec,
            mode,
            dir_fd=parent_fd,
        )
        try:
            file_stat = os.fstat(descriptor)
        except OSError:
            os.close(descriptor)
            raise
        if not stat.S_ISREG(file_stat.st_mode):
            os.close(descriptor)
            raise RepoSandboxError("repository artifact is not a regular file")
        if file_stat.st_nlink != 1:
            os.close(descriptor)
            raise RepoSandboxError("repository artifact hardlink is not allowed")
        return descriptor
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise RepoSandboxError("repository artifact path contains a symlink") from exc
        raise
    finally:
        try:
            os.close(parent_fd)
        except OSError:
            pass



def _repo_change_read_patch(artifact_id: str) -> bytes:
    """Read an approved patch through a descriptor-safe workspace path."""

    candidates = _repo_change_patch_candidates(artifact_id)
    for relative in candidates:
        try:
            descriptor = _repo_change_open_workspace_file(relative, flags=os.O_RDONLY)
        except FileNotFoundError:
            continue
        except RepoSandboxError as exc:
            if "symlink" in str(exc):
                raise HTTPException(status_code=422, detail={"code": "patch_artifact_symlink"}) from exc
            if "hardlink" in str(exc):
                raise HTTPException(status_code=422, detail={"code": "patch_artifact_hardlink"}) from exc
            continue
        try:
            with os.fdopen(descriptor, "rb") as handle:
                # Read one byte beyond the fixed profile bound so an
                # oversized artifact is rejected before an unbounded
                # allocation can occur.  The same profile limit is bound into
                # the durable authority and worker input contract.
                max_patch_bytes = RepoSandboxLimits.from_settings(settings.repo_sandbox).max_patch_bytes
                payload = handle.read(max_patch_bytes + 1)
                if len(payload) > max_patch_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail={"code": "patch_artifact_too_large", "max_bytes": max_patch_bytes},
                    )
                return payload
        except OSError as exc:
            raise HTTPException(status_code=422, detail={"code": "patch_artifact_unavailable"}) from exc
    raise HTTPException(status_code=422, detail={"code": "patch_artifact_unavailable"})



def _repo_change_write_artifact(
    job_id: str,
    name: str,
    payload: bytes,
    *,
    namespace: str = "repo-change",
) -> str:
    """Write one fixed result artifact without following workspace symlinks."""

    if not re.fullmatch(r"(?:repo-change|repo-repair)-[0-9a-f]{32}", str(job_id or "")):
        raise RepoSandboxError("repository job artifact identity is invalid")
    if namespace not in {"repo-change", "repo-repair"}:
        raise RepoSandboxError("repository result artifact namespace is not allowed")
    if name not in {"manifest.json", "readback.json", "diff.patch", "pytest.stdout", "pytest.stderr", "build.stdout", "build.stderr"}:
        raise RepoSandboxError("repository result artifact name is not allowed")
    if not isinstance(payload, bytes):
        raise RepoSandboxError("repository result artifact must be bytes")
    relative = f"artifacts/{namespace}/{job_id}/{name}"
    try:
        descriptor = _repo_change_open_workspace_file(
            relative,
            flags=os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            create_parents=True,
        )
    except FileExistsError:
        existing_descriptor = _repo_change_open_workspace_file(relative, flags=os.O_RDONLY)
        try:
            metadata = os.fstat(existing_descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_mode & 0o077
                or metadata.st_uid != os.getuid()
                or metadata.st_nlink != 1
            ):
                raise RepoSandboxError("repository result artifact permissions are unsafe")
            maximum = RepoSandboxLimits.from_settings(settings.repo_sandbox).max_output_bytes
            with os.fdopen(existing_descriptor, "rb") as handle:
                existing_descriptor = -1
                existing = handle.read(maximum + 1)
            if len(existing) > maximum:
                raise RepoSandboxError("repository result artifact exceeds its fixed bound")
            if existing != payload:
                raise RepoSandboxError("repository result artifact collision")
            return relative
        finally:
            if existing_descriptor >= 0:
                os.close(existing_descriptor)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_mode & 0o077
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
        ):
            raise RepoSandboxError("repository result artifact permissions are unsafe")
        os.ftruncate(descriptor, 0)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise RepoSandboxError("repository result artifact write failed") from exc
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
    return relative



def _repo_change_verify_persisted_artifact(relative_path: str) -> str:
    """Hash the reopened, no-follow persisted result before success receipt."""

    descriptor = _repo_change_open_workspace_file(relative_path, flags=os.O_RDONLY)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_mode & 0o077
            or metadata.st_uid != os.getuid()
            or metadata.st_nlink != 1
        ):
            raise RepoSandboxError("repository result artifact permissions are unsafe")
        maximum = RepoSandboxLimits.from_settings(settings.repo_sandbox).max_output_bytes
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            payload = handle.read(maximum + 1)
        if len(payload) > maximum:
            raise RepoSandboxError("repository result artifact exceeds its fixed bound")
        return hashlib.sha256(payload).hexdigest()
    except OSError as exc:
        raise RepoSandboxError("repository result artifact readback failed") from exc
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass



def _repo_change_track_sandbox_call(job_id: str, callable_obj: Any, *args: Any, **kwargs: Any) -> asyncio.Task[Any]:
    """Keep a cancelled caller's worker thread addressable until it settles."""
    from src.api import workflows as _wf

    task = asyncio.create_task(asyncio.to_thread(callable_obj, *args, **kwargs))
    _wf._REPO_CHANGE_INFLIGHT_TASKS[job_id] = task

    def _forget(done: asyncio.Task[Any]) -> None:
        if _wf._REPO_CHANGE_INFLIGHT_TASKS.get(job_id) is done:
            _wf._REPO_CHANGE_INFLIGHT_TASKS.pop(job_id, None)
        try:
            done.exception()
        except BaseException:
            pass

    task.add_done_callback(_forget)
    return task



async def _repo_change_settle_cancelled_sandbox(
    *,
    job_id: str,
    owner: str,
    fencing_token: int,
    task: asyncio.Task[Any] | None,
    recovered: bool = False,
) -> dict[str, Any]:
    """Settle coroutine cancellation without losing the sandbox thread."""
    from src.api import workflows as _wf

    settlement_error = False
    try:
        latest = await _wf.durable_job_repository.get_job(job_id)
    except BaseException:
        # Cancellation must remain operator-visible even when the durable read
        # is itself interrupted or temporarily unavailable.  Keep the worker
        # task addressable and never claim that a terminal receipt was written.
        latest = {}
        settlement_error = True
    latest = _raw if isinstance(_raw := latest, dict) else {}
    status = str(latest.get("status") or "")
    if not settlement_error and status not in {"cancelled", "unknown_external_effect", "cost_liability", "succeeded", "failed", "blocked"}:
        dispatch_reserved = _repo_change_dispatch_reserved(latest)
        target_status = "unknown_external_effect" if dispatch_reserved else "cancelled"
        reason = "cancelled_after_dispatch" if dispatch_reserved else "cancelled_before_dispatch"
        result = {
            "learning": "no_learning",
            "memory_status": "no_learning",
            "reason_code": reason,
            "recovered": recovered,
            "dispatch_reserved": dispatch_reserved,
            "operator_action": "reconcile_or_cancel" if dispatch_reserved else "none",
            "thread_tracked": True,
        }
        try:
            latest = await _wf.durable_job_repository.transition_job(
                job_id,
                target_status,
                owner=owner,
                fencing_token=fencing_token,
                expected_revision=latest.get("revision"),
                reason=reason,
                result=result,
                result_summary=(
                    "Sandbox dispatch was interrupted; reconcile the external worker before retry."
                    if dispatch_reserved
                    else "Sandbox cancellation was recorded before external dispatch."
                ),
            )
            status = str(latest.get("status") or target_status)
        except BaseException:
            settlement_error = True
            try:
                refreshed = await _wf.durable_job_repository.get_job(job_id)
            except BaseException:
                refreshed = None
            latest = refreshed if isinstance(refreshed, dict) else latest
            status = str(latest.get("status") or "unknown_external_effect")

    # Give a cooperative worker a short bounded opportunity to settle.  The
    # task remains in _REPO_CHANGE_INFLIGHT_TASKS when the deadline is reached,
    # so a cancelled request never silently forgets a live Docker thread.
    timeout_seconds = 0.0
    deadline_value = latest.get("deadline_at") if isinstance(latest, dict) else None
    if deadline_value:
        try:
            deadline = datetime.fromisoformat(str(deadline_value).replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            timeout_seconds = max(0.0, min(5.0, (deadline - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError):
            timeout_seconds = 0.0
    if task is not None and timeout_seconds > 0 and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout_seconds)
        except BaseException:
            pass
    return {
        "status": status or "unknown_external_effect",
        "job_id": job_id,
        "job": latest,
        "reason_code": (
            "cancellation_settlement_unavailable"
            if settlement_error
            else ("cancelled_after_dispatch" if _repo_change_dispatch_reserved(latest) else "cancelled_before_dispatch")
        ),
        "operator_action": (
            "reconcile_or_cancel"
            if settlement_error or _repo_change_dispatch_reserved(latest)
            else "none"
        ),
        "thread_tracked": bool(task is not None and not task.done()),
        "learning": "no_learning",
        "operator_visible": True,
    }



def _repo_change_dispatch_checkpoint_envelope(
    job: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, int | None, bool]:
    """Return the dispatch payload and its server-owned checkpoint fence.

    ``record_checkpoint`` safely redacts token-shaped fields inside a payload,
    while the checkpoint receipt's top-level ``fencing_token`` is the durable
    CAS envelope written by the server.  Cancellation/recovery must use that
    envelope for the original worker fence; the public payload is only a
    structural projection.
    """

    checkpoints = job.get("checkpoints") if isinstance(job, dict) else None
    if not isinstance(checkpoints, list):
        return None, None, True
    for item in reversed(checkpoints):
        payload = item.get("payload") if isinstance(item, dict) else None
        if isinstance(payload, dict) and payload.get("phase") in {
            "docker_dispatch_reserved",
            "executor_dispatch_reserved",
        }:
            envelope_fence: int | None = None
            envelope_valid = True
            if isinstance(item, dict) and "fencing_token" in item:
                raw_fence = item.get("fencing_token")
                if type(raw_fence) is int and raw_fence > 0:
                    envelope_fence = raw_fence
                else:
                    envelope_valid = False
            return dict(payload), envelope_fence, envelope_valid
    return None, None, True



def _repo_change_dispatch_checkpoint(job: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return the latest durable executor dispatch fence payload."""

    payload, envelope_fence, envelope_valid = _repo_change_dispatch_checkpoint_envelope(job)
    if payload is None:
        return None
    if envelope_valid and envelope_fence is not None:
        payload_fence = payload.get("fencing_token")
        if payload_fence in (None, "[redacted]"):
            payload["fencing_token"] = envelope_fence
    return payload



def _repo_change_dispatch_reserved(job: dict[str, Any] | None) -> bool:
    """Return whether the durable row crossed the executor dispatch fence."""

    return _repo_change_dispatch_checkpoint(job) is not None



def _repo_change_dispatch_contract(
    job: dict[str, Any] | None,
    authority: dict[str, Any] | None,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Validate the persisted dispatch fence before adopting external work."""
    from src.api import workflows as _wf

    payload, envelope_fence, envelope_valid = _repo_change_dispatch_checkpoint_envelope(job)
    if payload is None:
        return False, "recovery_dispatch_fence_missing", None
    if not envelope_valid:
        return False, "recovery_dispatch_contract_mismatch", payload
    payload_fence = payload.get("fencing_token")
    if envelope_fence is not None:
        if payload_fence not in (None, "[redacted]") and (
            type(payload_fence) is not int or payload_fence != envelope_fence
        ):
            return False, "recovery_dispatch_contract_mismatch", payload
        payload["fencing_token"] = envelope_fence
    elif payload_fence is not None and (
        type(payload_fence) is not int or payload_fence <= 0
    ):
        return False, "recovery_dispatch_contract_mismatch", payload
    job = _raw if isinstance(_raw := job, dict) else {}
    authority = _raw if isinstance(_raw := authority, dict) else {}
    try:
        expected_base_digest = _repo_change_normalize_base_digest(authority)
    except RepoSandboxError:
        return False, "recovery_dispatch_contract_mismatch", payload
    token = _wf.RootlessDockerRepoSandbox._server_token(str(job.get("job_id") or ""))
    executor_kind = str(authority.get("executor_kind") or "docker_rootless")
    # Checkpoints written before the selectable-executor extension have no
    # discriminator.  They are historical repo-change/rootless work and must
    # remain replayable without inventing a new local authority field.
    payload_executor_kind = str(payload.get("executor_kind") or "docker_rootless")
    if payload_executor_kind != executor_kind:
        return False, "recovery_dispatch_contract_mismatch", payload
    expected = {
        "job_id": str(job.get("job_id") or ""),
        "attempt": int(job.get("attempt_count") or 0),
        "authority_digest": str(job.get("authority_digest") or ""),
        "base_digest": expected_base_digest,
    }
    if "attempt_id" in payload:
        raw_declared_authority = job.get("declared_authority")
        declared_authority = (
            raw_declared_authority
            if isinstance(raw_declared_authority, Mapping)
            else {}
        )
        expected_attempt_id = str(
            authority.get("attempt_id")
            or authority.get("work_board_attempt_id")
            or declared_authority.get("attempt_id")
            or ""
        )
        if not expected_attempt_id or payload.get("attempt_id") != expected_attempt_id:
            return False, "recovery_dispatch_contract_mismatch", payload
        try:
            if int(payload.get("fencing_token") or 0) <= 0:
                return False, "recovery_dispatch_contract_mismatch", payload
        except (TypeError, ValueError, OverflowError):
            return False, "recovery_dispatch_contract_mismatch", payload
    if "executor_kind" in payload:
        expected["executor_kind"] = executor_kind
    if executor_kind == "local":
        expected["process_group_identity"] = f"{token}-local"
    else:
        expected.update({
            "patch_sha256": str(authority.get("patch_sha256") or ""),
            "image_digest": str(authority.get("image_digest") or ""),
            "limits_digest": str(authority.get("limits_digest") or ""),
            "container_name": f"{token}-worker",
            "input_volume": f"{token}-input",
        })
    if any(payload.get(key) != value for key, value in expected.items()):
        return False, "recovery_dispatch_contract_mismatch", payload
    return True, "", payload



def _repo_change_execution_authority(
    job: Mapping[str, Any],
    dispatch_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return worker authority with the original dispatch attempt/fence.

    The durable row's current lease can be a newly reclaimed cancellation or
    recovery lease. Worker cleanup must use the accepted execution binding
    recorded at dispatch, while owner/session and current-lease checks happen
    independently before this helper is called.
    """

    raw_declared = job.get("declared_authority")
    authority = dict(
        raw_declared
        if isinstance(raw_declared, Mapping)
        else {}
    )
    payload = (
        dispatch_payload
        if isinstance(dispatch_payload, Mapping)
        else _repo_change_dispatch_checkpoint(dict(job))
    )
    if isinstance(payload, Mapping):
        attempt_id = str(payload.get("attempt_id") or "").strip()
        if attempt_id:
            authority["attempt_id"] = attempt_id
        try:
            accepted_fence = int(payload.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError):
            accepted_fence = 0
        if accepted_fence > 0:
            authority["fencing_token"] = accepted_fence
    _repo_change_normalize_base_digest(authority)
    return authority



def _repo_change_normalize_base_digest(authority: dict[str, Any]) -> str:
    """Normalize the server-owned repair base field used by the runner.

    Repair proposals call the inspected snapshot ``base_snapshot_digest``;
    the shared sandbox dispatch envelope calls the same immutable value
    ``base_digest``.  A caller or a redacted checkpoint payload must never be
    allowed to choose between two values, so an explicit disagreement fails
    closed before any cleanup or worker contact.
    """

    canonical = str(authority.get("base_snapshot_digest") or "").strip()
    alias = str(authority.get("base_digest") or "").strip()
    if canonical and alias and canonical != alias:
        raise RepoSandboxError("repository base digest authority changed")
    resolved = alias or canonical
    if resolved:
        authority["base_digest"] = resolved
    return resolved



async def _repo_change_recovery_authority(
    job: Mapping[str, Any],
    dispatch_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Rebuild the exact repair authority needed for cleanup/recovery.

    The durable admission envelope predates the inspected source packet and
    therefore may not contain the proposal's base snapshot or patch fields.
    Recovery reads the owner/job-bound immutable proposal and source packet to
    recover those fields.  It deliberately does not resolve approval expiry,
    call the model, probe an executor, or replay proposal execution: cleanup
    of an already-dispatched work item must remain possible after approval
    expiry.  The dispatch payload remains a consistency check only.
    """

    authority = _repo_change_execution_authority(job, dispatch_payload)
    if str(job.get("job_kind") or "") != "engineering.repo-repair.v1":
        return authority

    raw_owner = job.get("owner")
    owner = raw_owner if isinstance(raw_owner, Mapping) else {}
    raw_declared = job.get("declared_authority")
    declared = raw_declared if isinstance(raw_declared, Mapping) else {}
    principal_id = str(owner.get("principal_id") or declared.get("principal") or "").strip()
    session_id = str(
        job.get("session_id")
        or job.get("operator_session_id")
        or declared.get("session_id")
        or declared.get("operator_session_id")
        or ""
    ).strip()
    job_id = str(job.get("job_id") or job.get("run_identity") or "").strip()
    if not principal_id or not session_id or not job_id:
        raise RepoSandboxError("repository repair recovery authority is incomplete")

    approval_id = str(authority.get("approval_id") or declared.get("approval_id") or "").strip()
    task_id = str(declared.get("task_id") or "").strip()
    attempt_id = str(declared.get("attempt_id") or "").strip()
    async with get_session() as db:
        proposal_query = select(RepoRepairProposalRow).where(
            RepoRepairProposalRow.workflow_run_id == job_id,
            RepoRepairProposalRow.owner_principal_id == principal_id,
            RepoRepairProposalRow.owner_session_id == session_id,
        )
        if task_id:
            proposal_query = proposal_query.where(RepoRepairProposalRow.work_board_task_id == task_id)
        if attempt_id:
            proposal_query = proposal_query.where(RepoRepairProposalRow.work_board_attempt_id == attempt_id)
        if approval_id:
            proposal_query = proposal_query.where(RepoRepairProposalRow.approval_id == approval_id)
        proposals = (
            await db.execute(proposal_query.order_by(col(RepoRepairProposalRow.created_at).desc()))
        ).scalars().all()
        if len(proposals) != 1:
            raise RepoSandboxError("repository repair recovery proposal is unavailable")
        proposal = proposals[0]
        packet = (
            await db.execute(
                select(RepoRepairSourcePacketRow).where(
                    RepoRepairSourcePacketRow.id == proposal.source_packet_id,
                    RepoRepairSourcePacketRow.workflow_run_id == job_id,
                    RepoRepairSourcePacketRow.owner_principal_id == principal_id,
                    RepoRepairSourcePacketRow.owner_session_id == session_id,
                    RepoRepairSourcePacketRow.work_board_task_id == proposal.work_board_task_id,
                    RepoRepairSourcePacketRow.work_board_attempt_id == proposal.work_board_attempt_id,
                )
            )
        ).scalar_one_or_none()
        if packet is None:
            raise RepoSandboxError("repository repair recovery source binding is unavailable")
        db.expunge(proposal)
        db.expunge(packet)

    if str(proposal.status or "") not in {"approved", "consumed", "execution_failed", "blocked"}:
        raise RepoSandboxError("repository repair recovery proposal is not executable")
    if (
        str(packet.state or "") != "verified"
        or
        str(packet.base_snapshot_digest or "") != str(proposal.base_snapshot_digest or "")
        or str(packet.source_manifest_digest or "") != str(proposal.source_digest or "")
    ):
        raise RepoSandboxError("repository repair recovery source binding changed")
    if (
        str(proposal.owner_principal_id) != principal_id
        or str(proposal.owner_session_id) != session_id
        or str(proposal.workflow_run_id) != job_id
        or str(proposal.goal_id or "") != str(job.get("goal_id") or declared.get("goal_id") or "")
        or int(proposal.goal_revision or 0) != int(job.get("goal_revision") or declared.get("goal_revision") or 0)
    ):
        raise RepoSandboxError("repository repair recovery authority binding changed")
    for authority_key, proposal_key in (
        ("task_id", "work_board_task_id"),
        ("attempt_id", "work_board_attempt_id"),
    ):
        declared_value = str(declared.get(authority_key) or "").strip()
        if declared_value and declared_value != str(getattr(proposal, proposal_key) or ""):
            raise RepoSandboxError("repository repair recovery attempt binding changed")

    try:
        from src.workflows.repo_repair import _proposal_authority_payload

        canonical = _proposal_authority_payload(proposal)
    except Exception as exc:
        raise RepoSandboxError("repository repair recovery proposal authority is invalid") from exc
    canonical["base_digest"] = str(proposal.base_snapshot_digest or "")
    # The immutable proposal uses descriptive selector names while the shared
    # runner consumes the legacy execution names.  Keep both server-derived;
    # never fill these from the redacted dispatch payload.
    for canonical_key, runner_key in (
        ("sandbox_profile", "profile"),
        ("sandbox_image_digest", "image_digest"),
        ("sandbox_limits_digest", "limits_digest"),
    ):
        value = str(canonical.get(canonical_key) or "")
        if value:
            canonical[runner_key] = value
    for key, value in canonical.items():
        if value in (None, "", [], {}):
            continue
        existing = authority.get(key)
        if existing not in (None, "", [], {}) and existing != value:
            raise RepoSandboxError("repository repair recovery authority changed")
        authority[key] = value
    _repo_change_normalize_base_digest(authority)
    return authority



def _repo_change_error_code(exc: BaseException) -> str:
    """Project execution exceptions to bounded operator reason codes."""

    if isinstance(exc, RepoSandboxError) and (
        str(exc) == "output_lost"
        or (exc.phase == "output_exported" and exc.terminal_status == "failed")
    ):
        return "output_lost"
    from src.execution.repo_sandbox import RepositoryCapabilityRefused
    if isinstance(exc, RepositoryCapabilityRefused):
        # #1328: the repository seam refused the launch before any container existed.
        return RepositoryCapabilityRefused.code
    if isinstance(exc, RepoSandboxError):
        return "repo_sandbox_execution_failed"
    return "repo_change_execution_error"



def _repo_change_execution_failure_status(exc: BaseException, authority: Mapping[str, Any]) -> str:
    """Keep selected Node cleanup uncertainty visible; preserve legacy mapping."""
    if isinstance(exc, RepoSandboxError):
        if authority.get("sandbox_profile") == "repo-node24-npm-v1" and exc.terminal_status == "unknown_external_effect":
            return "unknown_external_effect"
        if exc.terminal_status == "failed":
            return "failed"
    return "blocked"



def _repo_change_patch_error_code(exc: BaseException) -> str:
    """Return a bounded reason code for an approved patch read failure."""

    if isinstance(exc, RepoSandboxError) and str(exc) == "patch_digest_changed":
        return "patch_digest_changed"
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            code = detail.get("code")
            if isinstance(code, str) and code.startswith("patch_artifact_"):
                return code[:80]
    return "patch_artifact_unavailable"



def _repo_change_terminal_action(status: str) -> str:
    if status in {"unknown_external_effect", "cost_liability"}:
        return "reconcile_or_cancel"
    if status in {"failed", "blocked"}:
        return "retry_or_cancel"
    return "none"



def _repo_change_cleanup_proven(cleanup: Any) -> bool:
    """Require an explicit cleanup proof before projecting cancellation."""

    return bool(
        isinstance(cleanup, dict)
        and cleanup.get("cleanup_proven") is True
        and str(cleanup.get("status") or "") in {"cancelled", "cleanup_verified"}
    )



async def _repo_change_reserve_cancel_cleanup(
    job: Mapping[str, Any],
    *,
    reason: str,
    expected_owner: str | None = None,
    expected_fencing_token: int | None = None,
) -> dict[str, Any]:
    """Reserve cancellation before touching an externally dispatched worker."""
    from src.api import workflows as _wf

    job_id = str(job.get("job_id") or "")
    status = str(job.get("status") or "")
    if status == "unknown_external_effect":
        return dict(job)
    raw_lease = job.get("lease")
    lease = raw_lease if isinstance(raw_lease, Mapping) else {}
    owner = str(lease.get("owner") or "") or None
    try:
        fencing_token = int(lease.get("fencing_token") or 0) or None
    except (TypeError, ValueError, OverflowError):
        fencing_token = None
    if expected_owner is not None and owner != str(expected_owner):
        raise DurableJobLeaseError("repository cancellation lease owner changed")
    if expected_fencing_token is not None and fencing_token != int(expected_fencing_token):
        raise DurableJobLeaseError("repository cancellation fencing token changed")
    reserved = await _wf.durable_job_repository.transition_job(
        job_id,
        "unknown_external_effect",
        owner=owner,
        fencing_token=fencing_token,
        expected_revision=job.get("revision"),
        reason="cancel_cleanup_pending",
        result={
            "learning": "no_learning",
            "memory_status": "no_learning",
            "cancellation_pending": True,
            "operator_action": "reconcile_or_cancel",
            "requested_reason": reason,
        },
    )
    return reserved



async def _repo_change_record_cancel_cleanup(
    job: Mapping[str, Any],
    *,
    cleanup: Mapping[str, Any],
) -> dict[str, Any]:
    """Retain an unproven cancellation receipt on the reserved root."""
    from src.api import workflows as _wf

    raw_owner = job.get("owner")
    owner = raw_owner if isinstance(raw_owner, Mapping) else {}
    return await _wf.durable_job_repository.record_recovery_checkpoint(
        str(job.get("job_id") or ""),
        owner_kind=str(owner.get("kind") or "user"),
        owner_principal_id=str(owner.get("principal_id") or ""),
        checkpoint_id=f"repo-change-cancel-cleanup:{job.get('job_id')}",
        state={"phase": "cancel_cleanup", "status": "unknown_external_effect"},
        checkpoint_payload={
            "kind": "repo_change_cancel_cleanup",
            "status": "unknown_external_effect",
            "cleanup": dict(cleanup),
            "operator_action": "reconcile_or_cancel",
        },
        expected_revision=int(job.get("revision") or 0),
    )



async def _repo_change_settle_reserved_cancel(
    reserved: Mapping[str, Any],
    *,
    cleanup: Mapping[str, Any],
    reason: str,
) -> dict[str, Any]:
    """Finish a cancellation that already owns the durable no-retry fence."""
    from src.api import workflows as _wf

    job_id = str(reserved.get("job_id") or "")
    latest = await _wf.durable_job_repository.get_job(job_id) or dict(reserved)
    latest_status = str(latest.get("status") or "")
    if latest_status != "unknown_external_effect":
        if latest_status in {"cancelled", "succeeded", "failed", "blocked", "cost_liability"}:
            return {
                "status": latest_status,
                "job": latest,
                "cleanup": dict(cleanup),
                "operator_action": _repo_change_terminal_action(latest_status),
                "learning": "no_learning",
            }
        # The reservation disappeared or was replaced while external cleanup
        # was in flight.  Never adopt that row's lease; retain an operator
        # visible unknown outcome for explicit reconciliation.
        return {
            "status": "unknown_external_effect",
            "durable_status": latest_status,
            "job": latest,
            "cleanup": dict(cleanup),
            "operator_action": "reconcile_or_cancel",
            "learning": "no_learning",
        }
    cleanup_proven = _repo_change_cleanup_proven(cleanup)
    if cleanup_proven:
        settled = await _wf.durable_job_repository.transition_job(
            job_id,
            "cancelled",
            expected_revision=latest.get("revision"),
            reason=reason,
            result={
                "learning": "no_learning",
                "memory_status": "no_learning",
                "cleanup": dict(cleanup),
                "cleanup_proven": True,
                "operator_action": "none",
            },
        )
        return {
            "status": settled.get("status"),
            "job": settled,
            "cleanup": dict(cleanup),
            "operator_action": "none",
        }
    try:
        retained = await _repo_change_record_cancel_cleanup(latest, cleanup=cleanup)
    except Exception:
        retained = latest
    return {
        "status": "unknown_external_effect",
        "job": retained,
        "cleanup": dict(cleanup),
        "operator_action": "reconcile_or_cancel",
        "learning": "no_learning",
    }



async def _repo_change_patch_read_blocked(
    *,
    job_id: str,
    owner: str,
    fencing_token: int,
    revision: int,
    exc: BaseException,
    authority: Mapping[str, Any] | None = None,
    recovered: bool = False,
) -> dict[str, Any]:
    """Persist an operator-visible block when an approved patch cannot be read.

    Patch resolution happens after admission and approval in both the normal
    and restart paths.  Letting that read exception escape leaves the durable
    row running even though no worker can be dispatched, so this helper owns
    the terminal-to-recovery transition and its bounded operator receipt.
    """
    from src.api import workflows as _wf

    error_code = _repo_change_patch_error_code(exc)
    latest = await _wf.durable_job_repository.get_job(job_id)
    latest = _raw if isinstance(_raw := latest, dict) else {}
    latest_status = str(latest.get("status") or "")
    if latest_status in {
        "cancelled",
        "unknown_external_effect",
        "succeeded",
        "failed",
        "blocked",
        "cost_liability",
    }:
        return {
            "status": latest_status,
            "job_id": job_id,
            "job": latest,
            "reason_code": error_code,
            "operator_action": _repo_change_terminal_action(latest_status),
            "learning": "no_learning",
            "operator_visible": True,
        }
    latest_lease = _raw if isinstance(_raw := latest.get("lease"), dict) else {}
    try:
        live_fence = int(latest_lease.get("fencing_token") or 0)
    except (TypeError, ValueError, OverflowError):
        live_fence = -1
    # This helper is called by the executor that held the original claim.  A
    # successor lease must never be borrowed to finalize the old executor's
    # patch-read failure; leave the row for bounded reconciliation instead.
    if (
        latest_status != "running"
        or str(latest_lease.get("owner") or "") != str(owner)
        or live_fence != int(fencing_token)
    ):
        return {
            "status": "unknown_external_effect",
            "job_id": job_id,
            "job": latest,
            "reason_code": "repository_recovery_lease_changed",
            "operator_action": "reconcile_or_cancel",
            "learning": "no_learning",
            "operator_visible": True,
        }
    transition_owner = str(owner)
    transition_fence = int(fencing_token)
    transition_revision = int(latest.get("revision") or revision)
    cleanup: dict[str, Any] | None = None
    cleanup_reserved = False
    if _repo_change_dispatch_reserved(latest):
        # The patch reader is an expired/restarted executor.  Reserve the
        # durable root before touching Docker so a successor cannot claim the
        # same job while this stale process is deleting its worker.
        try:
            reserved = await _repo_change_reserve_cancel_cleanup(
                latest,
                reason=error_code,
                expected_owner=transition_owner,
                expected_fencing_token=transition_fence,
            )
        except (DurableJobError, OSError, ValueError) as reserve_exc:
            refreshed = await _wf.durable_job_repository.get_job(job_id) or latest
            return {
                "status": "unknown_external_effect",
                "job_id": job_id,
                "job": refreshed,
                "reason_code": "repository_recovery_lease_changed",
                "operator_action": "reconcile_or_cancel",
                "error_type": type(reserve_exc).__name__,
                "learning": "no_learning",
                "operator_visible": True,
            }
        latest = reserved
        transition_revision = int(latest.get("revision") or transition_revision)
        cleanup_reserved = True
        dispatch_payload = _repo_change_dispatch_checkpoint(latest)
        try:
            execution_authority = await _repo_change_recovery_authority(latest, dispatch_payload)
            if authority:
                execution_authority.update(dict(authority))
                _repo_change_normalize_base_digest(execution_authority)
            executor = _build_repo_repair_executor_for_authority(execution_authority)
            await asyncio.to_thread(
                _preflight_approved_executor_for_cleanup,
                executor,
                execution_authority,
            )
            if str(getattr(executor, "kind", "") or "") == "local":
                cleanup = await asyncio.to_thread(
                    executor.cancel,
                    job_id=job_id,
                    authority=execution_authority,
                )
            else:
                token = _wf.RootlessDockerRepoSandbox._server_token(job_id)
                cleanup = await asyncio.to_thread(
                    executor.cancel,
                    container_name=str((dispatch_payload or {}).get("container_name") or f"{token}-worker"),
                    additional_container_names=(f"{token}-loader",),
                    input_volume=str((dispatch_payload or {}).get("input_volume") or f"{token}-input"),
                )
        except (OSError, RepoSandboxError, ValueError) as cleanup_exc:
            cleanup = {
                "status": "unknown_external_effect",
                "reason": "cleanup_unproven",
                "error": type(cleanup_exc).__name__,
            }
    cleanup_proven = _repo_change_cleanup_proven(cleanup)
    transition_status = "blocked" if cleanup is None or cleanup_proven else "unknown_external_effect"
    result = {
        "learning": "no_learning",
        "memory_status": "no_learning",
        "reason_code": error_code,
        "phase": "approved_patch_read",
        "recovery_action": "create_fresh_preview_and_approval",
        "recovered": recovered,
        "cleanup": cleanup,
        "cleanup_proven": cleanup_proven,
        "operator_action": "retry_or_cancel" if transition_status == "blocked" else "reconcile_or_cancel",
    }
    if cleanup_reserved:
        # The reservation intentionally clears the lease.  Settle only from
        # that same unknown row; never write a blocked terminal state with the
        # stale executor's owner/fence.
        if cleanup_proven:
            try:
                reserved_latest = await _wf.durable_job_repository.get_job(job_id) or latest
                blocked = await _wf.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    expected_revision=reserved_latest.get("revision"),
                    reason=error_code,
                    result=result,
                    result_summary="Approved patch artifact could not be read after verified worker cleanup; create a fresh preview or cancel the job.",
                )
            except Exception as settle_exc:
                refreshed = await _wf.durable_job_repository.get_job(job_id) or latest
                return {
                    "status": "unknown_external_effect",
                    "job_id": job_id,
                    "job": refreshed,
                    "reason_code": "repository_recovery_cleanup_settlement_unavailable",
                    "operator_action": "reconcile_or_cancel",
                    "error_type": type(settle_exc).__name__,
                    "learning": "no_learning",
                    "operator_visible": True,
                }
            return {
                "status": "blocked",
                "job_id": job_id,
                "job": blocked,
                "reason_code": error_code,
                "operator_action": "retry_or_cancel",
                "learning": "no_learning",
                "operator_visible": True,
            }
        try:
            retained = await _repo_change_record_cancel_cleanup(latest, cleanup=cleanup or {})
        except Exception:
            retained = latest
        return {
            "status": "unknown_external_effect",
            "job_id": job_id,
            "job": retained,
            "reason_code": error_code,
            "operator_action": "reconcile_or_cancel",
            "learning": "no_learning",
            "operator_visible": True,
        }
    blocked = await _wf.durable_job_repository.transition_job(
        job_id,
        transition_status,
        owner=transition_owner,
        fencing_token=transition_fence,
        expected_revision=transition_revision,
        reason=error_code,
        result=result,
        result_summary=(
            "Approved patch artifact could not be read after verified worker cleanup; create a fresh preview or cancel the job."
            if transition_status == "blocked"
            else "Approved patch artifact could not be read and worker cleanup is unproven; reconcile before retry."
        ),
    )
    return {
        "status": transition_status,
        "job_id": job_id,
        "job": blocked,
        "reason_code": error_code,
        "operator_action": "retry_or_cancel" if transition_status == "blocked" else "reconcile_or_cancel",
        "learning": "no_learning",
        "operator_visible": True,
    }



async def _record_repo_change_goal_outcome(
    *,
    job: dict[str, Any],
    authority: dict[str, Any],
    artifact_ref: str,
    recovered: bool = False,
) -> GoalOutcomeReceipt:
    """Write the canonical no-learning goal outcome after verified readback."""
    from src.api import workflows as _wf

    job_id = str(job.get("job_id") or "")
    candidate_id = str(authority.get("candidate_id") or job.get("candidate_id") or "")
    goal_id = str(job.get("goal_id") or "")
    goal_revision = int(job.get("goal_revision") or 0)
    if not candidate_id or not goal_id or goal_revision < 1:
        raise ValueError("repo-change goal outcome binding is incomplete")
    inputs = {
        "job_id": job_id,
        "base_digest": _repo_change_normalize_base_digest(authority),
        "patch_sha256": str(authority.get("patch_sha256") or ""),
    }
    dedupe_key = f"repo-change-outcome:{job_id}"
    evidence_refs = _safe_evidence_refs(
        *(authority.get("evidence_refs") or []),
        f"repo-change-job:{job_id}",
        f"artifact:{artifact_ref}",
    )
    candidate = GoalCandidateDecision(
        candidate_id=candidate_id,
        dedupe_key=dedupe_key,
        goal_id=goal_id,
        goal_revision=goal_revision,
        action=GoalCandidateAction.act,
        reason="repo_change_readback_verified",
        evidence_refs=list(evidence_refs),
        capability_id=_REPO_CHANGE_JOB_KIND,
        capability_version=_REPO_CHANGE_CAPABILITY_VERSION,
        inputs=inputs,
        expected_outcome="bounded repository change completed with verified readback",
    )
    receipt = GoalOutcomeReceipt(
        receipt_type="outcome",
        outcome_id="out_" + hashlib.sha256(
            f"{dedupe_key}:succeeded:{artifact_ref}".encode("utf-8")
        ).hexdigest()[:24],
        candidate_id=candidate_id,
        dedupe_key=dedupe_key,
        decision_input_digest=hashlib.sha256(
            json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        goal_id=goal_id,
        goal_revision=goal_revision,
        execution_status="succeeded",
        verification="passed",
        usefulness="unknown",
        learning="no_learning",
        artifact_ref=artifact_ref,
        evidence_refs=list(evidence_refs),
        reason="repo_change_readback_verified_recovered" if recovered else "repo_change_readback_verified",
    )
    await _wf._persist_receipt_compat(
        event_type=_OUTCOME_EVENT,
        summary=f"Goal candidate {candidate_id} repository outcome recorded",
        details=_outcome_receipt_details(receipt, capability_id=_REPO_CHANGE_JOB_KIND),
        candidate=candidate,
        goal=None,
    )
    return receipt



async def _repo_change_local_finalize_pending(
    *,
    job_id: str,
    owner: str,
    fencing_token: int,
    revision: int,
    retry: bool = False,
    recovered: bool = False,
    error_type: str = "Exception",
) -> dict[str, Any]:
    """Leave a durable blocked receipt when local result finalization fails."""
    from src.api import workflows as _wf

    latest = await _wf.durable_job_repository.get_job(job_id)
    if latest is not None and str(latest.get("status") or "") in {
        "cancelled", "unknown_external_effect", "succeeded", "failed",
    }:
        status = str(latest.get("status"))
        return {
            "status": status,
            "job_id": job_id,
            "job": latest,
            "operator_action": "reconcile_or_cancel" if status == "unknown_external_effect" else "none",
            "learning": "no_learning",
        }
    if latest is not None:
        raw_live_lease = latest.get("lease")
        live_lease = raw_live_lease if isinstance(raw_live_lease, Mapping) else {}
        try:
            live_fence = int(live_lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError):
            live_fence = -1
        if str(live_lease.get("owner") or "") != str(owner) or live_fence != int(fencing_token):
            return {
                "status": "unknown_external_effect",
                "job_id": job_id,
                "job": latest,
                "reason_code": "repository_execution_lease_changed",
                "operator_action": "reconcile_or_cancel",
                "learning": "no_learning",
                "operator_visible": True,
            }
    current_revision = int((latest or {}).get("revision") or revision)
    try:
        blocked = await _wf.durable_job_repository.transition_job(
            job_id,
            "blocked",
            # Keep the caller's original fence.  Never adopt a newer lease
            # merely because local finalization failed after a race.
            owner=owner,
            fencing_token=fencing_token,
            expected_revision=current_revision,
            reason="local_finalize_pending",
            result={
                "reason_code": "local_finalize_pending",
                "recovery_action": "local_finalize",
                "error_type": str(error_type or "Exception")[:80],
                "learning": "no_learning",
                "memory_status": "no_learning",
                "retry": retry,
                "recovered": recovered,
            },
            result_summary="Execution completed but local artifact/readback finalization needs operator recovery.",
        )
        return {
            "status": "blocked",
            "job_id": job_id,
            "job": blocked,
            "reason_code": "local_finalize_pending",
            "operator_action": "local_finalize",
            "learning": "no_learning",
            "operator_visible": True,
        }
    except Exception:
        latest_after_error = await _wf.durable_job_repository.get_job(job_id)
        return {
            "status": "blocked",
            "job_id": job_id,
            "job": latest_after_error or latest,
            "reason_code": "local_finalize_pending",
            "operator_action": "local_finalize",
            "learning": "no_learning",
            "operator_visible": True,
        }



async def _repo_change_reconcile_verified_local_result(
    *,
    job: dict[str, Any],
    authority: dict[str, Any],
) -> dict[str, Any] | None:
    """Finalize a verified local result before attempting worker adoption."""
    from src.api import workflows as _wf

    job_id = str(job.get("job_id") or "")
    if not job_id:
        return None
    expected_path = f"artifacts/repo-change/{job_id}/readback.json"
    effects = _raw if isinstance(_raw := job.get("effects"), list) else []
    readback = next(
        (
            item
            for item in reversed(effects)
            if isinstance(item, dict)
            and str(item.get("receipt_kind") or "") == "readback"
            and str(item.get("status") or "") == "succeeded"
            and str(item.get("target_path") or "") == expected_path
            and isinstance(item.get("details"), dict)
            and item["details"].get("verified") is True
        ),
        None,
    )
    if readback is None:
        return None
    expected_digest = str(readback.get("content_sha256") or readback.get("target_digest") or "")
    if not expected_digest:
        return None
    try:
        # Restart adoption must apply the same private owner/mode/link checks
        # as the normal success path.  A matching digest alone cannot prove
        # that a readback file remained private after the original worker
        # wrote it.
        actual_digest = _wf._repo_change_verify_persisted_artifact(expected_path)
    except (OSError, RepoSandboxError, ValueError):
        return None
    if actual_digest != expected_digest:
        return None
    current = await _wf.durable_job_repository.get_job(job_id) or job
    if str(current.get("status") or "") == "succeeded":
        return {"status": "succeeded", "job": current, "recovery": "local_finalize_already_complete"}
    if str(current.get("status") or "") == "running":
        try:
            current = await _wf.durable_job_repository.recover_stale_job(job_id)
        except (DurableJobError, ValueError):
            return None
    if str(current.get("status") or "") not in {"blocked", "failed"}:
        return None
    try:
        await _record_repo_change_goal_outcome(
            job=current,
            authority=authority,
            artifact_ref=expected_path,
            recovered=True,
        )
        finalized = await _wf.durable_job_repository.finalize_reconciled_job(
            job_id,
            owner_kind=str(current.get("owner", {}).get("kind") or "user"),
            owner_principal_id=str(current.get("owner", {}).get("principal_id") or ""),
            expected_revision=current.get("revision"),
            result={
                "readback_path": expected_path,
                "learning": "no_learning",
                "recovery": "local_finalize_reconciled",
            },
            result_summary="Verified local readback finalized after worker cleanup.",
        )
    except (DurableJobError, DurableJobTransitionError, ValueError):
        return None
    return {
        "status": "succeeded",
        "job": finalized,
        "recovery": "local_finalize_reconciled",
        "readback_path": expected_path,
        "learning": "no_learning",
    }



def _repo_change_patch_path(artifact_id: str) -> Path:
    candidates = _repo_change_patch_candidates(artifact_id)
    root = _repo_change_workspace_root()
    for relative in candidates:
        candidate = root / relative
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"code": "patch_artifact_outside_workspace"}) from exc
        current = candidate
        while current != root:
            if current.is_symlink():
                raise HTTPException(status_code=422, detail={"code": "patch_artifact_symlink"})
            current = current.parent
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"code": "patch_artifact_outside_workspace"}) from exc
        if not resolved.is_file() or resolved.is_symlink():
            raise HTTPException(status_code=422, detail={"code": "patch_artifact_unavailable"})
        try:
            if resolved.stat().st_nlink != 1:
                raise HTTPException(status_code=422, detail={"code": "patch_artifact_hardlink"})
        except OSError as exc:
            raise HTTPException(status_code=422, detail={"code": "patch_artifact_unavailable"}) from exc
        return resolved
    raise HTTPException(status_code=422, detail={"code": "patch_artifact_unavailable"})



def _repo_change_job_id(principal_id: str, idempotency_key: str) -> str:
    digest = hashlib.sha256(
        f"{_REPO_CHANGE_JOB_KIND}\0{principal_id}\0{idempotency_key}".encode("utf-8")
    ).hexdigest()[:32]
    return f"repo-change-{digest}"



def _repo_change_candidate_plan_matches(watch: Any, packet: Any) -> bool:
    """Require the packet proof and active watch to share one plan revision."""

    return int(getattr(watch, "plan_revision", 0) or 0) == int(getattr(packet, "plan_revision", 0) or 0)



def _validate_repo_test_args(test_args: tuple[str, ...], allowed_paths: tuple[str, ...]) -> tuple[str, ...]:
    accepted_flags = {"pytest", "-q", "-x", "--maxfail=1", "--disable-warnings"}
    allowed = set(allowed_paths)
    if not test_args or len(test_args) > 16:
        raise HTTPException(status_code=422, detail={"code": "test_args_invalid"})
    normalized: list[str] = []
    named_path = False
    for value in test_args:
        item = str(value).strip()
        if not item or len(item.encode("utf-8")) > 4096:
            raise HTTPException(status_code=422, detail={"code": "test_args_invalid"})
        if item in accepted_flags:
            if item != "pytest":
                normalized.append(item)
            continue
        path = _repo_change_safe_relative(item, field_name="test_arg")
        if path not in allowed:
            raise HTTPException(status_code=422, detail={"code": "test_arg_outside_allowed_paths"})
        named_path = True
        normalized.append(path)
    if not named_path:
        raise HTTPException(status_code=422, detail={"code": "test_path_required"})
    if sum(len(item.encode("utf-8")) for item in normalized) > 64 * 1024:
        raise HTTPException(status_code=422, detail={"code": "test_args_invalid"})
    return tuple(normalized)



async def _resolve_repo_change_candidate(
    *,
    candidate_id: str,
    goal_id: str,
    goal_revision: int,
    owner_principal_id: str,
    owner_session_id: str,
    evidence_refs: list[str],
) -> dict[str, Any]:
    """Resolve the M1 proof used by repository execution.

    The request may name a candidate, but it cannot manufacture the authority
    chain.  A successful, owner-bound M1 packet is the canonical candidate
    proof for this capability; all execution bindings are derived from it.
    """
    async with get_session() as db:
        goal = (await db.execute(select(Goal).where(Goal.id == goal_id))).scalars().first()
        if goal is None or str(goal.owner_principal_id or "") != owner_principal_id or str(goal.owner_session_id or "") != owner_session_id:
            raise HTTPException(status_code=404, detail={"code": "goal_not_owned"})
        if int(goal.revision or 0) != int(goal_revision) or str(getattr(goal.status, "value", goal.status) or "") != "active":
            raise HTTPException(status_code=409, detail={"code": "goal_revision_stale"})
        packet = (
            await db.execute(
                select(GuardianDecisionPacket).where(
                    GuardianDecisionPacket.id == candidate_id,
                    GuardianDecisionPacket.goal_id == goal_id,
                    GuardianDecisionPacket.goal_revision == goal_revision,
                    GuardianDecisionPacket.status == "succeeded",
                    GuardianDecisionPacket.verification_status == "passed",
                )
            )
        ).scalars().first()
        if packet is None:
            raise HTTPException(status_code=409, detail={"code": "m1_candidate_proof_required"})
        watch = (
            await db.execute(
                select(GuardianSourceWatch).where(
                    GuardianSourceWatch.id == packet.source_watch_id,
                    GuardianSourceWatch.owner_principal_id == owner_principal_id,
                    GuardianSourceWatch.goal_id == goal_id,
                    GuardianSourceWatch.state == "active",
                )
            )
        ).scalars().first()
        if (
            watch is None
            or int(watch.goal_revision or 0) != int(goal_revision)
            or not _repo_change_candidate_plan_matches(watch, packet)
            or not packet.dossier_artifact_id
            or not packet.dossier_sha256
        ):
            raise HTTPException(status_code=409, detail={"code": "m1_candidate_proof_stale"})
        canonical_refs = {
            f"guardian-packet:{packet.id}",
            str(packet.id),
            str(packet.dossier_artifact_id),
        }
        supplied = {str(item).strip() for item in evidence_refs if str(item).strip()}
        if supplied and not supplied.intersection(canonical_refs):
            raise HTTPException(status_code=409, detail={"code": "m1_evidence_binding_mismatch"})
        return {
            "source_watch_id": packet.source_watch_id,
            "source_watch_job_id": packet.run_identity,
            "source_packet_id": packet.id,
            "source_plan_revision": int(packet.plan_revision),
            "dossier_artifact_id": str(packet.dossier_artifact_id),
            "dossier_sha256": str(packet.dossier_sha256),
            "evidence_refs": sorted(canonical_refs),
        }



def _repo_change_dispatch_payload(
    *,
    current: dict[str, Any],
    claimed: dict[str, Any],
    authority: dict[str, Any],
    retry: bool,
) -> dict[str, Any]:
    """Build the dispatch fence from the post-claim durable job identity."""
    from src.api import workflows as _wf

    job_id = str(current["job_id"])
    dispatch_token = _wf.RootlessDockerRepoSandbox._server_token(job_id)
    executor_kind = str(authority.get("executor_kind") or "docker_rootless")
    dispatch_phase = "executor_dispatch_reserved" if executor_kind == "local" else "docker_dispatch_reserved"
    payload = {
        "phase": dispatch_phase,
        "job_id": job_id,
        "attempt": int(claimed.get("attempt_count") or 0),
        "authority_digest": str(current.get("authority_digest") or ""),
        "base_digest": _repo_change_normalize_base_digest(authority),
        "retry": retry,
        "executor_kind": executor_kind,
    }
    # Cancellation and restart reconciliation must target the exact accepted
    # worker attempt. A later cancellation lease is an ownership check only;
    # it cannot authorize a different child fence.
    raw_claimed_decl = claimed.get("declared_authority")
    claimed_decl = raw_claimed_decl if isinstance(raw_claimed_decl, Mapping) else {}
    accepted_attempt_id = str(
        authority.get("attempt_id")
        or authority.get("work_board_attempt_id")
        or claimed_decl.get("attempt_id")
        or ""
    ).strip()
    if accepted_attempt_id:
        payload["attempt_id"] = accepted_attempt_id
    try:
        accepted_fence = int((claimed.get("lease") or {}).get("fencing_token") or 0)
    except (TypeError, ValueError, OverflowError):
        accepted_fence = 0
    if accepted_fence > 0:
        payload["fencing_token"] = accepted_fence
    if executor_kind == "local":
        payload["process_group_identity"] = f"{dispatch_token}-local"
    else:
        payload.update({
            "patch_sha256": str(authority.get("patch_sha256") or ""),
            "image_digest": str(authority.get("image_digest") or ""),
            "limits_digest": str(authority.get("limits_digest") or ""),
            "container_name": f"{dispatch_token}-worker",
            "input_volume": f"{dispatch_token}-input",
        })
    return payload



async def _execute_repo_change_claimed_inner(
    *,
    current: dict[str, Any],
    authority: dict[str, Any],
    claimed: dict[str, Any],
    approval_id: str | None = None,
    retry: bool = False,
    proof_kind: str = "GuardianPacket",
    execution_deadline_at: str | None = None,
) -> dict[str, Any]:
    """Run one already-approved, fenced repository job exactly once.

    ``GuardianPacket`` is the historical ``engineering.repo-change.v1``
    authority.  ``RepoRepairProposal`` is an explicit second proof shape for
    the M4 repair capability; it shares the fixed sandbox runner and durable
    readback path but never enters the Guardian candidate resolver.
    """
    from src.api import workflows as _wf
    if proof_kind not in {"GuardianPacket", "RepoRepairProposal"}:
        raise DurableJobError("repository execution proof kind is invalid")
    artifact_namespace = "repo-repair" if proof_kind == "RepoRepairProposal" else "repo-change"
    lease = claimed.get("lease") or {}
    owner = str(lease.get("owner") or _REPO_CHANGE_SERVICE_LEASE)
    fencing_token = int(lease.get("fencing_token") or 0)
    revision = int(claimed.get("revision") or 0)
    claimed_owner = owner
    claimed_fencing_token = fencing_token

    async def current_claim() -> dict[str, Any]:
        """Reload the root without adopting a successor worker's lease."""

        latest = await _wf.durable_job_repository.get_job(str(current["job_id"]))
        if not latest:
            raise DurableJobError("repository_execution_root_missing")
        latest_lease = latest.get("lease") or {}
        live_owner = str(latest_lease.get("owner") or "")
        try:
            live_fence = int(latest_lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DurableJobLeaseError("repository execution lease is malformed") from exc
        status = str(latest.get("status") or "")
        if status in {"cancelled", "unknown_external_effect", "cost_liability"}:
            return latest
        if status != "running" or live_owner != claimed_owner or live_fence != claimed_fencing_token:
            raise DurableJobLeaseError("repository execution lease changed")
        return latest

    def claim_matches(latest: Mapping[str, Any] | None) -> bool:
        if not isinstance(latest, Mapping):
            return False
        live_lease = latest.get("lease") or {}
        try:
            live_fence = int(live_lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        return (
            str(latest.get("status") or "") == "running"
            and str(live_lease.get("owner") or "") == claimed_owner
            and live_fence == claimed_fencing_token
        )

    async def record_repo_phase(
        phase: str,
        *,
        checkpoint_payload: dict[str, Any] | None = None,
        **details: Any,
    ) -> dict[str, Any]:
        nonlocal revision
        latest = await current_claim()
        if str(latest.get("status") or "") in {"cancelled", "unknown_external_effect", "cost_liability"}:
            raise DurableJobLeaseError("repository execution root is no longer runnable")
        updated = await _wf.durable_job_repository.record_checkpoint(
            str(current["job_id"]),
            checkpoint_id=phase,
            state={"phase": phase, **details},
            checkpoint_payload=checkpoint_payload,
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            expected_revision=int(latest.get("revision") or revision),
        )
        updated_lease = updated.get("lease") or {}
        if (
            str(updated_lease.get("owner") or "") != claimed_owner
            or int(updated_lease.get("fencing_token") or 0) != claimed_fencing_token
        ):
            raise DurableJobLeaseError("repository checkpoint changed execution lease")
        revision = int(updated.get("revision") or revision)
        return updated

    sandbox_task: asyncio.Task[Any] | None = None
    try:
        # These checkpoints are the last durable owner/fence checks before
        # patch loading and Docker dispatch.  Keep them inside the same
        # failure boundary as the worker so a cancellation or lease change
        # observed here never escapes into a caller that could retry the
        # sandbox without a canonical receipt.
        await record_repo_phase(
            "admitted",
            job_status="accepted",
            retry=retry,
        )
        await record_repo_phase(
            "approved",
            approval_id=approval_id or str(authority.get("approval_id") or ""),
            retry=retry,
        )
        try:
            patch = _wf._repo_change_read_patch(str(authority.get("patch_artifact_id") or ""))
        except (HTTPException, OSError) as exc:
            return await _repo_change_patch_read_blocked(
                job_id=str(current["job_id"]),
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                revision=revision,
                exc=exc,
                authority=authority,
            )
        if hashlib.sha256(patch).hexdigest() != str(authority.get("patch_sha256") or ""):
            return await _repo_change_patch_read_blocked(
                job_id=str(current["job_id"]),
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                revision=revision,
                exc=RepoSandboxError("patch_digest_changed"),
                authority=authority,
            )
        await record_repo_phase("worker_started", retry=retry)

        dispatch_loop = asyncio.get_running_loop()
        dispatch_payload = _repo_change_dispatch_payload(
            current=current,
            claimed=claimed,
            authority=authority,
            retry=retry,
        )

        async def reserve_dispatch() -> dict[str, Any]:
            # This CAS is the final durable boundary before the sandbox's
            # first Docker volume/container creation.  A cancellation that
            # wins first changes the row to terminal and makes this write
            # fail; a cancellation that arrives after this write must retain
            # an unknown-effect recovery state.
            dispatch_details = {
                "retry": retry,
                "executor_kind": dispatch_payload.get("executor_kind"),
            }
            for key in ("container_name", "input_volume", "process_group_identity"):
                if key in dispatch_payload:
                    dispatch_details[key] = dispatch_payload[key]
            return await record_repo_phase(
                str(dispatch_payload.get("phase") or "docker_dispatch_reserved"),
                checkpoint_payload=dispatch_payload,
                **dispatch_details,
            )

        def dispatch_guard() -> None:
            future = asyncio.run_coroutine_threadsafe(reserve_dispatch(), dispatch_loop)
            try:
                future.result(timeout=10)
            except Exception as exc:
                future.cancel()
                raise RepoSandboxError("repo_change_dispatch_fence_lost", phase="worker_started") from exc

        execution_sandbox = (
            _build_repo_repair_executor_compat()
            if proof_kind == "RepoRepairProposal"
            else _wf.RootlessDockerRepoSandbox()
        )
        sandbox_task = _repo_change_track_sandbox_call(
            str(current["job_id"]),
            execution_sandbox.execute_job,
            RepoSandboxJob(
                job_id=str(current["job_id"]), repository_root=str(authority.get("repository_ref") or ""),
                patch_bytes=patch, allowed_paths=tuple(authority.get("allowed_paths") or ()),
                test_args=tuple(authority.get("test_args") or ()), authority_digest=str(current.get("authority_digest") or ""),
                base_digest=str(authority.get("base_digest") or ""), deadline_seconds=int(authority.get("deadline_seconds", 180)),
                worker_image_digest=str(authority.get("image_digest") or ""),
                limits_digest=str(authority.get("limits_digest") or ""),
                execution_deadline_at=(
                    str(execution_deadline_at or authority.get("execution_deadline_at") or "").strip() or None
                ),
                attempt_id=str(
                    authority.get("attempt_id")
                    or authority.get("work_board_attempt_id")
                    or (claimed.get("declared_authority") or {}).get("attempt_id")
                    or ""
                ),
                fencing_token=claimed_fencing_token,
                expected_posture_digest=str(authority.get("executor_posture_digest") or ""),
                expected_worker_source_sha256=str(
                    (authority.get("executor_posture") or {}).get("worker_source_sha256")
                    if isinstance(authority.get("executor_posture"), Mapping)
                    else ""
                ),
                expected_interpreter_sha256=str(
                    (authority.get("executor_posture") or {}).get("interpreter_sha256")
                    if isinstance(authority.get("executor_posture"), Mapping)
                    else ""
                ),
                expected_pytest_executable_sha256=str(
                    (authority.get("executor_posture") or {}).get("pytest_executable_sha256")
                    if isinstance(authority.get("executor_posture"), Mapping)
                    else ""
                ),
                expected_pytest_package_sha256=str(
                    (authority.get("executor_posture") or {}).get("pytest_package_sha256")
                    if isinstance(authority.get("executor_posture"), Mapping)
                    else ""
                ),
                # #1328: every caller decided the repository seam at its admission
                # (the approved resume's claim, or the WorkBoard capacity reservation).
                repository_seam_admitted=True,
            ),
            before_dispatch=dispatch_guard,
        )
        try:
            result = await asyncio.shield(sandbox_task)
        except asyncio.CancelledError:
            return await _repo_change_settle_cancelled_sandbox(
                job_id=str(current["job_id"]),
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                task=sandbox_task,
            )
        result_phases = result.get("checkpoint_phases") if isinstance(result, dict) else []
        for phase in ("snapshot_verified", "input_loaded", "tests_finished", "output_exported"):
            if isinstance(result_phases, list) and phase in result_phases:
                await record_repo_phase(
                    phase,
                    profile=authority.get("profile"),
                    image_digest=authority.get("image_digest"),
                    retry=retry,
                )
    except asyncio.CancelledError:
        # Cancellation can happen during any claimed boundary, including a
        # phase checkpoint or patch read before the sandbox task is created.
        # Reuse the same owner/fence settlement path so pre-dispatch work is
        # terminally cancelled while a crossed dispatch fence remains
        # unknown until its external worker settles.
        return await _repo_change_settle_cancelled_sandbox(
            job_id=str(current["job_id"]),
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            task=sandbox_task,
        )
    except (OSError, RepoSandboxError, DurableJobError) as exc:
        latest = await _wf.durable_job_repository.get_job(str(current["job_id"]))
        if latest and str(latest.get("status") or "") in {"cancelled", "unknown_external_effect"}:
            status = str(latest.get("status"))
            return {
                "status": status,
                "job_id": current["job_id"],
                "job": latest,
                "operator_action": "reconcile_or_cancel" if status == "unknown_external_effect" else "none",
                "learning": "no_learning",
            }
        if latest is not None and not claim_matches(latest):
            return {
                "status": "unknown_external_effect",
                "reason_code": "repository_execution_lease_changed",
                "job_id": current["job_id"],
                "job": latest,
                "operator_action": "reconcile_or_cancel",
                "learning": "no_learning",
            }
        if isinstance(exc, RepoSandboxError):
            for phase in exc.checkpoint_phases:
                if phase in {"snapshot_verified", "input_loaded", "tests_finished", "output_exported"}:
                    try:
                        await record_repo_phase(phase, error_phase=True, retry=retry)
                    except Exception:
                        break
        failure_status = _repo_change_execution_failure_status(exc, authority)
        error_code = _repo_change_error_code(exc)
        # A proven pre-launch block (#1328) is retried or cancelled, never reconciled.
        failure_action = ("inspect_output_and_create_fresh_preview" if error_code == "output_lost"
                          else _repo_change_terminal_action(failure_status)
                          if error_code == "repository_capability_unavailable" else "reconcile_or_cancel")
        try:
            await _wf.durable_job_repository.transition_job(
                str(current["job_id"]),
                failure_status,
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                expected_revision=(await _wf.durable_job_repository.get_job(str(current["job_id"])) or latest or {}).get("revision"),
                reason=error_code,
                result={
                    "learning": "no_learning",
                    "memory_status": "no_learning",
                    "reason_code": error_code,
                    "phase": getattr(exc, "phase", "admitted"),
                    "operator_action": failure_action,
                    "retry": retry,
                },
            )
        except Exception:
            pass
        return {
            "status": failure_status,
            "reason_code": error_code,
            "job_id": current["job_id"],
            "operator_action": failure_action,
            "learning": "no_learning",
        }

    latest = await _wf.durable_job_repository.get_job(str(current["job_id"]))
    revision = int((latest or {}).get("revision") or 0)
    if latest and str(latest.get("status") or "") in {"cancelled", "unknown_external_effect"}:
        status = str(latest.get("status"))
        return {
            "status": status,
            "job_id": current["job_id"],
            "job": latest,
            "operator_action": "reconcile_or_cancel" if status == "unknown_external_effect" else "none",
            "learning": "no_learning",
        }
    if latest is not None and not claim_matches(latest):
        return {
            "status": "unknown_external_effect",
            "reason_code": "repository_execution_lease_changed",
            "job_id": current["job_id"],
            "job": latest,
            "operator_action": "reconcile_or_cancel",
            "learning": "no_learning",
        }
    if result.get("status") == "unknown_external_effect":
        unknown_result = {
            "learning": "no_learning",
            "memory_status": "no_learning",
            "retry": retry,
            "operator_action": "reconcile_or_cancel",
            "operator_visible": True,
        }
        await _wf.durable_job_repository.transition_job(
            str(current["job_id"]), "unknown_external_effect", owner=claimed_owner, fencing_token=claimed_fencing_token,
            expected_revision=revision, reason="cleanup_unproven",
            result=unknown_result,
        )
        return {"status": "unknown_external_effect", "job_id": current["job_id"], **unknown_result}
    outputs = result.get("outputs") if isinstance(result, dict) else {}
    manifest = result.get("manifest") if isinstance(result, dict) else {}
    outputs = _raw if isinstance(_raw := outputs, dict) else {}
    manifest = _raw if isinstance(_raw := manifest, dict) else {}
    result_phases = result.get("checkpoint_phases") if isinstance(result, dict) else []
    if result.get("status") == "blocked":
        if isinstance(result_phases, list):
            for phase in result_phases:
                if phase in {"snapshot_verified", "input_loaded", "tests_finished", "output_exported"}:
                    await record_repo_phase(phase, profile=authority.get("profile"), image_digest=authority.get("image_digest"), retry=retry)
        latest = await _wf.durable_job_repository.get_job(str(current["job_id"])) or latest or current
        if not claim_matches(latest):
            return {
                "status": "unknown_external_effect",
                "reason_code": "repository_execution_lease_changed",
                "job_id": current["job_id"],
                "job": latest,
                "operator_action": "reconcile_or_cancel",
                "learning": "no_learning",
            }
        blocked = await _wf.durable_job_repository.transition_job(
            str(current["job_id"]), "blocked",
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            expected_revision=int(latest.get("revision") or revision),
            reason=str(result.get("reason") or "sandbox_preflight_blocked"),
            result={"learning": "no_learning", "memory_status": "no_learning", "preflight": result.get("preflight"), "retry": retry},
        )
        return {
            "status": "blocked",
            "job_id": current["job_id"],
            "learning": "no_learning",
            "operator_action": "retry_or_cancel",
            "job": blocked,
        }
    try:
        if isinstance(result.get("cleanup"), dict) and result["cleanup"].get("status") == "cleanup_verified":
            cleanup_checkpoint = await record_repo_phase("cleanup_verified", retry=retry)
            revision = int(cleanup_checkpoint.get("revision") or revision)
        written: dict[str, str] = {}
        output_names: tuple[str, ...] = ("manifest.json", "readback.json", "diff.patch", "pytest.stdout", "pytest.stderr")
        if authority.get("sandbox_profile") == "repo-node24-npm-v1":
            output_names += ("build.stdout", "build.stderr")
        for name in output_names:
            payload = outputs.get(name)
            if not isinstance(payload, bytes):
                continue
            written[name] = _repo_change_write_artifact(
                str(current["job_id"]),
                name,
                payload,
                namespace=artifact_namespace,
            )
            latest = await _wf.durable_job_repository.record_artifact(
                str(current["job_id"]), file_path=written[name], artifact_type="repo_change_" + name.replace(".", "_"),
                owner=owner, fencing_token=fencing_token, expected_revision=revision,
            )
            revision = int(latest.get("revision") or revision)
        readback_path = written.get("readback.json")
        readback_bytes = outputs.get("readback.json")
        if result.get("status") == "succeeded" and readback_path and isinstance(readback_bytes, bytes):
            expected_readback_digest = hashlib.sha256(readback_bytes).hexdigest()
            readback_digest = _wf._repo_change_verify_persisted_artifact(readback_path)
            if readback_digest != expected_readback_digest:
                raise RepoSandboxError("repository result artifact readback digest changed")
            readback_identity_digest = hashlib.sha256(
                f"{current['job_id']}:{readback_path}:{readback_digest}".encode("utf-8")
            ).hexdigest()[:32]
            readback_id = f"{artifact_namespace}-readback-{readback_identity_digest}"
            latest = await _wf.durable_job_repository.record_readback(
                str(current["job_id"]), target_path=readback_path, status="succeeded",
                target_digest=readback_digest, content_sha256=readback_digest,
                readback_id=readback_id, verified_at=datetime.now(timezone.utc).isoformat(),
                details={"verified": True, "output_exists": True, "workspace_contained": True, "goal_id_read_back": bool(current.get("goal_id")), "learning": "no_learning", "retry": retry},
                owner=owner, fencing_token=fencing_token, expected_revision=revision,
            )
            revision = int(latest.get("revision") or revision)
            latest = await _wf.durable_job_repository.get_job(str(current["job_id"])) or latest
            if not claim_matches(latest):
                return await _repo_change_local_finalize_pending(
                    job_id=str(current["job_id"]),
                    owner=claimed_owner,
                    fencing_token=claimed_fencing_token,
                    revision=revision,
                    retry=retry,
                    error_type="repository_execution_lease_changed",
                )
            checkpoint = await _wf.durable_job_repository.record_checkpoint(
                str(current["job_id"]), checkpoint_id="readback_verified",
                state={"phase": "readback_verified", "readback_path": readback_path, "retry": retry},
                owner=owner, fencing_token=fencing_token, expected_revision=int(latest.get("revision") or revision),
            )
            revision = int(checkpoint.get("revision") or revision)
            if proof_kind == "GuardianPacket":
                await _record_repo_change_goal_outcome(
                    job=latest,
                    authority=authority,
                    artifact_ref=readback_path,
                )
            await _wf.durable_job_repository.transition_job(
                str(current["job_id"]), "succeeded", owner=claimed_owner, fencing_token=claimed_fencing_token, expected_revision=revision,
                reason="repo_change_readback_verified", result={"readback_path": readback_path, "learning": "no_learning", "manifest": manifest, "retry": retry},
                result_summary=(
                    "Bounded repository repair completed with verified readback."
                    if proof_kind == "RepoRepairProposal"
                    else "Bounded repository change completed with verified readback."
                ),
            )
        else:
            await _wf.durable_job_repository.transition_job(
                str(current["job_id"]), "failed", owner=claimed_owner, fencing_token=claimed_fencing_token, expected_revision=revision,
                reason="worker_failed",
                result={"learning": "no_learning", "memory_status": "no_learning", "manifest": manifest, "retry": retry},
            )
    except Exception as exc:
        return await _repo_change_local_finalize_pending(
            job_id=str(current["job_id"]),
            owner=owner,
            fencing_token=fencing_token,
            revision=revision,
            retry=retry,
            error_type=type(exc).__name__,
        )
    return (await _wf.durable_job_repository.get_job(str(current["job_id"]))) or {"status": "failed", "job_id": current["job_id"]}



async def _execute_repo_change_claimed(
    *,
    current: dict[str, Any],
    authority: dict[str, Any],
    claimed: dict[str, Any],
    approval_id: str | None = None,
    retry: bool = False,
    proof_kind: str = "GuardianPacket",
    execution_deadline_at: str | None = None,
) -> dict[str, Any]:
    """Keep cancellation operator-visible across the whole claimed boundary."""

    try:
        return await _execute_repo_change_claimed_inner(
            current=current,
            authority=authority,
            claimed=claimed,
            approval_id=approval_id,
            retry=retry,
            proof_kind=proof_kind,
            execution_deadline_at=execution_deadline_at,
        )
    except asyncio.CancelledError:
        raw_lease = claimed.get("lease")
        lease = raw_lease if isinstance(raw_lease, Mapping) else {}
        try:
            fencing_token = int(lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError):
            fencing_token = 0
        return await _repo_change_settle_cancelled_sandbox(
            job_id=str(current.get("job_id") or ""),
            owner=str(lease.get("owner") or _REPO_CHANGE_SERVICE_LEASE),
            fencing_token=fencing_token,
            task=None,
        )



def _require_repository_capability_http() -> None:
    """#1328: refuse new repository work with the seam's typed 503, before any claim or approval use."""
    from src.runtime_plugins.repository_seam import repository_seam
    block = repository_seam.evaluate()
    if block is not None:
        raise HTTPException(status_code=503, detail={
            "code": "repository_capability_unavailable", "reason": block.reason,
            "recovery_action": block.recovery_action, "operator_visible": True})



def _repo_repair_error(exc: Exception) -> HTTPException:
    """Map a repair service error without exposing private artifact content."""

    from src.workflows.repo_repair import RepoRepairError

    if isinstance(exc, RepoRepairError):
        return HTTPException(
            status_code=int(exc.status_code),
            detail={"code": exc.code, "message": str(exc), "operator_visible": True},
        )
    if isinstance(exc, BoardError):
        return HTTPException(
            status_code=409,
            detail={"code": getattr(exc, "code", "repair_board_recovery_blocked"), "operator_visible": True},
        )
    if isinstance(exc, (DurableJobError, DurableJobTransitionError, ValueError)):
        return HTTPException(
            status_code=409,
            detail={"code": "repair_recovery_blocked", "reason": str(exc)[:256], "operator_visible": True},
        )
    return HTTPException(
        status_code=503,
        detail={"code": "repair_storage_unavailable", "operator_visible": True},
    )

"""ADR-043 Kernel-Proof Repository Restart Reconciler (#1063).

Transitions wedged crashed repository attempts cleanly out of running / unknown
states using strictly kernel-level liveness proofs (``process_gone.observe``),
fenced repository leases (CAS on revision and fencing_token), and durable
original-producer provenance.

Follows ADR-043's narrowed crash-recovery threat model:
- Defends against crashes, SIGKILL, OOM kills, container death, host reboot,
  pid reuse, torn/partial writes, and stale DB restore.
- Does NOT assume a same-user adversary rewriting SQLite or private artifacts.
- Uses ZERO wall-clock heuristics: elapsed time, lease expiry, and deadlines
  never decide whether a prior producer is dead or recoverable.
- Recovery NEVER re-executes commands, model calls, or remote writes.
- Stage cleanup runs strictly AFTER the ``BEGIN IMMEDIATE`` fenced DB CAS
  pre-check passes, and strictly OUTSIDE SQLite's write lock (while holding
  ``held_lane``), via component-wise ``dir_fd`` ``O_NOFOLLOW`` traversal
  confined to ``<workspace>/artifacts/repo-sandbox/staging`` with verified
  inode identity. Verified ``stage.removed = True`` is required before
  writing ``repository:physical-cleanup:v1``.
- ``close_no_result`` writes ``repository:physical-cleanup:v1`` leaving the
  Root non-terminal, releases ``held_lane``, and delegates terminalization /
  lane release to the canonical Stop owner (``repository:stop-intent:v1`` ->
  ``repository:terminal:v1`` + ``repo-repair-execution-release``). It never
  jumps directly to ``status="failed"``.
- ``adopt`` delegates to the canonical cleanup/readback writer
  (``_reconcile_original_repository_cleanup`` /
  ``publish_original_repository_completion``) and fails closed if no
  canonical writer is attached. It never writes synthetic
  ``repository:cleanup`` / ``repository:readback`` checkpoints directly.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import uuid
from datetime import timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlmodel import col, desc, select

from config.settings import settings
from src.db import engine as database
from src.db.models import (
    AuditEvent,
    WorkBoardAttempt,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.execution import process_gone
from src.execution import repo_original_producer as producer
from src.utils.clock import get_clock
from src.workflows.repo_restart_recovery import (
    Completion,
    Decision,
    Marker,
    Presence,
    Producer,
    RestartFacts,
    SETTLED_STATUSES,
    classify,
    descendants_gone as restart_descendants_gone,
)

PHYSICAL_CLEANUP_CHECKPOINT_ID = "repository:physical-cleanup:v1"
MAX_PHYSICAL_CLEANUP_BYTES = 16_384
MAX_CHECKPOINT_HISTORY = 50
MAX_RESTART_OUTPUT_BYTES = 16 * 1024 * 1024
_SHA256_HEX_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_logger = logging.getLogger(__name__)


class StopDelegationStatus(str, Enum):
    """Status of delegating a closed-without-result Root to the canonical Stop owner."""

    NOT_APPLICABLE = "not_applicable"
    COMPLETED = "completed"
    PENDING = "pending"
    UNAVAILABLE = "unavailable"


class RecoveryOutcome(str, Enum):
    """Terminal or transitional outcome produced by ``RepoRestartReconciler``."""

    ADOPTED_RESULT = "adopted_result"
    CLOSED_NO_RESULT = "closed_no_result"
    RESUMED = "resumed"
    NO_ACTION = "no_action"


class RecoveryRefusalCode(str, Enum):
    """Fail-closed machine-readable refusal codes for ADR-043 recovery."""

    PRODUCER_STILL_ALIVE = "PRODUCER_STILL_ALIVE"
    WITNESS_UNVERIFIED = "WITNESS_UNVERIFIED"
    DESCENDANTS_UNPROVEN = "DESCENDANTS_UNPROVEN"
    LEASE_FENCE_MISMATCH = "LEASE_FENCE_MISMATCH"
    OWNER_MISMATCH = "OWNER_MISMATCH"
    ATTEMPT_NOT_RECOVERABLE = "ATTEMPT_NOT_RECOVERABLE"
    NOT_FOUND = "NOT_FOUND"


class SourceRecoveryAction(str, Enum):
    """Supported ADR-043 source-recovery request actions."""

    RECONCILE_RESTART_RECOVERY = "reconcile_restart_recovery"
    RECONCILE_ORIGINAL_CLEANUP = "reconcile_original_cleanup"
    SETTLE_ORIGINAL_HOST_BOOT_CLEANUP = "settle_original_host_boot_cleanup"


class RepoRestartRecoveryError(Exception):
    """Typed fail-closed error raised when restart recovery cannot be proven safe."""

    def __init__(
        self,
        code: RecoveryRefusalCode,
        message: str,
        *,
        status_code: int = 409,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = dict(details or {})
        super().__init__(message)


class PhysicalCleanupStage(BaseModel):
    """Verified stage-cleanup outcome; ``removed`` is strictly ``True`` per ADR-043."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: list[int] | None = None
    removed: Literal[True] = True


class PhysicalCleanupRecord(BaseModel):
    """ADR-043 ``repository.physical_cleanup.v1`` journal record (<= 16 KiB, zero clock fields)."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    schema_version: Literal["repository.physical_cleanup.v1"] = Field(
        default="repository.physical_cleanup.v1",
        alias="schema",
    )
    iteration_id: str | None = None
    registration_digest: str | None = None
    classification: Literal[
        "model_call_interrupted",
        "not_dispatched",
        "interrupted_confined",
        "lost_after_reboot",
        "evidence_invalid",
    ]
    producer_gone: dict[str, str]
    descendants_gone: dict[str, str] | None = None
    dispatch_marker: Literal["absent", "present", "unknown"]
    completion: str
    stage: PhysicalCleanupStage
    effects: Literal["none", "confined_to_stage", "unknown_outside_sandbox"]
    recorded_by: Literal["restart_reconciler"] = "restart_reconciler"

    def canonical_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


class ReconciliationReceipt(BaseModel):
    """Durable, operator-visible recovery receipt emitted on successful reconciliation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    receipt_version: Literal["adr043.restart_recovery.v1"] = "adr043.restart_recovery.v1"
    task_id: str | None = None
    attempt_id: str | None = None
    job_id: str
    owner_principal_id: str
    outcome: RecoveryOutcome
    reason: str
    classification: str | None = None
    effects: str | None = None
    producer_gone_kind: str | None = None
    descendants_gone_kind: str | None = None
    subreaper_cleanup_proven: bool = False
    previous_run_status: str
    new_run_status: str
    previous_task_status: str | None = None
    new_task_status: str | None = None
    previous_revision: int
    new_revision: int
    fencing_token: int
    physical_cleanup_record: dict[str, Any] | None = None
    stop_status: StopDelegationStatus = StopDelegationStatus.NOT_APPLICABLE
    audit_event_id: str
    receipt_digest: str
    no_learning: Literal[True] = True
    operator_visible: Literal[True] = True


class SourceRecoveryRequest(BaseModel):
    """Authenticated request contract for ``POST /api/work-board/tasks/{task_id}/source-recovery``."""

    model_config = ConfigDict(extra="forbid")

    expected_task_revision: int = Field(strict=True, ge=1)
    expected_job_revision: int | None = Field(default=None, strict=True, ge=0)
    expected_fencing_token: int | None = Field(default=None, strict=True, ge=0)
    action: SourceRecoveryAction = SourceRecoveryAction.RECONCILE_RESTART_RECOVERY


@runtime_checkable
class ProducerObserver(Protocol):
    """Injectable kernel liveness observer matching ``process_gone.observe``."""

    def __call__(
        self,
        facts: process_gone.ProducerFacts,
        *,
        boot_reader: Callable[[], str | None] = process_gone.current_boot_id,
        lane: process_gone.LaneMode = "retain",
    ) -> process_gone.Observation: ...


@runtime_checkable
class RestartCompletionVerifier(Protocol):
    """Injectable clock-free restart completion verifier."""

    def __call__(
        self,
        registration: dict[str, Any],
        *,
        maximum_output: int,
    ) -> tuple[dict[str, Any], dict[str, bytes]]: ...


@runtime_checkable
class StageRemover(Protocol):
    """Injectable safe stage-directory cleanup hook."""

    def __call__(self, stage_path: Path, expected_identity: tuple[int, int] | None) -> bool: ...


@runtime_checkable
class CanonicalCompletionPublisher(Protocol):
    """Canonical cleanup/readback writer delegating to ``_reconcile_original_repository_cleanup``."""

    async def __call__(
        self,
        *,
        service: Any,
        jobs: Any,
        job_id: str,
        owner_principal_id: str,
        owner_session_id: str,
        expected_job_revision: int,
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class CanonicalStopRunner(Protocol):
    """Canonical Stop/release owner delegating to ``repo_repair_stop.stop_repository_root``."""

    async def __call__(
        self,
        *,
        service: Any,
        jobs: Any,
        job_id: str,
        owner_principal_id: str,
        owner_session_id: str,
        reason: str,
    ) -> Mapping[str, Any]: ...


def _digest_payload(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and _SHA256_HEX_RE.fullmatch(value) is not None


def _parse_identity_pair(raw: Any) -> tuple[int, int] | None:
    if isinstance(raw, (list, tuple)) and len(raw) == 2 and all(type(item) is int and item >= 0 for item in raw):
        return (raw[0], raw[1])
    return None


def _parse_checkpoints(raw_json: str | None) -> list[dict[str, Any]]:
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError) as exc:
        raise RepoRestartRecoveryError(
            RecoveryRefusalCode.WITNESS_UNVERIFIED,
            "Workflow run checkpoint journal is corrupt",
        ) from exc
    if not isinstance(parsed, list):
        raise RepoRestartRecoveryError(
            RecoveryRefusalCode.WITNESS_UNVERIFIED,
            "Workflow run checkpoint journal must be a list",
        )
    entries: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict) or not isinstance(item.get("checkpoint_id"), str):
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.WITNESS_UNVERIFIED,
                "Malformed checkpoint record in workflow run journal",
            )
        entries.append(item)
    return entries


def _verified_checkpoint_payload(item: Mapping[str, Any]) -> dict[str, Any]:
    payload = item.get("payload")
    if item.get("safe") is not True or not isinstance(payload, dict):
        raise RepoRestartRecoveryError(
            RecoveryRefusalCode.WITNESS_UNVERIFIED,
            f"Checkpoint '{item.get('checkpoint_id')}' lacks safe structured payload",
        )
    recorded_digest = item.get("state_digest")
    if not _is_valid_sha256(recorded_digest):
        raise RepoRestartRecoveryError(
            RecoveryRefusalCode.WITNESS_UNVERIFIED,
            f"Checkpoint '{item.get('checkpoint_id')}' is missing a valid state_digest",
        )
    expected = _digest_payload(payload)
    if recorded_digest != expected:
        raise RepoRestartRecoveryError(
            RecoveryRefusalCode.WITNESS_UNVERIFIED,
            f"Checkpoint '{item.get('checkpoint_id')}' state_digest mismatch",
        )
    return payload


def _extract_journal_evidence(
    checkpoints: list[dict[str, Any]],
) -> dict[str, Any]:
    """Read durable iteration, registration, intent, result, and stop records from checkpoints."""
    by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    for item in checkpoints:
        cid = str(item["checkpoint_id"])
        by_id[cid] = item
        ordered_ids.append(cid)

    registrations_by_id: dict[str, dict[str, Any]] = {}
    prepared_candidates: list[tuple[int, int, str]] = []
    activity_candidates: list[tuple[int, int, str]] = []
    intent_ids: set[str] = set()
    callback_starts: set[str] = set()
    responses: set[str] = set()
    cleanups: set[str] = set()
    readbacks: dict[str, dict[str, Any]] = {}
    stop_intent_reason: str | None = None
    inventory_schema: str | None = None

    for seq, item in enumerate(checkpoints, start=1):
        cid = str(item["checkpoint_id"])
        if cid.startswith("repository:prepared:"):
            iteration_id = cid.removeprefix("repository:prepared:")
            payload = _verified_checkpoint_payload(item)
            raw_idx = payload.get("iteration_index")
            idx = raw_idx if type(raw_idx) is int and raw_idx >= 1 else 0
            prepared_candidates.append((idx, seq, iteration_id))
            activity_candidates.append((idx, seq, iteration_id))
        elif cid.startswith("repository:producer:"):
            iteration_id = cid.removeprefix("repository:producer:")
            payload = _verified_checkpoint_payload(item)
            registrations_by_id[iteration_id] = payload
            raw_idx = payload.get("iteration_index")
            idx = raw_idx if type(raw_idx) is int and raw_idx >= 1 else 0
            activity_candidates.append((idx, seq, iteration_id))
        elif cid.startswith("repository:execution:"):
            iteration_id = cid.removeprefix("repository:execution:")
            payload = _verified_checkpoint_payload(item)
            intent_ids.add(iteration_id)
            raw_idx = payload.get("iteration_index")
            idx = raw_idx if type(raw_idx) is int and raw_idx >= 1 else 0
            activity_candidates.append((idx, seq, iteration_id))
        elif cid.startswith("repository:callback-start:"):
            iteration_id = cid.removeprefix("repository:callback-start:")
            payload = _verified_checkpoint_payload(item)
            callback_starts.add(iteration_id)
            raw_idx = payload.get("iteration_index")
            idx = raw_idx if type(raw_idx) is int and raw_idx >= 1 else 0
            activity_candidates.append((idx, seq, iteration_id))
        elif cid.startswith("repository:response:"):
            iteration_id = cid.removeprefix("repository:response:")
            _verified_checkpoint_payload(item)
            responses.add(iteration_id)
        elif cid.startswith("repository:cleanup:"):
            _verified_checkpoint_payload(item)
            cleanups.add(cid.removeprefix("repository:cleanup:"))
        elif cid.startswith("repository:readback:"):
            readbacks[cid.removeprefix("repository:readback:")] = _verified_checkpoint_payload(item)
        elif cid == "repository:inventory:v1":
            payload = _verified_checkpoint_payload(item)
            raw_schema = payload.get("schema")
            if isinstance(raw_schema, str):
                inventory_schema = raw_schema
        elif cid in {"repository:stop-intent:v1", "repository:terminal:v1"}:
            payload = _verified_checkpoint_payload(item)
            if cid == "repository:stop-intent:v1" and isinstance(payload.get("stop_reason"), str):
                stop_intent_reason = payload["stop_reason"]

    # Derive the latest iteration strictly from prepared/execution/producer/callback journal order:
    # a newer prepared or execution iteration always supersedes an older registered iteration.
    latest_iteration_id: str | None = None
    if activity_candidates:
        # Compare by explicit positive iteration_index first when present across candidates,
        # otherwise fall back to journal append sequence order.
        if prepared_candidates:
            prepared_candidates.sort(key=lambda entry: (entry[0], entry[1]))
            best_prepared = prepared_candidates[-1]
            # Account for any newer activity checkpoint appended after the latest prepared entry.
            newer_activity = [entry for entry in activity_candidates if entry[1] > best_prepared[1]]
            if newer_activity:
                newer_activity.sort(key=lambda entry: (entry[0], entry[1]))
                latest_iteration_id = newer_activity[-1][2]
            else:
                latest_iteration_id = best_prepared[2]
        else:
            activity_candidates.sort(key=lambda entry: (entry[1], entry[0]))
            latest_iteration_id = activity_candidates[-1][2]

    latest_reg = registrations_by_id.get(latest_iteration_id) if latest_iteration_id is not None else None
    stop_requested = (
        "repository:stop-intent:v1" in by_id and "repository:terminal:v1" not in by_id
    )
    has_intent = bool(latest_iteration_id and latest_iteration_id in intent_ids) or bool(latest_reg is not None)
    result_recorded = bool(
        latest_iteration_id
        and latest_iteration_id in cleanups
        and latest_iteration_id in readbacks
    )
    model_call_open = bool(
        latest_iteration_id
        and latest_iteration_id in callback_starts
        and latest_iteration_id not in responses
    )
    return {
        "iteration_id": latest_iteration_id,
        "registration": latest_reg,
        "registered": latest_reg is not None,
        "intent": has_intent,
        "result_recorded": result_recorded,
        "readback": readbacks.get(latest_iteration_id) if latest_iteration_id else None,
        "model_call_open": model_call_open,
        "stop_requested": stop_requested,
        "stop_intent_reason": stop_intent_reason,
        "inventory_schema": inventory_schema,
        "physical_cleanup_recorded": PHYSICAL_CLEANUP_CHECKPOINT_ID in by_id,
    }


def _open_private_producer_dir(
    directory_path: Path,
    *,
    expected_identity: tuple[int, int] | None = None,
) -> int:
    """Open a private 0700 producer directory strictly through ``_open_trusted_directory``."""
    from src.execution.repo_sandbox import _open_trusted_directory

    fd = _open_trusted_directory(directory_path)
    try:
        metadata = os.fstat(fd)
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or stat.S_IMODE(metadata.st_mode) != 0o700
        ):
            raise ValueError("original_producer_directory_untrusted")
        if expected_identity is not None and (metadata.st_dev, metadata.st_ino) != expected_identity:
            raise ValueError("original_producer_directory_changed")
        return fd
    except Exception:
        os.close(fd)
        raise


def _read_admission_for_reconcile(
    directory_path: Path,
    registration: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    expected_id: tuple[int, int] | None = None
    if registration is not None:
        ready = registration.get("ready")
        if not isinstance(ready, Mapping):
            return None
        expected_id = _parse_identity_pair(ready.get("directory_identity"))
        if expected_id is None:
            return None
        recorded_digest = registration.get("admission_digest")
        ready_digest = ready.get("admission_digest")
        if not _is_valid_sha256(recorded_digest) or not _is_valid_sha256(ready_digest):
            return None
        if recorded_digest != ready_digest:
            return None

    try:
        directory = _open_private_producer_dir(directory_path, expected_identity=expected_id)
    except (OSError, ValueError):
        return None
    try:
        raw = producer.read_file(directory, "admission.json", producer.MAX_ENVELOPE)
    except (OSError, ValueError):
        return None
    finally:
        os.close(directory)

    if registration is not None:
        computed = producer.digest(raw)
        if computed != registration.get("admission_digest") or computed != (registration.get("ready") or {}).get(
            "admission_digest"
        ):
            return None

    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    durable = parsed.get("original_producer")
    if not isinstance(durable, dict) or durable.get("directory") != str(directory_path):
        return None
    return parsed


def _directory_presence(directory_path: Path | None) -> Presence:
    if directory_path is None:
        return "unknown"
    try:
        metadata = os.lstat(directory_path)
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "unknown"
    return "present" if stat.S_ISDIR(metadata.st_mode) else "unknown"


def _stage_info(
    admission: Mapping[str, Any] | None,
    registration: Mapping[str, Any] | None,
) -> tuple[Presence, Path | None, tuple[int, int] | None]:
    if admission is None or not isinstance(admission.get("stage"), str):
        return "unknown", None, None
    stage_path = Path(admission["stage"])
    recorded = (registration or {}).get("stage_identity") or (
        (admission.get("original_producer") or {}).get("stage_identity")
    )
    expected_identity = _parse_identity_pair(recorded)
    if expected_identity is None:
        return "unknown", stage_path, None
    try:
        metadata = os.lstat(stage_path)
    except FileNotFoundError:
        return "absent", stage_path, expected_identity
    except OSError:
        return "unknown", stage_path, expected_identity
    if not stat.S_ISDIR(metadata.st_mode):
        return "unknown", stage_path, expected_identity
    if (metadata.st_dev, metadata.st_ino) != expected_identity:
        return "unknown", stage_path, expected_identity
    return "present", stage_path, expected_identity


def _rmtree_dir_fd(dir_fd: int) -> None:
    """Recursively remove all entries inside an already-verified directory fd without following symlinks."""
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    for name in os.listdir(dir_fd):
        entry_stat = os.lstat(name, dir_fd=dir_fd)
        if stat.S_ISDIR(entry_stat.st_mode) and not stat.S_ISLNK(entry_stat.st_mode):
            child_fd = os.open(name, dir_flags, dir_fd=dir_fd)
            try:
                _rmtree_dir_fd(child_fd)
            finally:
                os.close(child_fd)
            os.rmdir(name, dir_fd=dir_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)


def _default_remove_stage(
    stage_path: Path,
    expected_identity: tuple[int, int] | None,
    *,
    workspace_root: Path | None = None,
) -> bool:
    """Safely remove a staging directory strictly inside ``<workspace>/artifacts/repo-sandbox/staging``.

    Uses component-wise ``dir_fd`` ``O_NOFOLLOW`` opening and ``fstat`` inode
    identity verification before ``dir_fd``-relative deletion (zero TOCTOU,
    never follows symlinks, never deletes outside staging root or without an
    expected inode identity).
    """
    if expected_identity is None:
        return False
    if not isinstance(stage_path, Path) or not stage_path.is_absolute():
        return False
    if ".." in stage_path.parts or stage_path == Path(os.sep):
        return False

    base_ws = workspace_root if workspace_root is not None else Path(settings.workspace_dir).expanduser()
    if not base_ws.is_absolute():
        base_ws = Path.cwd() / base_ws
    staging_root = base_ws / "artifacts" / "repo-sandbox" / "staging"
    try:
        rel = stage_path.relative_to(staging_root)
    except ValueError:
        return False
    parts = tuple(part for part in rel.parts if part not in {"", "."})
    if not parts or any(part == ".." for part in parts) or parts[0] == "original-producers":
        return False

    from src.execution.repo_sandbox import _open_trusted_directory

    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        parent_fd = _open_trusted_directory(staging_root)
    except FileNotFoundError:
        return True
    except OSError:
        return False

    try:
        for component in parts[:-1]:
            try:
                next_fd = os.open(component, dir_flags, dir_fd=parent_fd)
            except FileNotFoundError:
                return True
            except OSError:
                return False
            os.close(parent_fd)
            parent_fd = next_fd
            meta = os.fstat(parent_fd)
            if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
                return False

        leaf = parts[-1]
        try:
            stage_fd = os.open(leaf, dir_flags, dir_fd=parent_fd)
        except FileNotFoundError:
            return True
        except OSError:
            return False

        try:
            stage_meta = os.fstat(stage_fd)
            if (
                not stat.S_ISDIR(stage_meta.st_mode)
                or stage_meta.st_uid != os.getuid()
                or (stage_meta.st_dev, stage_meta.st_ino) != expected_identity
            ):
                return False
            _rmtree_dir_fd(stage_fd)
        except OSError:
            return False
        finally:
            os.close(stage_fd)

        try:
            os.rmdir(leaf, dir_fd=parent_fd)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True
    finally:
        os.close(parent_fd)


def _append_checkpoint(
    checkpoints: list[dict[str, Any]],
    *,
    checkpoint_id: str,
    payload: dict[str, Any],
    fencing_token: int,
) -> list[dict[str, Any]]:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(encoded) > MAX_PHYSICAL_CLEANUP_BYTES:
        raise RepoRestartRecoveryError(
            RecoveryRefusalCode.WITNESS_UNVERIFIED,
            f"Checkpoint '{checkpoint_id}' exceeds 16 KiB bound",
        )
    if any(item.get("checkpoint_id") == checkpoint_id for item in checkpoints):
        return list(checkpoints)
    if len(checkpoints) >= MAX_CHECKPOINT_HISTORY:
        raise RepoRestartRecoveryError(
            RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
            "Checkpoint inventory capacity exceeded",
        )
    return [
        *checkpoints,
        {
            "checkpoint_id": checkpoint_id,
            "safe": True,
            "fencing_token": fencing_token,
            "payload": payload,
            "state_digest": _digest_payload(payload),
        },
    ]


class RepoRestartReconciler:
    """ADR-043 kernel-proof restart reconciler for wedged repository runs and board attempts."""

    def __init__(
        self,
        *,
        observe_producer: ProducerObserver | None = None,
        boot_reader: Callable[[], str | None] = process_gone.current_boot_id,
        verify_completion: RestartCompletionVerifier | None = None,
        stage_remover: StageRemover | None = None,
        completion_publisher: CanonicalCompletionPublisher | None = None,
        stop_runner: CanonicalStopRunner | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self._observe_producer: ProducerObserver = observe_producer or process_gone.observe
        self._boot_reader = boot_reader
        self._verify_completion: RestartCompletionVerifier = (
            verify_completion or producer.verify_completion_for_restart
        )
        self._workspace_root_override = workspace_root
        self._stage_remover: StageRemover = stage_remover or (
            lambda path, expected_id: _default_remove_stage(
                path,
                expected_id,
                workspace_root=self._workspace_root(),
            )
        )
        self._completion_publisher = completion_publisher
        self._stop_runner = stop_runner

    @staticmethod
    async def _default_publish_completion(
        *,
        service: Any,
        jobs: Any,
        job_id: str,
        owner_principal_id: str,
        owner_session_id: str,
        expected_job_revision: int,
    ) -> Mapping[str, Any]:
        from src.work_board.contracts import WorkBoardOwner
        from src.workflows.repo_repair_source_recovery import _reconcile_original_repository_cleanup

        owner = WorkBoardOwner(principal_id=owner_principal_id, session_id=owner_session_id)
        return await _reconcile_original_repository_cleanup(
            service,
            jobs,
            job_id=job_id,
            owner=owner,
            expected_job_revision=expected_job_revision,
        )

    @staticmethod
    async def _default_stop_runner(
        *,
        service: Any,
        jobs: Any,
        job_id: str,
        owner_principal_id: str,
        owner_session_id: str,
        reason: str,
    ) -> Mapping[str, Any]:
        from src.work_board.contracts import WorkBoardOwner
        from src.workflows.repo_repair_stop import stop_repository_root

        owner = WorkBoardOwner(principal_id=owner_principal_id, session_id=owner_session_id)
        return await stop_repository_root(
            service,
            jobs,
            job_id=job_id,
            owner=owner,
            general_task_service=None,
            reason=reason,
        )

    async def _verify_fenced_rows(
        self,
        db: Any,
        *,
        job_id: str,
        owner_principal_id: str,
        previous_revision: int,
        current_fence: int,
        task_id: str | None,
        attempt_id: str | None,
        expected_task_revision: int | None,
        expected_fencing_token: int | None,
    ) -> tuple[WorkflowRunState, WorkBoardTask | None, WorkBoardAttempt | None]:
        """Verify run, task, and attempt CAS predicates under an active ``BEGIN IMMEDIATE`` transaction."""
        live_run = (
            await db.execute(
                select(WorkflowRunState)
                .where(col(WorkflowRunState.run_identity) == job_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if live_run is None:
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.NOT_FOUND,
                f"Workflow run '{job_id}' vanished before recovery commit",
                status_code=404,
            )
        if (
            live_run.owner_principal_id != owner_principal_id
            or live_run.revision != previous_revision
            or live_run.fencing_token != current_fence
            or live_run.status in SETTLED_STATUSES
        ):
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                "Workflow run state or fence changed concurrently before commit",
            )

        live_task: WorkBoardTask | None = None
        if task_id is not None:
            live_task = (
                await db.execute(
                    select(WorkBoardTask)
                    .where(col(WorkBoardTask.task_id) == task_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if live_task is None:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.NOT_FOUND,
                    f"WorkBoard task '{task_id}' vanished before recovery commit",
                    status_code=404,
                )
            if live_task.owner_principal_id != owner_principal_id:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.OWNER_MISMATCH,
                    "WorkBoard task owner mismatch before recovery commit",
                    status_code=403,
                )
            if expected_task_revision is not None and live_task.task_revision != expected_task_revision:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                    "Task revision changed concurrently before recovery commit",
                )

        live_attempt: WorkBoardAttempt | None = None
        if attempt_id is not None:
            live_attempt = await db.get(WorkBoardAttempt, attempt_id, populate_existing=True)
            if live_attempt is None:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.NOT_FOUND,
                    f"WorkBoard attempt '{attempt_id}' vanished before recovery commit",
                    status_code=404,
                )
            if live_attempt.ended_at is not None:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                    "WorkBoard attempt ended concurrently before recovery commit",
                )
            if task_id is not None and live_attempt.task_id != task_id:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                    "WorkBoard attempt task_id mismatch before recovery commit",
                )
            if (
                live_attempt.workflow_run_id != live_run.run_identity
                or live_attempt.fencing_token != live_run.fencing_token
                or (expected_fencing_token is not None and live_attempt.fencing_token != expected_fencing_token)
            ):
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                    "Attempt workflow binding or fencing token changed concurrently",
                )
        return live_run, live_task, live_attempt

    def _workspace_root(self) -> Path:
        root = (
            self._workspace_root_override
            if self._workspace_root_override is not None
            else Path(settings.workspace_dir).expanduser()
        )
        return root if root.is_absolute() else (Path.cwd() / root)

    def _producer_directory(
        self,
        registration: Mapping[str, Any] | None,
        iteration_id: str | None,
    ) -> Path | None:
        if registration is not None:
            raw_dir = registration.get("directory_path")
            if isinstance(raw_dir, str) and raw_dir and Path(raw_dir).is_absolute():
                return Path(raw_dir)
            return None
        if not iteration_id:
            return None
        return (
            self._workspace_root()
            / "artifacts"
            / "repo-sandbox"
            / "staging"
            / "original-producers"
            / iteration_id
        )

    def _verify_producer_provenance(
        self,
        run: WorkflowRunState,
        owner_principal_id: str,
        registration: Mapping[str, Any] | None,
    ) -> tuple[process_gone.ProducerFacts, str | None]:
        if registration is None:
            try:
                facts = process_gone.ProducerFacts.lane_only(self._workspace_root())
            except (OSError, ValueError) as exc:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.WITNESS_UNVERIFIED,
                    "Workspace lane lock unavailable for unregistered recovery proof",
                ) from exc
            return facts, None

        reg_job_id = registration.get("job_id")
        if not isinstance(reg_job_id, str) or not reg_job_id or reg_job_id != run.run_identity:
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.WITNESS_UNVERIFIED,
                "Producer registration job_id is missing or does not match workflow run",
            )
        reg_owner = registration.get("owner_principal_id")
        if not isinstance(reg_owner, str) or not reg_owner:
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.WITNESS_UNVERIFIED,
                "Producer registration owner_principal_id is missing",
            )
        if reg_owner != owner_principal_id:
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.OWNER_MISMATCH,
                "Producer registration owner_principal_id does not match operator",
                status_code=403,
            )
        reg_fence = registration.get("root_fence")
        if type(reg_fence) is not int or reg_fence != run.fencing_token:
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                "Producer registration fencing token is missing or does not match current run fence",
            )
        try:
            facts, reg_digest = producer.extract_restart_provenance(registration)
        except (ValueError, TypeError, KeyError) as exc:
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.WITNESS_UNVERIFIED,
                f"Original producer provenance verification failed: {exc}",
            ) from exc
        return facts, reg_digest

    def _inspect_completion(
        self,
        directory_path: Path | None,
        registration: dict[str, Any] | None,
        admission: Mapping[str, Any] | None,
    ) -> tuple[Completion, str | None, str | None, bool]:
        if directory_path is None:
            return "absent", None, None, False
        completion_path = directory_path / "completion.json"
        try:
            os.lstat(completion_path)
        except FileNotFoundError:
            return "absent", None, None, False
        except OSError:
            return "invalid", "original_producer_completion_unreadable", None, False
        if registration is None:
            return "invalid", "original_producer_registration_missing", None, False
        max_output = ((admission or {}).get("original_producer") or {}).get("max_output_bytes")
        if type(max_output) is not int or not 0 < max_output <= MAX_RESTART_OUTPUT_BYTES:
            return "invalid", "original_producer_admission_changed", None, False
        try:
            body, _outputs = self._verify_completion(registration, maximum_output=max_output)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            code = exc.args[0] if exc.args and isinstance(exc.args[0], str) else "original_producer_completion_invalid"
            return "invalid", code[:96], None, False
        outcome = body.get("outcome")
        if not isinstance(outcome, str):
            return "invalid", "original_producer_completion_schema", None, False
        return "valid", None, outcome, producer.completion_cleanup_proven(body)

    async def reconcile_run(
        self,
        *,
        owner_principal_id: str,
        job_id: str,
        expected_job_revision: int | None = None,
        expected_fencing_token: int | None = None,
        task_id: str | None = None,
        attempt_id: str | None = None,
        expected_task_revision: int | None = None,
        action: SourceRecoveryAction | str = SourceRecoveryAction.RECONCILE_RESTART_RECOVERY,
        source_service: Any = None,
        jobs: Any = None,
    ) -> ReconciliationReceipt:
        """Verify kernel-dead witness + lease fence + provenance and transition a wedged run."""
        try:
            resolved_action = (
                action if isinstance(action, SourceRecoveryAction) else SourceRecoveryAction(str(action))
            )
        except ValueError as exc:
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                f"Unsupported source recovery action '{action}'",
                status_code=422,
            ) from exc

        async with database.get_session() as db:
            run = (
                await db.execute(select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == job_id))
            ).scalar_one_or_none()
            if run is None:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.NOT_FOUND,
                    f"Workflow run '{job_id}' not found",
                    status_code=404,
                )
            task: WorkBoardTask | None = None
            attempt: WorkBoardAttempt | None = None
            if task_id is not None:
                task = (
                    await db.execute(select(WorkBoardTask).where(col(WorkBoardTask.task_id) == task_id))
                ).scalar_one_or_none()
                if task is None:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.NOT_FOUND,
                        f"WorkBoard task '{task_id}' not found",
                        status_code=404,
                    )
            if attempt_id is not None:
                attempt = await db.get(WorkBoardAttempt, attempt_id)
                if attempt is None:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.NOT_FOUND,
                        f"WorkBoard attempt '{attempt_id}' not found",
                        status_code=404,
                    )

            # ADR-043 D1: any authenticated session of the owning principal may close boot orphans.
            if run.owner_principal_id != owner_principal_id:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.OWNER_MISMATCH,
                    "Workflow run belongs to another principal",
                    status_code=403,
                )
            if task is not None and task.owner_principal_id != owner_principal_id:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.OWNER_MISMATCH,
                    "WorkBoard task belongs to another principal",
                    status_code=403,
                )
            if expected_task_revision is not None and task is not None and task.task_revision != expected_task_revision:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                    "Task revision changed before recovery commit",
                    details={"expected_task_revision": expected_task_revision, "actual_task_revision": task.task_revision},
                )
            if expected_job_revision is not None and run.revision != expected_job_revision:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                    "Job revision changed before recovery commit",
                    details={"expected_job_revision": expected_job_revision, "actual_job_revision": run.revision},
                )
            if expected_fencing_token is not None and run.fencing_token != expected_fencing_token:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                    "Job fencing token mismatch",
                    details={"expected_fencing_token": expected_fencing_token, "actual_fencing_token": run.fencing_token},
                )
            if attempt is not None:
                if attempt.ended_at is not None:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                        "WorkBoard attempt has already ended",
                    )
                if task_id is not None and attempt.task_id != task_id:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                        "WorkBoard attempt does not belong to target task",
                    )
                if attempt.workflow_run_id != run.run_identity or attempt.fencing_token != run.fencing_token:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                        "WorkBoard attempt binding or fencing token does not match workflow run",
                    )
                if expected_fencing_token is not None and attempt.fencing_token != expected_fencing_token:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                        "Attempt fencing token mismatch",
                        details={
                            "expected_fencing_token": expected_fencing_token,
                            "actual_attempt_fencing_token": attempt.fencing_token,
                        },
                    )
            if run.status in SETTLED_STATUSES:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                    f"Workflow run is already settled ({run.status})",
                )

            checkpoints = _parse_checkpoints(run.checkpoint_receipts_json)
            journal = _extract_journal_evidence(checkpoints)
            previous_run_status = str(run.status)
            previous_task_status = (
                str(getattr(task.status, "value", task.status)) if task is not None else None
            )
            previous_revision = int(run.revision)
            current_fence = int(run.fencing_token)
            owner_session_id = str(run.operator_session_id or "")

        if not (
            (journal["intent"] and not journal["result_recorded"])
            or journal["model_call_open"]
            or journal["stop_requested"]
            or journal["result_recorded"]
        ):
            raise RepoRestartRecoveryError(
                RecoveryRefusalCode.WITNESS_UNVERIFIED,
                "No recoverable open execution, producer registration, model call, or stop intent found",
            )

        registration: dict[str, Any] | None = journal["registration"]
        iteration_id: str | None = journal["iteration_id"]
        directory_path = self._producer_directory(registration, iteration_id)
        admission = (
            _read_admission_for_reconcile(directory_path, registration)
            if directory_path is not None
            else None
        )
        # Isolation proof comes strictly from verified, digest-bound admission.json (never from registration fallback).
        isolated = admission is not None and type(admission.get("isolation")) is dict

        marker: Marker = "unknown"
        if directory_path is not None and admission is not None:
            dir_identity = None if registration is None else (registration.get("ready") or {}).get("directory_identity")
            marker = producer.dispatch_marker_state(directory_path, admission, directory_identity=dir_identity)

        stage_presence, stage_path, stage_identity = _stage_info(admission, registration)
        completion, completion_error, completion_outcome, subreaper_proven = self._inspect_completion(
            directory_path,
            registration,
            admission,
        )

        # Observe kernel liveness proof when an execution intent is open without recorded results.
        producer_state: Producer = "not_observed"
        producer_proof: str | None = None
        registration_digest: str | None = None
        held_lane = None

        try:
            if journal["intent"] and not journal["result_recorded"]:
                facts, registration_digest = self._verify_producer_provenance(
                    run,
                    owner_principal_id,
                    registration,
                )
                observation = self._observe_producer(
                    facts,
                    boot_reader=self._boot_reader,
                    lane="retain",
                )
                verdict, proof_code = process_gone.classify_observation(observation)
                if verdict is process_gone.KernelProofVerdict.ALIVE:
                    assert isinstance(observation, process_gone.Alive)
                    try:
                        alive_pid = observation.pid
                    finally:
                        observation.close()
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.PRODUCER_STILL_ALIVE,
                        f"Original producer process (pid={alive_pid}) is still alive",
                        status_code=409,
                        details={"pid": alive_pid},
                    )
                if verdict is process_gone.KernelProofVerdict.UNPROVEN:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.WITNESS_UNVERIFIED,
                        f"Kernel liveness proof is unproven ({proof_code})",
                        status_code=409,
                        details={"unproven_reason": proof_code},
                    )
                assert isinstance(observation, process_gone.Gone)
                held_lane = observation.lane
                producer_state = "gone"
                producer_proof = observation.kind
            elif registration is not None:
                _, registration_digest = self._verify_producer_provenance(
                    run,
                    owner_principal_id,
                    registration,
                )

            if (
                resolved_action is SourceRecoveryAction.SETTLE_ORIGINAL_HOST_BOOT_CLEANUP
                and producer_proof != "boot_changed"
            ):
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.WITNESS_UNVERIFIED,
                    "Action 'settle_original_host_boot_cleanup' requires a verified 'boot_changed' kernel proof",
                    status_code=409,
                    details={"producer_proof": producer_proof},
                )

            restart_facts = RestartFacts(
                job_id=job_id,
                iteration_id=iteration_id,
                settled=False,
                model_call_open=bool(journal["model_call_open"]),
                intent=bool(journal["intent"]),
                registered=bool(journal["registered"]),
                result_recorded=bool(journal["result_recorded"]),
                stop_requested=bool(journal["stop_requested"]),
                producer_directory=_directory_presence(directory_path),
                marker=marker,
                completion=completion,
                completion_error=completion_error,
                completion_outcome=completion_outcome,
                isolated=isolated,
                stage=stage_presence,
                producer=producer_state,
                producer_proof=producer_proof,
            )
            decision: Decision = classify(restart_facts)

            if decision.action == "await_exit":
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.PRODUCER_STILL_ALIVE,
                    "Original producer is still running; wait for exit event",
                    status_code=409,
                )
            if decision.action == "blocked":
                refusal_code = (
                    RecoveryRefusalCode.DESCENDANTS_UNPROVEN
                    if decision.reason
                    in {
                        "restart_commands_unproven_outside_sandbox",
                        "restart_evidence_invalid_unproven",
                    }
                    else RecoveryRefusalCode.WITNESS_UNVERIFIED
                )
                raise RepoRestartRecoveryError(
                    refusal_code,
                    f"Restart recovery refused fail-closed ({decision.reason})",
                    status_code=409,
                    details={"decision_reason": decision.reason},
                )
            if decision.action == "no_action":
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                    f"No recovery action applicable ({decision.reason})",
                    status_code=409,
                )

            descendants_proof = decision.descendants_gone or restart_descendants_gone(restart_facts)

            if decision.action == "adopt" and resolved_action in {
                SourceRecoveryAction.RECONCILE_ORIGINAL_CLEANUP,
                SourceRecoveryAction.SETTLE_ORIGINAL_HOST_BOOT_CLEANUP,
            }:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                    f"Action '{resolved_action.value}' is negative cleanup only and cannot adopt a verified completion",
                    status_code=409,
                )

            new_run_status = previous_run_status
            new_task_status: str | None = previous_task_status
            outcome: RecoveryOutcome

            if decision.action == "adopt":
                # Fail closed: NEVER adopt a result unless subreaper ECHILD cleanup OR kernel descendants_gone is proven.
                if not subreaper_proven and descendants_proof is None:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.DESCENDANTS_UNPROVEN,
                        "Cannot adopt restart completion without proven subreaper or descendants-gone cleanup",
                        status_code=409,
                    )
                outcome = RecoveryOutcome.ADOPTED_RESULT
                if completion_outcome == "completed_requested_checks":
                    new_run_status = "succeeded"
                    new_task_status = WorkBoardStatus.review.value if task_id is not None else None
                elif completion_outcome in {"interrupted_prefix", "zero_command_prefix"}:
                    new_run_status = "degraded"
                    new_task_status = WorkBoardStatus.blocked.value if task_id is not None else None
                else:
                    new_run_status = "failed"
                    new_task_status = WorkBoardStatus.blocked.value if task_id is not None else None
            elif decision.action == "close_no_result":
                assert decision.classification is not None and decision.effects is not None
                outcome = RecoveryOutcome.CLOSED_NO_RESULT
                new_run_status = previous_run_status
                new_task_status = previous_task_status
            else:
                outcome = RecoveryOutcome.RESUMED

            audit_event_id = uuid.uuid4().hex
            now = get_clock().now(timezone.utc)
            physical_record_dict: dict[str, Any] | None = None
            stop_status = StopDelegationStatus.NOT_APPLICABLE

            if decision.action == "adopt":
                publisher = self._completion_publisher
                if publisher is None:
                    if source_service is None or jobs is None:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.WITNESS_UNVERIFIED,
                            "Canonical completion writer is required to adopt restart completion; refusing synthetic checkpoint write",
                            status_code=409,
                        )
                    publisher = self._default_publish_completion

                # Verify fenced DB state before releasing lane and delegating to canonical writer.
                async with database.get_session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    await self._verify_fenced_rows(
                        db,
                        job_id=job_id,
                        owner_principal_id=owner_principal_id,
                        previous_revision=previous_revision,
                        current_fence=current_fence,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        expected_task_revision=expected_task_revision,
                        expected_fencing_token=expected_fencing_token,
                    )

                # Release held_lane before invoking canonical writer so it can acquire the producer flock cleanly.
                if held_lane is not None:
                    held_lane.release()
                    held_lane = None

                try:
                    await publisher(
                        service=source_service,
                        jobs=jobs,
                        job_id=job_id,
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                        expected_job_revision=previous_revision,
                    )
                except RepoRestartRecoveryError:
                    raise
                except Exception as exc:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.WITNESS_UNVERIFIED,
                        f"Canonical completion writer rejected adoption ({type(exc).__name__})",
                        status_code=409,
                    ) from exc

                # Read back committed state and verify the canonical writer actually committed adoption.
                async with database.get_session() as db:
                    committed_run = (
                        await db.execute(
                            select(WorkflowRunState)
                            .where(col(WorkflowRunState.run_identity) == job_id)
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    if committed_run is None:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.NOT_FOUND,
                            f"Workflow run '{job_id}' vanished during adoption",
                            status_code=404,
                        )
                    committed_checkpoints = _parse_checkpoints(committed_run.checkpoint_receipts_json)
                    committed_ids = {str(item["checkpoint_id"]) for item in committed_checkpoints}
                    cleanup_readback_committed = bool(
                        iteration_id
                        and f"repository:cleanup:{iteration_id}" in committed_ids
                        and f"repository:readback:{iteration_id}" in committed_ids
                    )
                    if not cleanup_readback_committed and committed_run.status not in SETTLED_STATUSES:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.WITNESS_UNVERIFIED,
                            "Canonical completion writer did not commit cleanup/readback or settle the run",
                            status_code=409,
                        )
                    committed_task = (
                        (
                            await db.execute(
                                select(WorkBoardTask)
                                .where(col(WorkBoardTask.task_id) == task_id)
                                .execution_options(populate_existing=True)
                            )
                        ).scalar_one_or_none()
                        if task_id is not None
                        else None
                    )
                    new_run_status = str(committed_run.status)
                    new_revision = int(committed_run.revision)
                    if committed_task is not None:
                        new_task_status = str(getattr(committed_task.status, "value", committed_task.status))

                    receipt_body = {
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "job_id": job_id,
                        "owner_principal_id": owner_principal_id,
                        "action": resolved_action.value,
                        "outcome": outcome.value,
                        "reason": decision.reason,
                        "classification": decision.classification,
                        "effects": decision.effects,
                        "producer_gone_kind": producer_proof,
                        "descendants_gone_kind": descendants_proof,
                        "stop_status": stop_status.value,
                        "previous_run_status": previous_run_status,
                        "new_run_status": new_run_status,
                        "previous_revision": previous_revision,
                        "new_revision": new_revision,
                        "fencing_token": current_fence,
                    }
                    receipt_digest = _digest_payload(receipt_body)
                    db.add(
                        AuditEvent(
                            id=audit_event_id,
                            actor=owner_principal_id,
                            event_type=f"repo_restart_recovery_{outcome.value}",
                            tool_name="repo_restart_reconciler",
                            summary=f"ADR-043 kernel-proof restart recovery ({outcome.value}: {decision.reason})",
                            details_json=json.dumps(
                                {
                                    **receipt_body,
                                    "receipt_digest": receipt_digest,
                                    "subreaper_cleanup_proven": subreaper_proven,
                                    "physical_cleanup_record": None,
                                    "delegated_to_canonical_writer": True,
                                },
                                sort_keys=True,
                            ),
                        )
                    )
            elif decision.action == "close_no_result":
                assert decision.classification is not None and decision.effects is not None

                # Fail closed if the Root's sealed inventory predates repository:physical-cleanup:v1 (v3/v4).
                inv_schema = journal.get("inventory_schema")
                if inv_schema is not None and inv_schema not in {
                    "repository.checkpoint_inventory.v3",
                    "repository.checkpoint_inventory.v4",
                }:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.WITNESS_UNVERIFIED,
                        f"Root sealed inventory '{inv_schema}' does not reserve '{PHYSICAL_CLEANUP_CHECKPOINT_ID}'",
                        status_code=409,
                    )

                # Fail closed when stage presence is unknown unless provably undispatched with no stage created.
                provably_no_stage = (
                    not journal["registered"]
                    and (marker == "absent" or restart_facts.producer_directory == "absent")
                )
                if stage_presence == "unknown" and not provably_no_stage:
                    raise RepoRestartRecoveryError(
                        RecoveryRefusalCode.WITNESS_UNVERIFIED,
                        "Staging directory presence/identity is unknown; refusing to record stage.removed=True",
                        status_code=409,
                        details={"stage_presence": stage_presence},
                    )

                # Phase 1: Short BEGIN IMMEDIATE CAS pre-check BEFORE touching the filesystem.
                # Releases SQLite's write lock immediately before recursive dir_fd removal.
                async with database.get_session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    await self._verify_fenced_rows(
                        db,
                        job_id=job_id,
                        owner_principal_id=owner_principal_id,
                        previous_revision=previous_revision,
                        current_fence=current_fence,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        expected_task_revision=expected_task_revision,
                        expected_fencing_token=expected_fencing_token,
                    )

                # Phase 2: Remove staging directory strictly OUTSIDE BEGIN IMMEDIATE while holding held_lane.
                # Never record stage.removed=False silently: fail closed if removal is not verified True.
                if stage_presence == "present" and stage_path is not None:
                    stage_removed = bool(self._stage_remover(stage_path, stage_identity))
                    if not stage_removed:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.WITNESS_UNVERIFIED,
                            "Staging directory removal failed; refusing to commit closing record",
                            status_code=409,
                            details={"stage_removed": False},
                        )

                completion_label = (
                    f"invalid:{completion_error or 'unknown'}"
                    if completion == "invalid"
                    else "absent"
                )
                physical_record = PhysicalCleanupRecord(
                    iteration_id=iteration_id,
                    registration_digest=registration_digest,
                    classification=decision.classification,
                    producer_gone={"kind": producer_proof or "not_applicable"},
                    descendants_gone=(
                        {"kind": decision.descendants_gone}
                        if decision.descendants_gone is not None
                        else None
                    ),
                    dispatch_marker=marker,
                    completion=completion_label,
                    stage=PhysicalCleanupStage(
                        identity=list(stage_identity) if stage_identity is not None else None,
                        removed=True,
                    ),
                    effects=decision.effects,
                )
                physical_record_dict = physical_record.canonical_payload()

                # Phase 3: Short BEGIN IMMEDIATE commit of repository:physical-cleanup:v1 ONLY.
                # Per ADR-043, leaves the Root non-terminal (never jumps directly to status="failed").
                new_run_status = previous_run_status
                new_task_status = previous_task_status
                new_revision = previous_revision
                already_recorded = False
                async with database.get_session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    live_run, _live_task, _live_attempt = await self._verify_fenced_rows(
                        db,
                        job_id=job_id,
                        owner_principal_id=owner_principal_id,
                        previous_revision=previous_revision,
                        current_fence=current_fence,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        expected_task_revision=expected_task_revision,
                        expected_fencing_token=expected_fencing_token,
                    )
                    live_checkpoints = _parse_checkpoints(live_run.checkpoint_receipts_json)
                    already_recorded = any(
                        item.get("checkpoint_id") == PHYSICAL_CLEANUP_CHECKPOINT_ID
                        for item in live_checkpoints
                    )
                    if not already_recorded:
                        live_checkpoints = _append_checkpoint(
                            live_checkpoints,
                            checkpoint_id=PHYSICAL_CLEANUP_CHECKPOINT_ID,
                            payload=physical_record_dict,
                            fencing_token=current_fence,
                        )
                        live_run.checkpoint_receipts_json = json.dumps(
                            live_checkpoints, sort_keys=True, separators=(",", ":")
                        )
                        new_revision = previous_revision + 1
                        live_run.revision = new_revision
                        live_run.updated_at = now
                        db.add(live_run)

                # Phase 4: Release held_lane BEFORE invoking canonical Stop owner so it can acquire its own flock.
                if held_lane is not None:
                    held_lane.release()
                    held_lane = None

                # Phase 5: Delegate Stop/release sequence.
                # Note: repo_repair_stop._positive_witness does not yet accept repository:physical-cleanup:v1
                # without repository:cleanup/readback; calling stop_repository_root directly on a dispatched
                # close_no_result Root would commit a dangling repository:stop-intent:v1 before raising.
                # Keep stop_status=PENDING honestly until that separate Stop-witness slice lands.
                runner = self._stop_runner
                if runner is None and source_service is not None and jobs is not None:
                    if journal["result_recorded"]:
                        runner = self._default_stop_runner
                    else:
                        stop_status = StopDelegationStatus.PENDING
                if runner is None:
                    if stop_status is StopDelegationStatus.NOT_APPLICABLE:
                        stop_status = StopDelegationStatus.UNAVAILABLE
                else:
                    stop_reason = (
                        str(journal["stop_intent_reason"])
                        if journal["stop_requested"] and journal.get("stop_intent_reason")
                        else "operator_cancelled"
                    )
                    try:
                        stop_result = await runner(
                            service=source_service,
                            jobs=jobs,
                            job_id=job_id,
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                            reason=stop_reason,
                        )
                        stop_status = (
                            StopDelegationStatus.PENDING
                            if bool(stop_result.get("pending"))
                            else StopDelegationStatus.COMPLETED
                        )
                    except Exception as exc:
                        _logger.warning(
                            "ADR-043 canonical Stop delegation remained pending for job_id=%s: %s",
                            job_id,
                            type(exc).__name__,
                        )
                        stop_status = StopDelegationStatus.PENDING

                # Phase 6: Read back actual committed DB state and emit AuditEvent with the EXACT final receipt_digest.
                async with database.get_session() as db:
                    post_run = (
                        await db.execute(
                            select(WorkflowRunState)
                            .where(col(WorkflowRunState.run_identity) == job_id)
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    post_task = (
                        (
                            await db.execute(
                                select(WorkBoardTask)
                                .where(col(WorkBoardTask.task_id) == task_id)
                                .execution_options(populate_existing=True)
                            )
                        ).scalar_one_or_none()
                        if task_id is not None
                        else None
                    )
                    if post_run is not None:
                        new_run_status = str(post_run.status)
                        new_revision = int(post_run.revision)
                    if post_task is not None:
                        new_task_status = str(getattr(post_task.status, "value", post_task.status))

                    receipt_body = {
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "job_id": job_id,
                        "owner_principal_id": owner_principal_id,
                        "action": resolved_action.value,
                        "outcome": outcome.value,
                        "reason": decision.reason,
                        "classification": decision.classification,
                        "effects": decision.effects,
                        "producer_gone_kind": producer_proof,
                        "descendants_gone_kind": descendants_proof,
                        "stop_status": stop_status.value,
                        "previous_run_status": previous_run_status,
                        "new_run_status": new_run_status,
                        "previous_revision": previous_revision,
                        "new_revision": new_revision,
                        "fencing_token": current_fence,
                    }
                    receipt_digest = _digest_payload(receipt_body)
                    db.add(
                        AuditEvent(
                            id=audit_event_id,
                            actor=owner_principal_id,
                            event_type=f"repo_restart_recovery_{outcome.value}",
                            tool_name="repo_restart_reconciler",
                            summary=f"ADR-043 kernel-proof restart physical cleanup ({decision.reason})",
                            details_json=json.dumps(
                                {
                                    **receipt_body,
                                    "receipt_digest": receipt_digest,
                                    "subreaper_cleanup_proven": subreaper_proven,
                                    "physical_cleanup_record": physical_record_dict,
                                },
                                sort_keys=True,
                            ),
                        )
                    )
            else:
                # decision.action == "resume": verify fence, release lane, then delegate to canonical owner.
                async with database.get_session() as db:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    await self._verify_fenced_rows(
                        db,
                        job_id=job_id,
                        owner_principal_id=owner_principal_id,
                        previous_revision=previous_revision,
                        current_fence=current_fence,
                        task_id=task_id,
                        attempt_id=attempt_id,
                        expected_task_revision=expected_task_revision,
                        expected_fencing_token=expected_fencing_token,
                    )

                if journal["stop_requested"]:
                    runner = self._stop_runner
                    if runner is None and source_service is not None and jobs is not None:
                        runner = self._default_stop_runner
                    if runner is None:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.WITNESS_UNVERIFIED,
                            "Canonical Stop owner is required to resume stop_intent; refusing direct status write",
                            status_code=409,
                        )
                    if held_lane is not None:
                        held_lane.release()
                        held_lane = None
                    stop_reason = str(journal.get("stop_intent_reason") or "operator_cancelled")
                    try:
                        stop_result = await runner(
                            service=source_service,
                            jobs=jobs,
                            job_id=job_id,
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                            reason=stop_reason,
                        )
                        stop_status = (
                            StopDelegationStatus.PENDING
                            if bool(stop_result.get("pending"))
                            else StopDelegationStatus.COMPLETED
                        )
                    except RepoRestartRecoveryError:
                        raise
                    except Exception as exc:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.WITNESS_UNVERIFIED,
                            f"Canonical Stop owner rejected resume ({type(exc).__name__})",
                            status_code=409,
                        ) from exc
                else:
                    publisher = self._completion_publisher
                    if publisher is None and source_service is not None and jobs is not None:
                        publisher = self._default_publish_completion
                    if publisher is None:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.WITNESS_UNVERIFIED,
                            "Canonical completion writer is required to resume recorded result; refusing direct status write",
                            status_code=409,
                        )
                    if held_lane is not None:
                        held_lane.release()
                        held_lane = None
                    try:
                        await publisher(
                            service=source_service,
                            jobs=jobs,
                            job_id=job_id,
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                            expected_job_revision=previous_revision,
                        )
                    except RepoRestartRecoveryError:
                        raise
                    except Exception as exc:
                        raise RepoRestartRecoveryError(
                            RecoveryRefusalCode.WITNESS_UNVERIFIED,
                            f"Canonical completion writer rejected resume ({type(exc).__name__})",
                            status_code=409,
                        ) from exc

                async with database.get_session() as db:
                    resumed_run = (
                        await db.execute(
                            select(WorkflowRunState)
                            .where(col(WorkflowRunState.run_identity) == job_id)
                            .execution_options(populate_existing=True)
                        )
                    ).scalar_one_or_none()
                    resumed_task = (
                        (
                            await db.execute(
                                select(WorkBoardTask)
                                .where(col(WorkBoardTask.task_id) == task_id)
                                .execution_options(populate_existing=True)
                            )
                        ).scalar_one_or_none()
                        if task_id is not None
                        else None
                    )
                    if resumed_run is not None:
                        new_run_status = str(resumed_run.status)
                        new_revision = int(resumed_run.revision)
                    else:
                        new_revision = previous_revision
                    if resumed_task is not None:
                        new_task_status = str(getattr(resumed_task.status, "value", resumed_task.status))

                    receipt_body = {
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "job_id": job_id,
                        "owner_principal_id": owner_principal_id,
                        "action": resolved_action.value,
                        "outcome": outcome.value,
                        "reason": decision.reason,
                        "classification": decision.classification,
                        "effects": decision.effects,
                        "producer_gone_kind": producer_proof,
                        "descendants_gone_kind": descendants_proof,
                        "stop_status": stop_status.value,
                        "previous_run_status": previous_run_status,
                        "new_run_status": new_run_status,
                        "previous_revision": previous_revision,
                        "new_revision": new_revision,
                        "fencing_token": current_fence,
                    }
                    receipt_digest = _digest_payload(receipt_body)
                    db.add(
                        AuditEvent(
                            id=audit_event_id,
                            actor=owner_principal_id,
                            event_type=f"repo_restart_recovery_{outcome.value}",
                            tool_name="repo_restart_reconciler",
                            summary=f"ADR-043 kernel-proof restart resume ({decision.reason})",
                            details_json=json.dumps(
                                {
                                    **receipt_body,
                                    "receipt_digest": receipt_digest,
                                    "subreaper_cleanup_proven": subreaper_proven,
                                    "physical_cleanup_record": None,
                                    "delegated_to_canonical_writer": True,
                                },
                                sort_keys=True,
                            ),
                        )
                    )

            return ReconciliationReceipt(
                task_id=task_id,
                attempt_id=attempt_id,
                job_id=job_id,
                owner_principal_id=owner_principal_id,
                outcome=outcome,
                reason=decision.reason,
                classification=decision.classification,
                effects=decision.effects,
                producer_gone_kind=producer_proof,
                descendants_gone_kind=descendants_proof,
                subreaper_cleanup_proven=subreaper_proven,
                previous_run_status=previous_run_status,
                new_run_status=new_run_status,
                previous_task_status=previous_task_status,
                new_task_status=new_task_status,
                previous_revision=previous_revision,
                new_revision=new_revision,
                fencing_token=current_fence,
                physical_cleanup_record=physical_record_dict,
                stop_status=stop_status,
                audit_event_id=audit_event_id,
                receipt_digest=receipt_digest,
            )
        finally:
            if held_lane is not None:
                held_lane.release()

    async def reconcile_task(
        self,
        *,
        owner_principal_id: str,
        task_id: str,
        expected_task_revision: int,
        expected_job_revision: int | None = None,
        expected_fencing_token: int | None = None,
        action: SourceRecoveryAction | str = SourceRecoveryAction.RECONCILE_RESTART_RECOVERY,
        source_service: Any = None,
        jobs: Any = None,
    ) -> ReconciliationReceipt:
        """Resolve a wedged WorkBoard task + latest open attempt + workflow run and reconcile it."""
        async with database.get_session() as db:
            task = (
                await db.execute(select(WorkBoardTask).where(col(WorkBoardTask.task_id) == task_id))
            ).scalar_one_or_none()
            if task is None:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.NOT_FOUND,
                    f"WorkBoard task '{task_id}' not found",
                    status_code=404,
                )
            if task.owner_principal_id != owner_principal_id:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.OWNER_MISMATCH,
                    "WorkBoard task belongs to another principal",
                    status_code=403,
                )
            if task.task_revision != expected_task_revision:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.LEASE_FENCE_MISMATCH,
                    "Task revision changed before recovery",
                    details={"expected_task_revision": expected_task_revision, "actual_task_revision": task.task_revision},
                )
            attempt = (
                await db.execute(
                    select(WorkBoardAttempt)
                    .where(col(WorkBoardAttempt.task_id) == task_id)
                    .order_by(desc(col(WorkBoardAttempt.created_at)), desc(col(WorkBoardAttempt.attempt_id)))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if attempt is None or not attempt.workflow_run_id:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                    "WorkBoard task has no linked durable workflow attempt to recover",
                )
            if attempt.ended_at is not None:
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE,
                    "Latest WorkBoard attempt has already ended and is not recoverable",
                )
            attempt_id = attempt.attempt_id
            job_id = attempt.workflow_run_id

        return await self.reconcile_run(
            owner_principal_id=owner_principal_id,
            job_id=job_id,
            expected_job_revision=expected_job_revision,
            expected_fencing_token=expected_fencing_token,
            task_id=task_id,
            attempt_id=attempt_id,
            expected_task_revision=expected_task_revision,
            action=action,
            source_service=source_service,
            jobs=jobs,
        )


repo_restart_reconciler = RepoRestartReconciler()

__all__ = [
    "CanonicalCompletionPublisher",
    "CanonicalStopRunner",
    "MAX_PHYSICAL_CLEANUP_BYTES",
    "PHYSICAL_CLEANUP_CHECKPOINT_ID",
    "PhysicalCleanupRecord",
    "PhysicalCleanupStage",
    "ProducerObserver",
    "ReconciliationReceipt",
    "RecoveryOutcome",
    "RecoveryRefusalCode",
    "RepoRestartReconciler",
    "RepoRestartRecoveryError",
    "RestartCompletionVerifier",
    "SourceRecoveryAction",
    "SourceRecoveryRequest",
    "StageRemover",
    "StopDelegationStatus",
    "repo_restart_reconciler",
]

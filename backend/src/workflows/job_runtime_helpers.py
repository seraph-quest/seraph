"""Pure validation, fencing, ledger, reconciliation, and serialization helpers.

Extracted from ``src/workflows/job_runtime.py`` (#1520).  All names remain
re-exported from ``src.workflows.job_runtime``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import and_, false, or_, true
from sqlalchemy.orm import aliased
from sqlmodel import col, select

from src.db.models import ApprovalRequest, Goal, WorkflowRunState
from src.utils.canonical import as_utc, canonical, digest, utc_now
from src.workflows.job_runtime_contracts import (
    CONNECTOR_READ_JOB_KIND,
    CONNECTOR_SEND_JOB_KIND,
    DURABLE_JOB_RECORD_SCHEMA_VERSION,
    DURABLE_JOB_STATUSES,
    DURABLE_JOB_TERMINAL_STATUSES,
    DURABLE_JOB_TRANSITIONS,
    DurableJobAdmissionDenied,
    DurableJobError,
    DurableJobIdempotencyConflict,
    DurableJobIdentity,
    DurableJobLeaseError,
    DurableJobNotFound,
    DurableJobRoutinePublicationAdmissionGuard,
    DurableJobSpec,
    DurableJobTransitionError,
    EFFECT_RECONCILIATION_REQUIRED_REASONS,
    NativePhysicalCleanupBinding,
    RECONCILIATION_RECEIPT_FIELDS,
    RECONCILIATION_RECEIPT_STATUSES,
    REMOTE_INFERENCE_EFFECT_STATUSES,
    REMOTE_INFERENCE_RECEIPT_FIELDS,
    REMOTE_INFERENCE_RECEIPT_STATUSES,
    SINGLE_REMOTE_CALL_JOB_KINDS,
    UNCERTAIN_EXTERNAL_EFFECT_STATUSES,
    UNRESOLVED_EFFECT_STATUSES,
    UNSAFE_RETRY_REASONS,
    _REPO_REPAIR_RESERVATION_CHECKPOINT_IDS,
    _jr_canonical,
    _jr_serialize,
    _jr_utc_now,
)

# Historical private aliases kept for internal use within helpers; module-level
# monkeypatches on ``src.workflows.job_runtime`` are honored via ``_jr_*``.
_utc_now = _jr_utc_now
_as_utc = as_utc
_canonical = _jr_canonical
_digest = digest


def _native_physical_witness(kind: str, witness: Any, binding: NativePhysicalCleanupBinding) -> None:
    """Closed native platform provenance; fixed owner checks physical truth."""
    source_common = {"platform", "boot_id", "pid", "runtime_nonce", "connection_id",
                     "scope_digest", "original_cursor_revision"}
    source_linux = source_common | {"pid_start_ticks", "pid_namespace"}
    source_darwin = source_common | {"pid_start_sec", "pid_start_usec"}
    browser = {"schema_version", "pid", "process_nonce", "context_nonce", "job_digest",
               "root_path_digest", "root_device", "root_inode", "lock_device", "lock_inode",
               "boot_platform", "boot_session_id", "positive_cleanup_required"}
    if not isinstance(witness, dict):
        raise DurableJobTransitionError("native physical witness schema changed")
    platform = witness.get("platform" if kind == "connection_source_sync" else "boot_platform")
    if not isinstance(platform, str) or platform not in {"linux", "darwin"}:
        raise DurableJobTransitionError("native physical platform is unknown")
    expected = (source_linux if platform == "linux" else source_darwin) if kind == "connection_source_sync" else browser
    if set(witness) != expected:
        raise DurableJobTransitionError("native physical witness schema changed")
    import uuid
    boot = witness["boot_id"] if kind == "connection_source_sync" else witness["boot_session_id"]
    try:
        # Browser witnesses may carry the upper-case macOS form (#1358); accept
        # any case but only a well-formed, non-zero UUID. Connection-source
        # witnesses stay canonical lower-case as before.
        if (not isinstance(boot, str) or len(boot) != 36 or uuid.UUID(boot).int == 0
                or (kind == "connection_source_sync" and str(uuid.UUID(boot)) != boot)
                or str(uuid.UUID(boot)) != boot.lower()):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise DurableJobTransitionError("native physical boot identity is invalid") from None
    integers = (["pid", "original_cursor_revision", "pid_namespace"] if platform == "linux" else
                ["pid", "original_cursor_revision", "pid_start_sec", "pid_start_usec"]) if kind == "connection_source_sync" else ["pid", "root_device", "root_inode", "lock_device", "lock_inode"]
    for key in integers:
        minimum = 1 if key in {"pid", "pid_namespace", "pid_start_sec", "root_inode", "lock_inode"} else 0
        if type(witness[key]) is not int or witness[key] < minimum:
            raise DurableJobTransitionError("native physical integer identity is invalid")
    if witness["pid"] > 2147483647:
        raise DurableJobTransitionError("native physical PID is invalid")
    nonces = ["runtime_nonce"] if kind == "connection_source_sync" else ["process_nonce", "context_nonce"]
    if any(not isinstance(witness[key], str) or re.fullmatch(r"[0-9a-f]{32}", witness[key]) is None for key in nonces):
        raise DurableJobTransitionError("native physical owner nonce is invalid")
    if kind == "connection_source_sync":
        if (not isinstance(witness["connection_id"], str) or not 0 < len(witness["connection_id"]) <= 128
            or binding.resource_claim != "connection-sync:" + witness["connection_id"]
            or not isinstance(witness["scope_digest"], str) or re.fullmatch(r"[0-9a-f]{64}", witness["scope_digest"]) is None):
            raise DurableJobTransitionError("native source scope witness is invalid")
        if platform == "linux" and (not isinstance(witness["pid_start_ticks"], str)
            or re.fullmatch(r"[0-9]{1,32}", witness["pid_start_ticks"]) is None):
            raise DurableJobTransitionError("native Linux process witness is invalid")
        if platform == "darwin" and witness["pid_start_usec"] >= 1000000:
            raise DurableJobTransitionError("native Darwin process witness is invalid")
    elif (type(witness["schema_version"]) is not int or witness["schema_version"] != 4
          or witness["positive_cleanup_required"] is not True
          or witness["job_digest"] != hashlib.sha256(binding.job_id.encode()).hexdigest()
          or not isinstance(witness["root_path_digest"], str) or re.fullmatch(r"[0-9a-f]{64}", witness["root_path_digest"]) is None):
        raise DurableJobTransitionError("native browser scope witness is invalid")


def durable_lease_id(job_id: str, fencing_token: int) -> str:
    """Derive the stable identity for one persisted lease epoch.

    ``WorkflowRunState`` predates an explicit lease-id column.  The job
    identity and fencing token are both durable and immutable for a lease
    epoch, so their digest gives recovery a stable, non-secret lease handle
    without introducing another mutable source of truth.
    """
    normalized_job_id = str(job_id or "").strip()
    if not normalized_job_id:
        raise ValueError("job_id is required to derive a lease id")
    try:
        normalized_fencing_token = int(fencing_token)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("fencing_token is required to derive a lease id") from exc
    if normalized_fencing_token < 0:
        raise ValueError("fencing_token must be nonnegative")
    digest = _digest(
        {
            "job_id": normalized_job_id,
            "fencing_token": normalized_fencing_token,
        }
    )
    return f"lease:{digest[:32]}"


def _text(value: Any, default: str = "") -> str:
    result = str(value or "").strip()
    return result or default


def _string_list(value: Iterable[Any] | None) -> list[str]:
    if value is None:
        return []
    return sorted({str(item).strip() for item in value if str(item or "").strip()})


def _json_load(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return fallback


def _bounded_checkpoint_receipts(
    history: Iterable[Any],
    *,
    limit: int = 50,
) -> list[Any]:
    """Trim checkpoint history while retaining an unresolved repair hold.

    Checkpoint receipts are intentionally bounded because they are persisted
    in one JSON column.  A repair reservation is also the cross-process
    execution lock, so evicting its held receipt would let a successor pass
    the durable admission query after a worker crash.  Preserve the latest
    reservation and release receipts within the same bound and use the
    remaining slots for ordinary history.  Malformed special receipts are
    retained too; the repair parser then fails closed instead of treating
    corruption as an absent reservation.
    """

    try:
        bounded_limit = max(1, int(limit))
    except (TypeError, ValueError, OverflowError):
        bounded_limit = 50
    items = list(history) if isinstance(history, Iterable) else []
    from src.workflows.general_task_guard import protected_checkpoint_ids
    protected_ids = protected_checkpoint_ids(items)
    protected_ids |= {item.get("checkpoint_id") for item in items if isinstance(item, Mapping)
        and item.get("checkpoint_id") in {"document-capacity", "document-child", "document-reaped"}}
    document_children = [item for item in items if isinstance(item, Mapping)
        and item.get("checkpoint_id") == "document-child"]
    if len(document_children) > 1 or any(type(item.get("payload")) is not dict for item in document_children):
        raise DurableJobTransitionError("malformed document process child checkpoint")
    latest_special: dict[str, tuple[int, Any]] = {}
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        checkpoint_id = _text(item.get("checkpoint_id"))
        if checkpoint_id in _REPO_REPAIR_RESERVATION_CHECKPOINT_IDS or checkpoint_id in protected_ids:
            latest_special[checkpoint_id] = (index, item)
    special_indexes = {index for index, _item in latest_special.values()}
    ordinary = [
        (index, item)
        for index, item in enumerate(items)
        if index not in special_indexes
    ]
    retained_special = list(latest_special.values())
    if len(retained_special) > bounded_limit:
        raise DurableJobTransitionError("protected checkpoint capacity reached")
    ordinary_slots = max(0, bounded_limit - len(retained_special))
    selected = ordinary[-ordinary_slots:] if ordinary_slots else []
    selected.extend(retained_special)
    selected.sort(key=lambda pair: pair[0])
    return [item for _index, item in selected]


def _cleanup_reservation_pending(run: WorkflowRunState) -> bool:
    """Return whether an exact private cleanup is between intent and receipt."""

    checkpoints = _json_load(getattr(run, "checkpoint_receipts_json", None), [])
    if not isinstance(checkpoints, list):
        return False
    for item in reversed(checkpoints):
        if not isinstance(item, dict):
            continue
        payload = item.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("kind") == "repo_repair_artifact_cleanup":
            return payload.get("status") in {"deletion_pending", "cleanup_required"}
    return False


def _effect_ledger_or_raise(raw: str | None) -> list[dict[str, Any]]:
    """Load effect history without treating corruption as an empty ledger."""
    if raw is None or not str(raw).strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise DurableJobTransitionError(
            "durable effect history is malformed; reconciliation is required"
        ) from exc
    if not isinstance(parsed, list) or any(not isinstance(item, dict) for item in parsed):
        raise DurableJobTransitionError(
            "durable effect history is malformed; reconciliation is required"
        )
    return parsed


def _rowcount_is_one(result: Any) -> bool:
    """Treat exactly one affected durable row as a successful CAS write."""
    return getattr(result, "rowcount", None) == 1


def _revision(run: WorkflowRunState) -> int:
    """Read a migrated row revision while tolerating pre-CAS test doubles."""
    return max(int(getattr(run, "revision", 0) or 0), 0)


def _general_task_approval_wait(run) -> bool:
    if run.job_kind != "agent.task.v1":
        return False
    checkpoints = _json_load(run.checkpoint_receipts_json, [])
    return run.failure_reason == "general_task_approval_required" or any(
        isinstance(item, dict) and isinstance(item.get("payload"), dict)
        and item["payload"].get("phase") == "approval_precontact"
        for item in checkpoints if isinstance(checkpoints, list))


def _job_has_unsafe_effects(effects: Any) -> bool:
    """Return true when an effect ledger still needs external reconciliation."""
    for item in effects if isinstance(effects, list) else []:
        if not isinstance(item, dict):
            continue
        if item.get("reconciled") is True or item.get("reconciliation_status") in {
            "reconciled",
            "resolved",
        }:
            continue
        status = _text(item.get("status"))
        if status in UNRESOLVED_EFFECT_STATUSES:
            return True
        details = item.get("details")
        if isinstance(details, dict):
            if details.get("reconciliation_required") or details.get("unknown_cost_outstanding"):
                return True
            nested = details.get("receipt")
            if isinstance(nested, dict) and (
                nested.get("reconciliation_required") or nested.get("unknown_cost_outstanding")
            ):
                return True
    return False


def native_external_effect_state(run: WorkflowRunState) -> str:
    """Redacted canonical liability projection; physical cleanup changes none."""
    if run.job_kind not in {"connection_source_sync", "browser_interact_v2", "forgejo_form_transaction_v1"}:
        raise DurableJobTransitionError("native external-state projection kind is invalid")
    effects = _effect_ledger_or_raise(run.effect_receipts_json)
    if run.job_kind == "forgejo_form_transaction_v1" and not effects:
        history = _json_load(run.checkpoint_receipts_json, None)
        entries = [item for item in history or [] if item.get("checkpoint_id") == "forgejo:state"]
        if len(entries) != 1 or not isinstance(entries[0].get("payload"), dict):
            raise DurableJobTransitionError("Forgejo form effect journal is unavailable")
        if any(call.get("method") == "POST" for call in entries[0]["payload"].get("calls", [])):
            return "unknown"
    if _job_has_unsafe_effects(effects):
        return "unknown"
    return "settled" if effects else "none"


def _effect_is_unresolved(item: Any) -> bool:
    """Return whether one receipt still carries an external liability."""
    if not isinstance(item, dict):
        return False
    if item.get("reconciled") is True or item.get("reconciliation_status") in {
        "reconciled",
        "resolved",
    }:
        return False
    if _text(item.get("status")) in UNRESOLVED_EFFECT_STATUSES:
        return True
    details = item.get("details")
    if isinstance(details, dict):
        if details.get("reconciliation_required") or details.get("unknown_cost_outstanding"):
            return True
        nested = details.get("receipt")
        if isinstance(nested, dict) and (
            nested.get("reconciliation_required") or nested.get("unknown_cost_outstanding")
        ):
            return True
    return False


def _bounded_effect_ledger(effects: list[dict[str, Any]], *, limit: int = 100) -> list[dict[str, Any]]:
    """Bound settled history while retaining every unresolved receipt."""
    unresolved = [item for item in effects if _effect_is_unresolved(item)]
    settled = [item for item in effects if not _effect_is_unresolved(item)]
    retained_settled = max(limit - len(unresolved), 0)
    return unresolved + (settled[-retained_settled:] if retained_settled else [])


def _job_effect_ledger(run, effects):
    # The fixed publication has up to 2,000 finite blob intents. Dropping old
    # settled rows loses its complete recovery inventory. Other jobs retain
    # the established generic history policy.
    if run.job_kind in {"engineering.repo-publication.v1", "github_followthrough_v1"}:
        if len(effects) > 4096 or len(_canonical(effects).encode()) > 4 * 1024 * 1024:
            raise DurableJobTransitionError("publication complete effect inventory limit")
        return effects
    return _bounded_effect_ledger(effects)


def _github_recovery_history(run, history, *, kind):
    """Fixed native histories append within a finite cap; never evict proof."""
    if run.job_kind in {"engineering.repo-publication.v1", "github_followthrough_v1"}:
        if not isinstance(history, list) or len(history) > 4096 or len(_canonical(history).encode()) > 4 * 1024 * 1024:
            raise DurableJobTransitionError("GitHub " + kind + " history bound reached")
        return history
    return _bounded_checkpoint_receipts(history) if kind == "checkpoint" else history[-100:]


def _verified_readback_exists(effects: Any) -> bool:
    """Require a capability-specific, positive readback before success."""
    for item in effects if isinstance(effects, list) else []:
        if not isinstance(item, dict) or _text(item.get("receipt_kind")) != "readback":
            continue
        if _text(item.get("status")) != "succeeded":
            continue
        if not _text(item.get("target_path")):
            continue
        details = item.get("details")
        if isinstance(details, dict) and details.get("never_contacted") is True:
            continue
        details_verified = isinstance(details, dict) and details.get("verified") is True
        goal_verified = isinstance(details, dict) and all(
            details.get(field_name) is True
            for field_name in ("output_exists", "workspace_contained", "goal_id_read_back")
        )
        if (details_verified or goal_verified) and (
            _text(item.get("content_sha256"))
            or _text(item.get("target_digest"))
            or _text(item.get("readback_digest"))
        ):
            return True
    return False


def _resolve_readback_observations(
    effects: list[dict[str, Any]], receipt: dict[str, Any]
) -> list[dict[str, Any]]:
    """Resolve diagnostics of this exact verified effect without erasing them.

    Called within the successful readback's existing revision CAS. A diagnostic
    never settles its parent, another operation, or an independent liability.
    """
    parent_id = receipt.get("effect_id")
    if (
        not isinstance(parent_id, str)
        or sum(item.get("effect_id") == parent_id for item in effects) != 1
        or receipt.get("reconciled") is not True
        or receipt.get("reconciliation_status") != "resolved"
        or not _verified_readback_exists([receipt])
        or not _text(receipt.get("readback_id"))
        or not _text(receipt.get("target_digest"))
    ):
        return effects
    try:
        verified_at = _as_utc(receipt.get("verified_at"))
    except (TypeError, ValueError):
        return effects
    if verified_at is None:
        return effects
    resolved = []
    for item in effects:
        details = item.get("details")
        nested = details.get("receipt") if isinstance(details, dict) else None
        try:
            observed_at = _as_utc(item.get("recorded_at"))
        except (TypeError, ValueError):
            observed_at = None
        matches = (
            item.get("receipt_kind") == "readback"
            and item.get("original_effect_id") == parent_id
            and isinstance(details, dict)
            and details.get("readback_observation_only") is True
            and details.get("verified") is False
            and not details.get("reconciliation_required")
            and not details.get("unknown_cost_outstanding")
            and not (isinstance(nested, dict) and (nested.get("reconciliation_required") or nested.get("unknown_cost_outstanding")))
            and item.get("effect_id") == f"{parent_id}:readback:{_digest({'status': item.get('status'), 'target_path': item.get('target_path')})[:16]}"
            and all(item.get(field) == receipt.get(field) for field in ("effect_type", "target_path", "target_digest", "approval_id", "adapter_idempotency_key"))
            and observed_at is not None and observed_at <= verified_at
        )
        resolved.append({**item, "reconciled": True, "reconciliation_status": "resolved", "resolution_parent_effect_id": parent_id, "resolution_readback_id": receipt["readback_id"], "resolution_verified_at": receipt["verified_at"]} if matches else item)
    return resolved


def _effect_recovery_state(effects: list[dict[str, Any]]) -> tuple[str, str]:
    """Classify an unresolved ledger for operator-visible recovery.

    ADR-037 (#1284): an unresolved remote call is an uncertain external
    effect (never replayed); a missing charge no longer parks it in
    ``cost_liability``. That status stays readable for jobs already in it.
    """
    del effects
    return "unknown_external_effect", "unknown_external_effect"


def _restart_recovery_plan(run: WorkflowRunState) -> tuple[str, str, list[dict[str, Any]] | None]:
    """``_restart_recovery_state`` plus the connector SDK's settled cases (#1309).

    * A taken-over connector read (``max_attempts=1``, never resumed) has no
      external effect to reconcile: it settles ``failed``, so replaying its
      request key answers ``failed`` instead of ``blocked`` forever.
    * A taken-over connector send whose send-once intent was never marked
      ``dispatched`` never made its contact (the dispatch mark commits under
      the fence before the request leaves, and this recovery moves the fence):
      it settles ``failed`` with the intent ``not_sent``. A ``dispatched``
      intent may have reached the provider and stays ``unknown_external_effect``
      for its readback.
    Returns the status, the reason and, when changed, the new effect ledger.
    """
    status, reason = _restart_recovery_state(run)
    if run.job_kind == CONNECTOR_READ_JOB_KIND and (status, reason) == ("blocked", "stale_lease_requires_reconciliation"):
        return "failed", "stale_lease_connector_read_not_finished", None
    if run.job_kind == CONNECTOR_SEND_JOB_KIND:
        try:
            effects = _effect_ledger_or_raise(getattr(run, "effect_receipts_json", None))
        except DurableJobTransitionError:
            return status, reason, None
        if (len(effects) == 1 and isinstance(effects[0], dict)
                and effects[0].get("effect_id") == f"{run.run_identity}:send-once"
                and effects[0].get("status") == "claimed"):
            effect_item = effects[0]
            assert isinstance(effect_item, dict)
            raw_details = effect_item.get("details")
            details = raw_details if isinstance(raw_details, dict) else {}
            settled = {**effect_item, "status": "not_sent", "details": {**details, "never_contacted": True}}
            return "failed", "stale_lease_connector_send_not_contacted", [settled]
    return status, reason, None


def _restart_recovery_state(run: WorkflowRunState) -> tuple[str, str]:
    """Classify a stale run without assuming an external callback was harmless."""
    try:
        effects = _effect_ledger_or_raise(getattr(run, "effect_receipts_json", None))
    except DurableJobTransitionError:
        return "blocked", "malformed_effect_history_requires_reconciliation"
    if _job_has_unsafe_effects(effects):
        status, reason = _effect_recovery_state(effects)
        return status, f"stale_lease_{reason}"
    return "blocked", "stale_lease_requires_reconciliation"


def _terminal_remote_settlement_effect(
    effects: Iterable[Any],
    *,
    expected_job_id: str | None = None,
    expected_owner_id: str | None = None,
) -> Mapping[str, Any] | None:
    """Find a broker-settled remote effect that can close a crashed run.

    The broker receipt is the durable readback for a remote invocation.  It
    contains the operation/job/owner binding and a terminal success status;
    unlike an ``intent`` or ``blocked`` projection it carries no unresolved
    external liability.  Recovery uses this narrow shape so an arbitrary
    successful effect can never promote a stale job to ``succeeded``.
    """
    for item in effects:
        if not isinstance(item, Mapping):
            continue
        if _text(item.get("effect_type")) != "remote_inference_admission":
            continue
        if _text(item.get("status")) != "succeeded":
            continue
        details = item.get("details")
        if not isinstance(details, Mapping):
            continue
        nested = details.get("receipt")
        if not isinstance(nested, Mapping):
            continue
        if _text(details.get("admission_status")) not in {"succeeded", "settled"}:
            continue
        if _text(nested.get("status")) not in {"succeeded", "settled"}:
            continue
        operation_id = _text(nested.get("operation_id"))
        job_id = _text(nested.get("job_id"))
        owner_id = _text(nested.get("owner_id"))
        if not operation_id or not job_id or not owner_id:
            continue
        if expected_job_id is not None and job_id != expected_job_id:
            continue
        if expected_owner_id is not None and owner_id != expected_owner_id:
            continue
        if _text(item.get("target_digest")) != operation_id:
            continue
        if details.get("reconciliation_required") or details.get("unknown_cost_outstanding"):
            continue
        if nested.get("reconciliation_required") or nested.get("unknown_cost_outstanding"):
            continue
        return item
    return None


def _single_call_terminal_settlement(
    run: WorkflowRunState,
    effects: list[dict[str, Any]] | None,
) -> Mapping[str, Any] | None:
    """Return the settled receipt only when it is the job's whole effect set.

    Stale recovery may close a crashed run as ``succeeded`` only when it can
    prove every expected external effect completed (#1302). That proof exists
    for a single-call job kind whose ledger holds exactly one remote
    admission, and that admission is settled. Anything else returns ``None``.
    """
    if effects is None or _text(getattr(run, "job_kind", None)) not in SINGLE_REMOTE_CALL_JOB_KINDS:
        return None
    if _job_has_unsafe_effects(effects):
        return None
    admissions = [
        item for item in effects
        if isinstance(item, Mapping)
        and _text(item.get("effect_type")) == "remote_inference_admission"
        and _text(item.get("receipt_kind") or "effect") == "effect"
    ]
    if len(admissions) != 1:
        return None
    return _terminal_remote_settlement_effect(
        admissions,
        expected_job_id=run.run_identity,
        expected_owner_id=_text(run.owner_principal_id),
    )


def _remote_terminal_recovery_readback(
    effect: Mapping[str, Any],
    *,
    observed_at: datetime,
) -> dict[str, Any]:
    """Build a verified readback marker for terminal remote settlement."""
    details = effect.get("details")
    nested = details.get("receipt") if isinstance(details, Mapping) else None
    nested = nested if isinstance(nested, Mapping) else {}
    effect_id = _text(effect.get("effect_id"))
    settlement_digest = _text(details.get("receipt_digest")) if isinstance(details, Mapping) else ""
    settlement_digest = settlement_digest or _digest(dict(nested))
    return {
        "kind": "remote_inference_terminal_recovery",
        "receipt_kind": "readback",
        "effect_id": f"{effect_id}:terminal_readback",
        "original_effect_id": effect_id,
        "effect_type": "remote_inference_admission",
        "target_path": _text(effect.get("target_path")),
        "target_digest": _text(effect.get("target_digest")),
        "status": "succeeded",
        "content_sha256": settlement_digest,
        "details": {
            "verified": True,
            "source": "durable_remote_settlement",
            "operation_id": _text(nested.get("operation_id")),
            "settlement_receipt_digest": settlement_digest,
        },
        "recorded_at": observed_at.isoformat(),
        "fencing_token": effect.get("fencing_token"),
        "reconciled": True,
        "reconciliation_status": "resolved",
    }


def _safe_structure(value: Any, *, max_depth: int = 3) -> Any:
    """Keep durable receipts structural and never persist secret values."""
    if max_depth <= 0:
        return "[redacted]"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            normalized_key = re.sub(r"[^a-z0-9]", "", key_text.lower())
            # Parent and board fencing counters are monotonic CAS identities,
            # not bearer credentials. Preserve only their typed non-negative
            # integer form so durable child authority can be rebound and
            # verified after recovery; all other token-like values remain
            # redacted, including strings and negative values.
            is_fencing_counter = (
                normalized_key in {
                    "parentfencingtoken",
                    "boardfencingtoken",
                    "routineparentfencingtoken",
                    "routineparentboardfencingtoken",
                    "watchparentfencingtoken",
                    "watchparentboardfencingtoken",
                    # The repair lane stores its exact durable reservation
                    # identity under the short ``fence`` field.  It is a
                    # monotonic CAS counter, so retaining its non-negative
                    # integer form is safe and required for same-job
                    # recovery/settlement.
                    "fence",
                }
                and type(item) is int
                and item >= 0
            )
            if not is_fencing_counter and (any(
                marker in normalized_key
                for marker in (
                    "secret",
                    "token",
                    "password",
                    "credential",
                    "apikey",
                    "privatekey",
                    "authorization",
                    "authheader",
                )
            ) or normalized_key in {"originalerror", "errordetail", "traceback"}):
                result[key_text] = "[redacted]"
            else:
                result[key_text] = _safe_structure(item, max_depth=max_depth - 1)
        return result
    if isinstance(value, (list, tuple, set)):
        return [_safe_structure(item, max_depth=max_depth - 1) for item in list(value)[:50]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _safe_inputs_digest(inputs: Any) -> tuple[str, dict[str, Any]]:
    keys = sorted(str(key) for key in inputs.keys()) if isinstance(inputs, dict) else []
    return _digest(inputs), {"redacted": True, "keys": keys, "shape": type(inputs).__name__}


_ROUTINE_PUBLICATION_BINDING_FIELDS = frozenset(
    {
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
)
_ROUTINE_PUBLICATION_BINDING_REVISIONS = frozenset(
    {"routine_revision", "routine_version", "goal_revision", "connection_revision"}
)


def _safe_routine_publication_binding(value: Any) -> dict[str, Any] | None:
    """Persist only the scalar server binding needed to fence routine M3."""
    if not isinstance(value, Mapping) or set(value) != _ROUTINE_PUBLICATION_BINDING_FIELDS:
        return None
    safe: dict[str, Any] = {}
    for key, item in value.items():
        if key in _ROUTINE_PUBLICATION_BINDING_REVISIONS:
            if type(item) is not int or item <= 0:
                return None
            safe[key] = item
        elif not isinstance(item, str) or not item or len(item) > 512:
            return None
        else:
            safe[key] = item
    return safe


def _safe_durable_authority(
    value: Any, *, repo_node_posture_expectation: Mapping[str, Any] | None = None,
    native_research_projection=None, native_job_kind=None,
) -> dict[str, Any]:
    # #1179: audio transcription admission is retired, so no caller may carry
    # the protected audio binding into a new durable authority.
    if isinstance(value, Mapping) and "audio_native_admission" in value:
        raise ValueError("audio_native_binding_unexpected")
    if isinstance(value, Mapping) and value.get("authority_type") == "goal_programme_discovery_v1":
        from src.work_board.research_parent import discovery_authority
        return discovery_authority(value).model_dump(mode="json")
    safe = _safe_structure(value)
    if not isinstance(safe, dict) or not isinstance(value, Mapping):
        return safe if isinstance(safe, dict) else {}
    if native_research_projection is not None:
        from src.work_board.research_parent import NativeResearchProjection, strategy_projection
        if (type(native_research_projection) is not NativeResearchProjection
            or native_job_kind not in {"research_dossier", "readonly_research_child"}
            or not native_research_projection.matches(value, native_job_kind)):
            raise ValueError("native research projection mismatch")
        safe["task_strategy_binding"] = strategy_projection(value["task_strategy_binding"])
    binding = _safe_routine_publication_binding(value.get("routine_binding"))
    if binding is not None:
        safe["routine_binding"] = binding
    if value.get("sandbox_profile") == "repo-node24-npm-v1":
        from src.execution.repo_node import safe_node_posture

        posture = safe_node_posture(value, expected_posture=repo_node_posture_expectation)
        if posture is None:
            raise DurableJobIdempotencyConflict("Node posture requires independent selected-executor preflight facts")
        safe["executor_posture"] = posture
    return safe


def _safe_durable_inputs(inputs: Any, *, discovery=False) -> tuple[str, dict[str, Any]]:
    if discovery:
        from src.work_board.research_parent import GoalDiscoveryInputs
        typed = GoalDiscoveryInputs.model_validate(inputs).model_dump(mode="json")
        return _digest(typed), typed
    digest, projection = _safe_inputs_digest(inputs)
    binding = (
        _safe_routine_publication_binding(inputs.get("routine_binding"))
        if isinstance(inputs, Mapping)
        else None
    )
    if binding is not None:
        projection["routine_binding"] = binding
    return digest, projection


def _positive_revision(value: Any) -> int | None:
    """Accept only positive JSON integer revisions at durable boundaries."""
    if type(value) is not int or value <= 0:
        return None
    return value


def _binding(
    *,
    owner_principal_id: str,
    goal_id: str | None,
    goal_revision: int | None,
    idempotency_scope: str,
    dedupe_key: str,
) -> str:
    return _digest({
        "owner_principal_id": owner_principal_id,
        "goal_id": goal_id or "",
        "goal_revision": goal_revision,
        "idempotency_scope": idempotency_scope,
        "candidate_dedupe_key": dedupe_key,
    })


def _validate_owner_fields(
    *, owner_kind: str, owner_principal_id: str, service_id: str | None
) -> None:
    """Validate the small owner identity shape this repository persists."""
    if owner_kind not in {"user", "service"}:
        raise ValueError("owner_kind must be user or service")
    if not _text(owner_principal_id):
        raise ValueError("owner_principal_id is required")
    if owner_kind == "service" and not _text(service_id):
        raise ValueError("service jobs require service_id")
    if owner_kind == "user" and _text(service_id):
        raise ValueError("user jobs cannot set service_id")


def _validate_admission_authority(spec: "DurableJobSpec") -> None:
    if not _text(spec.goal_id) and spec.goal_revision is not None:
        raise ValueError("goal_revision requires a canonical goal")
    identity = spec.identity
    _validate_owner_fields(
        owner_kind=identity.owner_kind,
        owner_principal_id=identity.owner_principal_id,
        service_id=spec.service_id,
    )
    authority = spec.declared_authority
    if identity.job_kind == "goal_public_discovery_v1":
        from src.work_board.research_parent import discovery_authority, DISCOVERY_SERVICE
        programme_authority = discovery_authority(authority)
        if (identity.owner_kind != "service" or identity.owner_principal_id != DISCOVERY_SERVICE
                or spec.service_id != DISCOVERY_SERVICE or spec.session_id is not None
                or spec.operator_session_id is not None or spec.parent_job_id
                or programme_authority.original_job_id != identity.job_id
                or programme_authority.programme_binding.goal_id != spec.goal_id
                or programme_authority.programme_binding.goal_revision != spec.goal_revision):
            raise ValueError("discovery requires its original native service lineage")
    elif authority.get("authority_type") == "goal_programme_discovery_v1":
        raise ValueError("programme authority cannot authorize another job kind")
    authority_principal = authority.get("principal")
    if _text(authority_principal) != identity.owner_principal_id:
        raise ValueError("declared authority principal must match owner_principal_id")
    authority_kind = authority.get("owner_kind", authority.get("kind"))
    if authority_kind is not None and _text(authority_kind) != identity.owner_kind:
        raise ValueError("declared authority owner kind must match owner_kind")
    authority_service_id = authority.get("service_id")
    if authority_service_id is not None and _text(authority_service_id) != _text(spec.service_id):
        raise ValueError("declared authority service_id must match service_id")
    authority_session_id = authority.get("session_id")
    if authority_session_id is not None and _text(authority_session_id) != _text(spec.session_id):
        raise ValueError("declared authority session_id must match session_id")
    if identity.owner_kind == "service" and _text(authority_service_id) != _text(spec.service_id):
        raise ValueError("service authority must declare the matching service_id")
    if identity.owner_kind == "user" and _text(authority_service_id):
        raise ValueError("user authority cannot declare service_id")
    for field_name in ("goal_revision", "plan_revision"):
        value = getattr(spec, field_name, None)
        if value is not None and _positive_revision(value) is None:
            raise ValueError(f"{field_name} must be a positive JSON integer")


def _goal_revision(value: Any, *, field_name: str = "goal_revision") -> int:
    """Return a strict positive goal revision for a durable fence."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DurableJobTransitionError(f"{field_name} must be a positive integer")
    return value


def _goal_owner_binding(goal: Goal) -> tuple[str, str]:
    """Return the complete canonical owner/session pair or fail closed."""
    owner = _text(getattr(goal, "owner_principal_id", None))
    session = _text(getattr(goal, "owner_session_id", None))
    if not owner or not session:
        raise DurableJobTransitionError("canonical goal owner/session binding is missing")
    return owner, session


def _goal_authority_binding(value: Any) -> tuple[str, str]:
    """Read the delegated target owner binding from a service authority."""
    authority = value if isinstance(value, Mapping) else _json_load(value, {})
    if not isinstance(authority, Mapping):
        authority = {}
    owner = _text(authority.get("goal_owner_principal_id"))
    session = _text(authority.get("goal_owner_session_id"))
    delegated = authority.get("goal_owner")
    if isinstance(delegated, Mapping):
        owner = owner or _text(delegated.get("principal_id") or delegated.get("owner_principal_id"))
        session = session or _text(delegated.get("session_id") or delegated.get("owner_session_id"))
    if not owner or not session:
        raise DurableJobTransitionError("service goal authority owner/session binding is missing")
    return owner, session


def _canonical_goal_max_outstanding(goal: Goal | None) -> int | None:
    """Read the already persisted Goal admission cap without caller input.

    Native procedure children use the same effective Goal cap as their parent
    Browser/Calendar adapter.  A missing legacy budget retains the historical
    serial child contract; a present malformed budget fails closed.
    """

    raw = getattr(goal, "admission_budget_json", None) if goal is not None else None
    if not raw:
        return None
    try:
        from src.goals.contracts import GoalAdmissionBudget

        return int(GoalAdmissionBudget.model_validate(json.loads(raw)).max_outstanding_jobs)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise DurableJobTransitionError("canonical goal admission budget is malformed") from exc


def _is_typed_admission_receipt(
    run: WorkflowRunState,
    *,
    effect_type: str,
    receipt_kind: str,
    status: str,
    details: Any,
    owner: str | None,
    fencing_token: int | None,
) -> bool:
    """Allow only the narrow ownerless receipt used before a claim.

    Admission authority denials are the one legitimate write before a durable
    job has a lease. Keep that projection typed and harmless: an arbitrary
    caller must not be able to append a success, intent, or external-effect
    receipt to an accepted row without a lease fence.
    """
    return bool(
        _text(getattr(run, "status", None)) == "accepted"
        and owner is None
        and fencing_token is None
        and effect_type == "authority_gate"
        and receipt_kind == "effect"
        and status == "blocked"
        and isinstance(details, Mapping)
        and _text(details.get("decision")) == "deny"
        and isinstance(details.get("redacted_receipt"), Mapping)
    )


async def _assert_canonical_goal_fence(
    db: Any,
    *,
    goal_id: str | None,
    goal_revision: int | None,
    owner_kind: str,
    owner_principal_id: str | None,
    session_id: str | None,
    authority: Any = None,
) -> Goal | None:
    """Check the canonical goal before a durable job can execute or mutate.

    User jobs are directly bound to the goal owner/session. Service jobs use an
    explicit delegated authority binding because their worker session is not
    the user's operator session. The SQL predicate added by
    ``_append_goal_fence_condition`` repeats existence, active status, and
    revision at the final CAS boundary, closing the read/check/write race.
    """
    if goal_id is None or not _text(goal_id):
        if goal_revision is not None:
            raise DurableJobTransitionError("goal_revision requires a canonical goal")
        return None
    revision = _goal_revision(goal_revision)
    result = await db.execute(select(Goal).where(col(Goal.id) == str(goal_id)))
    goal = result.scalars().first()
    if goal is None:
        raise DurableJobTransitionError("canonical goal does not exist")
    canonical_revision = _goal_revision(
        max(int(getattr(goal, "revision", 1) or 1), 1),
        field_name="canonical goal revision",
    )
    if canonical_revision != revision:
        raise DurableJobTransitionError("durable job goal revision is stale")
    goal_status = getattr(getattr(goal, "status", None), "value", getattr(goal, "status", None))
    if _text(goal_status) != "active":
        raise DurableJobTransitionError("canonical goal is not active")
    canonical_owner, canonical_session = _goal_owner_binding(goal)
    if owner_kind == "user":
        if _text(owner_principal_id) != canonical_owner:
            raise DurableJobTransitionError("durable job goal owner is stale")
        if _text(session_id) != canonical_session:
            raise DurableJobTransitionError("durable job goal session is stale")
    elif owner_kind == "service":
        authority_value = authority if isinstance(authority, Mapping) else _json_load(authority, {})
        declared_session_id = (
            _text(authority_value.get("session_id"))
            if isinstance(authority_value, Mapping)
            else ""
        )
        if declared_session_id and declared_session_id != _text(session_id):
            raise DurableJobTransitionError("service goal authority session is stale")
        delegated_owner, delegated_session = _goal_authority_binding(authority)
        if (delegated_owner, delegated_session) != (canonical_owner, canonical_session):
            raise DurableJobTransitionError("service goal authority owner/session is stale")
    else:
        raise DurableJobTransitionError("durable job owner kind is invalid")
    authority_value = authority if isinstance(authority, Mapping) else _json_load(authority, {})
    if isinstance(authority_value, Mapping) and authority_value.get("authority_type") == "goal_programme_discovery_v1":
        from src.workflows.research_guard import assert_discovery_authority
        from src.work_board.research_parent import discovery_authority, DISCOVERY_SERVICE
        native = discovery_authority(authority_value)
        if (owner_kind != "service" or owner_principal_id != DISCOVERY_SERVICE or session_id is not None
                or native.programme_binding.goal_id != goal_id
                or native.programme_binding.goal_revision != goal_revision):
            raise DurableJobTransitionError("programme canonical Goal binding changed")
        await assert_discovery_authority(db, authority_value)
    return goal


def _append_goal_fence_condition(conditions: list[Any], run: WorkflowRunState) -> None:
    """Repeat the canonical goal fence in the final durable row CAS."""
    goal_id = _text(getattr(run, "goal_id", None))
    if not goal_id:
        if getattr(run, "goal_revision", None) is not None:
            conditions.append(false())
        return
    try:
        revision = _goal_revision(getattr(run, "goal_revision", None))
    except DurableJobTransitionError:
        conditions.append(false())
        return
    owner_kind = _text(getattr(run, "owner_kind", None))
    if owner_kind == "user":
        expected_owner = _text(getattr(run, "owner_principal_id", None))
        expected_session = _text(getattr(run, "session_id", None))
    elif owner_kind == "service":
        try:
            expected_owner, expected_session = _goal_authority_binding(
                getattr(run, "declared_authority_json", None)
            )
        except DurableJobTransitionError:
            conditions.append(false())
            return
    else:
        conditions.append(false())
        return
    if not expected_owner or not expected_session:
        conditions.append(false())
        return
    goal = aliased(Goal)
    conditions.append(
        select(goal.id)
        .where(
            goal.id == goal_id,
            goal.revision == revision,
            goal.status == "active",
            goal.owner_principal_id == expected_owner,
            goal.owner_session_id == expected_session,
        )
        .exists()
    )


def _append_stale_goal_revision_condition(
    conditions: list[Any],
    run: WorkflowRunState,
    *,
    observed_at: datetime,
) -> None:
    """Fence one stale-revision cleanup to the exact expired durable row.

    The normal goal predicate cannot match after the canonical goal advances.
    Recovery still needs an atomic cleanup path, however, or an expired worker
    lease can permanently occupy the outstanding-job budget. Keep the old
    persisted owner/authority/goal identity in the CAS and require the current
    goal to be a later revision with the same canonical owner/session. This
    path only clears the lease and blocks the run; it never writes an effect.
    """
    goal_id = _text(getattr(run, "goal_id", None))
    if not goal_id:
        conditions.append(false())
        return
    try:
        revision = _goal_revision(getattr(run, "goal_revision", None))
    except DurableJobTransitionError:
        conditions.append(false())
        return

    owner_kind = _text(getattr(run, "owner_kind", None))
    if owner_kind == "user":
        expected_owner = _text(getattr(run, "owner_principal_id", None))
        expected_session = _text(getattr(run, "session_id", None))
    elif owner_kind == "service":
        try:
            expected_owner, expected_session = _goal_authority_binding(
                getattr(run, "declared_authority_json", None)
            )
        except DurableJobTransitionError:
            conditions.append(false())
            return
    else:
        conditions.append(false())
        return
    if not expected_owner or not expected_session:
        conditions.append(false())
        return

    def _match(column: Any, value: Any) -> None:
        conditions.append(column == value if value is not None else column.is_(None))

    # Preserve every immutable identity field that could otherwise allow a
    # stale recovery pass to settle a different row after a concurrent write.
    for column, value in (
        (WorkflowRunState.run_identity, getattr(run, "run_identity", None)),
        (WorkflowRunState.owner_kind, getattr(run, "owner_kind", None)),
        (WorkflowRunState.owner_principal_id, getattr(run, "owner_principal_id", None)),
        (WorkflowRunState.service_id, getattr(run, "service_id", None)),
        (WorkflowRunState.session_id, getattr(run, "session_id", None)),
        (WorkflowRunState.goal_id, getattr(run, "goal_id", None)),
        (WorkflowRunState.goal_revision, getattr(run, "goal_revision", None)),
        (WorkflowRunState.parent_job_id, getattr(run, "parent_job_id", None)),
        (WorkflowRunState.parent_fencing_token, getattr(run, "parent_fencing_token", None)),
        (WorkflowRunState.authority_digest, getattr(run, "authority_digest", None)),
        (WorkflowRunState.declared_authority_json, getattr(run, "declared_authority_json", None)),
    ):
        _match(column, value)
    _match(WorkflowRunState.lease_owner, getattr(run, "lease_owner", None))
    conditions.append(
        or_(
            col(WorkflowRunState.lease_expires_at).is_(None),
            col(WorkflowRunState.lease_expires_at) <= observed_at,
        )
    )

    goal = aliased(Goal)
    conditions.append(
        select(goal.id)
        .where(
            goal.id == goal_id,
            goal.revision > revision,
            goal.owner_principal_id == expected_owner,
            goal.owner_session_id == expected_session,
        )
        .exists()
    )


def _deadline_identity(value: datetime | str | None) -> str | None:
    parsed = _as_utc(value)
    return parsed.isoformat() if parsed else None


def _deadline_expired(run: WorkflowRunState, *, now: datetime | None = None) -> bool:
    """Return whether a persisted job deadline has passed."""
    try:
        deadline = _as_utc(getattr(run, "deadline_at", None))
    except ValueError as exc:
        raise DurableJobTransitionError("job deadline metadata is malformed") from exc
    return deadline is not None and deadline <= (now or _utc_now())


def _bounded_identifier(value: Any, *, field_name: str, limit: int = 512) -> str:
    """Normalize receipt identity without retaining unbounded/control text."""
    normalized = _text(value)
    if not normalized:
        return ""
    if len(normalized) > limit or any(ord(char) < 32 for char in normalized):
        raise ValueError(f"{field_name} must be a bounded identifier")
    return normalized


async def _verify_native_child_sql_scope(db, run, *, _repository_completion_witness=None):
    if run.job_kind == "audio_transcription_v1":
        from src.workflows.audio_native import guard_audio_pair, advance_audio_pair
        _binding, audio = await guard_audio_pair(db, run, require_current=False)
        await advance_audio_pair(db, run, audio)
    """Compile a private canonical journal witness before every child CAS."""
    from src.work_board.communication_preparation import assert_preparation_run_current
    await assert_preparation_run_current(db, run)
    if getattr(run, "job_kind", None) == "general_task_native_tool_v1":
        from src.workflows.general_task_guard import assert_general_task_child_phase_current
        await assert_general_task_child_phase_current(db, run,
            _repository_completion_witness=_repository_completion_witness)
    elif getattr(run, "job_kind", None) == "agent.task.v1":
        from src.workflows.specialist_delegation import is_specialist_root, assert_specialist_root_current
        if is_specialist_root(run):
            await assert_specialist_root_current(db, run)


def _append_parent_fence_condition(
    conditions: list[Any], run: WorkflowRunState, *, now: datetime,
    _repository_completion_witness=None
) -> None:
    """Require canonical goal identity and, for children, the live parent fence."""
    _append_goal_fence_condition(conditions, run)
    # A Cordis-bound job also repeats its exact ready composition owners.
    from src.runtime_plugins.ownership import composition_fence_predicates
    conditions.extend(composition_fence_predicates(getattr(run, "composition_binding_json", None)))
    if getattr(run, "job_kind", None) == "agent.task.v1":
        from src.workflows.general_task_guard import append_general_task_root_gate
        append_general_task_root_gate(conditions, run, now=now)
        from src.workflows.specialist_delegation import append_specialist_parent_gate
        if append_specialist_parent_gate(conditions, run, now=now):
            return
    if getattr(run, "job_kind", None) == "readonly_research_child":
        from src.workflows.research_guard import append_research_parent_gate
        if append_research_parent_gate(conditions, run, now=now):
            return
    if getattr(run, "job_kind", None) == "general_task_native_tool_v1":
        from src.workflows.general_task_guard import append_general_task_parent_gate
        if append_general_task_parent_gate(conditions, run, now=now,
                _repository_completion_witness=_repository_completion_witness):
            return
    parent_job_id = _text(getattr(run, "parent_job_id", None))
    if not parent_job_id:
        return
    try:
        parent_fence = int(getattr(run, "parent_fencing_token"))
    except (TypeError, ValueError):
        conditions.append(false())
        return
    if parent_fence <= 0:
        conditions.append(false())
        return
    parent = aliased(WorkflowRunState)
    conditions.append(
        select(parent.id)
        .where(
            col(parent.run_identity) == parent_job_id,
            col(parent.status) == "running",
            col(parent.lease_owner).is_not(None),
            col(parent.lease_expires_at) > now,
            col(parent.fencing_token) == parent_fence,
        )
        .exists()
    )


def _normalized_json_list(raw: str | None) -> str:
    parsed = _json_load(raw, None)
    if not isinstance(parsed, list):
        return "<invalid>"
    return _canonical(_string_list(parsed))


def _dependency_ids(run: WorkflowRunState) -> list[str]:
    """Read the persisted dependency set without hiding malformed metadata."""
    raw = getattr(run, "dependencies_json", None)
    if raw is None or not str(raw).strip():
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise DurableJobTransitionError(
            "durable dependency metadata is malformed; recovery is required"
        ) from exc
    if not isinstance(parsed, list) or any(not isinstance(item, str) for item in parsed):
        raise DurableJobTransitionError(
            "durable dependency metadata is malformed; recovery is required"
        )
    return _string_list(parsed)


def _admission_conflicts(
    existing: WorkflowRunState,
    *,
    spec: "DurableJobSpec",
    input_digest: str,
    authority_digest: str,
    deadline: datetime | None,
) -> list[str]:
    """Return immutable admission fields that differ without exposing values."""
    identity = spec.identity
    expected = {
        "job_id": identity.job_id,
        "input_digest": input_digest,
        "job_kind": identity.job_kind,
        "capability_version": identity.capability_version,
        "owner_kind": identity.owner_kind,
        "owner_principal_id": identity.owner_principal_id,
        "service_id": spec.service_id,
        "authority_digest": authority_digest,
        "dependencies": _canonical(_string_list(spec.dependencies)),
        "resource_claims": _canonical(_string_list(spec.resource_claims)),
        "deadline_at": _deadline_identity(deadline),
        "priority": int(spec.priority),
        "max_attempts": int(spec.max_attempts),
        "session_id": spec.session_id,
        "parent_job_id": spec.parent_job_id,
        "parent_fencing_token": spec.parent_fencing_token,
        "goal_id": spec.goal_id,
        "goal_revision": spec.goal_revision,
        "plan_revision": spec.plan_revision,
        "candidate_id": spec.candidate_id,
    }
    if spec.run_fingerprint is not None or hasattr(existing, "run_fingerprint"):
        expected["run_fingerprint"] = _text(spec.run_fingerprint, input_digest)
    if hasattr(existing, "budget_digest"):
        expected_budget = spec.budget_microusd
        if expected_budget is None:
            expected_budget = _authority_budget_microusd(spec.declared_authority)
        expected["budget_digest"] = _text(
            spec.budget_digest,
            _digest({"budget_microusd": expected_budget}),
        )
    actual = {
        "job_id": getattr(existing, "run_identity", None),
        "input_digest": getattr(existing, "input_digest", None),
        "job_kind": getattr(existing, "job_kind", None),
        "capability_version": getattr(existing, "capability_version", None),
        "owner_kind": getattr(existing, "owner_kind", None),
        "owner_principal_id": getattr(existing, "owner_principal_id", None),
        "service_id": getattr(existing, "service_id", None),
        "authority_digest": getattr(existing, "authority_digest", None),
        "dependencies": _normalized_json_list(getattr(existing, "dependencies_json", None)),
        "resource_claims": _normalized_json_list(getattr(existing, "resource_claims_json", None)),
        "deadline_at": _deadline_identity(getattr(existing, "deadline_at", None)),
        "priority": int(getattr(existing, "priority", 0) or 0),
        "max_attempts": int(getattr(existing, "max_attempts", 0) or 0),
        "session_id": getattr(existing, "session_id", None),
        "parent_job_id": getattr(existing, "parent_job_id", None),
        "parent_fencing_token": getattr(existing, "parent_fencing_token", None),
        "goal_id": getattr(existing, "goal_id", None),
        "goal_revision": getattr(existing, "goal_revision", None),
        "plan_revision": getattr(existing, "plan_revision", None),
        "candidate_id": getattr(existing, "candidate_id", None),
    }
    if "run_fingerprint" in expected:
        actual["run_fingerprint"] = getattr(existing, "run_fingerprint", None) or input_digest
    if "budget_digest" in expected:
        authority = _json_load(getattr(existing, "declared_authority_json", None), {})
        actual["budget_digest"] = getattr(existing, "budget_digest", None) or _digest(
            {"budget_microusd": _authority_budget_microusd(authority)}
        )
    # Scheduled child work is deliberately deduped across strategist parent
    # occurrences.  The first admitted child retains its original lineage;
    # a later parent may replay that same child only after its own fence has
    # been checked.  Other callers keep parent identity immutable.
    if identity.idempotency_scope == "goal-snapshot-to-file-scheduler":
        for field_name in ("parent_job_id", "parent_fencing_token", "deadline_at"):
            expected.pop(field_name, None)
            actual.pop(field_name, None)
    return [field_name for field_name, value in expected.items() if actual[field_name] != value]


def _canonical_reconciliation_receipt(value: Any) -> tuple[str, str]:
    """Return a typed, redacted receipt for one externally observed effect.

    A generic acknowledgement is not enough to clear a restart liability. The
    receipt must identify the exact effect and use a definitive readback or
    settlement status.  Unknown provider tokens are represented by digests or
    the allowlisted structural fields below, never copied into durable state.
    """
    if not isinstance(value, Mapping) or not value:
        raise ValueError("reconciliation_receipt must be a nonempty mapping")
    raw = dict(value)
    effect_id = _bounded_identifier(raw.get("effect_id"), field_name="effect_id")
    if not effect_id:
        raise ValueError("reconciliation_receipt requires effect_id")
    status = _text(raw.get("status"))
    if status not in RECONCILIATION_RECEIPT_STATUSES:
        raise ValueError(
            "reconciliation_receipt status must be read_back, settled, or reconciled"
        )
    effect_type = _bounded_identifier(raw.get("effect_type"), field_name="effect_type")
    if not effect_type:
        raise ValueError("reconciliation_receipt requires effect_type")
    target_path = _bounded_identifier(raw.get("target_path"), field_name="target_path")
    outcome = _bounded_identifier(raw.get("outcome"), field_name="outcome")
    readback_digest = _bounded_identifier(raw.get("readback_digest"), field_name="readback_digest")
    operator_id = _bounded_identifier(raw.get("operator_id"), field_name="operator_id")
    if status in {"read_back", "reconciled"} and not outcome and not readback_digest:
        raise ValueError("read_back reconciliation requires outcome or readback_digest")
    actual_cost = raw.get("actual_cost_microusd")
    if actual_cost is not None:
        if isinstance(actual_cost, bool) or (
            isinstance(actual_cost, float)
            and (not math.isfinite(actual_cost) or not actual_cost.is_integer())
        ):
            raise ValueError("actual_cost_microusd must be a nonnegative integer")
        try:
            actual_cost = int(actual_cost)
        except (TypeError, ValueError) as exc:
            raise ValueError("actual_cost_microusd must be a nonnegative integer") from exc
        if actual_cost < 0:
            raise ValueError("actual_cost_microusd must be a nonnegative integer")
    provider_operation_id = _bounded_identifier(
        raw.get("provider_operation_id"), field_name="provider_operation_id"
    )
    adapter_idempotency_key = _bounded_identifier(
        raw.get("adapter_idempotency_key"), field_name="adapter_idempotency_key"
    )
    if status == "settled":
        if actual_cost is None:
            raise ValueError("settled reconciliation requires actual_cost_microusd")
        if not provider_operation_id and not adapter_idempotency_key:
            raise ValueError(
                "settled reconciliation requires provider_operation_id or adapter_idempotency_key"
            )
    normalized = {
        field_name: raw[field_name]
        for field_name in RECONCILIATION_RECEIPT_FIELDS
        if field_name in raw
    }
    normalized.update(
        {
            "effect_id": effect_id,
            "effect_type": effect_type,
            "target_path": target_path,
            "outcome": outcome,
            "readback_digest": readback_digest,
            "operator_id": operator_id,
        }
    )
    safe = _safe_structure(normalized)
    safe.update({"effect_id": effect_id, "effect_type": effect_type, "status": status})
    if actual_cost is not None:
        safe["actual_cost_microusd"] = actual_cost
    if provider_operation_id:
        safe["provider_operation_id"] = provider_operation_id
    if adapter_idempotency_key:
        safe["adapter_idempotency_key"] = adapter_idempotency_key
    canonical = _canonical(safe)
    return canonical, _digest(safe)


def _reconciliation_matches_effect(
    effect: Mapping[str, Any],
    receipt: Mapping[str, Any],
    *,
    require_unresolved: bool = True,
) -> None:
    """Require a reconciliation receipt to describe the exact ledger effect.

    A receipt that merely has a valid shape must not be allowed to settle a
    different operation.  This helper is shared by recovery and retry so a
    settled/verified effect cannot later be paired with an unrelated receipt.
    """
    if _text(effect.get("effect_id")) != _text(receipt.get("effect_id")) or _text(
        effect.get("effect_type")
    ) != _text(receipt.get("effect_type")):
        raise DurableJobTransitionError(
            "reconciliation_receipt must identify one durable effect"
        )
    receipt_status = _text(receipt.get("status"))
    if receipt_status in {"read_back", "reconciled"}:
        observed_path = _text(receipt.get("target_path"))
        expected_path = _text(effect.get("target_path"))
        if not observed_path or not expected_path or observed_path != expected_path:
            raise DurableJobTransitionError(
                "readback reconciliation requires the exact effect target"
            )
        observed_digest = _text(receipt.get("target_digest"))
        expected_digest = _text(effect.get("target_digest"))
        if not observed_digest or not expected_digest:
            raise DurableJobTransitionError(
                "readback reconciliation requires the exact intended target digest"
            )
        if observed_digest != expected_digest:
            raise DurableJobIdempotencyConflict(
                "readback reconciliation target digest does not match the intended effect"
            )
    if receipt_status == "settled":
        details = effect.get("details") if isinstance(effect.get("details"), dict) else {}
        nested = details.get("receipt") if isinstance(details, dict) else None
        expected_operation = _text(effect.get("provider_operation_id")) or _text(
            nested.get("operation_id") if isinstance(nested, dict) else None
        )
        expected_adapter_key = _text(effect.get("adapter_idempotency_key")) or _text(
            nested.get("adapter_idempotency_key") if isinstance(nested, dict) else None
        )
        observed_operation = _text(receipt.get("provider_operation_id"))
        observed_adapter_key = _text(receipt.get("adapter_idempotency_key"))
        if not (
            (observed_operation and observed_operation == expected_operation)
            or (observed_adapter_key and observed_adapter_key == expected_adapter_key)
        ):
            raise DurableJobTransitionError(
                "settled reconciliation must bind the exact provider operation or adapter key"
            )
    if require_unresolved and not _effect_is_unresolved(effect):
        raise DurableJobTransitionError(
            "reconciliation_receipt must identify an unresolved durable effect"
        )


def _retry_reconciliation_marker_matches(
    effects: Iterable[Any],
    effect: Mapping[str, Any],
    receipt: Mapping[str, Any],
    receipt_digest: str,
) -> bool:
    """Allow retry only for the exact receipt that already settled this effect.

    ``reconcile_external_effect`` resolves an unresolved ledger item before a
    retry is admitted.  The original item is consequently marked resolved, so
    retry must use the durable reconciliation marker produced by that call;
    a normal succeeded/readback item or an unrelated receipt is never enough.
    """
    if not effect.get("reconciled") and _text(effect.get("reconciliation_status")) not in {
        "reconciled",
        "resolved",
    }:
        return False
    for item in effects:
        if not isinstance(item, Mapping) or _text(item.get("kind")) != "reconciliation":
            continue
        if _text(item.get("receipt_digest")) != receipt_digest:
            continue
        marker_receipt = item.get("receipt")
        if not isinstance(marker_receipt, Mapping):
            continue
        if (
            _text(marker_receipt.get("effect_id")) != _text(effect.get("effect_id"))
            or _text(marker_receipt.get("effect_type")) != _text(effect.get("effect_type"))
        ):
            continue
        try:
            _reconciliation_matches_effect(
                effect,
                receipt,
                require_unresolved=False,
            )
        except DurableJobError:
            return False
        return True
    return False


def _validate_no_effect_retry_receipt(job_id: str, receipt: Mapping[str, Any]) -> None:
    """Bind a no-dispatch retry proof to this exact failed job.

    Failed jobs with no effect ledger can be retried only after an explicit
    typed observation that this invocation never crossed an external boundary.
    A destination readback for another operation is not such a proof.
    """
    expected_effect_id = f"job-failure:{job_id}"
    expected_target = f"job:{job_id}"
    if (
        _text(receipt.get("effect_id")) != expected_effect_id
        or _text(receipt.get("effect_type")) != "job_failure"
        or _text(receipt.get("target_path")) != expected_target
        or _text(receipt.get("status")) not in {"read_back", "reconciled"}
        or _text(receipt.get("outcome")) not in {"no_external_effect", "not_dispatched"}
    ):
        raise DurableJobTransitionError(
            "retry without an effect requires a job-bound no_external_effect reconciliation receipt"
        )


def _canonical_remote_inference_receipt(
    value: Mapping[str, Any],
) -> tuple[dict[str, Any], str]:
    """Allowlist and redact a typed remote admission receipt before storage."""
    if not isinstance(value, Mapping):
        raise ValueError("remote inference receipt must be a mapping")
    raw = dict(value)
    status = _text(raw.get("status"))
    if status not in REMOTE_INFERENCE_RECEIPT_STATUSES:
        raise ValueError(f"unsupported remote inference receipt status: {status or '<empty>'}")
    required = ("operation_id", "job_id", "owner_id")
    missing = [field_name for field_name in required if not _text(raw.get(field_name))]
    if missing:
        raise ValueError("remote inference receipt requires " + ", ".join(missing))
    safe = _safe_structure(
        {field_name: raw[field_name] for field_name in REMOTE_INFERENCE_RECEIPT_FIELDS if field_name in raw}
    )
    # The status is validated above and normalized explicitly so a custom
    # mapping cannot smuggle a non-string status into the durable projection.
    safe["status"] = status
    return safe, _digest(safe)


def _validate_retry_actor(
    run: WorkflowRunState,
    *,
    owner_kind: str,
    owner_principal_id: str,
    service_id: str | None,
) -> None:
    """Require the retry actor to be the persisted job owner identity."""
    _validate_owner_fields(
        owner_kind=owner_kind,
        owner_principal_id=owner_principal_id,
        service_id=service_id,
    )
    if (
        getattr(run, "owner_kind", None) != owner_kind
        or getattr(run, "owner_principal_id", None) != owner_principal_id
        or getattr(run, "service_id", None) != service_id
    ):
        raise DurableJobLeaseError("retry actor is not the authenticated job owner")


def _authority_approval_id(authority: Any) -> str:
    """Read the approval identifier from the structured authority envelope."""
    if not isinstance(authority, Mapping):
        return ""
    direct = _text(authority.get("approval_id"))
    if direct:
        return direct
    nested = authority.get("approval")
    if isinstance(nested, Mapping):
        return _text(nested.get("approval_id") or nested.get("id"))
    return ""


def _authority_budget_microusd(authority: Any) -> int | None:
    """Return the persisted owner budget, preserving an absent budget as None."""
    if not isinstance(authority, Mapping):
        return None
    value: Any = None
    found = False
    for field_name in (
        "budget_microusd",
        "max_budget_microusd",
        "owner_cost_budget_microusd",
    ):
        if field_name in authority:
            value = authority[field_name]
            found = True
            break
    if not found and isinstance(authority.get("budget"), Mapping):
        budget = authority["budget"]
        for field_name in ("microusd", "max_microusd", "amount_microusd"):
            if field_name in budget:
                value = budget[field_name]
                found = True
                break
    if not found or value is None:
        return None
    if isinstance(value, bool):
        raise DurableJobTransitionError("durable approval budget metadata is malformed")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise DurableJobTransitionError("durable approval budget metadata is malformed") from exc
    if parsed < 0:
        raise DurableJobTransitionError("durable approval budget metadata is malformed")
    return parsed


def _validate_approval_resume_receipt(
    run: WorkflowRunState,
    receipt: Any,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Validate a current authenticated approval for an approval-held job.

    Approval state is intentionally checked against the immutable durable
    authority/goal/plan/capability/budget projection.  This leaves a narrow
    adapter seam for the existing approval API without allowing a stale
    ``approved`` flag to make an old run runnable.
    """
    if not isinstance(receipt, Mapping):
        raise DurableJobTransitionError(
            "illegal approval resume requires a current authenticated approval"
        )
    raw = dict(receipt)
    if _text(raw.get("status")) != "approved":
        raise DurableJobTransitionError("approval resume requires an approved receipt")
    if raw.get("authenticated") is not True or raw.get("revoked") is True:
        raise DurableJobTransitionError("approval resume requires a current authenticated operator")
    operator_principal_id = _bounded_identifier(
        raw.get("operator_principal_id"), field_name="operator_principal_id"
    )
    operator_session_id = _bounded_identifier(
        raw.get("operator_session_id"), field_name="operator_session_id"
    )
    if not operator_principal_id or not operator_session_id:
        raise DurableJobTransitionError(
            "approval resume requires authenticated operator and session identities"
        )
    owner_kind = _text(raw.get("owner_kind"))
    owner_principal_id = _bounded_identifier(
        raw.get("owner_principal_id"), field_name="owner_principal_id"
    )
    service_id = _bounded_identifier(raw.get("service_id"), field_name="service_id") or None
    try:
        _validate_owner_fields(
            owner_kind=owner_kind,
            owner_principal_id=owner_principal_id,
            service_id=service_id,
        )
    except ValueError as exc:
        raise DurableJobTransitionError("approval resume owner binding is malformed") from exc
    if (
        owner_kind != _text(getattr(run, "owner_kind", None))
        or owner_principal_id != _text(getattr(run, "owner_principal_id", None))
        or service_id != (_text(getattr(run, "service_id", None)) or None)
    ):
        raise DurableJobTransitionError("approval resume owner binding is stale")
    approval_id = _bounded_identifier(raw.get("approval_id"), field_name="approval_id")
    request_idempotency_key = _bounded_identifier(
        raw.get("request_idempotency_key"),
        field_name="request_idempotency_key",
        limit=160,
    ) if raw.get("request_idempotency_key") is not None else None
    authority = _json_load(getattr(run, "declared_authority_json", None), {})
    expected_approval_id = _authority_approval_id(authority)
    if not approval_id or not expected_approval_id or approval_id != expected_approval_id:
        raise DurableJobTransitionError("approval resume binding does not match the durable authority")
    if _text(raw.get("authority_digest")) != _text(getattr(run, "authority_digest", None)):
        raise DurableJobTransitionError("approval resume authority has changed")
    required_fields = ["capability_version", "budget_microusd"]
    if getattr(run, "goal_id", None) is not None:
        required_fields.extend(("goal_id", "goal_revision", "plan_revision"))
    missing = [field_name for field_name in required_fields if field_name not in raw]
    if missing:
        raise DurableJobTransitionError(
            "approval resume is missing current " + ", ".join(missing)
        )
    for field_name in ("goal_id", "goal_revision", "plan_revision", "capability_version"):
        expected = getattr(run, field_name, None)
        actual = raw.get(field_name)
        if field_name in {"goal_id", "goal_revision", "plan_revision"} and expected is None:
            if actual not in (None, ""):
                raise DurableJobTransitionError(f"approval resume {field_name} is stale")
            continue
        if field_name in {"goal_revision", "plan_revision"}:
            expected_revision = _positive_revision(expected)
            actual_revision = _positive_revision(actual)
            if expected_revision is None or actual_revision is None:
                raise DurableJobTransitionError(
                    f"approval resume {field_name} is malformed"
                )
            actual = actual_revision
            expected = expected_revision
        if actual != expected:
            raise DurableJobTransitionError(f"approval resume {field_name} is stale")
    # ADR-037 (#1284): a declared budget is never compared, so an approval is
    # not stale because of it. The recorded values are carried unchanged so
    # the approval row still matches the binding it was granted under.
    expected_budget = raw.get("budget_microusd")
    if isinstance(expected_budget, bool) or (expected_budget is not None and not isinstance(expected_budget, int)):
        expected_budget = None
    expected_budget_digest = _text(raw.get("budget_digest")) or _digest(
        {"budget_microusd": _authority_budget_microusd(authority)})
    try:
        raw_expires_at = raw.get("expires_at")
        if raw_expires_at is None:
            raise DurableJobTransitionError("approval resume expiry is malformed")
        expires_at = float(raw_expires_at)
    except (TypeError, ValueError, OverflowError) as exc:
        raise DurableJobTransitionError("approval resume expiry is malformed") from exc
    if not math.isfinite(expires_at) or expires_at <= now.timestamp():
        raise DurableJobTransitionError("approval resume approval has expired")
    return {
        "kind": "approval_resume",
        "status": "approved",
        "approval_id": approval_id,
        "operator_principal_id": operator_principal_id,
        "operator_session_id": operator_session_id,
        "owner_kind": owner_kind,
        "owner_principal_id": owner_principal_id,
        "service_id": service_id,
        "authority_digest": _text(getattr(run, "authority_digest", None)),
        "goal_id": getattr(run, "goal_id", None),
        "goal_revision": getattr(run, "goal_revision", None),
        "plan_revision": getattr(run, "plan_revision", None),
        "capability_version": getattr(run, "capability_version", None),
        "budget_microusd": expected_budget,
        "budget_digest": expected_budget_digest,
        "expires_at": expires_at,
        "request_idempotency_key": request_idempotency_key,
        "recorded_at": now.isoformat(),
    }


def _serialize(run: WorkflowRunState, *, receipt: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return an operator-safe durable job projection."""
    payload = {
        "job_id": run.run_identity,
        "run_identity": run.run_identity,
        "record_schema_version": int(getattr(run, "record_schema_version", DURABLE_JOB_RECORD_SCHEMA_VERSION) or 0),
        "root_run_identity": getattr(run, "root_run_identity", None),
        "parent_run_identity": getattr(run, "parent_run_identity", None),
        "parent_job_id": getattr(run, "parent_job_id", None),
        "parent_fencing_token": getattr(run, "parent_fencing_token", None),
        "branch_kind": getattr(run, "branch_kind", None),
        "branch_depth": int(getattr(run, "branch_depth", 0) or 0),
        "owner": {
            "kind": getattr(run, "owner_kind", "legacy"),
            "principal_id": getattr(run, "owner_principal_id", None),
            "service_id": getattr(run, "service_id", None),
        },
        "job_kind": getattr(run, "job_kind", "workflow"),
        "capability_version": getattr(run, "capability_version", "workflow-v1"),
        "workflow_name": run.workflow_name,
        "tool_name": run.tool_name,
        "session_id": run.session_id,
        "conversation_id": getattr(run, "conversation_id", None) or run.session_id,
        "operator_session_id": getattr(run, "operator_session_id", None),
        "run_fingerprint": getattr(run, "run_fingerprint", None),
        "goal_id": getattr(run, "goal_id", None),
        "goal_revision": getattr(run, "goal_revision", None),
        "plan_revision": getattr(run, "plan_revision", None),
        "candidate_id": getattr(run, "candidate_id", None),
        "source_task_id": getattr(run, "source_task_id", None),
        "status": run.status,
        "priority": int(getattr(run, "priority", 50) or 0),
        "dependencies": _json_load(getattr(run, "dependencies_json", None), []),
        "resource_claims": _json_load(getattr(run, "resource_claims_json", None), []),
        "input_digest": getattr(run, "input_digest", None),
        "authority_digest": getattr(run, "authority_digest", None),
        "budget_digest": getattr(run, "budget_digest", None),
        "declared_authority": _json_load(getattr(run, "declared_authority_json", None), {}),
        "idempotency": {
            "scope": getattr(run, "idempotency_scope", None),
            "key": getattr(run, "idempotency_key", None),
            "binding": getattr(run, "idempotency_binding", None),
        },
        "deadline_at": run.deadline_at.isoformat() if run.deadline_at is not None else None,
        "lease": {
            "owner": getattr(run, "lease_owner", None),
            "expires_at": run.lease_expires_at.isoformat() if run.lease_expires_at is not None else None,
            "fencing_token": int(getattr(run, "fencing_token", 0) or 0),
            "lease_id": durable_lease_id(
                run.run_identity,
                int(getattr(run, "fencing_token", 0) or 0),
            ),
            "revision": _revision(run),
        },
        "revision": _revision(run),
        "attempt_count": int(getattr(run, "attempt_count", 0) or 0),
        "max_attempts": int(getattr(run, "max_attempts", 1) or 1),
        "failure_reason": getattr(run, "failure_reason", None),
        "result": {
            "digest": getattr(run, "result_digest", None),
            "summary": getattr(run, "result_summary", None),
            # Keep a degraded execution distinguishable from a failed or
            # successful goal in every operator readback projection.
            "status": run.status,
        },
        "checkpoints": _json_load(getattr(run, "checkpoint_receipts_json", None), []),
        "artifacts": _json_load(getattr(run, "artifact_receipts_json", None), []),
        "effects": _json_load(getattr(run, "effect_receipts_json", None), []),
        "started_at": run.started_at.isoformat(),
        "updated_at": run.updated_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "claim_boundary": "durable_job_contract_on_workflow_state_not_exactly_once_external_execution",
    }
    if receipt is not None:
        payload["receipt"] = receipt
    if getattr(run, "github_capacity_closure_json", None):
        from src.extensions.github_capacity_closure import public_closure
        payload["github_capacity_closure"] = public_closure(run.github_capacity_closure_json)
    return payload


def _deduped_admission(existing: WorkflowRunState, *, binding: str) -> dict[str, Any]:
    """Return the canonical row for a repeated admission attempt.

    The unique index is the final race authority.  Both the read-before-insert
    path and the insert-conflict path must return the same operator receipt.
    """
    receipt = {
        "kind": "job_admission",
        "status": "deduped",
        "job_id": existing.run_identity,
        "idempotency_binding": binding,
        "terminal_noop": existing.status in DURABLE_JOB_TERMINAL_STATUSES,
        "operator_visible": True,
    }
    return _jr_serialize(existing, receipt=receipt)

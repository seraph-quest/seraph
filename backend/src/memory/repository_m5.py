"""M5 memory proposal cryptographic bindings, normalization, and lifecycle persistence."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import re
from typing import Any, cast

from sqlalchemy import case, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from src.db.engine import get_session
from src.db.models import (
    Memory,
    MemoryCategory,
    MemoryEdge,
    MemoryEdgeType,
    MemoryKind,
    MemoryProposal,
    MemoryProposalDecisionEffect,
    MemoryProposalPrivacyState,
    MemoryProposalProviderContactState,
    MemoryProposalStatus,
    MemorySource,
    MemoryStatus,
    MemoryTombstone,
    WorkBoardDecisionAdmissionStatus,
    WorkBoardDecisionReceipt,
    WorkBoardDecisionReceiptStage,
    WorkBoardDecisionStatus,
)
from src.extensions.capability_execution import CapabilityJournalError, _mac
from src.memory.repository_core import (
    _CANONICAL_MEMORY_DELETE_CONTENT,
    _CANONICAL_MEMORY_DELETE_EXPORT_REASON,
    _CANONICAL_MEMORY_REDACTED_STATE,
    _MAX_RECOVERY_SOURCES_PER_RECORD,
    _MemoryRepositoryBase,
    _coerce_enum,
    _normalize_utc_timestamp,
    _now,
    _parse_recovery_timestamp,
    _recovery_json_hash,
    _recovery_timestamp,
    _resolve_canonical_memory_deletion_marker,
    _resolve_effect_mac_key,
    mark_derived_vector_purge_pending,
)

# Recovery archives are operator-authenticated snapshots.  These validators
# keep M5 rows as identifiers/digests/enums only; proposal text, scope,
# provenance, and source bodies never cross the archive boundary.
_M5_RECOVERY_ID = re.compile(r"^[A-Za-z0-9_.:/-]{1,512}$")
_M5_RECOVERY_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_M5_SCOPE_SCHEMA_VERSION = "memory_scope.v1"
_M5_SCOPE_KEYS = frozenset(
    {
        "schema_version",
        "goal_id",
        "goal_revision",
        "source_context_digest",
        "preferred_capability_id",
        "preferred_capability_version",
        "candidate_capability_ids",
    }
)
_M5_SOURCE_EVIDENCE_LIMIT = 20

_M5_ROLLBACK_BINDING_SCHEMA_VERSION = "work-board-m5-rollback-binding.v2"
_M5_SELECTION_BINDING_SCHEMA_VERSION = "work-board-m5-selection-binding.v3"


def _m5_rollback_binding_key_id(*, _signing_key: bytes | None = None) -> str:
    """Return a non-secret identifier for the active rollback signing key."""

    return hashlib.sha256(
        b"seraph-m5-rollback-key-id-v1:" + (_resolve_effect_mac_key() if _signing_key is None else _signing_key)
    ).hexdigest()[:24]


def _m5_rollback_binding_mac(
    *,
    memory_id: str,
    proposal_id: str,
    accepted_content_digest: str,
    owner_principal_id: str,
    owner_session_id: str,
    rollback_at: datetime | str,
    rollback_reason: str,
    _signing_key: bytes | None = None,
) -> str:
    """Authenticate one operator rollback marker with existing server key material."""

    if isinstance(rollback_at, datetime):
        normalized_rollback_at = _recovery_timestamp(_normalize_utc_timestamp(rollback_at))
    else:
        parsed_rollback_at = _parse_recovery_timestamp(
            rollback_at,
            field_name="rollback_at",
        )
        normalized_rollback_at = _recovery_timestamp(parsed_rollback_at)
    accepted_digest = str(accepted_content_digest or "").strip().lower()
    values = {
        "memory_id": str(memory_id or "").strip(),
        "proposal_id": str(proposal_id or "").strip(),
        "accepted_content_digest": accepted_digest,
        "owner_principal_id": str(owner_principal_id or "").strip(),
        "owner_session_id": str(owner_session_id or "").strip(),
        "rollback_at": normalized_rollback_at,
        "rollback_reason": str(rollback_reason or "")[:500],
        "key_id": _m5_rollback_binding_key_id(_signing_key=_signing_key),
    }
    if (
        not values["memory_id"]
        or not values["proposal_id"]
        or not _M5_RECOVERY_DIGEST.fullmatch(accepted_digest)
        or not values["owner_principal_id"]
        or not values["owner_session_id"]
        or not values["rollback_at"]
    ):
        raise ValueError("M5 rollback binding identity is invalid")
    return _mac(
        {
            "version": _M5_ROLLBACK_BINDING_SCHEMA_VERSION,
            "rollback": values,
        },
        key=_resolve_effect_mac_key() if _signing_key is None else _signing_key,
    )
def _m5_selection_scope(value: Any) -> dict[str, Any] | None:
    """Project the selection fields bound into an accepted M5 memory.

    ``m5_memory_scope`` also contains owner and source execution fields.  The
    recovery archive intentionally keeps only the bounded scope fields, so the
    comparison must use the same projection on both sides.  A missing or
    malformed canonical projection fails closed.
    """

    if isinstance(value, dict) and value.get("schema_version") == "task_method_scope.v1":
        from src.memory.task_methods import TaskMethodScope
        try:
            return TaskMethodScope.model_validate(value).model_dump(mode="json")
        except (TypeError, ValueError):
            return None
    if isinstance(value, dict) and value.get("schema_version") == "guardian_opportunity_preference.v1":
        from src.guardian.opportunity_preferences import OpportunityPreferenceScope
        try:
            return OpportunityPreferenceScope.model_validate(value).model_dump(mode="json")
        except (TypeError, ValueError):
            return None
    if isinstance(value, dict) and value.get("schema_version") == "procedure_preference.v1":
        # This fixed schema authenticates an exact reviewed version and its
        # COMPLETE outcome set. Extra JSON fields never silently become a
        # signed preference. Ordinary M5 scope bytes remain unchanged below.
        identities = ("owner_principal_id", "owner_session_id", "goal_id",
            "routine_id", "version_id", "template_id")
        revisions = ("goal_revision", "routine_revision", "version")
        digests = ("source_context_digest", "plan_digest", "package_digest",
            "copied_input_digest", "membership_digest", "bundle_digest")
        expected = {"schema_version", "source_task_ids", *identities, *revisions, *digests}
        if set(value) != expected or value.get("template_id") != "public-browser-check":
            return None
        if any(type(value[k]) is not str or not value[k] or len(value[k]) > 256 for k in identities):
            return None
        if any(type(value[k]) is not int or value[k] < 1 for k in revisions):
            return None
        if any(type(value[k]) is not str or not re.fullmatch(r"[a-f0-9]{64}", value[k]) for k in digests):
            return None
        ids = value["source_task_ids"]
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 20
            or any(type(i) is not str or not i or len(i) > 256 for i in ids)
            or ids != sorted(set(ids))):
            return None
        return {k: list(value[k]) if k == "source_task_ids" else value[k] for k in sorted(expected)}
    if not isinstance(value, dict) or value.get("schema_version") != _M5_SCOPE_SCHEMA_VERSION:
        return None
    required = {
        "goal_id",
        "goal_revision",
        "source_context_digest",
        "preferred_capability_id",
        "candidate_capability_ids",
    }
    if not required.issubset(value):
        return None
    candidate_ids = value.get("candidate_capability_ids")
    if not isinstance(candidate_ids, list) or any(not isinstance(item, str) for item in candidate_ids):
        return None
    return {
        "schema_version": value["schema_version"],
        "goal_id": value["goal_id"],
        "goal_revision": value["goal_revision"],
        "source_context_digest": value["source_context_digest"],
        "preferred_capability_id": value.get("preferred_capability_id"),
        "preferred_capability_version": value.get("preferred_capability_version"),
        "candidate_capability_ids": list(candidate_ids),
    }


def _m5_correction_binding(value: Any) -> dict[str, str | None] | None:
    """Return the bounded supersession target covered by an M5 signature.

    A correction changes the rollback boundary: undoing the new memory may
    reinstate the target's previous status.  Keep both values in the keyed
    binding so a rehashed archive cannot redirect or alter that boundary.
    """

    if isinstance(value, dict):
        source = value
    else:
        source = value

    def _field(name: str) -> Any:
        if isinstance(source, dict):
            return source.get(name)
        return getattr(source, name, None)

    target_id = str(_field("corrects_memory_id") or "").strip() or None
    previous_status = str(_field("corrected_memory_previous_status") or "").strip() or None
    raw_target_digest = str(_field("corrected_memory_content_digest") or "").strip().lower()
    target_digest = raw_target_digest or None
    if bool(target_id) != bool(previous_status) or bool(target_id) != bool(target_digest):
        return None
    if target_id and not _M5_RECOVERY_ID.fullmatch(target_id):
        return None
    if target_digest and not _M5_RECOVERY_DIGEST.fullmatch(target_digest):
        return None
    if previous_status and previous_status not in {"active", "superseded", "archived"}:
        return None
    return {
        "corrects_memory_id": target_id,
        "corrected_memory_previous_status": previous_status,
        "corrected_memory_content_digest": target_digest,
    }


def _m5_verified_source_binding(value: Any) -> dict[str, Any] | None:
    """Return the bounded immutable source fields used by M5 decisions."""

    if isinstance(value, dict):
        raw = value.get("verified_source_binding", value)

        def get_field(name: str, default: Any = None) -> Any:
            return raw.get(name, default) if isinstance(raw, dict) else default

    else:

        def get_field(name: str, default: Any = None) -> Any:
            return getattr(value, name, default)

    if isinstance(value, dict) and isinstance(raw, dict) and "source_evidence_ids" in raw:
        evidence_value = raw.get("source_evidence_ids")
    else:
        evidence_value = get_field("source_evidence_ids")
        if evidence_value is None:
            evidence_value = get_field("source_refs_json", "[]")
    if isinstance(evidence_value, str):
        try:
            evidence_value = json.loads(evidence_value)
        except (TypeError, ValueError):
            return None
    if not isinstance(evidence_value, list) or any(not isinstance(item, str) for item in evidence_value):
        return None

    try:
        normalized = {
            "owner_principal_id": str(get_field("owner_principal_id") or ""),
            "owner_session_id": str(get_field("owner_session_id") or ""),
            "source_task_id": str(get_field("source_task_id") or ""),
            "source_task_revision": int(get_field("source_task_revision") or 0),
            "source_attempt_id": str(get_field("source_attempt_id") or ""),
            "source_attempt_fence": int(get_field("source_attempt_fence") or 0),
            "workflow_run_id": str(get_field("workflow_run_id") or ""),
            "workflow_run_revision": int(get_field("workflow_run_revision") or 0),
            "goal_id": str(get_field("goal_id") or ""),
            "goal_revision": int(get_field("goal_revision") or 0),
            "capability_id": str(get_field("capability_id") or ""),
            "capability_version": str(get_field("capability_version") or ""),
            "typed_input_digest": str(get_field("typed_input_digest") or ""),
            "source_context_digest": str(get_field("source_context_digest") or ""),
            "candidate_set_digest": str(get_field("candidate_set_digest") or ""),
            "evidence_digest": str(get_field("evidence_digest") or ""),
            "readback_kind": str(get_field("readback_kind") or ""),
            "readback_ref": str(get_field("readback_ref") or ""),
            "readback_digest": str(get_field("readback_digest") or ""),
            "artifact_ref": str(get_field("artifact_ref") or ""),
            "artifact_digest": str(get_field("artifact_digest") or ""),
            "proposal_job_id": str(get_field("proposal_job_id") or ""),
            "request_idempotency_key": str(get_field("request_idempotency_key") or ""),
            "request_binding_digest": str(get_field("request_binding_digest") or ""),
            "source_evidence_ids": list(evidence_value),
        }
    except (TypeError, ValueError, OverflowError):
        return None
    if not normalized["owner_principal_id"] or not normalized["owner_session_id"]:
        return None
    if not normalized["source_task_id"] or not normalized["source_attempt_id"]:
        return None
    if not normalized["goal_id"] or not normalized["capability_id"]:
        return None
    return normalized


def _m5_selection_binding_key_id(*, _signing_key: bytes | None = None) -> str:
    """Return a non-secret identifier for the active M5 signing key."""

    key = _resolve_effect_mac_key() if _signing_key is None else _signing_key
    return hashlib.sha256(b"seraph-m5-selection-key-id-v1:" + key).hexdigest()[:24]


def _m5_selection_binding_mac(
    *,
    proposal_id: str,
    accepted_content_digest: str,
    owner_principal_id: str,
    owner_session_id: str,
    source_context_digest: str,
    source_binding: Any,
    decision_effect: Any,
    memory_scope: Any,
    corrects_memory_id: str | None = None,
    corrected_memory_previous_status: str | None = None,
    corrected_memory_content_digest: str | None = None,
    recovered_from_proposal_id: str | None = None,
    lifecycle_state: str = "active",
    lifecycle_at: str | None = None,
    lifecycle_reason: str | None = None,
    _signing_key: bytes | None = None,
) -> str:
    """Authenticate the accepted M5 selection with existing server key material."""

    canonical_scope = _m5_selection_scope(memory_scope)
    if canonical_scope is None:
        raise ValueError("M5 selection scope is invalid")
    if (
        not owner_principal_id
        or not owner_session_id
        or not source_context_digest
        or source_context_digest != canonical_scope["source_context_digest"]
    ):
        raise ValueError("M5 selection binding identity is invalid")
    canonical_source = _m5_verified_source_binding(source_binding)
    if canonical_source is None:
        raise ValueError("M5 verified source binding is invalid")
    if (
        canonical_source["owner_principal_id"] != owner_principal_id
        or canonical_source["owner_session_id"] != owner_session_id
        or canonical_source["source_context_digest"] != source_context_digest
    ):
        raise ValueError("M5 verified source identity is invalid")
    canonical_effect = str(getattr(decision_effect, "value", decision_effect) or "").strip()
    if not canonical_effect:
        raise ValueError("M5 decision effect is invalid")
    canonical_correction = _m5_correction_binding(
        {
            "corrects_memory_id": corrects_memory_id,
            "corrected_memory_previous_status": corrected_memory_previous_status,
            "corrected_memory_content_digest": corrected_memory_content_digest,
        }
    )
    if canonical_correction is None:
        raise ValueError("M5 correction target binding is invalid")
    canonical_recovery_parent = str(recovered_from_proposal_id or "").strip() or None
    if canonical_recovery_parent and not _M5_RECOVERY_ID.fullmatch(canonical_recovery_parent):
        raise ValueError("M5 recovery parent binding is invalid")
    canonical_lifecycle_state = str(lifecycle_state or "").strip()
    if canonical_lifecycle_state not in {"active", "rolled_back"}:
        raise ValueError("M5 selection lifecycle state is invalid")
    payload = {
        "version": _M5_SELECTION_BINDING_SCHEMA_VERSION,
        "proposal_id": proposal_id,
        "accepted_content_digest": accepted_content_digest,
        "owner_principal_id": owner_principal_id,
        "owner_session_id": owner_session_id,
        "source_context_digest": source_context_digest,
        "verified_source_binding": canonical_source,
        "decision_effect": canonical_effect,
        "memory_scope": canonical_scope,
        "correction_target": canonical_correction,
        "recovered_from_proposal_id": canonical_recovery_parent,
        "lifecycle_state": canonical_lifecycle_state,
    }
    if canonical_lifecycle_state == "rolled_back":
        normalized_lifecycle_at = str(lifecycle_at or "").strip()
        normalized_lifecycle_reason = str(lifecycle_reason or "").strip()
        if not normalized_lifecycle_at or not normalized_lifecycle_reason or len(normalized_lifecycle_reason) > 500:
            raise ValueError("M5 rollback lifecycle metadata is invalid")
        payload["lifecycle_at"] = normalized_lifecycle_at
        payload["lifecycle_reason"] = normalized_lifecycle_reason
    return _mac(payload, key=_resolve_effect_mac_key() if _signing_key is None else _signing_key)


def _m5_selection_binding_matches(
    provenance: Any,
    *,
    proposal_id: Any,
    accepted_content_digest: Any,
    decision_effect: Any,
    memory_scope: Any,
    source_binding: Any,
    corrects_memory_id: str | None = None,
    recovered_from_proposal_id: str | None = None,
    _signing_key: bytes | None = None,
) -> bool:
    """Confirm that an accepted proposal still matches canonical memory.

    Recovery archive hashes are public integrity checks, not an operator
    signature.  The canonical Memory provenance therefore remains the binding
    authority for fields that can change a later task decision.
    """

    if not isinstance(provenance, dict):
        return False
    if provenance.get("proposal_id") != proposal_id:
        return False
    if provenance.get("accepted_content_digest") != accepted_content_digest:
        return False
    lifecycle_state = provenance.get("lifecycle_state")
    if lifecycle_state != "active":
        return False
    expected_effect = str(getattr(decision_effect, "value", decision_effect) or "").strip()
    canonical_effect = str(provenance.get("decision_effect") or "").strip()
    if not expected_effect or canonical_effect != expected_effect:
        return False
    expected_scope = _m5_selection_scope(memory_scope)
    canonical_scope = _m5_selection_scope(provenance.get("memory_scope"))
    if expected_scope is None or canonical_scope != expected_scope:
        return False
    expected_source = _m5_verified_source_binding(source_binding)
    canonical_source = _m5_verified_source_binding(provenance.get("verified_source_binding"))
    if expected_source is None or canonical_source != expected_source:
        return False
    expected_recovery_parent = (
        str(recovered_from_proposal_id).strip()
        if recovered_from_proposal_id is not None
        else str(getattr(source_binding, "recovered_from_proposal_id", "") or "").strip()
        if not isinstance(source_binding, dict)
        else str(source_binding.get("recovered_from_proposal_id") or "").strip()
    ) or None
    canonical_recovery_parent = str(provenance.get("recovered_from_proposal_id") or "").strip() or None
    if canonical_recovery_parent != expected_recovery_parent:
        return False
    expected_correction_id = (
        str(corrects_memory_id).strip()
        if corrects_memory_id is not None
        else str(getattr(source_binding, "corrects_memory_id", "") or "").strip()
        if not isinstance(source_binding, dict)
        else str(source_binding.get("corrects_memory_id") or "").strip()
    ) or None
    canonical_correction = _m5_correction_binding(provenance)
    if canonical_correction is None or canonical_correction["corrects_memory_id"] != expected_correction_id:
        return False
    if expected_correction_id and canonical_correction["corrected_memory_previous_status"] != "active":
        return False
    try:
        active_key_id = _m5_selection_binding_key_id(_signing_key=_signing_key)
        stored_key_id = provenance.get("selection_binding_key_id")
        if not hmac.compare_digest(
            stored_key_id if isinstance(stored_key_id, str) else "", active_key_id
        ):
            return False
        expected_mac = _m5_selection_binding_mac(
            proposal_id=proposal_id,
            accepted_content_digest=accepted_content_digest,
            owner_principal_id=str(provenance.get("owner_principal_id") or ""),
            owner_session_id=str(provenance.get("owner_session_id") or ""),
            source_context_digest=str(provenance.get("source_context_digest") or ""),
            source_binding=canonical_source,
            decision_effect=canonical_effect,
            memory_scope=canonical_scope,
            corrects_memory_id=canonical_correction["corrects_memory_id"],
            corrected_memory_previous_status=canonical_correction["corrected_memory_previous_status"],
            corrected_memory_content_digest=canonical_correction[
                "corrected_memory_content_digest"
            ],
            recovered_from_proposal_id=canonical_recovery_parent,
            lifecycle_state="active",
            _signing_key=_signing_key,
        )
    except (CapabilityJournalError, TypeError, ValueError):
        return False
    stored_mac = provenance.get("selection_binding_mac")
    return isinstance(stored_mac, str) and hmac.compare_digest(stored_mac, expected_mac)


def _m5_selection_binding_failure_reason(
    provenance: Any,
    *,
    proposal_id: Any,
    accepted_content_digest: Any,
    decision_effect: Any,
    memory_scope: Any,
    source_binding: Any,
    corrects_memory_id: str | None = None,
    recovered_from_proposal_id: str | None = None,
) -> str:
    """Classify a rejected accepted-memory binding without exposing key state."""

    if not isinstance(provenance, dict):
        return "unverifiable"
    if not provenance.get("selection_binding_mac") or not provenance.get("verified_source_binding"):
        return "unverifiable"
    if provenance.get("lifecycle_state") != "active":
        return "mismatch" if provenance.get("lifecycle_state") == "rolled_back" else "unverifiable"
    try:
        active_key_id = _m5_selection_binding_key_id()
    except CapabilityJournalError:
        return "unverifiable"
    stored_key_id = provenance.get("selection_binding_key_id")
    if (
        not isinstance(stored_key_id, str)
        or not re.fullmatch(r"[0-9a-f]{24}", stored_key_id)
        or not hmac.compare_digest(stored_key_id, active_key_id)
    ):
        return "unverifiable"
    expected_source = _m5_verified_source_binding(source_binding)
    canonical_source = _m5_verified_source_binding(provenance.get("verified_source_binding"))
    expected_scope = _m5_selection_scope(memory_scope)
    canonical_scope = _m5_selection_scope(provenance.get("memory_scope"))
    if expected_source is None or canonical_source is None or expected_scope is None:
        return "unverifiable"
    if canonical_source != expected_source or canonical_scope != expected_scope:
        return "mismatch"
    expected_recovery_parent = (
        str(recovered_from_proposal_id).strip()
        if recovered_from_proposal_id is not None
        else str(getattr(source_binding, "recovered_from_proposal_id", "") or "").strip()
        if not isinstance(source_binding, dict)
        else str(source_binding.get("recovered_from_proposal_id") or "").strip()
    ) or None
    canonical_recovery_parent = str(provenance.get("recovered_from_proposal_id") or "").strip() or None
    if canonical_recovery_parent != expected_recovery_parent:
        return "mismatch"
    expected_correction_id = (
        str(corrects_memory_id).strip()
        if corrects_memory_id is not None
        else str(getattr(source_binding, "corrects_memory_id", "") or "").strip()
        if not isinstance(source_binding, dict)
        else str(source_binding.get("corrects_memory_id") or "").strip()
    ) or None
    canonical_correction = _m5_correction_binding(provenance)
    if canonical_correction is None:
        return "unverifiable"
    if canonical_correction["corrects_memory_id"] != expected_correction_id:
        return "mismatch"
    if expected_correction_id and canonical_correction["corrected_memory_previous_status"] != "active":
        return "mismatch"
    try:
        expected_mac = _m5_selection_binding_mac(
            proposal_id=proposal_id,
            accepted_content_digest=accepted_content_digest,
            owner_principal_id=str(provenance.get("owner_principal_id") or ""),
            owner_session_id=str(provenance.get("owner_session_id") or ""),
            source_context_digest=str(provenance.get("source_context_digest") or ""),
            source_binding=canonical_source,
            decision_effect=decision_effect,
            memory_scope=canonical_scope,
            corrects_memory_id=canonical_correction["corrects_memory_id"],
            corrected_memory_previous_status=canonical_correction["corrected_memory_previous_status"],
            corrected_memory_content_digest=canonical_correction[
                "corrected_memory_content_digest"
            ],
            recovered_from_proposal_id=canonical_recovery_parent,
            lifecycle_state="active",
        )
    except CapabilityJournalError:
        return "unverifiable"
    except (TypeError, ValueError):
        return "mismatch"
    stored_mac = provenance.get("selection_binding_mac")
    if (
        not isinstance(stored_mac, str)
        or not re.fullmatch(r"[0-9a-f]{64}", stored_mac)
        or not hmac.compare_digest(stored_mac, expected_mac)
    ):
        return "mismatch"
    return "mismatch"


def _m5_rollback_lifecycle_state(
    provenance: Any,
    *,
    proposal_id: str,
    accepted_content_digest: str,
    owner_principal_id: str,
    owner_session_id: str,
) -> str:
    """Verify rollback state retained in the accepted-memory signature.

    The separate rollback marker carries a user-facing reason and timestamp,
    but an archive may omit that marker and recompute its public hashes. The
    selection signature is therefore re-signed at rollback with the terminal
    lifecycle, timestamp, and reason so removing the marker cannot reactivate
    the former acceptance.
    """

    if not isinstance(provenance, dict):
        return "absent"
    lifecycle_state = provenance.get("lifecycle_state")
    if lifecycle_state in {None, "active"}:
        return "absent"
    if lifecycle_state != "rolled_back":
        return "unverifiable"
    try:
        active_key_id = _m5_selection_binding_key_id()
        lifecycle_at = str(provenance.get("lifecycle_at") or "").strip()
        lifecycle_reason = str(provenance.get("lifecycle_reason") or "").strip()
        stored_key_id = provenance.get("selection_binding_key_id")
        stored_mac = provenance.get("selection_binding_mac")
        if (
            not isinstance(stored_key_id, str)
            or not re.fullmatch(r"[0-9a-f]{24}", stored_key_id)
            or not hmac.compare_digest(stored_key_id, active_key_id)
            or not isinstance(stored_mac, str)
            or not re.fullmatch(r"[0-9a-f]{64}", stored_mac)
            or not lifecycle_at
            or not lifecycle_reason
            or len(lifecycle_reason) > 500
        ):
            return "unverifiable"
        normalized_at = _recovery_timestamp(
            _parse_recovery_timestamp(lifecycle_at, field_name="M5 rollback lifecycle timestamp")
        )
        if normalized_at is None or normalized_at != lifecycle_at:
            return "unverifiable"
        if (
            provenance.get("proposal_id") != proposal_id
            or provenance.get("accepted_content_digest") != accepted_content_digest
            or provenance.get("owner_principal_id") != owner_principal_id
            or provenance.get("owner_session_id") != owner_session_id
        ):
            return "mismatch"
        correction_binding = _m5_correction_binding(provenance)
        expected_mac = _m5_selection_binding_mac(
            proposal_id=proposal_id,
            accepted_content_digest=accepted_content_digest,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            source_context_digest=str(provenance.get("source_context_digest") or ""),
            source_binding=provenance.get("verified_source_binding"),
            decision_effect=provenance.get("decision_effect"),
            memory_scope=provenance.get("memory_scope"),
            corrects_memory_id=(
                correction_binding["corrects_memory_id"]
                if correction_binding is not None
                else None
            ),
            corrected_memory_previous_status=(
                correction_binding["corrected_memory_previous_status"]
                if correction_binding is not None
                else None
            ),
            corrected_memory_content_digest=(
                correction_binding["corrected_memory_content_digest"]
                if correction_binding is not None
                else None
            ),
            recovered_from_proposal_id=provenance.get("recovered_from_proposal_id"),
            lifecycle_state="rolled_back",
            lifecycle_at=lifecycle_at,
            lifecycle_reason=lifecycle_reason,
        )
    except CapabilityJournalError:
        return "unverifiable"
    except (TypeError, ValueError):
        return "mismatch"
    return "valid" if hmac.compare_digest(stored_mac, expected_mac) else "mismatch"


def _m5_receipt_field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


_M5_RECEIPT_INTEGRITY_FIELDS = (
    "receipt_id",
    "schema_version",
    "receipt_stage",
    "receipt_binding_digest",
    "owner_principal_id",
    "owner_session_id",
    "source_proposal_id",
    "source_proposal_revision",
    "source_baseline_receipt_id",
    "source_task_id",
    "source_task_revision",
    "source_attempt_id",
    "source_attempt_fence",
    "source_workflow_run_id",
    "source_workflow_run_revision",
    "later_task_id",
    "later_task_revision",
    "later_attempt_id",
    "later_workflow_run_id",
    "later_attempt_fence",
    "goal_id",
    "goal_revision",
    "capability_id",
    "capability_version",
    "typed_input_digest",
    "task_intent_digest",
    "source_context_digest",
    "candidate_set_digest",
    "accepted_memory_id",
    "accepted_memory_content_digest",
    "before_input_digest",
    "after_input_digest",
    "before_action_id",
    "after_action_id",
    "before_selected_capability_id",
    "after_selected_capability_id",
    "confirmed_action_id",
    "comparison_context_digest",
    "retrieval_evidence_ids",
    "decision_status",
    "admission_status",
    "reason",
    "confirmer_principal_id",
    "confirmer_session_id",
    "confirmed_at",
    "confirmation_binding_digest",
    "consumed_at",
    "revision",
    "created_at",
    "updated_at",
)


def _m5_receipt_integrity_payload(value: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for field_name in _M5_RECEIPT_INTEGRITY_FIELDS:
        if field_name == "retrieval_evidence_ids":
            raw_evidence = _m5_receipt_field(value, field_name)
            if raw_evidence is None:
                raw_evidence = _m5_receipt_field(value, "retrieval_evidence_ids_json", "[]")
            if isinstance(raw_evidence, str):
                try:
                    raw_evidence = json.loads(raw_evidence)
                except (TypeError, ValueError):
                    raw_evidence = []
            payload[field_name] = raw_evidence if isinstance(raw_evidence, list) else []
            continue
        raw = _m5_receipt_field(value, field_name)
        if field_name in {"receipt_stage", "decision_status", "admission_status"}:
            raw = getattr(raw, "value", raw)
        elif field_name in {"confirmed_at", "consumed_at", "created_at", "updated_at"}:
            if raw is not None:
                if isinstance(raw, datetime):
                    raw = _recovery_timestamp(raw)
                elif isinstance(raw, str):
                    try:
                        raw = _recovery_timestamp(
                            _parse_recovery_timestamp(raw, field_name=f"receipt.{field_name}")
                        )
                    except ValueError:
                        # Normalized restore records have already validated
                        # timestamps.  Keep malformed values deterministic for
                        # the comparison helper, which will fail closed.
                        raw = str(raw)
                else:
                    raw = str(raw)
        payload[field_name] = raw
    return payload


def _m5_receipt_integrity_mac(value: Any, *, _signing_key: bytes | None = None) -> str:
    return _mac(
        {
            "version": "work-board-m5-receipt-integrity.v1",
            "receipt": _m5_receipt_integrity_payload(value),
        },
        key=_resolve_effect_mac_key() if _signing_key is None else _signing_key,
    )


def _m5_receipt_integrity_matches(value: Any, *, _signing_key: bytes | None = None) -> bool:
    """Verify the complete receipt record with the configured server key."""

    supplied = _m5_receipt_field(value, "receipt_integrity_mac")
    if not isinstance(supplied, str) or not _M5_RECOVERY_DIGEST.fullmatch(supplied):
        return False
    try:
        expected = _m5_receipt_integrity_mac(value, _signing_key=_signing_key)
    except (CapabilityJournalError, TypeError, ValueError):
        return False
    return hmac.compare_digest(supplied, expected)


def _m5_receipt_binding_digest(receipt: Any, proposal: Any | None = None) -> str | None:
    """Recompute one historical M5 receipt binding from canonical fields."""

    from src.memory.m5 import M5_NONE_DIGEST, M5_NONE_MEMORY, M5_NONE_PROPOSAL, M5_RECEIPT_SCHEMA_VERSION, m5_digest

    stage = str(getattr(_m5_receipt_field(receipt, "receipt_stage"), "value", _m5_receipt_field(receipt, "receipt_stage") or ""))
    owner_principal_id = str(_m5_receipt_field(receipt, "owner_principal_id") or "")
    owner_session_id = str(_m5_receipt_field(receipt, "owner_session_id") or "")
    if stage == "later_comparison":
        return m5_digest(
            {
                "version": M5_RECEIPT_SCHEMA_VERSION,
                "stage": stage,
                "owner_principal_id": owner_principal_id,
                "owner_session_id": owner_session_id,
                "later_task_id": _m5_receipt_field(receipt, "later_task_id"),
                "later_task_revision": int(_m5_receipt_field(receipt, "later_task_revision") or 0),
                "goal_id": _m5_receipt_field(receipt, "goal_id"),
                "goal_revision": int(_m5_receipt_field(receipt, "goal_revision") or 0),
                "source_context_digest": str(_m5_receipt_field(receipt, "source_context_digest") or "").lower(),
                "candidate_set_digest": _m5_receipt_field(receipt, "candidate_set_digest") or "",
                "accepted_proposal_id": _m5_receipt_field(receipt, "source_proposal_id") or M5_NONE_PROPOSAL,
                "source_proposal_revision": int(_m5_receipt_field(receipt, "source_proposal_revision") or 0),
                "accepted_memory_id": _m5_receipt_field(receipt, "accepted_memory_id") or M5_NONE_MEMORY,
                "accepted_memory_content_digest": _m5_receipt_field(receipt, "accepted_memory_content_digest") or M5_NONE_DIGEST,
            }
        )
    if stage != "source_baseline":
        return None
    if str(_m5_receipt_field(receipt, "reason") or "") == "source_baseline":
        return m5_digest(
            {
                "version": M5_RECEIPT_SCHEMA_VERSION,
                "stage": stage,
                "owner_principal_id": owner_principal_id,
                "owner_session_id": owner_session_id,
                "source_attempt_id": _m5_receipt_field(receipt, "source_attempt_id"),
                "source_task_revision": int(_m5_receipt_field(receipt, "source_task_revision") or 0),
                "source_proposal_id": _m5_receipt_field(receipt, "source_proposal_id"),
                "source_proposal_revision": int(_m5_receipt_field(receipt, "source_proposal_revision") or 0),
            }
        )
    if proposal is None:
        return None
    status = str(getattr(_m5_receipt_field(proposal, "status"), "value", _m5_receipt_field(proposal, "status") or ""))
    return m5_digest(
        {
            "version": M5_RECEIPT_SCHEMA_VERSION,
            "stage": stage,
            "owner_principal_id": owner_principal_id,
            "owner_session_id": owner_session_id,
            "source_task_id": _m5_receipt_field(receipt, "source_task_id"),
            "source_task_revision": int(_m5_receipt_field(receipt, "source_task_revision") or 0),
            "source_attempt_id": _m5_receipt_field(receipt, "source_attempt_id"),
            "source_proposal_id": _m5_receipt_field(receipt, "source_proposal_id"),
            "source_proposal_revision": int(_m5_receipt_field(receipt, "source_proposal_revision") or 0),
            "status": status,
            "reason": _m5_receipt_field(receipt, "reason") or "",
        }
    )


def _m5_receipt_source_matches_proposal(receipt: Any, proposal: Any) -> bool:
    source = _m5_verified_source_binding(proposal)
    if source is None:
        return False
    if _m5_receipt_field(receipt, "source_proposal_id") != _m5_receipt_field(proposal, "proposal_id"):
        return False
    try:
        source_proposal_revision = int(_m5_receipt_field(receipt, "source_proposal_revision") or 0)
        current_proposal_revision = int(_m5_receipt_field(proposal, "revision") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    if source_proposal_revision < 1 or source_proposal_revision > current_proposal_revision:
        return False
    for receipt_name, source_name in (
        ("owner_principal_id", "owner_principal_id"),
        ("owner_session_id", "owner_session_id"),
        ("source_task_id", "source_task_id"),
        ("source_task_revision", "source_task_revision"),
        ("source_attempt_id", "source_attempt_id"),
        ("source_attempt_fence", "source_attempt_fence"),
        ("source_workflow_run_id", "workflow_run_id"),
        ("source_workflow_run_revision", "workflow_run_revision"),
        ("goal_id", "goal_id"),
        ("goal_revision", "goal_revision"),
        ("source_context_digest", "source_context_digest"),
    ):
        receipt_value = _m5_receipt_field(receipt, receipt_name)
        if receipt_name == "source_workflow_run_id" and receipt_value is None:
            receipt_value = ""
        if str(receipt_value or "") != str(source.get(source_name) or ""):
            return False
    try:
        receipt_evidence = json.loads(_m5_receipt_field(receipt, "retrieval_evidence_ids_json") or "[]")
    except (TypeError, ValueError):
        return False
    return receipt_evidence == source["source_evidence_ids"]


def _m5_receipt_binding_matches(receipt: Any, proposal: Any | None = None) -> bool:
    if proposal is not None and not _m5_receipt_source_matches_proposal(receipt, proposal):
        return False
    expected = _m5_receipt_binding_digest(receipt, proposal)
    supplied = _m5_receipt_field(receipt, "receipt_binding_digest")
    return bool(
        expected
        and isinstance(supplied, str)
        and _M5_RECOVERY_DIGEST.fullmatch(supplied)
        and hmac.compare_digest(supplied, expected)
    )


def _m5_recovery_id(value: Any, *, field_name: str, required: bool = False) -> str | None:
    candidate = str(value or "").strip()
    if not candidate:
        if required:
            raise ValueError(f"memory restore M5 {field_name} is required")
        return None
    if not _M5_RECOVERY_ID.fullmatch(candidate):
        raise ValueError(f"memory restore M5 {field_name} is not a safe identifier")
    return candidate


def _m5_recovery_text(value: Any, *, field_name: str, maximum: int = 1000) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or "\x00" in value or len(value) > maximum:
        raise ValueError(f"memory restore M5 {field_name} is invalid")
    return value


def _m5_recovery_digest(
    value: Any,
    *,
    field_name: str,
    required: bool = False,
) -> str | None:
    if value is None or value == "":
        if required:
            raise ValueError(f"memory restore M5 {field_name} is required")
        return None
    candidate = str(value).strip().lower()
    if not _M5_RECOVERY_DIGEST.fullmatch(candidate):
        raise ValueError(f"memory restore M5 {field_name} must be a SHA-256 digest")
    return candidate


def _m5_recovery_int(
    value: Any,
    *,
    field_name: str,
    minimum: int = 0,
    maximum: int = 2**31 - 1,
) -> int:
    if isinstance(value, bool):
        raise ValueError(f"memory restore M5 {field_name} is invalid")
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"memory restore M5 {field_name} is invalid") from exc
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"memory restore M5 {field_name} is out of bounds")
    return parsed


def _m5_recovery_enum(value: Any, enum_cls: type, *, field_name: str) -> Any:
    try:
        return value if isinstance(value, enum_cls) else enum_cls(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"memory restore M5 {field_name} is invalid") from exc


def _m5_recovery_timestamp(value: Any, *, field_name: str, required: bool = False) -> datetime | None:
    parsed = _parse_recovery_timestamp(value, field_name=field_name)
    if required and parsed is None:
        raise ValueError(f"memory restore M5 {field_name} is required")
    return parsed


def _m5_recovery_evidence_ids(
    value: Any,
    *,
    field_name: str = "receipt evidence ids",
    maximum: int = _MAX_RECOVERY_SOURCES_PER_RECORD,
) -> str:
    if value is None:
        return "[]"
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"memory restore M5 {field_name} are invalid") from exc
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f"memory restore M5 {field_name} are invalid")
    normalized: list[str] = []
    for index, item in enumerate(value):
        normalized_id = _m5_recovery_id(
            item,
            field_name=f"{field_name[:-1] if field_name.endswith('s') else field_name} {index}",
            required=True,
        )
        if normalized_id is None:  # pragma: no cover - required=True raises first
            raise ValueError(f"memory restore M5 {field_name} are invalid")
        normalized.append(normalized_id)
    return json.dumps(normalized, separators=(",", ":"))


def _m5_export_enum(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _m5_export_evidence_ids(value: Any) -> list[str]:
    try:
        parsed = json.loads(value or "[]") if isinstance(value, str) else value
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [
        item.strip()
        for item in parsed
        if isinstance(item, str) and _M5_RECOVERY_ID.fullmatch(item.strip())
    ]


def _m5_export_source_evidence_ids(value: Any) -> list[str]:
    return _m5_export_evidence_ids(value)[:_M5_SOURCE_EVIDENCE_LIMIT]


def _m5_recovery_scope(
    value: Any,
    *,
    require_preferred_version: bool = False,
    reject_unknown_keys: bool = True,
) -> tuple[str | None, bool]:
    """Keep only the bounded scope needed for later M5 candidate matching.

    Old archives do not contain this object, and malformed or over-broad scope
    is treated as unavailable.  The caller can then restore the proposal as a
    visible blocked record with recovery guidance instead of granting an
    implicit decision source.
    """

    if value is None or value == "":
        return None, False
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None, False
    if not isinstance(value, dict) or (
        reject_unknown_keys and not set(value).issubset(_M5_SCOPE_KEYS)
    ):
        return None, False
    try:
        if value.get("schema_version") != _M5_SCOPE_SCHEMA_VERSION:
            return None, False
        goal_id = _m5_recovery_id(value.get("goal_id"), field_name="scope goal_id", required=True)
        goal_revision = _m5_recovery_int(
            value.get("goal_revision"), field_name="scope goal_revision", minimum=1
        )
        source_context_digest = _m5_recovery_digest(
            value.get("source_context_digest"),
            field_name="scope source_context_digest",
            required=True,
        )
        preferred_capability_id = _m5_recovery_id(
            value.get("preferred_capability_id"), field_name="scope preferred_capability_id"
        )
        preferred_capability_version = _m5_recovery_id(
            value.get("preferred_capability_version"),
            field_name="scope preferred_capability_version",
        )
        if preferred_capability_version and not preferred_capability_id:
            return None, False
        if require_preferred_version and preferred_capability_id and not preferred_capability_version:
            return None, False
        candidate_values = value.get("candidate_capability_ids")
        if not isinstance(candidate_values, list) or len(candidate_values) > _M5_SOURCE_EVIDENCE_LIMIT:
            return None, False
        candidate_capability_ids: list[str] = []
        for index, candidate in enumerate(candidate_values):
            normalized_candidate = _m5_recovery_id(
                candidate,
                field_name=f"scope candidate_capability_id {index}",
                required=True,
            )
            if normalized_candidate is not None and normalized_candidate not in candidate_capability_ids:
                candidate_capability_ids.append(normalized_candidate)
        if preferred_capability_id and preferred_capability_id not in candidate_capability_ids:
            return None, False
    except (TypeError, ValueError, OverflowError):
        return None, False
    normalized = {
        "schema_version": _M5_SCOPE_SCHEMA_VERSION,
        "goal_id": goal_id,
        "goal_revision": goal_revision,
        "source_context_digest": source_context_digest,
        "preferred_capability_id": preferred_capability_id,
        "preferred_capability_version": preferred_capability_version,
        "candidate_capability_ids": candidate_capability_ids,
    }
    return json.dumps(normalized, sort_keys=True, separators=(",", ":")), True


def _m5_proposal_archive_payload(proposal: MemoryProposal) -> dict[str, Any]:
    """Serialize the non-content fields needed to recover one M5 proposal."""

    scope_json, _scope_valid = _m5_recovery_scope(
        proposal.memory_scope_json,
        reject_unknown_keys=False,
    )
    scope = json.loads(scope_json) if scope_json else None
    if proposal.schema_version == "opportunity_recommendation.v1":
        try:
            candidate_scope = json.loads(proposal.memory_scope_json or "null")
        except (TypeError, ValueError):
            candidate_scope = None
        scope = _m5_selection_scope(candidate_scope)
        if scope is None or scope.get("schema_version") != "guardian_opportunity_preference.v1":
            scope = None

    return {
        "proposal_id": proposal.proposal_id,
        "recovered_from_proposal_id": proposal.recovered_from_proposal_id,
        "schema_version": proposal.schema_version,
        "owner_principal_id": proposal.owner_principal_id,
        "owner_session_id": proposal.owner_session_id,
        "source_task_id": proposal.source_task_id,
        "source_task_revision": proposal.source_task_revision,
        "source_attempt_id": proposal.source_attempt_id,
        "source_attempt_fence": proposal.source_attempt_fence,
        "workflow_run_id": proposal.workflow_run_id,
        "workflow_run_revision": proposal.workflow_run_revision,
        "goal_id": proposal.goal_id,
        "goal_revision": proposal.goal_revision,
        "capability_id": proposal.capability_id,
        "capability_version": proposal.capability_version,
        "typed_input_digest": proposal.typed_input_digest,
        "source_context_digest": proposal.source_context_digest,
        "candidate_set_digest": proposal.candidate_set_digest,
        "evidence_digest": proposal.evidence_digest,
        "readback_kind": proposal.readback_kind,
        "readback_ref": proposal.readback_ref,
        "readback_digest": proposal.readback_digest,
        "artifact_ref": proposal.artifact_ref,
        "artifact_digest": proposal.artifact_digest,
        "proposal_job_id": proposal.proposal_job_id,
        "request_idempotency_key": proposal.request_idempotency_key,
        "request_binding_digest": proposal.request_binding_digest,
        "acceptance_binding_digest": proposal.acceptance_binding_digest,
        "memory_kind": _m5_export_enum(proposal.memory_kind),
        "memory_scope": scope,
        "preview_text_digest": proposal.preview_text_digest,
        "source_evidence_ids": _m5_export_source_evidence_ids(proposal.source_refs_json),
        "decision_effect": _m5_export_enum(proposal.decision_effect),
        "confidence": proposal.confidence,
        "corrects_memory_id": proposal.corrects_memory_id,
        "reason_code": proposal.reason_code,
        "recovery_action": proposal.recovery_action,
        "provider_contact_started": bool(proposal.provider_contact_started),
        "provider_contact_state": _m5_export_enum(proposal.provider_contact_state),
        "provider_contact_count": proposal.provider_contact_count,
        "privacy_state": _m5_export_enum(proposal.privacy_state),
        "status": _m5_export_enum(proposal.status),
        "accepted_memory_id": proposal.accepted_memory_id,
        "accepted_memory_content_digest": proposal.accepted_memory_content_digest,
        "accepted_by_principal_id": proposal.accepted_by_principal_id,
        "accepted_by_session_id": proposal.accepted_by_session_id,
        "accepted_at": _recovery_timestamp(proposal.accepted_at),
        "rejected_by_principal_id": proposal.rejected_by_principal_id,
        "rejected_by_session_id": proposal.rejected_by_session_id,
        "rejected_at": _recovery_timestamp(proposal.rejected_at),
        "rollback_by_principal_id": proposal.rollback_by_principal_id,
        "rollback_by_session_id": proposal.rollback_by_session_id,
        "rollback_at": _recovery_timestamp(proposal.rollback_at),
        "rollback_reason": proposal.rollback_reason,
        "expires_at": _recovery_timestamp(proposal.expires_at),
        "revision": proposal.revision,
        "created_at": _recovery_timestamp(proposal.created_at),
        "updated_at": _recovery_timestamp(proposal.updated_at),
    }


def _m5_receipt_archive_payload(receipt: WorkBoardDecisionReceipt) -> dict[str, Any]:
    """Serialize the non-content fields needed to recover one decision receipt."""

    return {
        "receipt_id": receipt.receipt_id,
        "schema_version": receipt.schema_version,
        "receipt_stage": _m5_export_enum(receipt.receipt_stage),
        "receipt_binding_digest": receipt.receipt_binding_digest,
        "receipt_integrity_mac": receipt.receipt_integrity_mac,
        "owner_principal_id": receipt.owner_principal_id,
        "owner_session_id": receipt.owner_session_id,
        "source_proposal_id": receipt.source_proposal_id,
        "source_proposal_revision": receipt.source_proposal_revision,
        "source_baseline_receipt_id": receipt.source_baseline_receipt_id,
        "source_task_id": receipt.source_task_id,
        "source_task_revision": receipt.source_task_revision,
        "source_attempt_id": receipt.source_attempt_id,
        "source_attempt_fence": receipt.source_attempt_fence,
        "source_workflow_run_id": receipt.source_workflow_run_id,
        "source_workflow_run_revision": receipt.source_workflow_run_revision,
        "later_task_id": receipt.later_task_id,
        "later_task_revision": receipt.later_task_revision,
        "later_attempt_id": receipt.later_attempt_id,
        "later_workflow_run_id": receipt.later_workflow_run_id,
        "later_attempt_fence": receipt.later_attempt_fence,
        "goal_id": receipt.goal_id,
        "goal_revision": receipt.goal_revision,
        "capability_id": receipt.capability_id,
        "capability_version": receipt.capability_version,
        "typed_input_digest": receipt.typed_input_digest,
        "task_intent_digest": receipt.task_intent_digest,
        "source_context_digest": receipt.source_context_digest,
        "candidate_set_digest": getattr(receipt, "candidate_set_digest", ""),
        "accepted_memory_id": receipt.accepted_memory_id,
        "accepted_memory_content_digest": receipt.accepted_memory_content_digest,
        "before_input_digest": receipt.before_input_digest,
        "after_input_digest": receipt.after_input_digest,
        "before_action_id": receipt.before_action_id,
        "after_action_id": receipt.after_action_id,
        "before_selected_capability_id": receipt.before_selected_capability_id,
        "after_selected_capability_id": receipt.after_selected_capability_id,
        "confirmed_action_id": receipt.confirmed_action_id,
        "comparison_context_digest": receipt.comparison_context_digest,
        "retrieval_evidence_ids": _m5_export_evidence_ids(receipt.retrieval_evidence_ids_json),
        "decision_status": _m5_export_enum(receipt.decision_status),
        "admission_status": _m5_export_enum(receipt.admission_status),
        "reason": receipt.reason,
        "confirmer_principal_id": receipt.confirmer_principal_id,
        "confirmer_session_id": receipt.confirmer_session_id,
        "confirmed_at": _recovery_timestamp(receipt.confirmed_at),
        "confirmation_binding_digest": receipt.confirmation_binding_digest,
        "consumed_at": _recovery_timestamp(receipt.consumed_at),
        "revision": receipt.revision,
        "created_at": _recovery_timestamp(receipt.created_at),
        "updated_at": _recovery_timestamp(receipt.updated_at),
    }


def _m5_normalize_owner(value: Any, *, field_name: str, expected: str) -> str:
    actual = _m5_recovery_id(value, field_name=field_name, required=True)
    if actual != expected:
        raise PermissionError(f"memory restore M5 {field_name} does not match the authenticated owner")
    return actual


def _m5_normalize_optional_id(value: Any, *, field_name: str) -> str | None:
    return _m5_recovery_id(value, field_name=field_name)


def _m5_normalize_optional_digest(value: Any, *, field_name: str) -> str | None:
    return _m5_recovery_digest(value, field_name=field_name)


def _m5_normalize_proposal_record(
    record: Any,
    *,
    owner_principal_id: str,
    owner_session_id: str,
) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("memory restore archive contains an invalid M5 proposal")
    proposal_id = _m5_recovery_id(record.get("proposal_id"), field_name="proposal_id", required=True)
    recovered_from_proposal_id = _m5_normalize_optional_id(
        record.get("recovered_from_proposal_id"),
        field_name="recovered_from_proposal_id",
    )
    if recovered_from_proposal_id == proposal_id:
        raise ValueError(f"memory restore M5 proposal {proposal_id} cannot recover from itself")
    opportunity_schema = record.get("schema_version") == "opportunity_recommendation.v1"
    if record.get("schema_version") != "memory_proposal.v1" and not opportunity_schema:
        raise ValueError(f"memory restore M5 proposal {proposal_id} has an invalid schema version")
    if not opportunity_schema and isinstance(record.get("memory_scope"), dict) and record["memory_scope"].get("schema_version") == "guardian_opportunity_preference.v1":
        raise ValueError("specialized opportunity scope cannot be restored as generic M5")
    _m5_normalize_owner(record.get("owner_principal_id"), field_name="proposal owner principal", expected=owner_principal_id)
    _m5_normalize_owner(record.get("owner_session_id"), field_name="proposal owner session", expected=owner_session_id)
    source_task_id = _m5_recovery_id(record.get("source_task_id"), field_name="source_task_id", required=True)
    source_attempt_id = _m5_recovery_id(record.get("source_attempt_id"), field_name="source_attempt_id", required=True)
    workflow_run_id = _m5_recovery_id(record.get("workflow_run_id"), field_name="workflow_run_id")
    goal_id = _m5_recovery_id(record.get("goal_id"), field_name="goal_id", required=True)
    goal_revision = _m5_recovery_int(record.get("goal_revision"), field_name="goal_revision", minimum=1)
    capability_id = _m5_recovery_id(record.get("capability_id"), field_name="capability_id", required=True)
    typed_input_digest = _m5_recovery_digest(
        record.get("typed_input_digest"), field_name="typed_input_digest"
    ) or ""
    source_context_digest = _m5_recovery_digest(
        record.get("source_context_digest"), field_name="source_context_digest", required=True
    )
    candidate_set_digest = _m5_recovery_digest(
        record.get("candidate_set_digest"), field_name="candidate_set_digest"
    ) or ""
    request_binding_digest = _m5_recovery_digest(
        record.get("request_binding_digest"), field_name="request_binding_digest", required=True
    )
    accepted_memory_id = _m5_normalize_optional_id(
        record.get("accepted_memory_id"), field_name="accepted_memory_id"
    )
    accepted_memory_digest = _m5_normalize_optional_digest(
        record.get("accepted_memory_content_digest"), field_name="accepted_memory_content_digest"
    )
    if bool(accepted_memory_id) != bool(accepted_memory_digest):
        raise ValueError(f"memory restore M5 proposal {proposal_id} has an incomplete accepted memory binding")
    accepted_by_principal_id = _m5_normalize_optional_id(
        record.get("accepted_by_principal_id"), field_name="accepted_by_principal_id"
    )
    accepted_by_session_id = _m5_normalize_optional_id(
        record.get("accepted_by_session_id"), field_name="accepted_by_session_id"
    )
    for field_name, value, expected in (
        ("accepted_by_principal_id", accepted_by_principal_id, owner_principal_id),
        ("accepted_by_session_id", accepted_by_session_id, owner_session_id),
    ):
        if value and value != expected:
            raise PermissionError(f"memory restore M5 proposal {proposal_id} {field_name} does not match the owner")
    rejected_by_principal_id = _m5_normalize_optional_id(
        record.get("rejected_by_principal_id"), field_name="rejected_by_principal_id"
    )
    rejected_by_session_id = _m5_normalize_optional_id(
        record.get("rejected_by_session_id"), field_name="rejected_by_session_id"
    )
    rollback_by_principal_id = _m5_normalize_optional_id(
        record.get("rollback_by_principal_id"), field_name="rollback_by_principal_id"
    )
    rollback_by_session_id = _m5_normalize_optional_id(
        record.get("rollback_by_session_id"), field_name="rollback_by_session_id"
    )
    for field_name, value, expected in (
        ("rejected_by_principal_id", rejected_by_principal_id, owner_principal_id),
        ("rejected_by_session_id", rejected_by_session_id, owner_session_id),
        ("rollback_by_principal_id", rollback_by_principal_id, owner_principal_id),
        ("rollback_by_session_id", rollback_by_session_id, owner_session_id),
    ):
        if value and value != expected:
            raise PermissionError(f"memory restore M5 proposal {proposal_id} {field_name} does not match the owner")
    status = _m5_recovery_enum(record.get("status"), MemoryProposalStatus, field_name="proposal status")
    privacy_state = _m5_recovery_enum(
        record.get("privacy_state"), MemoryProposalPrivacyState, field_name="proposal privacy state"
    )
    memory_kind = record.get("memory_kind")
    normalized_memory_kind = _m5_recovery_enum(memory_kind, MemoryKind, field_name="proposal memory kind") if memory_kind else None
    if normalized_memory_kind is not None and normalized_memory_kind not in {MemoryKind.fact, MemoryKind.pattern}:
        raise ValueError(f"memory restore M5 proposal {proposal_id} has an invalid memory kind")
    decision_effect = _m5_recovery_enum(
        record.get("decision_effect"), MemoryProposalDecisionEffect, field_name="proposal decision effect"
    )
    provider_contact_state = _m5_recovery_enum(
        record.get("provider_contact_state"),
        MemoryProposalProviderContactState,
        field_name="proposal provider contact state",
    )
    confidence = record.get("confidence")
    if confidence is not None:
        if isinstance(confidence, bool):
            raise ValueError(f"memory restore M5 proposal {proposal_id} confidence is invalid")
        try:
            confidence = float(confidence)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"memory restore M5 proposal {proposal_id} confidence is invalid") from exc
        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            raise ValueError(f"memory restore M5 proposal {proposal_id} confidence is invalid")
    created_at = _m5_recovery_timestamp(record.get("created_at"), field_name="proposal.created_at", required=True)
    updated_at = _m5_recovery_timestamp(record.get("updated_at"), field_name="proposal.updated_at", required=True)
    provider_contact_started = record.get("provider_contact_started", False)
    if not isinstance(provider_contact_started, bool):
        raise ValueError(f"memory restore M5 proposal {proposal_id} provider contact flag is invalid")
    scope_json, scope_valid = _m5_recovery_scope(
        record.get("memory_scope"),
        require_preferred_version=(
            decision_effect is MemoryProposalDecisionEffect.require_operator_confirmation
        ),
    )
    if opportunity_schema:
        scope = _m5_selection_scope(record.get("memory_scope"))
        if (scope is None or scope.get("schema_version") != "guardian_opportunity_preference.v1"
            or scope["owner_principal_id"] != owner_principal_id or scope["owner_session_id"] != owner_session_id
            or capability_id != "memory.opportunity-preference.v1" or record.get("corrects_memory_id")
            or record.get("recovered_from_proposal_id")):
            raise ValueError("memory restore opportunity proposal has invalid schema/scope pairing")
        scope_json, scope_valid = json.dumps(scope, sort_keys=True, separators=(",", ":")), True
    if scope_valid:
        scope = json.loads(scope_json or "{}")
        if (
            scope.get("goal_id") != goal_id
            or int(scope.get("goal_revision") or 0) != goal_revision
            or scope.get("source_context_digest") != source_context_digest
        ):
            scope_json = None
            scope_valid = False
    if status is MemoryProposalStatus.accepted and not scope_valid:
        # A legacy accepted row without the bounded matching scope must remain
        # visible for recovery, but it cannot become a later decision source.
        status = MemoryProposalStatus.blocked
        reason_code = "memory_scope_not_restored"
        recovery_action = "request_verified_proposal_again"
    else:
        reason_code = _m5_recovery_text(record.get("reason_code"), field_name="reason_code")
        recovery_action = _m5_recovery_text(record.get("recovery_action"), field_name="recovery_action")
    if status is MemoryProposalStatus.proposed:
        # Proposal text is intentionally never exported.  Do not recreate an
        # apparently actionable proposal with a digest but no review content.
        status = MemoryProposalStatus.blocked
        reason_code = "proposal_preview_not_restored"
        recovery_action = "request_verified_proposal_again"
    return {
        "proposal_id": proposal_id,
        "recovered_from_proposal_id": recovered_from_proposal_id,
        "schema_version": "opportunity_recommendation.v1" if opportunity_schema else "memory_proposal.v1",
        "owner_principal_id": owner_principal_id,
        "owner_session_id": owner_session_id,
        "source_task_id": source_task_id,
        "source_task_revision": _m5_recovery_int(record.get("source_task_revision"), field_name="source_task_revision", minimum=1),
        "source_attempt_id": source_attempt_id,
        "source_attempt_fence": _m5_recovery_int(record.get("source_attempt_fence"), field_name="source_attempt_fence"),
        "workflow_run_id": workflow_run_id or "",
        "workflow_run_revision": _m5_recovery_int(record.get("workflow_run_revision"), field_name="workflow_run_revision"),
        "goal_id": goal_id,
        "goal_revision": goal_revision,
        "capability_id": capability_id,
        "capability_version": _m5_recovery_text(record.get("capability_version"), field_name="capability_version", maximum=255),
        "typed_input_digest": typed_input_digest,
        "source_context_digest": source_context_digest,
        "candidate_set_digest": candidate_set_digest,
        "evidence_digest": _m5_normalize_optional_digest(record.get("evidence_digest"), field_name="evidence_digest"),
        "readback_kind": _m5_recovery_text(record.get("readback_kind"), field_name="readback_kind", maximum=255),
        "readback_ref": _m5_recovery_text(record.get("readback_ref"), field_name="readback_ref", maximum=512) or None,
        "readback_digest": _m5_normalize_optional_digest(record.get("readback_digest"), field_name="readback_digest"),
        "artifact_ref": _m5_recovery_text(record.get("artifact_ref"), field_name="artifact_ref", maximum=512) or None,
        "artifact_digest": _m5_normalize_optional_digest(record.get("artifact_digest"), field_name="artifact_digest"),
        "proposal_job_id": _m5_normalize_optional_id(record.get("proposal_job_id"), field_name="proposal_job_id"),
        "request_idempotency_key": _m5_recovery_text(record.get("request_idempotency_key"), field_name="request_idempotency_key", maximum=512),
        "request_binding_digest": request_binding_digest,
        "acceptance_binding_digest": _m5_normalize_optional_digest(record.get("acceptance_binding_digest"), field_name="acceptance_binding_digest"),
        "memory_kind": normalized_memory_kind,
        # Only the allowlisted matching scope survives recovery.  Owner and
        # session are always taken from the authenticated restore context.
        "memory_scope_json": scope_json,
        "preview_text": None,
        "preview_text_digest": _m5_normalize_optional_digest(record.get("preview_text_digest"), field_name="preview_text_digest"),
        "decision_effect": decision_effect,
        "confidence": confidence,
        "corrects_memory_id": _m5_normalize_optional_id(record.get("corrects_memory_id"), field_name="corrects_memory_id"),
        "provenance_json": "{}",
        "source_refs_json": _m5_recovery_evidence_ids(
            record.get("source_evidence_ids"),
            field_name="proposal source evidence ids",
            maximum=_M5_SOURCE_EVIDENCE_LIMIT,
        ),
        "reason_code": reason_code,
        "recovery_action": recovery_action,
        "provider_contact_started": provider_contact_started,
        "provider_contact_state": provider_contact_state,
        "provider_contact_count": _m5_recovery_int(record.get("provider_contact_count"), field_name="provider_contact_count", maximum=10000),
        "privacy_state": privacy_state,
        "status": status,
        "accepted_memory_id": accepted_memory_id,
        "accepted_memory_content_digest": accepted_memory_digest,
        "accepted_by_principal_id": accepted_by_principal_id,
        "accepted_by_session_id": accepted_by_session_id,
        "accepted_at": _m5_recovery_timestamp(record.get("accepted_at"), field_name="proposal.accepted_at"),
        "rejected_by_principal_id": rejected_by_principal_id,
        "rejected_by_session_id": rejected_by_session_id,
        "rejected_at": _m5_recovery_timestamp(record.get("rejected_at"), field_name="proposal.rejected_at"),
        "rollback_by_principal_id": rollback_by_principal_id,
        "rollback_by_session_id": rollback_by_session_id,
        "rollback_at": _m5_recovery_timestamp(record.get("rollback_at"), field_name="proposal.rollback_at"),
        "rollback_reason": _m5_recovery_text(record.get("rollback_reason"), field_name="proposal.rollback_reason", maximum=500),
        "expires_at": _m5_recovery_timestamp(record.get("expires_at"), field_name="proposal.expires_at"),
        "revision": _m5_recovery_int(record.get("revision"), field_name="revision", minimum=1),
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _m5_normalize_receipt_record(
    record: Any,
    *,
    owner_principal_id: str,
    owner_session_id: str,
) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("memory restore archive contains an invalid M5 decision receipt")
    receipt_id = _m5_recovery_id(record.get("receipt_id"), field_name="receipt_id", required=True)
    if record.get("schema_version") != "work_board_decision_receipt.v1":
        raise ValueError(f"memory restore M5 receipt {receipt_id} has an invalid schema version")
    _m5_normalize_owner(record.get("owner_principal_id"), field_name="receipt owner principal", expected=owner_principal_id)
    _m5_normalize_owner(record.get("owner_session_id"), field_name="receipt owner session", expected=owner_session_id)
    receipt_binding_digest = _m5_recovery_digest(
        record.get("receipt_binding_digest"), field_name="receipt_binding_digest", required=True
    )
    accepted_memory_id = _m5_normalize_optional_id(record.get("accepted_memory_id"), field_name="receipt accepted_memory_id")
    accepted_memory_digest = _m5_normalize_optional_digest(
        record.get("accepted_memory_content_digest"), field_name="receipt accepted_memory_content_digest"
    )
    if bool(accepted_memory_id) != bool(accepted_memory_digest):
        raise ValueError(f"memory restore M5 receipt {receipt_id} has an incomplete accepted memory binding")
    created_at = _m5_recovery_timestamp(record.get("created_at"), field_name="receipt.created_at", required=True)
    updated_at = _m5_recovery_timestamp(record.get("updated_at"), field_name="receipt.updated_at", required=True)
    digest_fields = (
        "typed_input_digest",
        "task_intent_digest",
        "source_context_digest",
        "candidate_set_digest",
        "before_input_digest",
        "after_input_digest",
        "comparison_context_digest",
    )
    normalized_digests = {
        field: _m5_recovery_digest(record.get(field), field_name=f"receipt.{field}") or ""
        for field in digest_fields
    }
    confirmer_principal_id = _m5_normalize_optional_id(
        record.get("confirmer_principal_id"), field_name="confirmer_principal_id"
    )
    confirmer_session_id = _m5_normalize_optional_id(
        record.get("confirmer_session_id"), field_name="confirmer_session_id"
    )
    if confirmer_principal_id and confirmer_principal_id != owner_principal_id:
        raise PermissionError(f"memory restore M5 receipt {receipt_id} confirmer principal does not match the owner")
    if confirmer_session_id and confirmer_session_id != owner_session_id:
        raise PermissionError(f"memory restore M5 receipt {receipt_id} confirmer session does not match the owner")
    return {
        "receipt_id": receipt_id,
        "schema_version": "work_board_decision_receipt.v1",
        "receipt_stage": _m5_recovery_enum(record.get("receipt_stage"), WorkBoardDecisionReceiptStage, field_name="receipt stage"),
        "receipt_binding_digest": receipt_binding_digest,
        # This is optional only for legacy archives.  Restore never treats a
        # missing or invalid value as authenticated; the receipt/proposal is
        # quarantined below until the operator re-verifies and accepts it.
        "receipt_integrity_mac": _m5_normalize_optional_digest(
            record.get("receipt_integrity_mac"), field_name="receipt_integrity_mac"
        ),
        "owner_principal_id": owner_principal_id,
        "owner_session_id": owner_session_id,
        "source_proposal_id": _m5_normalize_optional_id(record.get("source_proposal_id"), field_name="source_proposal_id"),
        "source_proposal_revision": _m5_recovery_int(record.get("source_proposal_revision"), field_name="source_proposal_revision"),
        "source_baseline_receipt_id": _m5_normalize_optional_id(record.get("source_baseline_receipt_id"), field_name="source_baseline_receipt_id"),
        "source_task_id": _m5_normalize_optional_id(record.get("source_task_id"), field_name="source_task_id"),
        "source_task_revision": _m5_recovery_int(record.get("source_task_revision"), field_name="source_task_revision"),
        "source_attempt_id": _m5_normalize_optional_id(record.get("source_attempt_id"), field_name="source_attempt_id"),
        "source_attempt_fence": _m5_recovery_int(record.get("source_attempt_fence"), field_name="source_attempt_fence"),
        "source_workflow_run_id": _m5_normalize_optional_id(record.get("source_workflow_run_id"), field_name="source_workflow_run_id"),
        "source_workflow_run_revision": _m5_recovery_int(record.get("source_workflow_run_revision"), field_name="source_workflow_run_revision"),
        "later_task_id": _m5_recovery_id(record.get("later_task_id"), field_name="later_task_id", required=True),
        "later_task_revision": _m5_recovery_int(record.get("later_task_revision"), field_name="later_task_revision", minimum=1),
        "later_attempt_id": _m5_normalize_optional_id(record.get("later_attempt_id"), field_name="later_attempt_id"),
        "later_workflow_run_id": _m5_normalize_optional_id(record.get("later_workflow_run_id"), field_name="later_workflow_run_id"),
        "later_attempt_fence": _m5_recovery_int(record.get("later_attempt_fence"), field_name="later_attempt_fence"),
        "goal_id": _m5_recovery_id(record.get("goal_id"), field_name="receipt.goal_id", required=True),
        "goal_revision": _m5_recovery_int(record.get("goal_revision"), field_name="receipt.goal_revision", minimum=1),
        "capability_id": _m5_recovery_id(record.get("capability_id"), field_name="receipt.capability_id", required=True),
        "capability_version": _m5_recovery_text(record.get("capability_version"), field_name="receipt.capability_version", maximum=255),
        **normalized_digests,
        "accepted_memory_id": accepted_memory_id,
        "accepted_memory_content_digest": accepted_memory_digest,
        "before_action_id": _m5_recovery_text(record.get("before_action_id"), field_name="receipt.before_action_id", maximum=512),
        "after_action_id": _m5_recovery_text(record.get("after_action_id"), field_name="receipt.after_action_id", maximum=512),
        "before_selected_capability_id": _m5_normalize_optional_id(record.get("before_selected_capability_id"), field_name="before_selected_capability_id"),
        "after_selected_capability_id": _m5_normalize_optional_id(record.get("after_selected_capability_id"), field_name="after_selected_capability_id"),
        "confirmed_action_id": _m5_recovery_text(record.get("confirmed_action_id"), field_name="receipt.confirmed_action_id", maximum=512) or None,
        "retrieval_evidence_ids_json": _m5_recovery_evidence_ids(record.get("retrieval_evidence_ids", [])),
        "decision_status": _m5_recovery_enum(record.get("decision_status"), WorkBoardDecisionStatus, field_name="receipt decision status"),
        "admission_status": _m5_recovery_enum(record.get("admission_status"), WorkBoardDecisionAdmissionStatus, field_name="receipt admission status"),
        "reason": _m5_recovery_text(record.get("reason"), field_name="receipt.reason"),
        "confirmer_principal_id": confirmer_principal_id,
        "confirmer_session_id": confirmer_session_id,
        "confirmed_at": _m5_recovery_timestamp(record.get("confirmed_at"), field_name="receipt.confirmed_at"),
        "confirmation_binding_digest": _m5_normalize_optional_digest(record.get("confirmation_binding_digest"), field_name="confirmation_binding_digest"),
        "consumed_at": _m5_recovery_timestamp(record.get("consumed_at"), field_name="receipt.consumed_at"),
        "revision": _m5_recovery_int(record.get("revision"), field_name="receipt.revision", minimum=1),
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _m5_rollback_marker_from_memory(value: Any) -> dict[str, Any] | None:
    """Return a parsed durable M5 rollback marker from a memory payload."""

    metadata = value
    if isinstance(value, Memory):
        try:
            metadata = json.loads(value.metadata_json or "{}")
        except (TypeError, ValueError):
            return None
    elif isinstance(value, dict):
        metadata = value.get("metadata", value.get("metadata_json", value))
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata or "{}")
            except (TypeError, ValueError):
                return None
    if not isinstance(metadata, dict):
        return None
    marker = metadata.get("work_board_rollback")
    return marker if isinstance(marker, dict) else None


def _m5_rollback_proposal_id_from_memory(value: Any) -> str | None:
    """Return the proposal identifier from a durable rollback marker.

    Current database rows retain this identifier as a rollback barrier for
    compatibility with the canonical rollback audit.  Archive restore uses
    ``_m5_rollback_marker_state`` below before treating the marker as
    authoritative because public archive hashes are recomputable.
    """

    marker = _m5_rollback_marker_from_memory(value)
    if marker is None:
        return None
    proposal_id = marker.get("proposal_id")
    if not isinstance(proposal_id, str):
        return None
    proposal_id = proposal_id.strip()
    return proposal_id or None


def _m5_rollback_marker_state(
    value: Any,
    *,
    memory_id: str,
    proposal_id: str,
    accepted_content_digest: str,
    owner_principal_id: str,
    owner_session_id: str,
) -> str:
    """Classify an archive rollback marker without trusting public hashes.

    ``mismatch`` means a structurally complete marker carries the active key
    identifier but its signed identity does not match.  Such a marker is
    ignored so a rehashed archive cannot change an active memory's lifecycle.
    ``unverifiable`` means the marker is legacy, malformed, or cannot be
    checked with the active key.  Restore quarantines that memory/proposal and
    requires explicit re-verification instead of activating it.
    """

    marker = _m5_rollback_marker_from_memory(value)
    if marker is None:
        return "absent"
    if marker.get("version") != _M5_ROLLBACK_BINDING_SCHEMA_VERSION:
        return "unverifiable"
    required_fields = (
        "memory_id",
        "proposal_id",
        "accepted_content_digest",
        "owner_principal_id",
        "owner_session_id",
        "rollback_at",
        "key_id",
        "binding_mac",
    )
    if any(not isinstance(marker.get(field), str) or not marker[field].strip() for field in required_fields):
        return "unverifiable"
    marker_values = {
        field: marker[field].strip()
        for field in required_fields
        if field != "binding_mac"
    }
    rollback_reason = marker.get("rollback_reason")
    if not isinstance(rollback_reason, str) or len(rollback_reason) > 500:
        return "unverifiable"
    marker_values["rollback_reason"] = rollback_reason
    marker_values["accepted_content_digest"] = marker_values[
        "accepted_content_digest"
    ].lower()
    marker_values["binding_mac"] = marker["binding_mac"].strip().lower()
    if not _M5_RECOVERY_DIGEST.fullmatch(marker_values["accepted_content_digest"]):
        return "unverifiable"
    if not re.fullmatch(r"[0-9a-f]{24}", marker_values["key_id"]):
        return "unverifiable"
    if not _M5_RECOVERY_DIGEST.fullmatch(marker_values["binding_mac"]):
        return "unverifiable"
    try:
        parsed_rollback_at = _parse_recovery_timestamp(
            marker_values["rollback_at"],
            field_name="work_board_rollback.rollback_at",
        )
        active_key_id = _m5_rollback_binding_key_id()
    except (CapabilityJournalError, TypeError, ValueError):
        return "unverifiable"
    normalized_rollback_at = _recovery_timestamp(parsed_rollback_at)
    if normalized_rollback_at is None:
        return "unverifiable"
    legacy_at = marker.get("at")
    if legacy_at is not None:
        try:
            normalized_legacy_at = _recovery_timestamp(
                _parse_recovery_timestamp(
                    legacy_at,
                    field_name="work_board_rollback.at",
                )
            )
        except (TypeError, ValueError):
            return "unverifiable"
        if normalized_legacy_at != normalized_rollback_at:
            return "mismatch"
    if marker_values["key_id"] != active_key_id:
        return "unverifiable"
    expected_identity = {
        "memory_id": str(memory_id or "").strip(),
        "proposal_id": str(proposal_id or "").strip(),
        "accepted_content_digest": str(accepted_content_digest or "").strip().lower(),
        "owner_principal_id": str(owner_principal_id or "").strip(),
        "owner_session_id": str(owner_session_id or "").strip(),
    }
    for field, expected in expected_identity.items():
        if marker_values[field] != expected:
            return "mismatch"
    try:
        expected_mac = _m5_rollback_binding_mac(
            memory_id=marker_values["memory_id"],
            proposal_id=marker_values["proposal_id"],
            accepted_content_digest=marker_values["accepted_content_digest"],
            owner_principal_id=marker_values["owner_principal_id"],
            owner_session_id=marker_values["owner_session_id"],
            rollback_at=normalized_rollback_at,
            rollback_reason=marker_values["rollback_reason"],
        )
    except (CapabilityJournalError, TypeError, ValueError):
        return "unverifiable"
    return (
        "valid"
        if hmac.compare_digest(marker_values["binding_mac"], expected_mac)
        else "mismatch"
    )



class MemoryRepositoryM5Mixin(_MemoryRepositoryBase):
    """M5 accepted-memory creation, rollback, and verified candidate listing."""

    async def create_m5_memory_in_session(
        self,
        db,
        *,
        content: str,
        kind: MemoryKind,
        source_session_id: str,
        scope_key: str,
        metadata_json: str,
        confidence: float,
        corrects_memory_id: str | None = None,
        proposal_id: str = "",
        _memory_id: str | None = None,
    ) -> Memory:
        """Write one M5 memory through the canonical repository transaction.

        The caller owns ``BEGIN IMMEDIATE``.  This is the transaction-aware
        counterpart to the public correction writer; it preserves the same
        Memory/MemorySource/edge/tombstone authority without opening a second
        session or creating another memory store.
        """

        normalized_content = content.strip()
        if _memory_id is not None:
            from uuid import UUID
            from src.memory.task_methods import TaskMethodScope, CANDIDATE, digest as method_digest
            scope = TaskMethodScope.model_validate(json.loads(metadata_json)["work_board_provenance"]["memory_scope"])
            candidate = CANDIDATE.validate_json(normalized_content).model_dump(mode="json")
            if (str(UUID(_memory_id)) != _memory_id or scope.candidate_version != _memory_id
                or scope.proposal_id != proposal_id or str(getattr(kind, "value", kind)) != "pattern"
                or scope.candidate_schema != candidate["schema_version"]
                or scope.candidate_digest != method_digest(candidate)):
                raise ValueError("canonical_method_version_conflict")
        if not normalized_content:
            raise ValueError("content must be non-empty")
        normalized_kind = _coerce_enum(kind, MemoryKind)
        if normalized_kind not in {MemoryKind.fact, MemoryKind.pattern}:
            raise ValueError("M5 memories must be fact or pattern")
        existing = (
            await db.execute(
                select(Memory).where(
                    Memory.kind == normalized_kind,
                    Memory.scope_key == scope_key,
                )
            )
        ).scalars().first()
        if existing is not None:
            existing_provenance = {}
            try:
                existing_provenance = json.loads(existing.metadata_json or "{}").get(
                    "work_board_provenance", {}
                )
            except (TypeError, ValueError, AttributeError):
                existing_provenance = {}
            if _memory_id is not None and TaskMethodScope.model_validate(
                existing_provenance.get("memory_scope")) != scope:
                raise ValueError("canonical_method_version_conflict")
            if (
                existing.source_session_id != source_session_id
                or (_memory_id is not None and existing.id != _memory_id)
                or existing_provenance.get("proposal_id") != proposal_id
                or existing.content != normalized_content
                or _resolve_canonical_memory_deletion_marker(existing) is not None
            ):
                raise ValueError("canonical_write_conflict")
            return existing

        memory = Memory(
            **({"id": _memory_id} if _memory_id is not None else {}),
            content=normalized_content,
            category=MemoryCategory.fact if normalized_kind is MemoryKind.fact else MemoryCategory.pattern,
            kind=normalized_kind,
            summary=None,
            confidence=max(0.0, min(1.0, float(confidence))),
            importance=0.5,
            reinforcement=1.0,
            status=MemoryStatus.active,
            source_session_id=source_session_id,
            scope_key=scope_key,
            metadata_json=metadata_json,
            last_confirmed_at=_now(),
        )
        db.add(memory)
        await db.flush()
        db.add(
            MemorySource(
                memory_id=memory.id,
                source_type="work_board_m5",
                source_session_id=source_session_id,
                source_message_id=None,
                snippet=None,
            )
        )
        if corrects_memory_id:
            target = (
                await db.execute(select(Memory).where(Memory.id == corrects_memory_id))
            ).scalars().first()
            if target is None or target.source_session_id != source_session_id:
                raise PermissionError("correction_target_owner_mismatch")
            target_tombstone = (
                await db.execute(
                    select(MemoryTombstone).where(MemoryTombstone.memory_id == corrects_memory_id)
                )
            ).scalars().first()
            if target_tombstone is not None or _resolve_canonical_memory_deletion_marker(target) is not None:
                raise ValueError("correction_target_deleted")
            target.status = MemoryStatus.superseded
            target.updated_at = _now()
            db.add(target)
            edge_metadata = json.dumps({"proposal_id": proposal_id}, sort_keys=True)
            db.add(
                MemoryEdge(
                    from_memory_id=memory.id,
                    to_memory_id=target.id,
                    edge_type=MemoryEdgeType.supersedes,
                    metadata_json=edge_metadata,
                )
            )
            db.add(
                MemoryEdge(
                    from_memory_id=memory.id,
                    to_memory_id=target.id,
                    edge_type=MemoryEdgeType.contradicts,
                    metadata_json=edge_metadata,
                )
            )
        await db.flush()
        return memory

    async def rollback_m5_memory_in_session(
        self,
        db,
        *,
        memory_id: str,
        expected_content_digest: str,
        expected_proposal_id: str,
        rollback_reason: str,
        _signing_key: bytes | None = None,
    ) -> Memory:
        """Conditionally suppress an M5 memory inside its caller transaction."""

        memory = (
            await db.execute(select(Memory).where(Memory.id == memory_id))
        ).scalars().first()
        if memory is None:
            raise ValueError("accepted_memory_not_found")
        if memory.source_session_id is None or _resolve_canonical_memory_deletion_marker(memory) is not None:
            raise ValueError("memory_deleted_or_export_redacted")
        try:
            metadata = json.loads(memory.metadata_json or "{}")
        except (TypeError, ValueError):
            metadata = {}
        provenance = metadata.get("work_board_provenance") if isinstance(metadata, dict) else {}
        if not isinstance(provenance, dict) or provenance.get("proposal_id") != expected_proposal_id:
            raise ValueError("memory_provenance_mismatch")
        actual_digest = hashlib.sha256(memory.content.encode("utf-8")).hexdigest()
        if actual_digest != expected_content_digest or memory.status is not MemoryStatus.active:
            raise ValueError("memory_changed_before_rollback")
        correction_binding = _m5_correction_binding(provenance)
        if correction_binding is None:
            raise ValueError("correction_target_binding_invalid")
        try:
            _m5_selection_binding_key_id(_signing_key=_signing_key)
        except CapabilityJournalError:
            # A rollback of a memory without a correction target is still a
            # canonical operator action when the selection-MAC key is down.
            # A correction target has a second state transition to protect;
            # without the binding key it must remain fail-closed.
            if correction_binding["corrects_memory_id"] is not None:
                raise ValueError("correction_target_binding_mismatch")
        else:
            if not _m5_selection_binding_matches(
                provenance,
                proposal_id=expected_proposal_id,
                accepted_content_digest=actual_digest,
                decision_effect=provenance.get("decision_effect"),
                memory_scope=provenance.get("memory_scope"),
                source_binding=provenance.get("verified_source_binding"),
                corrects_memory_id=correction_binding["corrects_memory_id"],
                recovered_from_proposal_id=provenance.get("recovered_from_proposal_id"),
                _signing_key=_signing_key,
            ):
                raise ValueError("correction_target_binding_mismatch")
        normalized_rollback_reason = str(rollback_reason or "").strip()
        if not normalized_rollback_reason or len(normalized_rollback_reason) > 500:
            raise ValueError("rollback_reason_invalid")
        corrected_memory_id = str(provenance.get("corrects_memory_id") or "").strip()
        if corrected_memory_id:
            target = (
                await db.execute(select(Memory).where(Memory.id == corrected_memory_id))
            ).scalars().first()
            if target is None or target.source_session_id != memory.source_session_id:
                raise ValueError("correction_target_unavailable")
            target_tombstone = (
                await db.execute(
                    select(MemoryTombstone).where(MemoryTombstone.memory_id == corrected_memory_id)
                )
            ).scalars().first()
            if target_tombstone is not None or _resolve_canonical_memory_deletion_marker(target) is not None:
                raise ValueError("correction_target_deleted")
            try:
                previous_status = MemoryStatus(
                    str(provenance.get("corrected_memory_previous_status") or "")
                )
            except ValueError as exc:
                raise ValueError("correction_target_rollback_binding_invalid") from exc
            if previous_status is not MemoryStatus.active or target.status is not MemoryStatus.superseded:
                raise ValueError("correction_target_changed_before_rollback")
            from src.memory.m5 import m5_text_digest

            try:
                target_digest = m5_text_digest(target.content)
            except (TypeError, ValueError) as exc:
                raise ValueError("correction_target_changed_before_rollback") from exc
            if target_digest != correction_binding["corrected_memory_content_digest"]:
                raise ValueError("correction_target_changed_before_rollback")
            later_supersession = (
                await db.execute(
                    select(MemoryEdge).where(
                        MemoryEdge.to_memory_id == corrected_memory_id,
                        MemoryEdge.edge_type == MemoryEdgeType.supersedes,
                        MemoryEdge.from_memory_id != memory_id,
                    ).limit(1)
                )
            ).scalars().first()
            if later_supersession is not None:
                raise ValueError("correction_target_has_later_supersession")
            target.status = previous_status
            target.updated_at = _now()
            db.add(target)
        owner_principal_id = str(provenance.get("owner_principal_id") or "").strip()
        owner_session_id = str(
            provenance.get("owner_session_id") or memory.source_session_id or ""
        ).strip()
        if (
            not owner_principal_id
            or not owner_session_id
            or owner_session_id != str(memory.source_session_id or "").strip()
        ):
            raise ValueError("memory_provenance_mismatch")
        rollback_at = _now()
        rollback_at_value = _recovery_timestamp(rollback_at)
        if rollback_at_value is None:  # pragma: no cover - _now() is always aware.
            raise ValueError("rollback_timestamp_unavailable")
        provenance["lifecycle_state"] = "rolled_back"
        provenance["lifecycle_at"] = rollback_at_value
        provenance["lifecycle_reason"] = normalized_rollback_reason
        try:
            provenance["selection_binding_key_id"] = _m5_selection_binding_key_id(_signing_key=_signing_key)
            provenance["selection_binding_mac"] = _m5_selection_binding_mac(
                proposal_id=str(provenance.get("proposal_id") or ""),
                accepted_content_digest=actual_digest,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                source_context_digest=str(provenance.get("source_context_digest") or ""),
                source_binding=provenance.get("verified_source_binding"),
                decision_effect=provenance.get("decision_effect"),
                memory_scope=provenance.get("memory_scope"),
                corrects_memory_id=correction_binding["corrects_memory_id"],
                corrected_memory_previous_status=correction_binding[
                    "corrected_memory_previous_status"
                ],
                corrected_memory_content_digest=correction_binding[
                    "corrected_memory_content_digest"
                ],
                recovered_from_proposal_id=provenance.get("recovered_from_proposal_id"),
                _signing_key=_signing_key,
                lifecycle_state="rolled_back",
                lifecycle_at=rollback_at_value,
                lifecycle_reason=normalized_rollback_reason,
            )
        except (CapabilityJournalError, TypeError, ValueError):
            # A rolled-back memory must no longer carry an active acceptance
            # signature, even if signing is unavailable at rollback time.
            provenance["selection_binding_key_id"] = ""
            provenance["selection_binding_mac"] = ""
        metadata["work_board_provenance"] = provenance
        # Rollback itself remains canonical when the existing execution MAC
        # key is unavailable.  In that case keep only the historical marker;
        # archive restore treats it as unverifiable and quarantines the
        # memory/proposal rather than treating it as an activation authority.
        rollback_marker = {
            "proposal_id": expected_proposal_id,
            "at": rollback_at_value,
            "rollback_reason": normalized_rollback_reason,
        }
        try:
            signed_rollback_marker = {
                "version": _M5_ROLLBACK_BINDING_SCHEMA_VERSION,
                "memory_id": memory.id,
                "proposal_id": expected_proposal_id,
                "accepted_content_digest": actual_digest,
                "owner_principal_id": owner_principal_id,
                "owner_session_id": owner_session_id,
                "rollback_at": rollback_at_value,
                "rollback_reason": normalized_rollback_reason,
                # Keep the historical alias for content-free archive readers;
                # the canonical timestamp above is the field covered by the
                # MAC.
                "at": rollback_at_value,
                "key_id": _m5_rollback_binding_key_id(_signing_key=_signing_key),
            }
            signed_rollback_marker["binding_mac"] = _m5_rollback_binding_mac(
                memory_id=memory.id,
                proposal_id=expected_proposal_id,
                accepted_content_digest=actual_digest,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                rollback_at=rollback_at_value,
                rollback_reason=normalized_rollback_reason,
                _signing_key=_signing_key,
            )
        except (CapabilityJournalError, TypeError, ValueError):
            signed_rollback_marker = None
        if signed_rollback_marker is not None:
            rollback_marker = signed_rollback_marker
        metadata["work_board_rollback"] = rollback_marker
        memory.status = MemoryStatus.archived
        memory.metadata_json = json.dumps(metadata, sort_keys=True, ensure_ascii=False)
        memory.updated_at = rollback_at
        db.add(memory)
        await db.flush()
        return memory

    async def list_m5_accepted_memory_candidates(
        self,
        db,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        goal_id: str,
        goal_revision: int,
        source_context_digest: str,
        limit: int = 3,
    ) -> list[tuple[MemoryProposal, Memory]]:
        """Resolve active M5 memory only through canonical repository rules.

        Goal and board selectors share this bounded owner/session/provenance
        lookup.  Callers never search raw ``Memory`` rows or content; a
        proposal is eligible only when its accepted memory, digest, source
        session, tombstone state, and reserved provenance all agree.
        """

        rows = list(
            (
                await db.execute(
                    select(MemoryProposal)
                    .where(
                        MemoryProposal.owner_principal_id == owner_principal_id,
                        MemoryProposal.owner_session_id == owner_session_id,
                        MemoryProposal.goal_id == goal_id,
                        MemoryProposal.goal_revision == int(goal_revision),
                        MemoryProposal.source_context_digest == source_context_digest,
                        MemoryProposal.status == MemoryProposalStatus.accepted,
                        MemoryProposal.schema_version != "procedure_recommendation.v1",
                        MemoryProposal.schema_version != "opportunity_recommendation.v1",
                        MemoryProposal.schema_version != "task_method_proposal.v1",
                        or_(case((func.json_valid(MemoryProposal.memory_scope_json) == 1,
                                func.json_extract(MemoryProposal.memory_scope_json, "$.schema_version")), else_=None).is_(None),
                            case((func.json_valid(MemoryProposal.memory_scope_json) == 1,
                                func.json_extract(MemoryProposal.memory_scope_json, "$.schema_version")), else_=None) != "guardian_opportunity_preference.v1"),
                    )
                    .order_by(col(MemoryProposal.proposal_id).asc())
                    .limit(max(1, min(int(limit), 3)))
                )
            ).scalars().all()
        )
        eligible: list[tuple[MemoryProposal, Memory]] = []
        for proposal in rows:
            if proposal.privacy_state is MemoryProposalPrivacyState.redacted:
                continue

            def block_proposal(reason_code: str) -> None:
                proposal.status = MemoryProposalStatus.blocked
                proposal.reason_code = reason_code
                proposal.recovery_action = (
                    "verify_source_and_reaccept"
                    if reason_code == "accepted_memory_binding_unverifiable"
                    else "request_verified_proposal_again"
                )
                proposal.revision = int(proposal.revision or 0) + 1
                proposal.updated_at = _now()
                db.add(proposal)

            def quarantine_memory(memory_row: Memory) -> None:
                # Keep an unexpected active M5 record out of ordinary
                # canonical-memory retrieval while the operator reviews a
                # fresh source-bound proposal. Never change another session's
                # memory or override an existing deletion marker.
                if (
                    memory_row.source_session_id == owner_session_id
                    and memory_row.status is MemoryStatus.active
                    and _resolve_canonical_memory_deletion_marker(memory_row) is None
                ):
                    memory_row.status = MemoryStatus.archived
                    memory_row.updated_at = _now()
                    db.add(memory_row)

            memory_id = str(proposal.accepted_memory_id or "").strip()
            expected_digest = str(proposal.accepted_memory_content_digest or "").strip().lower()
            if not memory_id or not _M5_RECOVERY_DIGEST.fullmatch(expected_digest):
                block_proposal("accepted_memory_binding_unverifiable")
                continue
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().first()
            if memory is None:
                tombstone = (
                    await db.execute(
                        select(MemoryTombstone).where(MemoryTombstone.memory_id == memory_id)
                    )
                ).scalars().first()
                if tombstone is not None:
                    continue
                block_proposal("accepted_memory_binding_unverifiable")
                continue
            if _resolve_canonical_memory_deletion_marker(memory) is not None:
                continue
            tombstone = (
                await db.execute(select(MemoryTombstone).where(MemoryTombstone.memory_id == memory.id))
            ).scalars().first()
            if tombstone is not None:
                continue
            if memory.status is MemoryStatus.superseded:
                # A reviewed correction has replaced this accepted version.
                continue
            metadata: dict[str, Any] = {}
            provenance: Any = {}
            try:
                parsed_metadata = json.loads(memory.metadata_json or "{}")
                if isinstance(parsed_metadata, dict):
                    metadata = parsed_metadata
                    provenance = parsed_metadata.get("work_board_provenance", {})
            except (TypeError, ValueError, AttributeError):
                pass
            if memory.status is MemoryStatus.archived:
                operator_control = metadata.get("operator_control")
                if not isinstance(operator_control, dict):
                    operator_control = {}
                # Respect explicit canonical controls; never turn an operator
                # forget, rejection, or rollback into a recovery proposal.
                if (
                    metadata.get("archived_reason") == "operator_forget"
                    or operator_control.get("review_outcome") == "rejected"
                    or (
                        isinstance(provenance, dict)
                        and provenance.get("lifecycle_state") == "rolled_back"
                    )
                ):
                    continue
                block_proposal("accepted_memory_binding_mismatch")
                continue
            if memory.status is not MemoryStatus.active:
                block_proposal("accepted_memory_binding_unverifiable")
                continue
            if memory.source_session_id != owner_session_id:
                block_proposal("accepted_memory_binding_mismatch")
                continue
            if hashlib.sha256(memory.content.encode("utf-8")).hexdigest() != expected_digest:
                block_proposal("accepted_memory_binding_mismatch")
                quarantine_memory(memory)
                continue
            if not isinstance(provenance, dict):
                block_proposal("accepted_memory_binding_mismatch")
                quarantine_memory(memory)
                continue
            if (
                provenance.get("proposal_id") != proposal.proposal_id
                or provenance.get("owner_principal_id") != owner_principal_id
                or provenance.get("owner_session_id") != owner_session_id
                or provenance.get("source_context_digest") != source_context_digest
            ):
                block_proposal("accepted_memory_binding_mismatch")
                quarantine_memory(memory)
                continue
            try:
                proposal_scope = json.loads(proposal.memory_scope_json or "{}")
            except (TypeError, ValueError):
                proposal_scope = None
            if not _m5_selection_binding_matches(
                provenance,
                proposal_id=proposal.proposal_id,
                accepted_content_digest=expected_digest,
                decision_effect=proposal.decision_effect,
                memory_scope=proposal_scope,
                source_binding=proposal,
                recovered_from_proposal_id=proposal.recovered_from_proposal_id,
            ):
                failure_reason = _m5_selection_binding_failure_reason(
                    provenance,
                    proposal_id=proposal.proposal_id,
                    accepted_content_digest=expected_digest,
                    decision_effect=proposal.decision_effect,
                    memory_scope=proposal_scope,
                    source_binding=proposal,
                    recovered_from_proposal_id=proposal.recovered_from_proposal_id,
                )
                proposal.status = MemoryProposalStatus.blocked
                proposal.reason_code = (
                    "accepted_memory_binding_unverifiable"
                    if failure_reason == "unverifiable"
                    else "accepted_memory_binding_mismatch"
                )
                proposal.recovery_action = (
                    "verify_source_and_reaccept"
                    if failure_reason == "unverifiable"
                    else "request_verified_proposal_again"
                )
                proposal.revision = int(proposal.revision or 0) + 1
                proposal.updated_at = _now()
                db.add(proposal)
                if failure_reason == "mismatch":
                    quarantine_memory(memory)
                continue
            has_source = (
                await db.execute(
                    select(MemorySource).where(
                        MemorySource.memory_id == memory.id,
                        MemorySource.source_type == "work_board_m5",
                        MemorySource.source_session_id == owner_session_id,
                        col(MemorySource.source_message_id).is_(None),
                    )
                )
            ).scalars().first()
            if has_source is None:
                block_proposal("accepted_memory_binding_mismatch")
                quarantine_memory(memory)
                continue
            if proposal.recovered_from_proposal_id:
                recovery_parent = (
                    await db.execute(
                        select(MemoryProposal).where(
                            MemoryProposal.proposal_id
                            == proposal.recovered_from_proposal_id,
                            MemoryProposal.owner_principal_id == owner_principal_id,
                            MemoryProposal.owner_session_id == owner_session_id,
                        )
                    )
                ).scalars().first()
                from src.memory.m5 import _m5_authenticated_recovery_link

                if recovery_parent is None or not _m5_authenticated_recovery_link(
                    recovery_parent,
                    proposal,
                    memory,
                ):
                    block_proposal("recovery_parent_binding_mismatch")
                    quarantine_memory(memory)
                    continue
            eligible.append((proposal, memory))
        return eligible


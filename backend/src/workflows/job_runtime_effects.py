"""External effects, readbacks, remote inference receipts, retry, reconciliation, stale recovery, and session helpers.

Extracted from ``src/workflows/job_runtime.py`` (#1520).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Iterable

from sqlalchemy import and_, false, func, or_, text, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased
from sqlmodel import col, select

from src.artifacts.registry import build_artifact_record
from src.db.models import ApprovalRequest, Goal, GuardianRoutine, GuardianRoutineVersion, WorkflowRunState
from src.db.session_refs import ensure_sessions_exist
from src.utils.canonical import as_utc, digest
from src.workflows.job_runtime_contracts import (
    BrowserPhysicalCleanupOwner,
    CONNECTOR_READ_JOB_KIND,
    CONNECTOR_SEND_JOB_KIND,
    ConnectedSourcePhysicalCleanupOwner,
    DEPENDENCY_FAILURE_STATUSES,
    DEPENDENCY_UNRESOLVED_STATUSES,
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
    FENCED_LEASE_JOB_KINDS,
    NativePhysicalCleanupBinding,
    NativePhysicalCleanupProof,
    NodeProcessCleanupSettlement,
    RECONCILIATION_RECEIPT_FIELDS,
    RECONCILIATION_RECEIPT_STATUSES,
    REMOTE_INFERENCE_EFFECT_STATUSES,
    REMOTE_INFERENCE_RECEIPT_FIELDS,
    REMOTE_INFERENCE_RECEIPT_STATUSES,
    SEAM_ADMITTED_SEND_KINDS,
    SINGLE_REMOTE_CALL_JOB_KINDS,
    UNCERTAIN_EXTERNAL_EFFECT_STATUSES,
    UNRESOLVED_EFFECT_STATUSES,
    UNSAFE_RETRY_REASONS,
    _REPO_REPAIR_RESERVATION_CHECKPOINT_IDS,
    _jr_canonical,
    _jr_get_session,
    _jr_serialize,
    _jr_utc_now,
    _DurableJobHost,
    _jr_verify_native_child_sql_scope,
    native_physical_cleanup_binding_payload,
)
from src.workflows.job_runtime_helpers import (
    _admission_conflicts,
    _append_goal_fence_condition,
    _append_parent_fence_condition,
    _append_stale_goal_revision_condition,
    _assert_canonical_goal_fence,
    _authority_approval_id,
    _authority_budget_microusd,
    _binding,
    _bounded_checkpoint_receipts,
    _bounded_effect_ledger,
    _bounded_identifier,
    _canonical_goal_max_outstanding,
    _canonical_reconciliation_receipt,
    _canonical_remote_inference_receipt,
    _cleanup_reservation_pending,
    _deadline_expired,
    _deadline_identity,
    _deduped_admission,
    _dependency_ids,
    _effect_is_unresolved,
    _effect_ledger_or_raise,
    _effect_recovery_state,
    _general_task_approval_wait,
    _github_recovery_history,
    _goal_authority_binding,
    _goal_owner_binding,
    _goal_revision,
    _is_typed_admission_receipt,
    _job_effect_ledger,
    _job_has_unsafe_effects,
    _json_load,
    _native_physical_witness,
    _normalized_json_list,
    _positive_revision,
    _reconciliation_matches_effect,
    _resolve_readback_observations,
    _remote_terminal_recovery_readback,
    _restart_recovery_plan,
    _restart_recovery_state,
    _retry_reconciliation_marker_matches,
    _revision,
    _rowcount_is_one,
    _safe_durable_authority,
    _safe_durable_inputs,
    _safe_inputs_digest,
    _safe_routine_publication_binding,
    _safe_structure,
    _single_call_terminal_settlement,
    _string_list,
    _terminal_remote_settlement_effect,
    _text,
    _validate_admission_authority,
    _validate_approval_resume_receipt,
    _validate_no_effect_retry_receipt,
    _validate_owner_fields,
    _validate_retry_actor,
    _verified_readback_exists,
    durable_lease_id,
    native_external_effect_state,
)

# Route patchable hooks through src.workflows.job_runtime so existing
# monkeypatches on the facade module remain effective.
_utc_now = _jr_utc_now
_as_utc = as_utc
_canonical = _jr_canonical
_digest = digest
_serialize = _jr_serialize
_verify_native_child_sql_scope = _jr_verify_native_child_sql_scope
get_session = _jr_get_session


class _DurableJobEffectsMixin(_DurableJobHost):
    async def record_effect(
        self,
        job_id: str,
        *,
        effect_type: str,
        effect_id: str | None = None,
        target_path: str | None = None,
        target_digest: str | None = None,
        approval_id: str | None = None,
        adapter_idempotency_key: str | None = None,
        status: str = "succeeded",
        content_sha256: str | None = None,
        readback_id: str | None = None,
        verified_at: str | None = None,
        details: dict[str, Any] | None = None,
        receipt_kind: str = "effect",
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_revision: int | None = None,
        readback_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
        _repository_completion_witness=None,
    ) -> dict[str, Any]:
        """Persist a bounded effect or readback receipt on the job record.

        The effect ledger is intentionally part of the canonical durable job
        row.  A running job must use its current lease and fencing token, so a
        stale runner cannot report an external write or verification after
        restart recovery.  ``details`` is structural and redacted before it
        is persisted; callers should pass digests rather than content.
        """
        effect_type = _text(effect_type)
        receipt_kind = _text(receipt_kind, "effect")
        status = _text(status, "unknown")
        if not effect_type:
            raise ValueError("effect_type is required")
        if receipt_kind not in {"effect", "readback"}:
            raise ValueError("receipt_kind must be effect or readback")
        if status not in {"succeeded", "failed", "unknown", "blocked", "intent", "dispatched"}:
            raise ValueError("effect status is not supported")
        effect_id = _text(effect_id) or None
        target_path = _text(target_path) or None
        target_digest = _text(target_digest) or None
        approval_id = _text(approval_id) or None
        adapter_idempotency_key = _text(adapter_idempotency_key) or None
        readback_id = _text(readback_id) or None
        verified_at = _text(verified_at) or None
        if content_sha256 is not None and not _text(content_sha256):
            content_sha256 = None
        safe_details = _safe_structure(details or {})
        if effect_id is None:
            # The lifecycle status and receipt payload are observations of one
            # effect.  They must not create a new identity on every update or
            # an old ``intent`` would remain unresolved after ``succeeded``.
            effect_id = "eff_" + _digest({
                "job_id": job_id,
                "receipt_kind": receipt_kind,
                "effect_type": effect_type,
                "target_path": target_path or "",
                "target_digest": target_digest or "",
                "adapter_idempotency_key": adapter_idempotency_key or "",
            })[:24]
        if _repository_completion_witness is not None:
            from src.workflows.repo_repair_source import (
                verify_recovered_repository_final_writer, capture_recovered_repository_final_writer)
            if receipt_kind != "readback":
                raise ValueError("repository completion requires its original readback writer")
        async with self._session() as db:
            if readback_authority_check is not None or _repository_completion_witness is not None:
                if receipt_kind != "readback":
                    raise ValueError("authority callback requires a readback receipt")
            run = await self._fetch(db, job_id)
            recovery_readback = (
                receipt_kind == "readback"
                and owner is None
                and fencing_token is None
                and isinstance(safe_details, Mapping)
                and _text(safe_details.get("reconciliation_owner_id"))
                == _text(getattr(run, "owner_principal_id", None))
                and run.status in {"unknown_external_effect", "cost_liability", "blocked", "failed"}
                and not run.lease_owner
                and not run.lease_expires_at
            )
            remote_terminal_settlement = (
                effect_type == "remote_inference_admission"
                and status in {"succeeded", "failed"}
                and isinstance(safe_details, dict)
                and isinstance(safe_details.get("receipt"), dict)
                and _text(safe_details["receipt"].get("status"))
                in {"succeeded", "settled", "failed", "cancelled", "expired", "rejected"}
            )
            from src.workflows.general_task_guard import requires_native_writer, verify_native_writer
            if requires_native_writer(run):
                from src.workflows.general_task_guard import stage_native_journal
                await stage_native_journal(db, run)
                await db.rollback()
                from src.work_board.repository import _begin_sqlite_immediate
                await _begin_sqlite_immediate(db)
                run = await self._fetch(db, job_id)
                recovery_readback = (
                    receipt_kind == "readback"
                    and owner is None
                    and fencing_token is None
                    and isinstance(safe_details, Mapping)
                    and _text(safe_details.get("reconciliation_owner_id"))
                    == _text(getattr(run, "owner_principal_id", None))
                    and run.status in {"unknown_external_effect", "cost_liability", "blocked", "failed"}
                    and not run.lease_owner
                    and not run.lease_expires_at
                )
                remote_terminal_settlement = (
                    effect_type == "remote_inference_admission"
                    and status in {"succeeded", "failed"}
                    and isinstance(safe_details, dict)
                    and isinstance(safe_details.get("receipt"), dict)
                    and _text(safe_details["receipt"].get("status"))
                    in {"succeeded", "settled", "failed", "cancelled", "expired", "rejected"}
                )
                if _repository_completion_witness is not None:
                    await verify_recovered_repository_final_writer(self, db, run,
                        completion_witness=_repository_completion_witness, kind="readback",
                        descriptor={"effect_type": effect_type, "status": status,
                            "target_path": target_path, "target_digest": target_digest,
                            "content_sha256": content_sha256, "readback_id": readback_id,
                            "verified_at": verified_at, "details": details})
                await verify_native_writer(self, db, run,
                    _repository_completion_witness=_repository_completion_witness)
                if (not recovery_readback and not remote_terminal_settlement
                    and status not in {'unknown', 'failed', 'blocked', 'cancelled'}
                    and not (receipt_kind == 'readback' and status == 'succeeded'
                        and run.job_kind == 'agent.task.v1' and effect_type == 'general_tool_call'
                        and isinstance(safe_details, dict) and safe_details.get('verified') is True
                        and safe_details.get('never_contacted') is True and safe_details.get('approval_precontact') is True
                        and any(isinstance(item.get('payload'), dict)
                            and item['payload'].get('phase') == 'approval_precontact'
                            and item['payload'].get('effect_id') == effect_id
                            and item['payload'].get('fence') == fencing_token
                            and _digest(item['payload']) == content_sha256
                            for item in _json_load(run.checkpoint_receipts_json, [])))):
                    from src.workflows.general_task_guard import check_native_writer_source
                    await check_native_writer_source(db, run)
            elif readback_authority_check is not None or _repository_completion_witness is not None:
                await db.rollback()
                from src.work_board.repository import _begin_sqlite_immediate
                await _begin_sqlite_immediate(db)
                run = await self._fetch(db, job_id)
                if _repository_completion_witness is not None:
                    await verify_recovered_repository_final_writer(self, db, run,
                        completion_witness=_repository_completion_witness, kind="readback",
                        descriptor={"effect_type": effect_type, "status": status,
                            "target_path": target_path, "target_digest": target_digest,
                            "content_sha256": content_sha256, "readback_id": readback_id,
                            "verified_at": verified_at, "details": details})
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if run.job_kind in {"forgejo_issue_title_v1", "forgejo_form_transaction_v1"} and readback_authority_check is None:
                raise DurableJobTransitionError("Forgejo effects require its fixed native authority callback")
            if _deadline_expired(run) and not recovery_readback:
                raise DurableJobTransitionError("job deadline has expired")
            if run.status in DURABLE_JOB_TERMINAL_STATUSES or (
                run.status == "failed" and not recovery_readback
            ):
                raise DurableJobTransitionError(f"terminal job cannot record effects ({run.status})")
            lease_present = bool(run.lease_owner or run.lease_expires_at)
            if run.status == "running" and (owner is None or fencing_token is None):
                raise DurableJobLeaseError("active jobs require owner and fencing token for effect writes")
            if lease_present or run.status == "running":
                if owner is None or fencing_token is None:
                    raise DurableJobLeaseError("owner and fencing token are required for leased effect writes")
                self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            elif owner is None and fencing_token is None:
                if recovery_readback:
                    pass
                elif not _is_typed_admission_receipt(
                    run,
                    effect_type=effect_type,
                    receipt_kind=receipt_kind,
                    status=status,
                    details=safe_details,
                    owner=owner,
                    fencing_token=fencing_token,
                ):
                    raise DurableJobLeaseError(
                        "accepted jobs require an authenticated owner lease for effect writes"
                    )
            else:
                self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            if readback_authority_check is not None:
                await readback_authority_check(db, run)
            recorded_at = _utc_now().isoformat()
            receipt = {
                "effect_id": effect_id,
                "receipt_kind": receipt_kind,
                "effect_type": effect_type,
                "target_path": target_path,
                "target_digest": target_digest,
                "approval_id": approval_id,
                "adapter_idempotency_key": adapter_idempotency_key,
                "status": status,
                "content_sha256": content_sha256,
                "details": safe_details,
                "recorded_at": recorded_at,
                "fencing_token": fencing_token,
            }
            if receipt_kind == "readback":
                # Readback identity and verification time must come from the
                # capability's actual verifier.  The durable runtime stores
                # them when supplied; it never promotes an operation ID or its
                # insertion time into proof fields.
                if readback_id:
                    receipt["readback_id"] = readback_id
                if verified_at:
                    receipt["verified_at"] = verified_at
            existing = _effect_ledger_or_raise(run.effect_receipts_json)
            previous = next(
                (
                    item
                    for item in existing
                    if isinstance(item, dict) and item.get("effect_id") == effect_id
                ),
                None,
            )
            if previous is not None and (
                _text(previous.get("effect_type")) != effect_type
                or _text(previous.get("target_path")) != _text(target_path)
                or any(
                    _text(previous.get(field_name))
                    and _text(value)
                    and _text(previous.get(field_name)) != _text(value)
                    for field_name, value in (
                        ("target_digest", target_digest),
                        ("approval_id", approval_id),
                        ("adapter_idempotency_key", adapter_idempotency_key),
                    )
                )
            ):
                raise DurableJobIdempotencyConflict(
                    "effect_id already identifies a different effect target"
                )
            if previous is not None:
                # A readback is an observation of the original effect.  Keep
                # its stable authority and adapter identity when the caller
                # only supplies the target and verification fields.
                for field_name in ("approval_id", "adapter_idempotency_key"):
                    if not receipt.get(field_name):
                        receipt[field_name] = previous.get(field_name)
                if receipt_kind == "readback":
                    for field_name in ("readback_id", "verified_at"):
                        if not receipt.get(field_name):
                            receipt[field_name] = previous.get(field_name)
            previous_status = _text(previous.get("status")) if previous is not None else ""
            remote_uncertain_projection = (
                effect_type == "remote_inference_admission"
                and status == "blocked"
                and isinstance(safe_details, dict)
                and isinstance(safe_details.get("receipt"), dict)
                and _text(safe_details["receipt"].get("status")) == "blocked"
            )
            if remote_terminal_settlement:
                prior_details = previous.get("details") if previous is not None else {}
                prior_details = prior_details if isinstance(prior_details, Mapping) else {}
                nested_receipt = safe_details.get("receipt") if isinstance(safe_details, Mapping) else None
                nested_receipt = nested_receipt if isinstance(nested_receipt, Mapping) else {}
                expected_operation_id = _text(
                    prior_details.get("operation_id")
                ) or _text(previous.get("target_digest") if previous is not None else None) or _text(
                    target_digest
                )
                expected_job_id = _text(prior_details.get("job_id")) or job_id
                expected_owner_id = _text(prior_details.get("owner_id")) or _text(
                    getattr(run, "owner_principal_id", None)
                )
                if (
                    not expected_operation_id
                    or not expected_job_id
                    or not expected_owner_id
                    or _text(nested_receipt.get("operation_id")) != expected_operation_id
                    or _text(nested_receipt.get("job_id")) != expected_job_id
                    or _text(nested_receipt.get("owner_id")) != expected_owner_id
                ):
                    raise DurableJobIdempotencyConflict(
                        "remote terminal receipt does not match the immutable intent binding"
                    )
            if previous is not None and previous_status in UNRESOLVED_EFFECT_STATUSES:
                # A terminal broker receipt is the exact settlement of the
                # pre-dispatch remote intent.  Provider errors remain
                # ``blocked`` and therefore still require reconciliation;
                # only the broker's settled success/failure states may close
                # this one effect identity.
                if (
                    receipt_kind == "effect"
                    and status not in UNRESOLVED_EFFECT_STATUSES
                    and not remote_terminal_settlement
                    and not remote_uncertain_projection
                ):
                    raise DurableJobTransitionError(
                        "unresolved external effect requires exact readback or cost settlement"
                    )
                if (
                    receipt_kind == "effect"
                    and not remote_terminal_settlement
                    and not remote_uncertain_projection
                ):
                    lifecycle_order = {"unknown": 0, "intent": 1, "dispatched": 2}
                    # A post-dispatch transport observation may be reported as
                    # ``unknown`` after an intent was durably recorded.  It
                    # remains unresolved, but is not a lifecycle rollback.
                    intent_to_unknown = previous_status == "intent" and status == "unknown"
                    if (
                        not intent_to_unknown
                        and lifecycle_order.get(status, -1) < lifecycle_order.get(previous_status, 0)
                    ):
                        raise DurableJobTransitionError(
                            "unresolved external effect lifecycle cannot move backwards"
                        )
                elif not _text(target_path) or _text(target_path) != _text(previous.get("target_path")):
                    raise DurableJobTransitionError(
                        "readback must identify the exact unresolved effect target"
                    )
                elif (
                    _text(previous.get("target_digest"))
                    and _text(target_digest)
                    and _text(previous.get("target_digest")) != _text(target_digest)
                ):
                    raise DurableJobIdempotencyConflict(
                        "readback target digest does not match the intended effect"
                    )
                if remote_terminal_settlement:
                    prior_details = previous.get("details")
                    if isinstance(prior_details, Mapping) and isinstance(safe_details, dict):
                        # Keep the immutable route/profile selected at intent
                        # time attached to the terminal settlement. A restart
                        # must be able to audit the exact route that crossed
                        # the provider boundary.
                        safe_details = {**dict(prior_details), **safe_details}
                        receipt["details"] = safe_details
            if receipt_kind == "readback" and status == "succeeded":
                precontact_absence = (
                    run.job_kind == "agent.task.v1" and effect_type == "general_tool_call"
                    and isinstance(safe_details, dict)
                    and safe_details.get("verified") is True
                    and safe_details.get("never_contacted") is True
                    and safe_details.get("approval_precontact") is True
                    and any(isinstance(item.get("payload"), dict)
                        and item["payload"].get("phase") == "approval_precontact"
                        and item["payload"].get("effect_id") == effect_id
                        and item["payload"].get("fence") == fencing_token
                        and _digest(item["payload"]) == content_sha256
                        for item in _json_load(run.checkpoint_receipts_json, []))
                )
                if not _verified_readback_exists([receipt]) and not precontact_absence:
                    raise DurableJobTransitionError(
                        "successful readback requires verified capability evidence"
                    )
                receipt["reconciled"] = True
                receipt["reconciliation_status"] = "resolved"
                existing = _resolve_readback_observations(existing, receipt)
            preserve_unresolved = (
                receipt_kind == "readback"
                and previous_status in UNRESOLVED_EFFECT_STATUSES
                and status != "succeeded"
            )
            if preserve_unresolved:
                # A failed/blocked/unknown readback is an observation about
                # verification, not proof that the intended effect was absent.
                # Keep the original intent/dispatched liability addressable by
                # reconciliation and retain this bounded diagnostic separately.
                receipt["original_effect_id"] = effect_id
                receipt["effect_id"] = (
                    f"{effect_id}:readback:{_digest({'status': status, 'target_path': target_path})[:16]}"
                )
                receipt["details"] = {
                    **(safe_details if isinstance(safe_details, dict) else {}),
                    "readback_observation_only": True,
                    "verified": False,
                }
                existing = [item for item in existing if not (
                    isinstance(item, dict) and item.get("effect_id") == receipt["effect_id"]
                )]
            else:
                existing = [
                    item
                    for item in existing
                    if isinstance(item, dict) and item.get("effect_id") != effect_id
                ]
            existing.append(receipt)
            now = _utc_now()
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
            ]
            if owner is not None:
                conditions.extend(
                    (
                        col(WorkflowRunState.lease_owner) == owner,
                        col(WorkflowRunState.fencing_token) == fencing_token,
                        col(WorkflowRunState.lease_expires_at) > now,
                    )
                )
            else:
                conditions.extend((col(WorkflowRunState.lease_owner).is_(None), col(WorkflowRunState.lease_expires_at).is_(None)))
            await _verify_native_child_sql_scope(db, run,
                _repository_completion_witness=_repository_completion_witness)
            _append_parent_fence_condition(conditions, run, now=now,
                _repository_completion_witness=_repository_completion_witness)
            result_update = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(
                    effect_receipts_json=_canonical(_job_effect_ledger(run, existing)),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(result_update):
                raise DurableJobLeaseError("stale job fencing token")
            refreshed = await self._fetch(db, job_id)
            if _repository_completion_witness is not None:
                await capture_recovered_repository_final_writer(self, db, refreshed,
                    completion_witness=_repository_completion_witness, kind="readback")
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": receipt_kind, "status": "recorded", **receipt})

    async def record_readback(
        self,
        job_id: str,
        *,
        target_path: str,
        status: str,
        effect_id: str | None = None,
        effect_type: str | None = None,
        target_digest: str | None = None,
        content_sha256: str | None = None,
        readback_id: str | None = None,
        verified_at: str | None = None,
        details: dict[str, Any] | None = None,
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_revision: int | None = None,
        readback_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
        _repository_completion_witness=None,
    ) -> dict[str, Any]:
        """Record an explicit readback receipt in the canonical effect ledger."""
        if effect_id and effect_type is None:
            current = await self.get_job(job_id)
            if current is not None:
                prior = next(
                    (
                        item
                        for item in current.get("effects", [])
                        if isinstance(item, dict) and item.get("effect_id") == effect_id
                    ),
                    None,
                )
                if prior is not None:
                    effect_type = _text(prior.get("effect_type"), "readback")
        return await self.record_effect(
            job_id,
            effect_type=effect_type or "readback",
            effect_id=effect_id,
            receipt_kind="readback",
            target_path=target_path,
            target_digest=target_digest,
            status=status,
            content_sha256=content_sha256,
            readback_id=readback_id,
            verified_at=verified_at,
            details=details,
            owner=owner,
            fencing_token=fencing_token,
            expected_revision=expected_revision,
            readback_authority_check=readback_authority_check,
            _repository_completion_witness=_repository_completion_witness,
        )

    async def record_remote_inference_receipt(
        self,
        receipt: Mapping[str, Any],
        *,
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Persist one redacted remote admission receipt on an existing job.

        This is an explicit caller-adoption seam for the process-local remote
        broker.  It records the broker status as an effect receipt and leaves
        the canonical job lifecycle under the existing job methods.  In
        particular, an uncertain ``blocked`` receipt cannot release or retry
        the remote lease, and a queued/cancelled/expired receipt cannot invoke
        a provider callback through this method.

        A durable job row is required; this method never creates one. Every
        effect receipt must provide the existing owner/fencing pair. The only
        ownerless write permitted on an ``accepted`` row is the narrow typed
        authority-denial projection; a remote admission receipt must wait
        until its durable job has been claimed.
        """
        safe_receipt, receipt_digest = _canonical_remote_inference_receipt(receipt)
        job_id = str(safe_receipt["job_id"])
        current = await self.get_job(job_id)
        if current is None:
            raise DurableJobNotFound(job_id)
        persisted_owner = str(current["owner"].get("principal_id") or "")
        if persisted_owner != str(safe_receipt["owner_id"]):
            raise DurableJobLeaseError("remote inference receipt owner does not match the durable job owner")
        admission_status = str(safe_receipt["status"])
        from src.db.models import InferenceCostReservation
        async with self._session() as accounting_db:
            accounting_row = await accounting_db.get(InferenceCostReservation, str(safe_receipt["operation_id"]))
            # Only a call still in flight is an unresolved effect. A finished
            # call the provider has not priced yet ("unknown") never withholds the
            # result (ADR-037, #1284); an uncertain broker receipt still maps
            # to an unknown effect through its own status.
            unknown_cost = accounting_row is not None and accounting_row.state == "contact_started"
        return await self.record_effect(
            job_id,
            effect_type="remote_inference_admission",
            effect_id=f"remote_inference:{safe_receipt['operation_id']}",
            target_path=f"remote_inference:{safe_receipt['operation_id']}",
            target_digest=_text(safe_receipt.get("operation_id")) or None,
            adapter_idempotency_key=_text(safe_receipt.get("operation_id")) or None,
            status="unknown" if unknown_cost else REMOTE_INFERENCE_EFFECT_STATUSES[admission_status],
            details={
                "admission_status": admission_status,
                "receipt": safe_receipt,
                "receipt_digest": receipt_digest,
                "unknown_cost_outstanding": unknown_cost,
            },
            owner=owner,
            fencing_token=fencing_token,
            expected_revision=expected_revision,
        )

    async def record_remote_inference_intent(
        self,
        *,
        operation_id: str,
        job_id: str,
        owner_id: str,
        parent_job_id: str | None = None,
        runtime_path: str = "",
        profile_id: str = "",
        priority: str = "",
        deadline_at: float | None = None,
        capability_version: str = "",
        owner: str | None = None,
        fencing_token: int | None = None,
    ) -> dict[str, Any]:
        """Fence one remote operation before its provider callback starts.

        The process-local remote broker cannot survive a worker restart.  The
        intent effect therefore reserves the durable operation identity under
        the existing job lease before dispatch.  A repeated operation ID is a
        hard idempotency conflict, including after a process restart; callers
        must reconcile the prior effect instead of issuing another provider
        request.
        """
        operation_id = _bounded_identifier(operation_id, field_name="operation_id", limit=256)
        job_id = _bounded_identifier(job_id, field_name="job_id", limit=256)
        owner_id = _bounded_identifier(owner_id, field_name="owner_id", limit=256)
        if not operation_id or not job_id or not owner_id:
            raise DurableJobLeaseError("remote inference intent requires operation, job, and owner identities")
        parent_job_id = (
            _bounded_identifier(parent_job_id, field_name="parent_job_id", limit=256)
            if parent_job_id is not None
            else None
        )
        runtime_path = _bounded_identifier(runtime_path, field_name="runtime_path", limit=128)
        profile_id = _bounded_identifier(profile_id, field_name="profile_id", limit=256)
        priority = _bounded_identifier(priority, field_name="priority", limit=64)
        capability_version = _bounded_identifier(
            capability_version,
            field_name="capability_version",
            limit=256,
        )
        normalized_deadline = None if deadline_at is None else float(deadline_at)
        if normalized_deadline is not None and not math.isfinite(normalized_deadline):
            raise DurableJobTransitionError("remote inference deadline is malformed")
        effect_id = f"remote_inference:{operation_id}"
        target_path = f"remote_inference:{operation_id}"
        intent_details = {
            "admission_status": "intent",
            "operation_id": operation_id,
            "job_id": job_id,
            "owner_id": owner_id,
            "parent_job_id": parent_job_id,
            "runtime_path": runtime_path,
            "profile_id": profile_id,
            "priority": priority,
            "deadline_at": normalized_deadline,
            "capability_version": capability_version,
        }
        safe_details = _safe_structure(intent_details)
        async with self._session() as db:
            now = _utc_now()
            run = await self._fetch(db, job_id)
            if _deadline_expired(run, now=now):
                raise DurableJobTransitionError("job deadline has expired")
            if run.status in DURABLE_JOB_TERMINAL_STATUSES:
                raise DurableJobTransitionError("terminal durable job cannot dispatch remote inference")
            persisted_owner = _text(getattr(run, "owner_principal_id", None))
            if persisted_owner != owner_id:
                raise DurableJobLeaseError(
                    "remote inference intent owner does not match the durable job owner"
                )
            if owner is None or fencing_token is None:
                raise DurableJobLeaseError(
                    "remote inference intent requires the active durable job lease"
                )
            self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            effects = _effect_ledger_or_raise(run.effect_receipts_json)
            previous = next(
                (
                    item
                    for item in effects
                    if isinstance(item, dict) and _text(item.get("effect_id")) == effect_id
                ),
                None,
            )
            if previous is not None:
                previous_details = previous.get("details")
                previous_details = previous_details if isinstance(previous_details, Mapping) else {}
                from src.model_fabric.caller_context import stored_route_matches
                # #1111: an intent recorded before its caller moved off
                # strategist_agent still binds the same operation.
                if (not stored_route_matches(_text(previous_details.get("runtime_path")),
                        _text(intent_details["runtime_path"]))
                        or _text(previous_details.get("profile_id")) != _text(intent_details["profile_id"])):
                    raise DurableJobIdempotencyConflict(
                        "remote inference operation identity is bound to a different route/profile"
                    )
                if previous.get("status") == "blocked" and previous_details.get("never_contacted") is True and await self._accounting_resume_claim_allowed(db, run):
                    db.expunge(run)
                    return _serialize(run, receipt=previous)
                if run.job_kind == "readonly_research_child" and previous.get("status") == "intent":
                    from src.work_board.research_control import precontact_intent_reusable
                    if (all(previous_details.get(key) == value for key, value in safe_details.items())
                        and await precontact_intent_reusable(self, db, run, effects)):
                        db.expunge(run)
                        return _serialize(run, receipt=previous)
                raise DurableJobIdempotencyConflict(
                    "remote inference operation identity is already fenced"
                )
            receipt = {
                "effect_id": effect_id,
                "receipt_kind": "effect",
                "effect_type": "remote_inference_admission",
                "target_path": target_path,
                "target_digest": operation_id,
                "approval_id": None,
                "adapter_idempotency_key": operation_id,
                "status": "intent",
                "content_sha256": None,
                "details": safe_details,
                "recorded_at": now.isoformat(),
                "fencing_token": fencing_token,
            }
            current_revision = _revision(run)
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.lease_owner) == owner,
                col(WorkflowRunState.fencing_token) == fencing_token,
                col(WorkflowRunState.lease_expires_at) > now,
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(conditions, run, now=now)
            effects.append(receipt)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(
                    effect_receipts_json=_canonical(_job_effect_ledger(run, effects)),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                # The revision predicate is the durable unique-operation CAS.
                # A concurrent process that won the same identity cannot be
                # overwritten by this stale intent.
                raise DurableJobLeaseError(
                    "remote inference intent lost the concurrent durable fence"
                )
            refreshed = await self._fetch(db, job_id)
            db.expunge(refreshed)
            return _serialize(
                refreshed,
                receipt={"kind": "effect", "status": "recorded", **receipt},
            )

    async def retry_job(
        self,
        job_id: str,
        *,
        owner_kind: str,
        owner_principal_id: str,
        service_id: str | None = None,
        reconciliation_receipt: Any,
        reconciled: bool | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        if reconciled is False:
            raise DurableJobTransitionError("failed jobs require external-effect reconciliation before retry")
        canonical_receipt, receipt_digest = _canonical_reconciliation_receipt(reconciliation_receipt)
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if run.status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES:
                raise DurableJobTransitionError(
                    f"{run.status} requires explicit reconciliation before retry"
                )
            if run.status != "failed":
                raise DurableJobTransitionError(f"only failed jobs may be retried (current={run.status})")
            if run.job_kind == CONNECTOR_SEND_JOB_KIND:
                # #1309 slice 4: a failed send never queues again; a new send is a new draft and approval.
                raise DurableJobTransitionError("connector sends are never retried")
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            if _cleanup_reservation_pending(run):
                raise DurableJobTransitionError(
                    "private artifact cleanup is reserved; reconcile the exact cleanup receipt before retry"
                )
            _validate_retry_actor(
                run,
                owner_kind=owner_kind,
                owner_principal_id=owner_principal_id,
                service_id=service_id,
            )
            if int(run.attempt_count or 0) >= int(run.max_attempts or 1):
                raise DurableJobTransitionError("attempt budget exhausted")
            if _deadline_expired(run):
                raise DurableJobTransitionError("job deadline has expired")
            existing_effects = _effect_ledger_or_raise(run.effect_receipts_json)
            failure_reason = _text(run.failure_reason)
            if not existing_effects and failure_reason in EFFECT_RECONCILIATION_REQUIRED_REASONS:
                raise DurableJobTransitionError(
                    "durable effect history is missing for an effect-bound failure; reconciliation is required"
                )
            if _job_has_unsafe_effects(existing_effects) or _text(run.failure_reason) in UNSAFE_RETRY_REASONS:
                raise DurableJobTransitionError(
                    "failed job retains unknown external effect or cost liability; reconcile before retry"
                )
            receipt_payload = _json_load(canonical_receipt, {})
            matched_effect: Mapping[str, Any] | None = None
            if existing_effects:
                for item in existing_effects:
                    if (
                        isinstance(item, Mapping)
                        and _text(item.get("effect_id")) == _text(receipt_payload.get("effect_id"))
                        and _text(item.get("effect_type")) == _text(receipt_payload.get("effect_type"))
                    ):
                        matched_effect = item
                        break
                if matched_effect is None:
                    raise DurableJobTransitionError(
                        "retry reconciliation receipt does not match a durable effect"
                    )
                if not _effect_is_unresolved(matched_effect):
                    if _text(matched_effect.get("status")) == "succeeded":
                        raise DurableJobTransitionError(
                            "retry reconciliation cannot reuse an already-succeeded effect"
                        )
                    if not _retry_reconciliation_marker_matches(
                        existing_effects,
                        matched_effect,
                        receipt_payload,
                        receipt_digest,
                    ):
                        raise DurableJobTransitionError(
                            "retry reconciliation requires the exact receipt that resolved an unresolved effect"
                        )
                else:
                    _reconciliation_matches_effect(matched_effect, receipt_payload)
            else:
                _validate_no_effect_retry_receipt(job_id, receipt_payload)
            existing_effects.append(
                {
                    "kind": "reconciliation",
                    "status": "reconciled",
                    "receipt": _json_load(canonical_receipt, {}),
                    "receipt_digest": receipt_digest,
                    "owner_kind": owner_kind,
                    "owner_principal_id": owner_principal_id,
                    "service_id": service_id,
                    "recorded_at": _utc_now().isoformat(),
                }
            )
            now = _utc_now()
            retry_conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == "failed",
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.owner_kind) == owner_kind,
                col(WorkflowRunState.owner_principal_id) == owner_principal_id,
                col(WorkflowRunState.service_id) == service_id,
            ]
            _append_goal_fence_condition(retry_conditions, run)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*retry_conditions)
                .values(
                    status="queued",
                    failure_reason=None,
                    lease_owner=None,
                    lease_expires_at=None,
                    effect_receipts_json=_canonical(_job_effect_ledger(run, existing_effects)),
                    finished_at=None,
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("retry actor is unauthorized or job changed")
            refreshed = await self._fetch(db, job_id)
            receipt = {
                "kind": "retry",
                "status": "recorded",
                "owner_kind": owner_kind,
                "owner_principal_id": owner_principal_id,
                "service_id": service_id,
                "reconciliation_receipt_digest": receipt_digest,
                "revision": _revision(refreshed),
                "operator_visible": True,
            }
            db.expunge(refreshed)
            return _serialize(refreshed, receipt=receipt)

    async def finalize_reconciled_job(
        self,
        job_id: str,
        *,
        owner_kind: str,
        owner_principal_id: str,
        expected_revision: int | None = None,
        result: Any = None,
        result_summary: str | None = None,
    ) -> dict[str, Any]:
        """Close an uncertain job only after its exact effect was read back.

        This is intentionally separate from ``transition_job``: recovery has
        no worker lease and must never make an arbitrary blocked job
        successful.  The effect ledger must already contain a verified
        readback and no unresolved liability.
        """
        if not _text(owner_kind) or not _text(owner_principal_id):
            raise DurableJobLeaseError("recovery owner identity is required")
        from src.extensions.github_recovery import KINDS, check_persisted_readback
        preliminary = await self.get_job(job_id)
        github_recovery = preliminary is not None and preliminary.get("job_kind") in KINDS
        if github_recovery and preliminary is not None:
            from src.extensions.github_consent import live_operator
            await live_operator(owner_principal_id, preliminary["operator_session_id"])
        async with self._session() as db:
            if github_recovery and getattr(getattr(db.get_bind(), "dialect", None), "name", "") == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id)
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if (
                _text(getattr(run, "owner_kind", None)) != _text(owner_kind)
                or _text(getattr(run, "owner_principal_id", None)) != _text(owner_principal_id)
            ):
                raise DurableJobLeaseError("recovery owner does not match durable job owner")
            if run.status not in {"unknown_external_effect", "cost_liability", "blocked", "failed"}:
                raise DurableJobTransitionError(
                    f"only an uncertain job may be finalized by reconciliation (current={run.status})"
                )
            if run.lease_owner or run.lease_expires_at:
                raise DurableJobLeaseError("reconciled finalization requires an unleased job")
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            effects = _effect_ledger_or_raise(run.effect_receipts_json)
            if _job_has_unsafe_effects(effects):
                raise DurableJobTransitionError(
                    "cannot finalize reconciliation while an external effect remains unresolved"
                )
            if not _verified_readback_exists(effects):
                raise DurableJobTransitionError(
                    "reconciled finalization requires a verified capability readback"
                )
            try:
                protected = await check_persisted_readback(db, run) if github_recovery else None
            except (ValueError, KeyError, TypeError) as exc:
                raise DurableJobLeaseError(str(exc)) from exc
            now = _utc_now()
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.owner_kind) == owner_kind,
                col(WorkflowRunState.owner_principal_id) == owner_principal_id,
                col(WorkflowRunState.lease_owner).is_(None),
                col(WorkflowRunState.lease_expires_at).is_(None),
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(conditions, run, now=now)
            values: dict[str, Any] = {
                "status": "succeeded",
                "failure_reason": None,
                "lease_owner": None,
                "lease_expires_at": None,
                "finished_at": now,
                "updated_at": now,
                "heartbeat_at": now,
                "revision": WorkflowRunState.revision + 1,
            }
            if protected is not None:
                protected.pop("receipt_digest")
                protected["finalized_job_revision"] = current_revision + 1
                protected["receipt_digest"] = _digest(protected)
                values["github_read_revision_json"] = _canonical(protected)
            if result is not None:
                values["result_digest"] = _digest(result)
                values["result_summary"] = _text(result_summary, "reconciled result recorded")
            elif result_summary is not None:
                values["result_summary"] = _text(result_summary)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(**values)
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed during reconciled finalization")
            refreshed = await self._fetch(db, job_id)
            receipt = {
                "kind": "reconciled_finalization",
                "status": "recorded",
                "owner_kind": owner_kind,
                "owner_principal_id": owner_principal_id,
                "reason": "verified_external_readback",
                "revision": _revision(refreshed),
                "operator_visible": True,
            }
            db.expunge(refreshed)
            return _serialize(refreshed, receipt=receipt)

    async def reconcile_external_effect(
        self,
        job_id: str,
        *,
        owner_kind: str,
        owner_principal_id: str,
        service_id: str | None = None,
        reconciliation_receipt: Any,
        target_status: str = "failed",
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Resolve an uncertain restart state before any retry is admitted."""
        if target_status not in {"failed", "blocked", "cancelled"}:
            raise DurableJobTransitionError("reconciliation target must be failed, blocked, or cancelled")
        canonical_receipt, receipt_digest = _canonical_reconciliation_receipt(reconciliation_receipt)
        receipt_payload = _json_load(canonical_receipt, {})
        receipt_effect_id = _text(receipt_payload.get("effect_id"))
        receipt_effect_type = _text(receipt_payload.get("effect_type"))
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if run.job_kind == CONNECTOR_SEND_JOB_KIND:
                # #1309 slice 4: likewise no generic reconciliation hides an uncertain connector send.
                raise DurableJobTransitionError(
                    "an uncertain connector send is resolved only by its readback"
                )
            effects = _effect_ledger_or_raise(run.effect_receipts_json)
            can_reconcile_failed = run.status == "failed" and _job_has_unsafe_effects(effects)
            can_reconcile_blocked = run.status == "blocked" and _job_has_unsafe_effects(effects)
            if (
                run.status not in UNCERTAIN_EXTERNAL_EFFECT_STATUSES
                and not can_reconcile_failed
                and not can_reconcile_blocked
            ):
                raise DurableJobTransitionError(
                    f"only uncertain jobs or jobs with unresolved effects may be reconciled (current={run.status})"
                )
            _validate_retry_actor(
                run,
                owner_kind=owner_kind,
                owner_principal_id=owner_principal_id,
                service_id=service_id,
            )
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            resolved_effects: list[Any] = []
            matched_effect = False
            for item in effects:
                if (
                    isinstance(item, dict)
                    and _text(item.get("effect_id")) == receipt_effect_id
                    and _text(item.get("effect_type")) == receipt_effect_type
                    and _text(item.get("status")) in {"unknown", "intent", "dispatched"}
                ):
                    # A charge is never required to resolve the effect (#1284).
                    _reconciliation_matches_effect(item, receipt_payload)
                    matched_effect = True
                    item = {
                        **item,
                        "reconciled": True,
                        "reconciliation_status": "resolved",
                        "reconciliation_receipt_digest": receipt_digest,
                    }
                resolved_effects.append(item)
            if not matched_effect:
                raise DurableJobTransitionError(
                    "reconciliation_receipt must identify one unresolved effect in the durable ledger"
                )
            resolved_effects.append(
                {
                    "kind": "reconciliation",
                    "status": "reconciled",
                    "receipt": _json_load(canonical_receipt, {}),
                    "receipt_digest": receipt_digest,
                    "owner_kind": owner_kind,
                    "owner_principal_id": owner_principal_id,
                    "service_id": service_id,
                    "recorded_at": _utc_now().isoformat(),
                }
            )
            now = _utc_now()
            reconciliation_conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.owner_kind) == owner_kind,
                col(WorkflowRunState.owner_principal_id) == owner_principal_id,
                col(WorkflowRunState.service_id) == service_id,
            ]
            _append_goal_fence_condition(reconciliation_conditions, run)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*reconciliation_conditions)
                .values(
                    status=target_status,
                    failure_reason=("external_effect_reconciled" if target_status == "failed" else target_status),
                    effect_receipts_json=_canonical(_job_effect_ledger(run, resolved_effects)),
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=now,
                    heartbeat_at=now,
                    finished_at=(
                        now
                        if target_status in DURABLE_JOB_TERMINAL_STATUSES or target_status == "failed"
                        else None
                    ),
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed during external-effect reconciliation")
            refreshed = await self._fetch(db, job_id)
            receipt = {
                "kind": "external_effect_reconciliation",
                "status": "recorded",
                "from": run.status,
                "to": target_status,
                "reconciliation_receipt_digest": receipt_digest,
                "revision": _revision(refreshed),
                "operator_visible": True,
            }
            db.expunge(refreshed)
            return _serialize(refreshed, receipt=receipt)

    # Alias used by recovery adapters that call the operation by its shorter name.
    reconcile_job = reconcile_external_effect

    async def recover_stale_jobs(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        from src.workflows.repo_repair_source import _repository_startup_mutation_fence
        async with _repository_startup_mutation_fence():
            return await self._recover_stale_jobs_locked(now=now)

    async def _recover_stale_jobs_locked(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        observed_at = now or _utc_now()
        recovered: list[dict[str, Any]] = await self.recover_inference_accounting(now=observed_at)
        async with self._session() as db:
            from src.work_board.repository import _begin_sqlite_immediate
            from src.workflows.repo_repair_source import _repository_startup_protected_lineage
            await _begin_sqlite_immediate(db)
            protected = await _repository_startup_protected_lineage(db)
            result = await db.execute(
                select(WorkflowRunState).where(
                    col(WorkflowRunState.status) == "running",
                    or_(col(WorkflowRunState.lease_expires_at).is_(None), col(WorkflowRunState.lease_expires_at) <= observed_at),
                )
            )
            runs = result.scalars().all()
            for run in runs:
                if run.run_identity in protected:
                    continue
                old_owner = run.lease_owner
                expected_token = run.fencing_token
                expected_revision = _revision(run)
                recovery_effects: list[dict[str, Any]] | None = None
                try:
                    await _assert_canonical_goal_fence(
                        db,
                        goal_id=getattr(run, "goal_id", None),
                        goal_revision=getattr(run, "goal_revision", None),
                        owner_kind=_text(getattr(run, "owner_kind", None)),
                        owner_principal_id=getattr(run, "owner_principal_id", None),
                        session_id=getattr(run, "session_id", None),
                        authority=getattr(run, "declared_authority_json", None),
                    )
                except DurableJobTransitionError as exc:
                    if str(exc) != "durable job goal revision is stale":
                        # A missing, unbound, or revoked goal is not recoverable
                        # by a job-only transition. Leave it for the canonical
                        # owner/deletion path rather than clearing authority.
                        continue

                    # The canonical goal still exists but has advanced beyond
                    # this run. Clear the expired lease through a dedicated
                    # old-identity/current-later-revision CAS. No effect or
                    # delivery receipt is synthesized on this path.
                    recovery_conditions = [
                        col(WorkflowRunState.run_identity) == run.run_identity,
                        col(WorkflowRunState.status) == "running",
                        col(WorkflowRunState.revision) == expected_revision,
                        col(WorkflowRunState.fencing_token) == expected_token,
                    ]
                    _append_stale_goal_revision_condition(
                        recovery_conditions,
                        run,
                        observed_at=observed_at,
                    )
                    updated = await db.execute(
                        update(WorkflowRunState)
                        .execution_options(synchronize_session=False)
                        .where(*recovery_conditions)
                        .values(
                            status="blocked",
                            failure_reason="stale_goal_revision",
                            lease_owner=None,
                            lease_expires_at=None,
                            updated_at=observed_at,
                            heartbeat_at=observed_at,
                            revision=WorkflowRunState.revision + 1,
                            fencing_token=WorkflowRunState.fencing_token + 1,
                        )
                    )
                    if not _rowcount_is_one(updated):
                        continue
                    refreshed = await self._fetch(db, run.run_identity)
                    db.expunge(refreshed)
                    recovered.append(
                        _serialize(
                            refreshed,
                            receipt={
                                "kind": "restart_recovery",
                                "status": "blocked",
                                "reason": "stale_goal_revision",
                                "recovery_state": "stale_goal_revision",
                                "previous_owner": old_owner,
                                "fencing_token": refreshed.fencing_token,
                                "revision": _revision(refreshed),
                                "operator_action": (
                                    "discard_stale_goal_revision_before_new_admission"
                                ),
                                "stale_goal_revision": True,
                                "operator_visible": True,
                            },
                        )
                    )
                    continue
                try:
                    persisted_deadline = _as_utc(run.deadline_at)
                except ValueError:
                    persisted_deadline = None
                    recovered_status, recovery_reason = (
                        "blocked",
                        "stale_lease_malformed_deadline_requires_reconciliation",
                    )
                else:
                    if persisted_deadline is not None and persisted_deadline <= observed_at:
                        recovered_status, recovery_reason = "failed", "deadline_expired"
                        recovery_effects = None
                    else:
                        try:
                            effects = _effect_ledger_or_raise(run.effect_receipts_json)
                        except DurableJobTransitionError:
                            effects = None
                        # #1302: only a single-call job's one settled receipt
                        # proves the whole job's external effect completed.
                        terminal_settlement = _single_call_terminal_settlement(run, effects)
                        if terminal_settlement is not None and effects is not None:
                            recovered_status = "succeeded"
                            recovery_reason = "remote_terminal_settlement_recovered"
                            recovery_effects = [
                                *effects,
                                _remote_terminal_recovery_readback(
                                    terminal_settlement,
                                    observed_at=observed_at,
                                ),
                            ]
                        else:
                            recovered_status, recovery_reason, recovery_effects = _restart_recovery_plan(run)
                recovery_values: dict[str, Any] = {
                    "status": recovered_status,
                    "failure_reason": recovery_reason,
                    "lease_owner": None,
                    "lease_expires_at": None,
                    "fencing_token": WorkflowRunState.fencing_token + 1,
                    "revision": WorkflowRunState.revision + 1,
                    "updated_at": observed_at,
                    "heartbeat_at": observed_at,
                    "finished_at": (
                        observed_at
                        if recovered_status in {"failed", "succeeded"}
                        else None
                    ),
                }
                if recovery_effects is not None:
                    recovery_values["effect_receipts_json"] = _canonical(
                        _job_effect_ledger(run, recovery_effects)
                    )
                recovery_conditions = [
                    col(WorkflowRunState.run_identity) == run.run_identity,
                    col(WorkflowRunState.status) == "running",
                    col(WorkflowRunState.revision) == expected_revision,
                    col(WorkflowRunState.fencing_token) == expected_token,
                ]
                _append_goal_fence_condition(recovery_conditions, run)
                updated = await db.execute(
                    update(WorkflowRunState)
                    .execution_options(synchronize_session=False)
                    .where(*recovery_conditions)
                    .values(**recovery_values)
                )
                if not _rowcount_is_one(updated):
                    continue
                refreshed = await self._fetch(db, run.run_identity)
                receipt = {
                    "kind": "restart_recovery",
                    "status": recovered_status,
                    "reason": recovery_reason,
                    "recovery_state": recovered_status,
                    "previous_owner": old_owner,
                    "fencing_token": refreshed.fencing_token,
                    "revision": _revision(refreshed),
                    "operator_action": (
                        "deadline_expired_no_retry"
                        if recovered_status == "failed" and recovery_reason == "deadline_expired"
                        else (
                            "resume_already_settled_remote_operation"
                            if recovered_status == "succeeded"
                            else (
                                "reconcile_external_effect_and_cost_then_retry_or_cancel"
                                if recovered_status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES
                                else "reconcile_effects_then_retry_or_cancel"
                            )
                        )
                    ),
                    "operator_visible": True,
                }
                db.expunge(refreshed)
                recovered.append(_serialize(refreshed, receipt=receipt))
        return recovered

    async def recover_stale_job(
        self,
        job_id: str,
        *,
        now: datetime | None = None,
        goal_may_have_changed: bool = False,
    ) -> dict[str, Any]:
        from src.workflows.repo_repair_source import _repository_startup_mutation_fence
        async with _repository_startup_mutation_fence():
            return await self._recover_stale_job_locked(
                job_id, now=now, goal_may_have_changed=goal_may_have_changed)

    async def _recover_stale_job_locked(
        self, job_id: str, *, now: datetime | None = None, goal_may_have_changed: bool = False,
    ) -> dict[str, Any]:
        """Recover one expired lease without touching unrelated jobs.

        Capability-specific recovery routes must not run the global stale-job
        sweep as a side effect of inspecting one receipt.  This narrow CAS
        uses the same conservative classification as ``recover_stale_jobs``:
        an expired worker is cleared to a visible blocked/failed state, while
        any unresolved effect remains authoritative.  A caller can then make
        a capability-specific decision under the new fencing token.

        ``goal_may_have_changed`` is for a caller that only ends the run, never
        resumes it: it also accepts a later revision of the same owner's Goal,
        as the startup sweep does. Unresolved effects stay unresolved.
        """

        observed_at = now or _utc_now()
        await self.recover_inference_accounting(now=observed_at, job_id=job_id)
        async with self._session() as db:
            from src.work_board.repository import _begin_sqlite_immediate
            from src.workflows.repo_repair_source import _repository_startup_protected_lineage
            await _begin_sqlite_immediate(db)
            protected = await _repository_startup_protected_lineage(db)
            run = await self._fetch(db, job_id)
            if job_id in protected:
                db.expunge(run)
                return _serialize(run, receipt={"kind": "targeted_recovery", "status": "noop",
                    "reason": "original_repository_source_recovery_required", "operator_visible": True})
            if run.status != "running":
                db.expunge(run)
                return _serialize(run, receipt={"kind": "targeted_recovery", "status": "noop", "operator_visible": True})
            try:
                lease_expires = _as_utc(run.lease_expires_at)
            except ValueError as exc:
                raise DurableJobTransitionError("job lease metadata is malformed") from exc
            if lease_expires is not None and lease_expires > observed_at:
                raise DurableJobLeaseError("job lease is still active")
            try:
                deadline = _as_utc(run.deadline_at)
            except ValueError:
                deadline = None
            recovery_effects = None
            if deadline is not None and deadline <= observed_at:
                recovery_status, recovery_reason = "failed", "deadline_expired"
            else:
                recovery_status, recovery_reason, recovery_effects = _restart_recovery_plan(run)
            expected_revision = _revision(run)
            expected_fence = int(run.fencing_token or 0)
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == "running",
                col(WorkflowRunState.revision) == expected_revision,
                col(WorkflowRunState.fencing_token) == expected_fence,
            ]
            goal_conditions: list[Any] = [true()]
            _append_goal_fence_condition(goal_conditions, run)
            if goal_may_have_changed:
                later_goal: list[Any] = []
                _append_stale_goal_revision_condition(later_goal, run, observed_at=observed_at)
                conditions.append(or_(and_(*goal_conditions), and_(*later_goal)))
            else:
                conditions.extend(goal_conditions)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(
                    status=recovery_status,
                    failure_reason=recovery_reason,
                    lease_owner=None,
                    lease_expires_at=None,
                    fencing_token=WorkflowRunState.fencing_token + 1,
                    revision=WorkflowRunState.revision + 1,
                    updated_at=observed_at,
                    heartbeat_at=observed_at,
                    finished_at=(observed_at if recovery_status == "failed" else None),
                    **({"effect_receipts_json": _canonical(_job_effect_ledger(run, recovery_effects))}
                       if recovery_effects is not None else {}),
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed during targeted recovery")
            refreshed = await self._fetch(db, job_id)
            receipt = {
                "kind": "targeted_recovery",
                "status": recovery_status,
                "reason": recovery_reason,
                "previous_owner": run.lease_owner,
                "fencing_token": refreshed.fencing_token,
                "revision": _revision(refreshed),
                "operator_visible": True,
            }
            db.expunge(refreshed)
            return _serialize(refreshed, receipt=receipt)

    def _assert_lease(self, run: WorkflowRunState, *, owner: str | None, fencing_token: int | None) -> None:
        if owner is None and fencing_token is None:
            return
        if not owner or fencing_token is None or run.lease_owner != owner or run.fencing_token != fencing_token:
            raise DurableJobLeaseError("active owner lease and fencing token are required")
        try:
            persisted_expiry = _as_utc(run.lease_expires_at)
        except ValueError as exc:
            raise DurableJobLeaseError("job lease metadata is malformed") from exc
        if persisted_expiry is None or persisted_expiry <= _utc_now():
            raise DurableJobLeaseError("job lease has expired")

    async def _fetch(self, db: Any, job_id: str, *, allow_closed=False) -> WorkflowRunState:
        # Bulk CAS updates deliberately disable ORM session synchronization so
        # timezone-aware predicates are evaluated by the database. Refresh the
        # identity-map row on every read before serializing the receipt.
        run = (
            await db.execute(
                select(WorkflowRunState)
                .where(col(WorkflowRunState.run_identity) == job_id)
                .execution_options(populate_existing=True)
            )
        ).scalars().first()
        if run is None:
            raise DurableJobNotFound(job_id)
        if run.github_capacity_closure_json and not allow_closed:
            raise DurableJobLeaseError("GitHub capacity is permanently closed for this job")
        return run

    @staticmethod
    @asynccontextmanager
    async def _session():
        # Resolve dynamically so DB fixtures and migration shims can patch the
        # canonical job runtime session factory without changing production
        # persistence behavior.
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            async with get_session() as db:
                try:
                    yield db
                finally:
                    from src.workflows.general_task_guard import close_native_journals
                    close_native_journals(db)

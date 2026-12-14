"""Operator-admitted memory mutations through Cordis (#1064).

One mutation is one durable job of kind ``runtime_service_memory_v1`` on the
existing ``base`` branch, whose closure is the origin method alone. Python
admits it from an authenticated operator Root (the operator gate runs inside
admission), crosses to the child once with only the job reference, and the
child's facade calls back here. The callback performs the effect with the
existing session-pure owner inside the dispatcher's own immediate writer, in a
SAVEPOINT, and seals the result, its checkpoint receipt and the domain audit
row in the same transaction. Accounting is what that transaction writes; it is
never on the authority path.

Slice S1 ships ``memory.forget`` only: the irreversible canonical tombstone
(delete/export semantics) with an explicit acknowledgement. ``memory.propose``
and ``memory.applyReviewed`` stay blocked. Nothing in production calls
``execute_memory_mutation`` yet; the cockpit routes stay native (ADR-003).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from types import MappingProxyType

from sqlalchemy import select

from .contracts import MEMORY_STATUS, ref, succeeded
from .dispatch import (MEMORY_MUTATION_METHODS, NativeServiceBlocked, _append_receipt, _canonical, _digest,
                       _writer, cas_run, checkpoint_receipt, read_context)

MEMORY_JOB_KIND = "runtime_service_memory_v1"
# Methods this module serves (the dispatcher routes exactly these here);
# S3/S4 add applyReviewed and propose.
MEMORY_MUTATIONS = MEMORY_MUTATION_METHODS
# The wire field that carries the job reference for each method.
REF_FIELDS = MappingProxyType({"memory.forget": "request_ref"})
RESULT_CHECKPOINT = "cordis-memory:result"
FORGET_LABEL = "delete_permanently"
CANDIDATE_SCHEMA = 1


class MemoryMutationBlocked(NativeServiceBlocked):
    """A typed refusal that also says whether the effect had already committed.

    ``effect_committed`` is derived from the sealed result, never stored as a
    flag: the effect and its seal commit in one transaction.
    """

    def __init__(self, reason_code: str, *, effect_committed: bool):
        super().__init__(reason_code)
        self.effect_committed = effect_committed


# ---------------------------------------------------------------- operator gate

def require_memory_operator(operator) -> None:
    """The memory routes' own operator gate (``src.auth.service.is_memory_operator``).

    Runs inside admission so no caller can admit a memory mutation for an
    agent, service or partial principal.
    """
    from src.auth.service import is_memory_operator
    if not is_memory_operator(operator):
        raise NativeServiceBlocked("native_memory_operator_required")


# ---------------------------------------------------------------- candidates

def memory_candidate(method: str, request) -> dict:
    """Build the closed server-side candidate from an operator request; never text."""
    if method not in MEMORY_MUTATIONS or type(request) is not dict:
        raise NativeServiceBlocked("native_memory_request_invalid")
    if method == "memory.forget":
        if set(request) - {"memory_id", "acknowledge_irreversible"} or "memory_id" not in request:
            raise NativeServiceBlocked("native_memory_request_invalid")
        if request.get("acknowledge_irreversible") is not True:
            raise NativeServiceBlocked("native_memory_forget_acknowledgement_required")
        return validate_memory_candidate({"schema_version": CANDIDATE_SCHEMA, "method": method,
                                          "memory_id": request["memory_id"], "mode": "tombstone"})
    raise NativeServiceBlocked("native_memory_request_invalid")  # pragma: no cover - closed above


def validate_memory_candidate(value) -> dict:
    if (type(value) is not dict or value.get("method") not in MEMORY_MUTATIONS
            or value.get("schema_version") != CANDIDATE_SCHEMA):
        raise NativeServiceBlocked("native_memory_candidate_invalid")
    if value["method"] == "memory.forget":
        if set(value) != {"schema_version", "method", "memory_id", "mode"} or value["mode"] != "tombstone":
            raise NativeServiceBlocked("native_memory_candidate_invalid")
        try:
            ref(value["memory_id"])
        except Exception as exc:  # ProtocolError or a non-string id
            raise NativeServiceBlocked("native_memory_candidate_invalid") from exc
    return dict(value)


async def _forget_target(db, *, root_session_id: str, memory_id: str) -> None:
    """The memory exists and belongs to the Root's session (the cockpit's 403 codes)."""
    from sqlmodel import col
    from src.db.models import Memory
    row = (await db.execute(select(col(Memory.id), col(Memory.source_session_id)).where(
        col(Memory.id) == memory_id).execution_options(populate_existing=True))).first()
    if row is None:
        raise NativeServiceBlocked("native_memory_unknown")
    bound = str(row.source_session_id or "").strip()
    if not bound:
        raise NativeServiceBlocked("memory_owner_session_unbound")
    if bound != root_session_id:
        raise NativeServiceBlocked("memory_owner_session_forbidden")


def memory_admission(operator, origin_method: str, candidate):
    """Admission branch for ``admit_service_job``: gate, closed candidate and the
    current-row recheck that runs in ``admit_job``'s own insert writer."""
    require_memory_operator(operator)
    candidate = validate_memory_candidate(candidate)
    if candidate["method"] != origin_method:
        raise NativeServiceBlocked("native_memory_candidate_changed")
    root_session_id = operator.session_id

    async def current_rows(db, _run) -> None:
        if candidate["method"] == "memory.forget":
            await _forget_target(db, root_session_id=root_session_id, memory_id=candidate["memory_id"])

    return candidate, current_rows


# ---------------------------------------------------------------- callback

def _sealed(run) -> dict | None:
    sealed = read_context(run)["result"]
    if sealed is None:
        return None
    if (type(sealed) is not dict or set(sealed) != {"result_digest", "projection", "outcome"}
            or type(sealed["result_digest"]) is not str):
        raise NativeServiceBlocked("native_private_context_changed")
    return sealed


async def _forget_effect(db, run, candidate: dict) -> dict:
    """The canonical tombstone plus its audit row, in the caller's writer."""
    from src.db.models import AuditEvent
    from src.db.session_refs import ensure_sessions_exist
    from src.memory.control import _operator_metadata
    from src.memory.repository import (_CANONICAL_MEMORY_DELETE_EXPORT_REASON, _CANONICAL_MEMORY_REDACTED_STATE,
                                       memory_repository)
    memory_id = candidate["memory_id"]
    await _forget_target(db, root_session_id=run.operator_session_id, memory_id=memory_id)
    actor = run.owner_principal_id
    written = await memory_repository.mark_memory_tombstoned_in_session(
        db, memory_id, actor=actor, metadata_updates={
            **_operator_metadata(action="propagate_delete_export", actor=actor, privacy_boundary="operator_visible",
                                 reason=None, extra={
                                     "delete_export_state": _CANONICAL_MEMORY_REDACTED_STATE,
                                     "provider_propagation_state": "runtime_receipt_only_no_full_provider_parity_claim",
                                     "operator_label": FORGET_LABEL}),
            "archived_reason": _CANONICAL_MEMORY_DELETE_EXPORT_REASON,
            "archived_at": datetime.now(timezone.utc).isoformat()})
    await ensure_sessions_exist(db, [run.operator_session_id])
    event = AuditEvent(session_id=run.operator_session_id, actor=actor, event_type="memory_forgotten",
                       tool_name="memory_control", risk_level="medium", policy_mode="operator_controlled",
                       summary="Operator permanently deleted guardian memory through Cordis",
                       details_json=_canonical({
                           "memory_id": memory_id, "tombstone_id": written.tombstone.id,
                           "created": written.created, "mode": "tombstone", "operator_label": FORGET_LABEL,
                           "job_ref": run.run_identity, "inference": "none"}))
    db.add(event)
    await db.flush()
    return {"memory_id": memory_id, "tombstone_id": written.tombstone.id, "created": written.created,
            "audit_event_id": event.id}


async def dispatch_memory_mutation(dispatcher, frame, payload, scope) -> dict:
    """One callback: authority, effect, seal and receipt in one writer."""
    method = frame["method"]
    async with dispatcher.jobs._session() as db:
        await _writer(db)
        run, binding, mode = await dispatcher.current(db, scope, method)
        if (run.job_kind != MEMORY_JOB_KIND or binding.origin_method != method
                or binding.native_branch != "base" or method not in MEMORY_MUTATIONS):
            raise NativeServiceBlocked("native_memory_candidate_not_bound")
        if mode != "operator-root":
            raise NativeServiceBlocked("native_memory_operator_required")
        if payload[REF_FIELDS[method]] != run.run_identity:
            raise NativeServiceBlocked("native_memory_reference_not_bound")
        context = read_context(run)
        if context["result"] is not None:
            raise NativeServiceBlocked("native_memory_replay_denied")
        candidate = validate_memory_candidate(context["candidate"])
        if candidate["method"] != method:
            raise NativeServiceBlocked("native_memory_candidate_not_bound")
        try:
            async with db.begin_nested():
                outcome = await _forget_effect(db, run, candidate)
        except NativeServiceBlocked:
            raise
        except PermissionError as exc:
            raise NativeServiceBlocked("native_memory_owner_forbidden") from exc
        except ValueError as exc:
            # Owner refusals carry free text; only a fixed code is ever kept.
            raise NativeServiceBlocked("native_memory_mutation_rejected") from exc
        # Read the effect back in the same writer before sealing it.
        await _verify_tombstone(db, root_session_id=run.operator_session_id, outcome=outcome)
        value = {"record_ref": outcome["memory_id"], "receipt_ref": outcome["tombstone_id"]}
        result = succeeded(method, value)
        # Ids only: the forget result holds no private text, so a plain digest
        # seals it and a key outage can never block a deletion.
        result_digest = _digest(result)
        context["result"] = {"result_digest": result_digest, "projection": value, "outcome": outcome}
        receipt = checkpoint_receipt(RESULT_CHECKPOINT, {"method": method, "result_digest": result_digest,
                                                         "effect_committed": True, "inference": "none"},
                                     run.fencing_token)
        # The job runtime settles a job only on a verified readback receipt. The
        # effect is local and already read back above, so the receipt is
        # resolved (never an unsafe or unknown external effect), as for #1018.
        now = datetime.now(timezone.utc).isoformat()
        readback = {"effect_id": "cordis-memory:" + run.run_identity, "receipt_kind": "readback",
                    "effect_type": "cordis_memory_" + method.split(".")[1].lower(), "status": "succeeded",
                    "target_path": "memory-tombstone:" + outcome["tombstone_id"], "content_sha256": result_digest,
                    "target_digest": result_digest, "verified_at": now, "recorded_at": now,
                    "readback_id": "cordis-memory-readback:" + run.run_identity, "reconciled": True,
                    "reconciliation_status": "resolved", "fencing_token": run.fencing_token,
                    "details": {"verified": True, "inference": "none"}}
        # The composition SQL predicates ride in this CAS, in the effect's writer.
        await cas_run(db, run, checkpoint_context_json=_canonical(context),
                      checkpoint_receipts_json=_append_receipt(run.checkpoint_receipts_json, receipt,
                                                               key="checkpoint_id"),
                      effect_receipts_json=_append_receipt(run.effect_receipts_json, readback, key="effect_id"))
        await db.commit()
    # Post-commit: retrieval caches never outlive a committed tombstone.
    from src.memory.snapshots import invalidate_bounded_guardian_snapshot_cache
    invalidate_bounded_guardian_snapshot_cache()
    return result


# ---------------------------------------------------------------- completion

async def _sealed_for(jobs, job_id: str) -> dict | None:
    async with jobs._session() as db:
        return _sealed(await jobs._fetch(db, job_id, allow_closed=True))


async def effect_committed(jobs, job_id: str, *, memory_id: str) -> bool:
    """Derived, never stored: the effect and its seal commit in one transaction.

    If the job's private context cannot be read, the canonical ledger decides:
    a tombstone on the target memory means the delete is committed, so a
    committed delete is never reported as not committed.
    """
    try:
        return await _sealed_for(jobs, job_id) is not None
    except NativeServiceBlocked:
        from src.db.models import MemoryTombstone
        from sqlmodel import col
        async with jobs._session() as db:
            return (await db.execute(select(col(MemoryTombstone.id)).where(
                col(MemoryTombstone.memory_id) == memory_id))).first() is not None


async def _readback(db, run) -> dict:
    """The canonical rows still show exactly the sealed effect."""
    sealed = _sealed(run)
    if sealed is None:
        raise NativeServiceBlocked("native_memory_readback_mismatch")
    await _verify_tombstone(db, root_session_id=run.operator_session_id, outcome=sealed["outcome"])
    return sealed


async def _verify_tombstone(db, *, root_session_id: str, outcome: dict) -> None:
    from src.db.models import Memory, MemoryStatus, MemoryTombstone
    from src.memory.repository import _CANONICAL_MEMORY_DELETE_CONTENT
    tombstone = (await db.execute(select(MemoryTombstone).where(
        MemoryTombstone.memory_id == outcome["memory_id"]).execution_options(populate_existing=True))).scalars().first()
    memory = (await db.execute(select(Memory).where(Memory.id == outcome["memory_id"])
                               .execution_options(populate_existing=True))).scalars().first()
    try:
        metadata = json.loads(memory.metadata_json or "{}") if memory is not None else {}
    except (TypeError, ValueError):
        metadata = {}
    if (tombstone is None or tombstone.id != outcome["tombstone_id"] or memory is None
            or memory.source_session_id != root_session_id
            or memory.status != MemoryStatus.archived
            or memory.content != _CANONICAL_MEMORY_DELETE_CONTENT
            or memory.summary != _CANONICAL_MEMORY_DELETE_CONTENT
            or not isinstance(metadata, dict) or metadata.get("canonical_tombstone_id") != tombstone.id):
        raise NativeServiceBlocked("native_memory_readback_mismatch")


async def _purge_derived_vectors(owner_session_id: str) -> str:
    """Post-commit vector purge (#1119). A failure leaves the durable markers pending."""
    from src.memory.repository import DERIVED_VECTOR_PURGE_COVERED, DERIVED_VECTOR_PURGE_KEY, memory_repository
    try:
        purge = await memory_repository.purge_pending_derived_vectors(owner_session_id=owner_session_id)
    except Exception:  # noqa: BLE001 - the durable marker stays pending
        # Later purges finish it: backend startup, each NEAR re-index, a
        # recovery restore whose reconcile re-applies a tombstone, and the next
        # forget, redact or delete for this owner. A reconcile that re-applies
        # nothing does not purge.
        return "pending"
    return "covered" if purge.get(DERIVED_VECTOR_PURGE_KEY) == DERIVED_VECTOR_PURGE_COVERED else "pending"


async def execute_memory_mutation(*, operator, method: str, request: dict, idempotency_key: str,
                                  host=None, jobs=None, source_role: str = "operator") -> dict:
    """Operator request -> one admitted job -> one crossing -> sealed effect -> readback.

    No production caller yet (like ``execute_native_read``).
    """
    from .bridge import HostBlocked, cordis_host
    from src.workflows.job_runtime import DurableJobError
    from .service_jobs import _block, _jobs, admit_service_job, claim_service_job, open_invocation
    host = host or cordis_host
    jobs = _jobs(jobs)
    if str(source_role or "").strip().lower() != "operator":
        raise NativeServiceBlocked("memory_source_role_forbidden")
    require_memory_operator(operator)
    candidate = memory_candidate(method, request)
    if not host.admitting or host.reviewed is None:
        raise NativeServiceBlocked("native_memory_host_unavailable")
    job, replayed = await admit_service_job(operator=operator, origin_method=method, native_branch="base",
                                            candidate=candidate, idempotency_key=idempotency_key,
                                            reviewed_composition=host.reviewed, jobs=jobs)
    if job["status"] != "accepted":
        # An exact retry reuses original truth; it never re-executes.
        return {"job": job, "replayed": True, "memory_status": MEMORY_STATUS[method],
                "effect_committed": await effect_committed(jobs, job["job_id"], memory_id=candidate["memory_id"])}
    owner, fence = await claim_service_job(job, host=host, jobs=jobs)
    scope = await open_invocation(job_id=job["job_id"], owner=owner, fence=fence, host=host,
                                  admission_replayed=replayed, candidate=candidate, jobs=jobs)
    try:
        result = await host.request_service(method, {REF_FIELDS[method]: job["job_id"]}, original_scope=scope)
        if result["status"] != "succeeded":
            raise NativeServiceBlocked(result["reason_code"])
        sealed = await _sealed_for(jobs, job["job_id"])
        # The child's answer is never authority: it must equal Python's seal.
        if sealed is None or _digest(result) != sealed["result_digest"]:
            raise NativeServiceBlocked("native_child_result_mismatch")
        proof: dict = {}

        async def readback(db, run):
            # Lease and fence are the CAS's; a committed effect does not
            # re-require the Root (a later revoke cannot undo a tombstone).
            proof.update(await _readback(db, run))

        completed = await jobs.transition_job(
            job["job_id"], "succeeded", owner=owner, fencing_token=fence,
            result={"method": method, "memory_status": MEMORY_STATUS[method],
                    "sealed_result_digest": sealed["result_digest"], "effect_committed": True,
                    "inference": "none"},
            result_summary="Memory forgotten through Cordis (irreversible tombstone)",
            terminal_authority_check=readback)
    except (NativeServiceBlocked, HostBlocked, DurableJobError) as exc:
        reason = getattr(exc, "reason_code", None) or (
            "native_memory_completion_refused" if isinstance(exc, DurableJobError)
            else "native_memory_execution_blocked")
        await _block(jobs, scope, reason)
        committed = await effect_committed(jobs, job["job_id"], memory_id=candidate["memory_id"])
        if committed:
            # The tombstone stays (irreversible); its derived vectors still go.
            await _purge_derived_vectors(operator.session_id)
        raise MemoryMutationBlocked(reason, effect_committed=committed) from exc
    # After the terminal transition, so slow store I/O can never push
    # completion past the job's deadline. Its outcome is reported here and in
    # the durable marker on the memory row, not in the job's result digest.
    purge = await _purge_derived_vectors(operator.session_id)
    return {"job": completed, "result": result, "replayed": False, "memory_status": MEMORY_STATUS[method],
            "effect_committed": True, "derived_vector_purge": purge, "outcome": dict(proof["outcome"])}

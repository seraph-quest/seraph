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

Slice S1 ships ``memory.forget``: the irreversible canonical tombstone
(delete/export semantics) with an explicit acknowledgement. Slice S3 adds
``memory.applyReviewed`` for the ``accept`` and ``reject`` review actions,
through the session-pure M5 core ``apply_memory_proposal_action_in_session``;
``edit_accept``, ``rollback`` and ``recover`` stay on the cockpit route. Slice
S4 adds ``memory.propose`` through the session-pure M5 core
``create_memory_proposal_in_session``. Nothing in production calls
``execute_memory_mutation`` yet; the cockpit routes stay native (ADR-003).

Writer lock: every ``*_in_session`` owner core runs on the callback's single
session after ``_writer`` has taken SQLite's writer lock (``BEGIN IMMEDIATE``),
inside a SAVEPOINT, so the cores' contract (the caller holds the writer) holds
for every routed mutation. The cores never open a second session.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
from types import MappingProxyType

from sqlalchemy import select

from .contracts import MEMORY_STATUS, SHA, blocked, ref, succeeded
from .dispatch import (MEMORY_MUTATION_METHODS, NativeServiceBlocked, _append_receipt, _canonical, _digest,
                       _writer, cas_run, checkpoint_receipt, read_context, service_mac_key)

MEMORY_JOB_KIND = "runtime_service_memory_v1"
FORGET = "memory.forget"
APPLY = "memory.applyReviewed"
PROPOSE = "memory.propose"
# Methods this module serves (the dispatcher routes exactly these here).
MEMORY_MUTATIONS = MEMORY_MUTATION_METHODS
# The wire field that carries the job reference for each method.
REF_FIELDS = MappingProxyType({FORGET: "request_ref", APPLY: "review_ref", PROPOSE: "request_ref"})
RESULT_CHECKPOINT = "cordis-memory:result"
FORGET_LABEL = "delete_permanently"
CANDIDATE_SCHEMA = 1
# HKDF label of the key that MACs review previews and acceptance bindings.
MUTATION_KEY_INFO = b"seraph.cordis-memory-mutation.v1"
REVIEW_ACTIONS = frozenset({"accept", "reject"})
# Review actions that stay on the cockpit route (#1064 S3).
COCKPIT_ONLY_REVIEW_ACTIONS = frozenset({"edit_accept", "rollback", "recover"})
DECISION_EFFECTS = frozenset({"none", "require_operator_confirmation"})
_REVISIONS = ("expected_revision", "expected_task_revision", "expected_goal_revision")
_APPLY_OPTIONAL = ("decision_effect", "corrects_memory_id", "preferred_capability_id")
_APPLY_REQUEST = frozenset({"proposal_id", "action", "expected_preview_text_digest", *_REVISIONS, *_APPLY_OPTIONAL})
_APPLY_CANDIDATE = frozenset({"schema_version", "method", "proposal_id", "action", "preview_mac",
                              *_REVISIONS, *_APPLY_OPTIONAL})
_PROPOSE_REQUEST = frozenset({"task_id", "expected_task_revision", "attempt_id"})
_PROPOSE_CANDIDATE = frozenset({"schema_version", "method", *_PROPOSE_REQUEST})
# Fixed reason codes for ``memory.propose`` ``no_learning`` outcomes sealed blocked.
PROPOSE_NO_LEARNING_CODES = frozenset({
    "unknown_effect", "failed_attempt_no_learning", "readback_not_verified",
    "decision_effect_invalid", "memory_candidate_rejected"})
# Fixed refusal codes of the M5 review core that pass through as
# ``native_memory_<code>``; any other owner refusal is ``native_memory_mutation_rejected``.
OWNER_CODES = frozenset({
    "correction_target_deleted", "correction_target_requires_accept", "correction_target_unavailable",
    "decision_effect_invalid", "memory_kind_invalid", "memory_scope_invalid",
    "opportunity_preference_requires_specialized_review", "preferred_capability_unregistered",
    "preview_digest_required", "procedure_preference_requires_specialized_review", "proposal_already_accepted",
    "proposal_not_accepting", "proposal_source_binding_conflict", "source_attempt_binding_invalid",
    "source_attempt_not_found", "source_baseline_binding_mismatch", "source_not_verified",
    "source_workflow_run_not_found", "stale_goal_revision", "stale_preview_digest", "stale_proposal_revision",
    "stale_source_attempt", "stale_source_evidence", "stale_source_task_status", "stale_task_goal_revision",
    "stale_task_revision", "task_method_requires_specialized_review", "verified_memory_candidate_unavailable",
    "verified_source_binding_invalid"})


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

def mutation_key() -> bytes:
    return service_mac_key(MUTATION_KEY_INFO, unavailable="native_memory_mutation_key_unavailable")


def _mac(key: bytes, label: bytes, value) -> str:
    return hmac.new(key, label + b"\0" + _canonical(value).encode("utf-8"), hashlib.sha256).hexdigest()


def preview_mac(key: bytes, *, proposal_id: str, revision: int, preview_text_digest, owner_session_id: str) -> str:
    """Keyed stand-in for the preview digest: job rows never keep the unkeyed digest."""
    return _mac(key, b"preview", {"proposal_id": proposal_id, "revision": int(revision),
                                  "preview_text_digest": str(preview_text_digest or ""),
                                  "owner_session_id": owner_session_id})


def _review_candidate(request: dict, owner_session_id) -> dict:
    if set(request) - _APPLY_REQUEST or not {"proposal_id", "action", *_REVISIONS} <= set(request):
        raise NativeServiceBlocked("native_memory_request_invalid")
    action = request["action"]
    if action in COCKPIT_ONLY_REVIEW_ACTIONS:
        raise NativeServiceBlocked("native_memory_review_action_unsupported")
    if action not in REVIEW_ACTIONS:
        raise NativeServiceBlocked("native_memory_request_invalid")
    digest = request.get("expected_preview_text_digest")
    if digest is None or digest == "":
        raise NativeServiceBlocked("native_memory_preview_digest_required")
    if type(digest) is not str or not SHA.fullmatch(digest):
        raise NativeServiceBlocked("native_memory_request_invalid")
    optional = {name: request.get(name) for name in _APPLY_OPTIONAL}
    if action == "reject":
        if optional["corrects_memory_id"] is not None:
            raise NativeServiceBlocked("native_memory_correction_target_requires_accept")
        if optional["decision_effect"] is not None or optional["preferred_capability_id"] is not None:
            raise NativeServiceBlocked("native_memory_request_invalid")
    if type(owner_session_id) is not str or not owner_session_id:
        raise NativeServiceBlocked("native_memory_request_invalid")
    candidate = {"schema_version": CANDIDATE_SCHEMA, "method": APPLY, "proposal_id": request["proposal_id"],
                 "action": action, **{name: request[name] for name in _REVISIONS}, **optional}
    # Shape first, so a malformed request never needs the key.
    validate_memory_candidate({**candidate, "preview_mac": "0" * 64})
    candidate["preview_mac"] = preview_mac(mutation_key(), proposal_id=candidate["proposal_id"],
                                           revision=candidate["expected_revision"], preview_text_digest=digest,
                                           owner_session_id=owner_session_id)
    return validate_memory_candidate(candidate)


def memory_candidate(method: str, request, *, owner_session_id: str | None = None) -> dict:
    """Build the closed server-side candidate from an operator request; never text.

    ``memory.applyReviewed`` also needs the Root's session: its candidate keeps
    the preview digest only as a MAC bound to the proposal, revision and Root.
    """
    if method not in MEMORY_MUTATIONS or type(request) is not dict:
        raise NativeServiceBlocked("native_memory_request_invalid")
    if method == APPLY:
        return _review_candidate(request, owner_session_id)
    if method == PROPOSE:
        if set(request) != _PROPOSE_REQUEST:
            raise NativeServiceBlocked("native_memory_request_invalid")
        return validate_memory_candidate({"schema_version": CANDIDATE_SCHEMA, "method": PROPOSE, **request})
    if method == FORGET:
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
    if value["method"] == FORGET:
        if set(value) != {"schema_version", "method", "memory_id", "mode"} or value["mode"] != "tombstone":
            raise NativeServiceBlocked("native_memory_candidate_invalid")
        try:
            ref(value["memory_id"])
        except Exception as exc:  # ProtocolError or a non-string id
            raise NativeServiceBlocked("native_memory_candidate_invalid") from exc
    elif value["method"] == PROPOSE:
        if (set(value) != _PROPOSE_CANDIDATE
                or type(value["expected_task_revision"]) is not int
                or value["expected_task_revision"] < 0):
            raise NativeServiceBlocked("native_memory_candidate_invalid")
        try:
            ref(value["task_id"])
            ref(value["attempt_id"])
        except Exception as exc:  # ProtocolError or a non-string id
            raise NativeServiceBlocked("native_memory_candidate_invalid") from exc
    else:
        if (set(value) != _APPLY_CANDIDATE or value["action"] not in REVIEW_ACTIONS
                or any(type(value[name]) is not int or value[name] < 0 for name in _REVISIONS)
                or value["decision_effect"] not in {None, *DECISION_EFFECTS}
                or type(value["preview_mac"]) is not str or not SHA.fullmatch(value["preview_mac"])):
            raise NativeServiceBlocked("native_memory_candidate_invalid")
        try:
            ref(value["proposal_id"])
            for name in ("corrects_memory_id", "preferred_capability_id"):
                if value[name] is not None:
                    ref(value[name])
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


def _specialised_review(row) -> str | None:
    """The M5 owner's own refusal for proposals that need a specialised review."""
    try:
        scope = json.loads(row.memory_scope_json or "{}")
    except (TypeError, ValueError):
        scope = {}
    if row.schema_version == "task_method_proposal.v1":
        return "task_method_requires_specialized_review"
    if (row.schema_version == "opportunity_recommendation.v1"
            or row.capability_id == "memory.opportunity-preference.v1"
            or (isinstance(scope, dict) and scope.get("schema_version") == "guardian_opportunity_preference.v1")):
        return "opportunity_preference_requires_specialized_review"
    if row.schema_version == "procedure_recommendation.v1":
        return "procedure_preference_requires_specialized_review"
    return None


async def _review_target(db, *, principal_id: str, session_id: str, candidate: dict, admission: bool):
    """The proposal the operator reviewed, still exactly as reviewed.

    At admission each difference keeps the owner's own stale code. In the
    callback writer any difference since admission is ``native_memory_proposal_changed``:
    the MAC binds the proposal, its revision, its preview digest and the Root.
    """
    from sqlmodel import col
    from src.db.models import MemoryProposal, MemoryProposalStatus
    row = (await db.execute(select(MemoryProposal).where(
        MemoryProposal.proposal_id == candidate["proposal_id"], col(MemoryProposal.owner_principal_id) == principal_id,
        col(MemoryProposal.owner_session_id) == session_id).execution_options(populate_existing=True))).scalars().first()
    if row is None:
        raise NativeServiceBlocked("native_memory_proposal_owner_mismatch")
    specialised = _specialised_review(row)
    if specialised is not None:
        raise NativeServiceBlocked("native_memory_" + specialised)
    current_mac = preview_mac(mutation_key(), proposal_id=row.proposal_id, revision=int(row.revision or 0),
                              preview_text_digest=row.preview_text_digest, owner_session_id=session_id)
    if not admission:
        if (row.status is not MemoryProposalStatus.proposed or int(row.revision or 0) != candidate["expected_revision"]
                or not hmac.compare_digest(current_mac, candidate["preview_mac"])):
            raise NativeServiceBlocked("native_memory_proposal_changed")
        return row
    if row.status is not MemoryProposalStatus.proposed:
        raise NativeServiceBlocked("native_memory_proposal_not_accepting")
    if int(row.revision or 0) != candidate["expected_revision"]:
        raise NativeServiceBlocked("native_memory_stale_proposal_revision")
    if int(row.source_task_revision or 0) != candidate["expected_task_revision"]:
        raise NativeServiceBlocked("native_memory_stale_task_revision")
    if int(row.goal_revision or 0) != candidate["expected_goal_revision"]:
        raise NativeServiceBlocked("native_memory_stale_goal_revision")
    if not hmac.compare_digest(current_mac, candidate["preview_mac"]):
        raise NativeServiceBlocked("native_memory_stale_preview_digest")
    if row.corrects_memory_id and candidate["corrects_memory_id"] != row.corrects_memory_id:
        # The proposal would correct a memory the operator's request never named.
        raise NativeServiceBlocked("native_memory_correction_target_unseen")
    return row


async def _propose_target(db, *, principal_id: str, session_id: str, candidate: dict):
    """The source task exists, belongs to the Root, and is at the requested revision."""
    from sqlmodel import col
    from src.db.models import WorkBoardTask
    task = (await db.execute(select(WorkBoardTask).where(
        col(WorkBoardTask.task_id) == candidate["task_id"],
        col(WorkBoardTask.owner_principal_id) == principal_id,
        col(WorkBoardTask.owner_session_id) == session_id,
    ).execution_options(populate_existing=True))).scalars().first()
    if task is None:
        raise NativeServiceBlocked("native_memory_owner_forbidden")
    if task.capability_id == "memory.opportunity-preference.v1":
        raise NativeServiceBlocked("native_memory_opportunity_preference_requires_specialized_review")
    if int(task.task_revision or 0) != candidate["expected_task_revision"]:
        raise NativeServiceBlocked("native_memory_stale_task_revision")
    return task


def memory_admission(operator, origin_method: str, candidate):
    """Admission branch for ``admit_service_job``: gate, closed candidate and the
    current-row recheck that runs in ``admit_job``'s own insert writer."""
    require_memory_operator(operator)
    candidate = validate_memory_candidate(candidate)
    if candidate["method"] != origin_method:
        raise NativeServiceBlocked("native_memory_candidate_changed")
    root_session_id = operator.session_id
    principal_id = operator.principal.principal_id

    async def current_rows(db, _run) -> None:
        if candidate["method"] == FORGET:
            await _forget_target(db, root_session_id=root_session_id, memory_id=candidate["memory_id"])
        elif candidate["method"] == PROPOSE:
            await _propose_target(db, principal_id=principal_id, session_id=root_session_id, candidate=candidate)
        else:
            await _review_target(db, principal_id=principal_id, session_id=root_session_id, candidate=candidate,
                                 admission=True)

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


async def _review_effect(db, run, candidate: dict) -> dict:
    """The reviewed accept or reject by the session-pure M5 core, in the caller's writer.

    The core writes its own audit row. A payload that records a recovery state
    instead (journal outage, expiry) is committed as recorded and sealed blocked.
    """
    from src.db.models import MemoryProposalStatus
    from src.memory import m5
    principal_id, session_id = run.owner_principal_id, run.operator_session_id
    row = await _review_target(db, principal_id=principal_id, session_id=session_id, candidate=candidate,
                               admission=False)
    accept = candidate["action"] == "accept"
    applied = await m5.apply_memory_proposal_action_in_session(
        db, owner_principal_id=principal_id, owner_session_id=session_id, proposal_id=row.proposal_id,
        action=candidate["action"], expected_revision=candidate["expected_revision"],
        # Equal to the reviewed digest: the MAC check above just proved it.
        expected_preview_text_digest=row.preview_text_digest,
        expected_task_revision=candidate["expected_task_revision"],
        expected_goal_revision=candidate["expected_goal_revision"], decision_effect=candidate["decision_effect"],
        corrects_memory_id=candidate["corrects_memory_id"],
        preferred_capability_id=candidate["preferred_capability_id"])
    await db.flush()
    status = applied.get("status")
    blocked_code = None
    if applied.get("error_code") == "accepted_binding_unavailable":
        blocked_code = "native_memory_accepted_binding_unavailable"
    elif status == MemoryProposalStatus.expired.value:
        blocked_code = "native_memory_proposal_expired"
    elif (applied.get("idempotent_replay") or not applied.get("audit_event_id")
          or status != (MemoryProposalStatus.accepted if accept else MemoryProposalStatus.rejected).value):
        raise NativeServiceBlocked("native_memory_mutation_rejected")
    binding_mac = None
    if blocked_code is None and accept:
        binding_mac = _mac(mutation_key(), b"binding", str(row.acceptance_binding_digest or ""))
    return {"proposal_id": row.proposal_id, "action": candidate["action"], "status": status,
            "revision": int(row.revision or 0), "accepted_memory_id": applied.get("accepted_memory_id"),
            "audit_event_id": applied.get("audit_event_id"), "binding_mac": binding_mac, "blocked": blocked_code}


async def _propose_effect(db, run, candidate: dict) -> dict:
    """Create or replay one source-verified M5 proposal in the caller's writer.

    Only IDs, revisions and closed status/reason codes are returned so no
    preview text or unkeyed preview digest enters the job's sealed context.
    """
    from src.db.models import MemoryProposalStatus
    from src.memory import m5
    principal_id, session_id = run.owner_principal_id, run.operator_session_id
    await _propose_target(db, principal_id=principal_id, session_id=session_id, candidate=candidate)
    proposed = await m5.create_memory_proposal_in_session(
        db, owner_principal_id=principal_id, owner_session_id=session_id,
        task_id=candidate["task_id"], expected_task_revision=candidate["expected_task_revision"],
        attempt_id=candidate["attempt_id"])
    await db.flush()
    proposal_id = str(proposed.get("proposal_id") or "")
    status = str(proposed.get("status") or "")
    revision = int(proposed.get("revision") or 0)
    reason_code = str(proposed.get("reason_code") or "")
    if not proposal_id or revision < 1:
        raise NativeServiceBlocked("native_memory_mutation_rejected")
    if status == MemoryProposalStatus.no_learning.value:
        blocked_code: str | None = (
            "native_memory_" + reason_code if reason_code in PROPOSE_NO_LEARNING_CODES
            else "native_memory_no_learning"
        )
    elif status in {MemoryProposalStatus.proposed.value, MemoryProposalStatus.blocked.value}:
        blocked_code = None
    else:
        raise NativeServiceBlocked("native_memory_mutation_rejected")
    return {"proposal_id": proposal_id, "task_id": candidate["task_id"], "attempt_id": candidate["attempt_id"],
            "status": status, "revision": revision, "reason_code": reason_code,
            "error_code": proposed.get("error_code"), "blocked": blocked_code}


def _owner_refusal(exc: ValueError) -> str:
    code = exc.args[0] if exc.args else None
    return "native_memory_" + code if code in OWNER_CODES else "native_memory_mutation_rejected"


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
        from src.extensions.capability_execution import CapabilityJournalError
        try:
            # Under ``_writer`` above: the owner cores run with the writer lock held.
            async with db.begin_nested():
                if method == FORGET:
                    outcome = await _forget_effect(db, run, candidate)
                elif method == PROPOSE:
                    outcome = await _propose_effect(db, run, candidate)
                else:
                    outcome = await _review_effect(db, run, candidate)
        except NativeServiceBlocked:
            raise
        except PermissionError as exc:
            raise NativeServiceBlocked("native_memory_owner_forbidden") from exc
        except CapabilityJournalError as exc:
            raise NativeServiceBlocked("native_memory_accepted_binding_unavailable") from exc
        except ValueError as exc:
            # Owner refusals carry free text; only a fixed code is ever kept.
            raise NativeServiceBlocked(_owner_refusal(exc)) from exc
        # Read the effect back in the same writer before sealing it.
        value: dict | None
        target: str | None
        if method == FORGET:
            await _verify_tombstone(db, root_session_id=run.operator_session_id, outcome=outcome)
            value = {"record_ref": outcome["memory_id"], "receipt_ref": outcome["tombstone_id"]}
            target = "memory-tombstone:" + outcome["tombstone_id"]
            result = succeeded(method, value)
        elif outcome["blocked"] is not None:
            # The owner recorded a recovery state: it commits, sealed blocked.
            value, target, result = None, None, blocked(outcome["blocked"])
        elif method == PROPOSE:
            await _verify_propose(db, root_session_id=run.operator_session_id, outcome=outcome)
            value = {"proposal_ref": outcome["proposal_id"], "revision": outcome["revision"],
                     "state": outcome["status"]}
            target = "memory-proposal:" + outcome["proposal_id"]
            result = succeeded(method, value)
        else:
            await _verify_review(db, root_session_id=run.operator_session_id, outcome=outcome)
            value = {"record_ref": outcome["accepted_memory_id"] or outcome["proposal_id"],
                     "receipt_ref": outcome["audit_event_id"]}
            target = "memory-proposal:" + outcome["proposal_id"]
            result = succeeded(method, value)
        # Ids, revisions and MACs only: the result holds no private text, so a
        # plain digest seals it and a key outage can never block a deletion.
        result_digest = _digest(result)
        context["result"] = {"result_digest": result_digest, "projection": value, "outcome": outcome}
        receipt = checkpoint_receipt(RESULT_CHECKPOINT, {"method": method, "result_digest": result_digest,
                                                         "effect_committed": True, "inference": "none"},
                                     run.fencing_token)
        effect_receipts = run.effect_receipts_json
        if target is not None:
            # The job runtime settles a job only on a verified readback receipt. The
            # effect is local and already read back above, so the receipt is
            # resolved (never an unsafe or unknown external effect), as for #1018.
            now = datetime.now(timezone.utc).isoformat()
            readback = {"effect_id": "cordis-memory:" + run.run_identity, "receipt_kind": "readback",
                        "effect_type": "cordis_memory_" + method.split(".")[1].lower(), "status": "succeeded",
                        "target_path": target, "content_sha256": result_digest,
                        "target_digest": result_digest, "verified_at": now, "recorded_at": now,
                        "readback_id": "cordis-memory-readback:" + run.run_identity, "reconciled": True,
                        "reconciliation_status": "resolved", "fencing_token": run.fencing_token,
                        "details": {"verified": True, "inference": "none"}}
            effect_receipts = _append_receipt(effect_receipts, readback, key="effect_id")
        # The composition SQL predicates ride in this CAS, in the effect's writer.
        await cas_run(db, run, checkpoint_context_json=_canonical(context),
                      checkpoint_receipts_json=_append_receipt(run.checkpoint_receipts_json, receipt,
                                                               key="checkpoint_id"),
                      effect_receipts_json=effect_receipts)
        await db.commit()
    # Post-commit: retrieval caches never outlive a committed tombstone or review.
    from src.memory.snapshots import invalidate_bounded_guardian_snapshot_cache
    invalidate_bounded_guardian_snapshot_cache()
    return result


# ---------------------------------------------------------------- completion

async def _sealed_for(jobs, job_id: str) -> dict | None:
    async with jobs._session() as db:
        return _sealed(await jobs._fetch(db, job_id, allow_closed=True))


async def effect_committed(jobs, job_id: str, *, memory_id: str | None = None,
                           proposal_id: str | None = None, task_id: str | None = None,
                           attempt_id: str | None = None) -> bool:
    """Derived, never stored: the effect and its seal commit in one transaction.

    If the job's private context cannot be read, the canonical rows decide
    conservatively: a tombstone on the target memory, a target proposal no
    longer ``proposed`` (admission required it), or a proposal recorded for the
    target ``(task_id, attempt_id)`` counts as committed, so a committed effect
    is never reported as not committed.
    """
    try:
        return await _sealed_for(jobs, job_id) is not None
    except NativeServiceBlocked:
        from src.db.models import MemoryProposal, MemoryProposalStatus, MemoryTombstone
        from sqlmodel import col
        async with jobs._session() as db:
            if memory_id is not None:
                return (await db.execute(select(col(MemoryTombstone.id)).where(
                    col(MemoryTombstone.memory_id) == memory_id))).first() is not None
            if proposal_id is not None:
                status = (await db.execute(select(col(MemoryProposal.status)).where(
                    col(MemoryProposal.proposal_id) == proposal_id))).scalar_one_or_none()
                return status is not None and status != MemoryProposalStatus.proposed
            if task_id is not None and attempt_id is not None:
                return (await db.execute(select(col(MemoryProposal.proposal_id)).where(
                    col(MemoryProposal.source_task_id) == task_id,
                    col(MemoryProposal.source_attempt_id) == attempt_id))).first() is not None
            return False


async def _readback(db, run) -> dict:
    """The canonical rows still show exactly the sealed effect."""
    sealed = _sealed(run)
    if sealed is None or sealed["projection"] is None:
        raise NativeServiceBlocked("native_memory_readback_mismatch")
    method = validate_memory_candidate(read_context(run)["candidate"])["method"]
    if method == FORGET:
        await _verify_tombstone(db, root_session_id=run.operator_session_id, outcome=sealed["outcome"])
    elif method == PROPOSE:
        await _verify_propose(db, root_session_id=run.operator_session_id, outcome=sealed["outcome"])
    else:
        await _verify_review(db, root_session_id=run.operator_session_id, outcome=sealed["outcome"])
    return sealed


async def _verify_propose(db, *, root_session_id: str, outcome: dict) -> None:
    """The proposed or blocked M5 proposal exists in the Root's session at the sealed revision."""
    from src.db.models import MemoryProposal
    row = (await db.execute(select(MemoryProposal).where(MemoryProposal.proposal_id == outcome["proposal_id"])
                            .execution_options(populate_existing=True))).scalars().first()
    if (row is None or row.owner_session_id != root_session_id
            or row.source_task_id != outcome["task_id"]
            or row.source_attempt_id != outcome["attempt_id"]
            or row.status.value != outcome["status"]
            or int(row.revision or 0) != outcome["revision"]):
        raise NativeServiceBlocked("native_memory_readback_mismatch")


async def _verify_review(db, *, root_session_id: str, outcome: dict) -> None:
    """Accept: accepted with the sealed binding and its memory in the Root's
    session. Reject: rejected at the sealed revision."""
    from src.db.models import Memory, MemoryProposal, MemoryProposalStatus
    row = (await db.execute(select(MemoryProposal).where(MemoryProposal.proposal_id == outcome["proposal_id"])
                            .execution_options(populate_existing=True))).scalars().first()
    if row is None or row.owner_session_id != root_session_id:
        raise NativeServiceBlocked("native_memory_readback_mismatch")
    if outcome["action"] == "accept":
        memory = (await db.execute(select(Memory).where(Memory.id == outcome["accepted_memory_id"])
                                   .execution_options(populate_existing=True))).scalars().first()
        binding = _mac(mutation_key(), b"binding", str(row.acceptance_binding_digest or ""))
        if (row.status is not MemoryProposalStatus.accepted or not outcome["accepted_memory_id"]
                or row.accepted_memory_id != outcome["accepted_memory_id"]
                or type(outcome["binding_mac"]) is not str or not hmac.compare_digest(binding, outcome["binding_mac"])
                or memory is None or memory.source_session_id != root_session_id):
            raise NativeServiceBlocked("native_memory_readback_mismatch")
    elif row.status is not MemoryProposalStatus.rejected or int(row.revision or 0) != outcome["revision"]:
        raise NativeServiceBlocked("native_memory_readback_mismatch")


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
    from .bridge import HostBlocked, cordis_host, select_composition_host
    from src.workflows.job_runtime import DurableJobError
    from .service_jobs import _block, _jobs, admit_service_job, claim_service_job, open_invocation
    host = host or select_composition_host(override=cordis_host)
    jobs = _jobs(jobs)
    if str(source_role or "").strip().lower() != "operator":
        raise NativeServiceBlocked("memory_source_role_forbidden")
    require_memory_operator(operator)
    candidate = memory_candidate(method, request, owner_session_id=operator.session_id)
    if method == FORGET:
        target = {"memory_id": candidate["memory_id"]}
        summary = "Memory forgotten through Cordis (irreversible tombstone)"
    elif method == PROPOSE:
        target = {"task_id": candidate["task_id"], "attempt_id": candidate["attempt_id"]}
        summary = "Memory proposal created through Cordis"
    else:
        target = {"proposal_id": candidate["proposal_id"]}
        summary = f"Memory proposal review ({candidate['action']}) applied through Cordis"
    if not host.admitting or host.reviewed is None:
        raise NativeServiceBlocked("native_memory_host_unavailable")
    job, replayed = await admit_service_job(operator=operator, origin_method=method, native_branch="base",
                                            candidate=candidate, idempotency_key=idempotency_key,
                                            reviewed_composition=host.reviewed, jobs=jobs)
    if job["status"] != "accepted":
        # An exact retry reuses original truth; it never re-executes.
        return {"job": job, "replayed": True, "memory_status": MEMORY_STATUS[method],
                "effect_committed": await effect_committed(jobs, job["job_id"], **target)}
    owner, fence = await claim_service_job(job, host=host, jobs=jobs)
    scope = await open_invocation(job_id=job["job_id"], owner=owner, fence=fence, host=host,
                                  admission_replayed=replayed, candidate=candidate, jobs=jobs)
    try:
        result = await host.request_service(method, {REF_FIELDS[method]: job["job_id"]}, original_scope=scope)
        sealed = await _sealed_for(jobs, job["job_id"])
        if result["status"] != "succeeded":
            # A sealed block (a recorded recovery state) must be echoed exactly too.
            if sealed is not None and _digest(result) != sealed["result_digest"]:
                raise NativeServiceBlocked("native_child_result_mismatch")
            raise NativeServiceBlocked(result["reason_code"])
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
            result_summary=summary,
            terminal_authority_check=readback)
    except (NativeServiceBlocked, HostBlocked, DurableJobError) as exc:
        reason = getattr(exc, "reason_code", None) or (
            "native_memory_completion_refused" if isinstance(exc, DurableJobError)
            else "native_memory_execution_blocked")
        await _block(jobs, scope, reason)
        committed = await effect_committed(jobs, job["job_id"], **target)
        if committed and method == FORGET:
            # The tombstone stays (irreversible); its derived vectors still go.
            await _purge_derived_vectors(operator.session_id)
        raise MemoryMutationBlocked(reason, effect_committed=committed) from exc
    # After the terminal transition, so slow store I/O can never push
    # completion past the job's deadline. Its outcome is reported here and in
    # the durable marker on the memory row, not in the job's result digest.
    value = {"job": completed, "result": result, "replayed": False, "memory_status": MEMORY_STATUS[method],
             "effect_committed": True, "outcome": dict(proof["outcome"])}
    if method == FORGET:
        value["derived_vector_purge"] = await _purge_derived_vectors(operator.session_id)
    return value

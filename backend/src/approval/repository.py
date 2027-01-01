"""Persistence for pending approval requests."""

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from sqlalchemy import or_, update
from sqlmodel import select, col

from sqlalchemy.exc import OperationalError

from src.db.engine import bound_lock_wait, get_session, is_database_locked
from src.db.models import ApprovalRequest, Session
from src.db.session_refs import ensure_sessions_exist
from src.utils.clock import get_clock
from src.approval.runtime import (
    _CAPABILITY_APPROVAL_KEY,
    _approval_repository_proof_bytes,
    _seal_capability_approval,
)
from src.conversation.identity import (
    ConversationIdentityError,
    build_conversation_identity,
    validate_attachment_refs,
)


_DEFAULT_PENDING_TTL_SECONDS = 5 * 60.0


def _approval_expiry(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None


def _approval_timestamp(value: object) -> str | None:
    """Publish SQLite's naive UTC timestamps with explicit UTC authority."""
    parsed = _approval_expiry(value)
    return parsed.isoformat() if parsed is not None else None


def _approval_is_expired(value: object, *, now: datetime | None = None) -> bool:
    """Treat malformed or elapsed approval expiry as unusable."""
    if value is None:
        return False
    expiry = _approval_expiry(value)
    if expiry is None:
        return True
    current = now or get_clock().now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return expiry <= current


def _bounded_pending_expiry(value: object, *, now: datetime) -> datetime:
    """Return a finite, future expiry for a pending approval row."""
    default_expiry = now + timedelta(seconds=_DEFAULT_PENDING_TTL_SECONDS)
    expiry = _approval_expiry(value)
    if expiry is None or expiry <= now:
        return default_expiry
    return min(expiry, default_expiry)


def _pending_is_expired(value: object, *, now: datetime) -> bool:
    """Pending approvals must always have a usable finite decision window."""
    return value is None or _approval_is_expired(value, now=now)


def _pending_approval_matches_identity(
    request: ApprovalRequest,
    *,
    conversation_id: str | None,
    owner_principal_id: str | None,
    owner_operator_session_id: str | None,
) -> bool:
    """Match a pending row without allowing a legacy row to shadow it.

    ``get_or_create_pending`` historically selected the newest row before
    checking its owner.  That made an ownerless legacy row win over a newer
    row requested by an authenticated operator.  Treat every owner binding as
    part of the lookup key and require the canonical conversation on rows
    that can be reused.
    """
    expected_conversation = str(conversation_id or "").strip()
    if not expected_conversation:
        return False
    actual_conversation = str(
        getattr(request, "conversation_id", None)
        or _approval_detail_value(
            _approval_details(request),
            "conversation_id",
            "approval_conversation_id",
        )
        or ""
    ).strip()
    if actual_conversation != expected_conversation:
        return False

    details = _approval_details(request)
    actual_owner = str(
        getattr(request, "owner_principal_id", None)
        or _approval_detail_value(
            details,
            "owner_principal_id",
            "approval_owner_principal_id",
        )
        or ""
    ).strip()
    actual_operator_session = str(
        getattr(request, "operator_session_id", None)
        or _approval_detail_value(
            details,
            "operator_session_id",
            "approval_owner_operator_session_id",
            "approval_owner_auth_session_id",
            "approval_owner_session_id",
        )
        or ""
    ).strip()
    expected_owner = str(owner_principal_id or "").strip()
    expected_operator_session = str(owner_operator_session_id or "").strip()

    # Bound callers may reuse only a row carrying both halves of the same
    # owner identity.  An ownerless legacy row is deliberately not a match.
    if expected_owner or expected_operator_session:
        return bool(
            expected_owner
            and expected_operator_session
            and actual_owner == expected_owner
            and actual_operator_session == expected_operator_session
        )

    # An unbound caller can reuse only an explicitly unbound row.  This keeps
    # a bound operator's approval from being selected by an ambient request.
    return not actual_owner and not actual_operator_session


def _approval_attachment_refs(request: ApprovalRequest) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(request.attachment_refs_json or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    try:
        return validate_attachment_refs(
            parsed,
            owner_principal_id=request.owner_principal_id,
        )
    except ConversationIdentityError:
        return []


def _validated_approval_attachment_refs(request: ApprovalRequest) -> list[dict[str, Any]]:
    """Revalidate persisted attachment receipts at the point of execution.

    Approval rows deliberately retain only signed receipt metadata.  A row can
    outlive that receipt, so read-time redaction is insufficient for an effect
    path: every execution must prove that each stored handoff is still valid.
    """
    try:
        parsed = json.loads(request.attachment_refs_json or "[]")
    except (TypeError, ValueError) as exc:
        raise ConversationIdentityError(
            "attachment_reference_invalid",
            "Stored approval attachment references are invalid.",
        ) from exc
    if not isinstance(parsed, list):
        raise ConversationIdentityError(
            "attachment_reference_invalid",
            "Stored approval attachment references are invalid.",
        )
    return validate_attachment_refs(
        parsed,
        owner_principal_id=request.owner_principal_id,
    )


async def _expire_approval_for_attachment_failure_in_session(
    db: Any,
    request: ApprovalRequest,
    *,
    now: datetime,
    error: ConversationIdentityError,
) -> None:
    """Fence an approved row using the caller's already-owned session."""
    try:
        details = json.loads(request.details_json) if request.details_json else {}
    except (TypeError, ValueError):
        details = {}
    if not isinstance(details, dict):
        details = {}
    details["attachment_refs"] = []
    details["attachment_refs_status"] = (
        "expired" if error.code == "attachment_receipt_expired" else "unavailable"
    )
    await db.execute(
        update(ApprovalRequest)
        .execution_options(synchronize_session=False)
        .where(
            ApprovalRequest.id == request.id,
            ApprovalRequest.status == "approved",
        )
        .values(
            status="expired",
            resolved_at=now,
            attachment_refs_json="[]",
            details_json=json.dumps(details, sort_keys=True),
        )
    )


async def _expire_approval_for_attachment_failure(
    request: ApprovalRequest,
    *,
    now: datetime,
    error: ConversationIdentityError,
) -> None:
    """Fence an approved row in a transaction independent of resume state.

    Durable resume callers may be inside a transaction that intentionally
    rolls back after this method returns ``None``.  Re-read and commit the
    quarantine in its own session so the fail-closed expiry and redaction
    survive that caller error.
    """
    async with get_session() as quarantine_db:
        persisted = (
            await quarantine_db.execute(
                select(ApprovalRequest).where(ApprovalRequest.id == request.id)
            )
        ).scalars().first()
        if persisted is None or persisted.status != "approved":
            return
        await _expire_approval_for_attachment_failure_in_session(
            quarantine_db,
            persisted,
            now=now,
            error=error,
        )


def fingerprint_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    approval_context: dict[str, Any] | None = None,
) -> str:
    """Build a stable fingerprint for a tool invocation."""
    fingerprint_payload: dict[str, Any] = {
        "tool_name": tool_name,
        "arguments": arguments,
    }
    if isinstance(approval_context, dict) and approval_context:
        fingerprint_payload["approval_context"] = approval_context
    payload = json.dumps(fingerprint_payload, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _approval_belongs_to_operator_session(
    request: ApprovalRequest,
    owner_operator_session_id: str,
) -> bool:
    """Check the explicit operator-session owner binding on an approval.

    Old rows used ``session_id`` for both conversation and authentication
    scope.  They are accepted only when those values are exactly the same;
    an ambiguous conversation-only row therefore fails closed.
    """
    owner_operator_session_id = str(owner_operator_session_id or "").strip()
    if not owner_operator_session_id:
        return False
    try:
        details_json = getattr(request, "details_json", None)
        details = json.loads(details_json) if details_json else {}
    except (TypeError, ValueError):
        details = {}
    if not isinstance(details, dict):
        details = {}
    explicit_owner = str(
        details.get("approval_owner_operator_session_id")
        or details.get("approval_owner_auth_session_id")
        or getattr(request, "operator_session_id", None)
        or ""
    ).strip()
    if explicit_owner:
        return explicit_owner == owner_operator_session_id

    # ``approval_owner_session_id`` is the pre-migration field.  Its meaning
    # was ambiguous, so only preserve rows where it is also the persisted
    # repository session id (the old auth-session-only route).
    legacy_owner = str(details.get("approval_owner_session_id") or "").strip()
    return bool(legacy_owner) and legacy_owner == owner_operator_session_id and (
        getattr(request, "session_id", None) == owner_operator_session_id
    )


_APPROVAL_BINDING_FIELDS: dict[str, tuple[str, ...]] = {
    "workflow_id": (
        "workflow_id",
        "workflow_run_identity",
        "run_identity",
        "workflow_run_id",
        "durable_job_id",
        "job_id",
    ),
    "goal_id": ("goal_id", "durable_goal_id"),
    "criterion_id": ("criterion_id", "durable_criterion_id"),
    "goal_revision": ("goal_revision", "durable_goal_revision"),
    "plan_revision": ("plan_revision", "durable_plan_revision"),
    "candidate_id": (
        "candidate_id",
        "workflow_candidate_id",
        "durable_candidate_id",
    ),
}


def _approval_details(request: ApprovalRequest) -> dict[str, Any]:
    try:
        details_json = getattr(request, "details_json", None)
        parsed = json.loads(details_json) if details_json else {}
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _approval_detail_value(details: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in details:
            return details[name]
    nested_context = details.get("approval_context")
    if isinstance(nested_context, Mapping):
        for name in names:
            if name in nested_context:
                return nested_context[name]
    return None


def _approval_binding_matches(
    request: ApprovalRequest,
    *,
    session_id: str | None,
    owner_operator_session_id: str | None,
    owner_principal_id: str | None,
    approval_binding: Mapping[str, Any] | None,
) -> bool:
    """Return whether an approved row is the exact caller-owned capability.

    The generic approval APIs are used by tools and extension lifecycle calls,
    so the database query deliberately starts broad enough to find all rows
    with the same fingerprint.  Identity is then checked on every row before
    choosing one.  This prevents a newer row owned by another operator (or a
    duplicate row with a different run binding) from blocking or authorizing
    the current caller.
    """
    expected_session = str(session_id or "").strip()
    expected_operator_session = str(owner_operator_session_id or "").strip()
    expected_principal = str(owner_principal_id or "").strip()
    # Every selection/consumption path is an effect-authority lookup.  A
    # fingerprint and conversation id are not enough to prove who may spend
    # the approval, so ownerless legacy callers fail closed as well.
    if not expected_session or not expected_operator_session or not expected_principal:
        return False

    details = _approval_details(request)
    actual_conversation = str(
        getattr(request, "conversation_id", None)
        or _approval_detail_value(details, "conversation_id", "approval_conversation_id")
        or getattr(request, "session_id", None)
        or ""
    ).strip()
    if actual_conversation != expected_session:
        return False
    actual_principal = str(
        getattr(request, "owner_principal_id", None)
        or _approval_detail_value(
            details,
            "owner_principal_id",
            "approval_owner_principal_id",
        )
        or ""
    ).strip()
    if actual_principal != expected_principal:
        return False
    if not _approval_belongs_to_operator_session(request, expected_operator_session):
        return False

    if not isinstance(approval_binding, Mapping):
        return True
    for expected_name, aliases in _APPROVAL_BINDING_FIELDS.items():
        if expected_name not in approval_binding or approval_binding[expected_name] is None:
            continue
        expected = approval_binding[expected_name]
        if isinstance(expected, str):
            expected = expected.strip()
            if not expected:
                continue
        observed = _approval_detail_value(details, *aliases)
        if observed is None:
            return False
        if expected_name in {"goal_revision", "plan_revision"}:
            if type(expected) is not int or type(observed) is not int:
                return False
        elif isinstance(expected, str):
            observed = str(observed).strip()
        if observed != expected:
            return False
    return True


def _approval_rows(result: Any) -> list[ApprovalRequest]:
    """Materialize every candidate before applying the exact identity filter."""
    scalar_rows = result.scalars()
    all_rows = getattr(scalar_rows, "all", None)
    return list(all_rows()) if callable(all_rows) else []


def _select_exact_approval_rows(
    requests: list[ApprovalRequest],
    *,
    session_id: str | None,
    owner_operator_session_id: str | None,
    owner_principal_id: str | None,
    approval_binding: Mapping[str, Any] | None,
) -> list[ApprovalRequest]:
    return [
        request
        for request in requests
        if _approval_binding_matches(
            request,
            session_id=session_id,
            owner_operator_session_id=owner_operator_session_id,
            owner_principal_id=owner_principal_id,
            approval_binding=approval_binding,
        )
    ]


# #1309 slice 4 & #1683 (ADR-044): a connector send or governed external write
# approval is decided only by a caller that showed the operator the exact
# payload and passes its digest back (no blind approvals).
CONNECTOR_SEND_TOOL = "connector.send"
GOVERNED_WRITE_TOOL = "governed_write.execute"
NODE_INVOKE_TOOL = "node_invoke"
EXACT_PAYLOAD_APPROVAL_TOOLS = frozenset({CONNECTOR_SEND_TOOL, GOVERNED_WRITE_TOOL, NODE_INVOKE_TOOL})
_EXACT_PAYLOAD_APPROVAL_TOOLS = EXACT_PAYLOAD_APPROVAL_TOOLS


def _check_connector_send_decision(row: ApprovalRequest, decision: str, expected_payload_digest: str | None) -> None:
    """Refuse approving an exact-payload send/write/browser action without the exact payload digest."""
    if decision != "approved":
        return
    details = _approval_details(row)
    if (
        row.tool_name not in _EXACT_PAYLOAD_APPROVAL_TOOLS
        and details.get("require_exact_payload_digest") is not True
    ):
        return
    if not isinstance(expected_payload_digest, str) or not expected_payload_digest:
        raise ValueError("connector_send_payload_digest_required")
    bound = details.get("payload_digest")
    if not isinstance(bound, str) or not hmac.compare_digest(bound, expected_payload_digest):
        raise ValueError("connector_send_payload_digest_mismatch")


class ApprovalRepository:
    async def resolve_exact_in_session(
        self, db, approval_id: str, decision: str, *, expected_digest: str,
        expected_payload_digest: str | None = None,
    ) -> ApprovalRequest | None:
        """Resolve the exact inspected approval in the caller's writer transaction.

        The digest covers owner, details, fingerprint, state and expiry. The
        caller authenticates its authority in this same transaction; this
        method never opens a second session or consumes approved authority.
        """
        if decision not in {"approved", "denied"}:
            raise ValueError("Invalid approval decision")
        row = await db.get(ApprovalRequest, approval_id)
        if row is None:
            return None
        if not hmac.compare_digest(approval_decision_digest(row), expected_digest):
            raise ValueError("approval_binding_changed")
        if row.status != "pending":
            return row
        _check_connector_send_decision(row, decision, expected_payload_digest)
        now = get_clock().now(timezone.utc)
        state = "expired" if _approval_is_expired(row.expires_at, now=now) else decision
        transition = await db.execute(update(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id, ApprovalRequest.status == "pending",
                   ApprovalRequest.fingerprint == row.fingerprint,
                   ApprovalRequest.details_json == row.details_json if row.details_json is not None
                   else ApprovalRequest.details_json.is_(None))
            .values(status=state, resolved_at=now)
            .execution_options(synchronize_session=False))
        await db.refresh(row)
        if transition.rowcount != 1:
            raise ValueError("approval_binding_changed")
        return row

    async def consume_exact_in_session(
        self, db, approval_id: str, *, tool_name: str, fingerprint: str, owner_principal_id: str,
        operator_session_id: str, conversation_id: str | None = None,
    ) -> bool:
        """Spend one exact approved request (one use) in the caller's writer transaction.

        The caller admits the approved work in this same transaction (#1309,
        connector sends), so a refusal later in it rolls the consumption back
        and the approval stays approved. The conditional approved -> consumed
        update is the one-use fence, as in ``consume_approved``. Returns False
        when the row is not that exact, current, approved request.
        """
        now = get_clock().now(timezone.utc)
        conditions = [
            ApprovalRequest.id == approval_id,
            ApprovalRequest.status == "approved",
            ApprovalRequest.tool_name == tool_name,
            ApprovalRequest.fingerprint == fingerprint,
            ApprovalRequest.owner_principal_id == owner_principal_id,
            ApprovalRequest.operator_session_id == operator_session_id,
            or_(ApprovalRequest.expires_at.is_(None), ApprovalRequest.expires_at > now),
        ]
        if conversation_id is not None:
            conditions.append(ApprovalRequest.conversation_id == conversation_id)
        consumed = await db.execute(
            update(ApprovalRequest)
            .execution_options(synchronize_session=False)
            .where(*conditions)
            .values(status="consumed", resolved_at=now)
        )
        return consumed.rowcount == 1

    async def resolve_exact(self, approval_id: str, decision: str, *, expected_digest: str,
                            owner_principal_id: str, operator_session_id: str,
                            expected_payload_digest: str | None = None):
        from src.work_board.repository import _begin_sqlite_immediate
        from src.auth.service import authenticate_principal, AuthFailure
        async with get_session() as db:
            await _begin_sqlite_immediate(db)
            try:
                operator = await authenticate_principal(owner_principal_id, db=db)
            except AuthFailure as exc:
                raise ValueError("approval_authority_changed") from exc
            if operator.session_id != operator_session_id:
                raise ValueError("approval_authority_changed")
            row = await self.resolve_exact_in_session(db, approval_id, decision,
                                                     expected_digest=expected_digest,
                                                     expected_payload_digest=expected_payload_digest)
            if row is not None:
                db.expunge(row)
            return row

    async def get(self, approval_id: str) -> ApprovalRequest | None:
        """Fetch an approval without resolving it."""

        async with get_session() as db:
            result = await db.execute(
                select(ApprovalRequest).where(ApprovalRequest.id == approval_id)
            )
            request = result.scalars().first()
            if request is not None:
                db.expunge(request)
            return request

    async def update_pending_details(
        self,
        approval_id: str,
        *,
        owner_principal_id: str,
        operator_session_id: str,
        updates: Mapping[str, Any],
    ) -> ApprovalRequest | None:
        """Add server-derived binding fields to one still-pending approval.

        Native workflows create their durable job before the approval row so
        the inspected workspace is part of the request.  Once the row id is
        known, this owner-bound update records the exact job/authority digest
        that the durable resume CAS will require.
        """
        if not approval_id or not owner_principal_id or not operator_session_id:
            return None
        async with get_session() as db:
            result = await db.execute(
                select(ApprovalRequest).where(
                    ApprovalRequest.id == approval_id,
                    ApprovalRequest.status == "pending",
                    ApprovalRequest.owner_principal_id == owner_principal_id,
                    ApprovalRequest.operator_session_id == operator_session_id,
                )
            )
            request = result.scalars().first()
            if request is None:
                return None
            try:
                parsed = json.loads(request.details_json) if request.details_json else {}
            except (TypeError, ValueError):
                parsed = {}
            details = dict(parsed) if isinstance(parsed, Mapping) else {}
            details.update({str(key): value for key, value in dict(updates).items()})
            request.details_json = json.dumps(details, sort_keys=True)
            db.add(request)
            await db.flush()
            db.expunge(request)
            return request

    async def attach_general_task_wait_binding_in_session(
        self, db, approval_id: str, *, owner_principal_id: str,
        operator_session_id: str, runtime_owner: str, binding: Mapping[str, Any],
        tool_name: str, approval_context: Mapping[str, Any],
        original_input_digest: str, verify_current,
    ) -> ApprovalRequest | None:
        """Attach display/recovery metadata without changing approved scope.

        A fast operator decision may precede the task's no-contact checkpoint.
        The exact unconsumed row may already be approved; its fingerprint,
        arguments and approval context remain immutable. This transaction
        neither consumes approval nor claims that a durable wait exists.
        """
        from src.db.models import WorkflowRunState
        from src.workflows.job_runtime import _assert_canonical_goal_fence
        from src.auth.service import authenticate_principal
        exact = dict(binding)
        now = get_clock().now(timezone.utc)
        request = await db.get(ApprovalRequest, approval_id)
        run = await db.scalar(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == exact.get("job_id")))
        if request is None or run is None:
            return None
        try:
            details = json.loads(request.details_json or "{}")
        except (TypeError, ValueError):
            return None
        if (not isinstance(details, dict) or request.status not in {"pending", "approved"}
            or _pending_is_expired(request.expires_at, now=now)
            or request.owner_principal_id != owner_principal_id
            or request.operator_session_id != operator_session_id
            or request.session_id != operator_session_id
            or request.tool_name != tool_name or request.fingerprint != exact.get("fingerprint")
            or details.get("approval_context") != dict(approval_context)
            or approval_context.get("workflow_run_identity") != run.run_identity
            or run.job_kind != "agent.task.v1" or run.status != "running"
            or run.parent_job_id is not None or run.root_run_identity != run.run_identity
            or run.owner_kind != "user" or run.owner_principal_id != owner_principal_id
            or run.operator_session_id != operator_session_id or run.session_id != operator_session_id
            or run.lease_owner != runtime_owner or run.fencing_token != exact.get("fence")
            or _pending_is_expired(run.lease_expires_at, now=now)
            or _pending_is_expired(run.deadline_at, now=now)
            or run.input_digest != original_input_digest
            or run.authority_digest != exact.get("authority_digest")
            or _approval_expiry(run.deadline_at) != _approval_expiry(exact.get("deadline_at"))):
            return None
        operator = await authenticate_principal(owner_principal_id, db=db)
        from src.security.trust_contract import AuthorityGrant
        if (operator.session_id != operator_session_id
            or AuthorityGrant.CAPABILITY_EXECUTE not in operator.principal.grants):
            return None
        await _assert_canonical_goal_fence(db, goal_id=run.goal_id,
            goal_revision=run.goal_revision, owner_kind=run.owner_kind,
            owner_principal_id=owner_principal_id, session_id=operator_session_id,
            authority=run.declared_authority_json)
        await verify_current(db, run)
        scope = {"workflow_run_identity": run.run_identity,
            "goal_id": run.goal_id, "goal_revision": run.goal_revision}
        updates = {"scope": scope, "general_task_step_id": exact["step_id"],
            "general_task_wait_binding": exact}
        # Repeated attachment is exact-only; approved data cannot be
        # rebound to a different input, deadline, root or descriptor.
        if any(key in details and details[key] != value for key, value in updates.items()):
            return None
        prior_details = request.details_json
        details.update(updates)
        mutation = await db.execute(update(ApprovalRequest).where(
            ApprovalRequest.id == approval_id,
            ApprovalRequest.status == request.status,
            ApprovalRequest.fingerprint == request.fingerprint,
            ApprovalRequest.resolved_at == request.resolved_at,
            ApprovalRequest.details_json == prior_details if prior_details is not None
            else ApprovalRequest.details_json.is_(None),
        ).values(details_json=json.dumps(details, sort_keys=True))
            .execution_options(synchronize_session=False))
        if mutation.rowcount != 1:
            return None
        await db.refresh(request)
        db.expunge(request)
        return request

    async def attach_general_task_native_child_wait_binding_in_session(
        self, db, approval_id: str, *, binding, tool_name: str,
        approval_context: Mapping[str, Any],
    ) -> ApprovalRequest | None:
        """Attach the fixed child wait without changing approval authority."""
        from src.db.models import WorkflowRunState
        from src.work_board.contracts import GeneralTaskApprovalTransitionV1
        from src.workflows.general_task_guard import child_binding, read_manifest, _protected_payload, approval_checkpoint_id
        from src.workflows.job_runtime import _assert_canonical_goal_fence, _digest
        from src.auth.service import authenticate_principal
        from src.security.trust_contract import AuthorityGrant
        if type(binding) is not GeneralTaskApprovalTransitionV1 or binding.phase != "approval_wait":
            return None
        original = binding.original_binding
        run = await db.scalar(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == original.invocation_id).execution_options(populate_existing=True))
        parent = await db.scalar(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == original.parent_job_id).execution_options(populate_existing=True))
        request = await db.get(ApprovalRequest, approval_id)
        if run is None or parent is None or request is None:
            return None
        now = get_clock().now(timezone.utc)
        try:
            details = json.loads(request.details_json or "{}")
            manifest = read_manifest(parent)
            if (child_binding(run) != original or run.status != "paused"
                or run.failure_reason != "general_task_approval_required"
                or run.lease_owner or run.lease_expires_at or run.attempt_count != 1
                or run.fencing_token != binding.waiting_child_fence
                or parent.status != "paused" or parent.failure_reason != "general_task_approval_required"
                or manifest.phase != "approval_wait" or manifest.phase_digest != binding.phase_digest
                or manifest.task_revision != binding.task_revision
                or _protected_payload(parent, approval_checkpoint_id(original), GeneralTaskApprovalTransitionV1) != binding
                or request.id != binding.approval_id or request.status not in {"pending", "approved"}
                or _pending_is_expired(request.expires_at, now=now)
                or _pending_is_expired(run.deadline_at, now=now)
                or request.owner_principal_id != original.owner_principal_id
                or request.operator_session_id != original.original_root_id
                or request.session_id != original.original_root_id
                or request.tool_name != tool_name or request.fingerprint != binding.approval_fingerprint
                or not isinstance(details, dict) or details.get("approval_context") != dict(approval_context)
                or _digest(dict(approval_context)) != binding.approval_context_digest
                or approval_context.get("workflow_run_identity") != run.run_identity):
                return None
            operator = await authenticate_principal(original.owner_principal_id, db=db)
            if (operator.session_id != original.original_root_id
                or AuthorityGrant.CAPABILITY_EXECUTE not in operator.principal.grants):
                return None
            await _assert_canonical_goal_fence(db, goal_id=run.goal_id, goal_revision=run.goal_revision,
                owner_kind=run.owner_kind, owner_principal_id=run.owner_principal_id,
                session_id=run.session_id, authority=run.declared_authority_json)
        except (KeyError, TypeError, ValueError):
            return None
        updates = {"scope": {"workflow_run_identity": run.run_identity,
            "goal_id": run.goal_id, "goal_revision": run.goal_revision},
            "general_task_step_id": original.step_id,
            "general_task_wait_binding": binding.model_dump(mode="json")}
        if any(key in details and details[key] != value for key, value in updates.items()):
            return None
        prior = request.details_json
        details.update(updates)
        changed = await db.execute(update(ApprovalRequest).where(
            ApprovalRequest.id == approval_id, ApprovalRequest.status == request.status,
            ApprovalRequest.fingerprint == request.fingerprint,
            ApprovalRequest.resolved_at == request.resolved_at,
            ApprovalRequest.details_json == prior if prior is not None else ApprovalRequest.details_json.is_(None),
        ).values(details_json=json.dumps(details, sort_keys=True, separators=(",", ":")))
            .execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            return None
        await db.refresh(request)
        from src.workflows.general_task_guard import verify_native_approval_transition
        await verify_native_approval_transition(db, run, parent)
        return request

    async def get_or_create_pending(
        self,
        *,
        session_id: str | None,
        tool_name: str,
        risk_level: str,
        summary: str,
        fingerprint: str,
        details: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> ApprovalRequest:
        details = dict(details or {})
        canonical_session_id = str(session_id or "").strip() or None
        supplied_conversation_id = str(
            details.get("conversation_id")
            or details.get("approval_conversation_id")
            or canonical_session_id
            or ""
        ).strip() or None
        if supplied_conversation_id != canonical_session_id:
            raise ConversationIdentityError(
                "conversation_session_mismatch",
                "Approval conversation identity must equal its session id.",
            )
        supplied_owner = str(
            details.get("owner_principal_id")
            or details.get("approval_owner_principal_id")
            or ""
        ).strip() or None
        supplied_operator_session = str(
            details.get("operator_session_id")
            or details.get("approval_owner_operator_session_id")
            or details.get("approval_owner_auth_session_id")
            or ""
        ).strip() or None
        attachment_value = details.get("attachment_refs", details.get("attachments"))
        if ("attachment_refs" in details or "attachments" in details) and attachment_value:
            if supplied_owner is None:
                raise ConversationIdentityError(
                    "conversation_owner_missing",
                    "Attachment approval metadata requires an owner principal.",
                )
            safe_attachment_refs = validate_attachment_refs(
                attachment_value,
                owner_principal_id=supplied_owner,
            )
        else:
            safe_attachment_refs = []
        if "attachment_refs" in details or "attachments" in details:
            details["attachment_refs"] = safe_attachment_refs
            details.pop("attachments", None)
        pending_now = get_clock().now(timezone.utc)
        pending_expires_at = _bounded_pending_expiry(
            details.get("expires_at", details.get("approval_expires_at")),
            now=pending_now,
        )
        details["expires_at"] = pending_expires_at.timestamp()
        if "approval_expires_at" in details:
            details["approval_expires_at"] = pending_expires_at.timestamp()
        channel = str(details.get("channel") or "web").strip()
        transport = str(details.get("transport") or "rest").strip()
        identity = build_conversation_identity(
            conversation_id=canonical_session_id,
            thread_id=details.get("thread_id") or canonical_session_id,
            owner_principal_id=supplied_owner or "ambient",
            operator_session_id=supplied_operator_session,
            device_id=details.get("device_id"),
            channel=channel,
            transport=transport,
            correlation_id=details.get("correlation_id") or f"approval:{fingerprint}",
            causation_id=details.get("causation_id"),
            require_owner=False,
        )

        async with get_session() as db:
            existing = await db.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.session_id == canonical_session_id)
                .where(ApprovalRequest.tool_name == tool_name)
                .where(ApprovalRequest.fingerprint == fingerprint)
                .where(ApprovalRequest.status == "pending")
                .order_by(col(ApprovalRequest.created_at).desc())
            )
            pending_rows = _approval_rows(existing)
            matching_rows = [
                request
                for request in pending_rows
                if _pending_approval_matches_identity(
                    request,
                    conversation_id=canonical_session_id,
                    owner_principal_id=supplied_owner,
                    owner_operator_session_id=supplied_operator_session,
                )
            ]
            current_rows = [
                request
                for request in matching_rows
                if not _pending_is_expired(request.expires_at, now=pending_now)
            ]
            if len(current_rows) > 1:
                raise ConversationIdentityError(
                    "approval_ambiguous",
                    "Multiple pending approvals match the same operator identity.",
                )
            if current_rows:
                request = current_rows[0]
                db.expunge(request)
                return request
            # Expire matching stale rows atomically before creating a new
            # bounded request.  Rows belonging to another owner remain
            # untouched and cannot shadow the request being created.
            for request in matching_rows:
                await db.execute(
                    update(ApprovalRequest)
                    .execution_options(synchronize_session=False)
                    .where(
                        ApprovalRequest.id == request.id,
                        ApprovalRequest.status == "pending",
                    )
                    .values(status="expired", resolved_at=pending_now)
                )

            safe_request_id = str(request_id or "").strip() or None
            if safe_request_id is not None and (
                len(safe_request_id) > 256 or any(ord(character) < 32 for character in safe_request_id)
            ):
                raise ValueError("request_id is not a bounded approval identity")
            request_fields = {
                "session_id": canonical_session_id,
                "conversation_id": identity.conversation_id or None,
                "thread_id": identity.thread_id or None,
                "owner_principal_id": supplied_owner,
                "operator_session_id": supplied_operator_session,
                "device_id": identity.device_id,
                "channel": identity.channel,
                "transport": identity.transport,
                "correlation_id": identity.correlation_id,
                "causation_id": identity.causation_id,
                "attachment_refs_json": json.dumps(safe_attachment_refs, sort_keys=True),
                "challenge": (str(details.get("challenge") or "").strip() or None),
                "action": (str(details.get("action") or "").strip() or None),
                "expires_at": pending_expires_at,
                "tool_name": tool_name,
                "risk_level": risk_level,
                "status": "pending",
                "fingerprint": fingerprint,
                "summary": summary,
                "details_json": json.dumps(details) if details else None,
            }
            if safe_request_id is not None:
                request_fields["id"] = safe_request_id
            request = ApprovalRequest(**request_fields)
            # The row id is part of the durable approval binding.  Persist it
            # in the server-owned details so a later resume can compare the
            # selected row with the job authority instead of trusting a
            # caller-supplied id alone.
            details["approval_id"] = str(request.id)
            details["durable_approval_id"] = str(request.id)
            request.details_json = json.dumps(details, sort_keys=True)
            await ensure_sessions_exist(db, [canonical_session_id])
            if canonical_session_id and supplied_owner:
                session_result = await db.execute(
                    select(Session).where(Session.id == canonical_session_id)
                )
                session = session_result.scalar_one_or_none()
                if session is None:
                    raise ConversationIdentityError(
                        "conversation_session_not_found",
                        "The approval conversation session was not found.",
                    )
                if session.owner_principal_id not in (None, supplied_owner):
                    raise ConversationIdentityError(
                        "conversation_owner_mismatch",
                        "Approval conversation belongs to another operator.",
                    )
                if session.owner_principal_id is None:
                    session.owner_principal_id = supplied_owner
                    db.add(session)
            db.add(request)
            await db.flush()
            db.expunge(request)
            return request

    async def resolve(self, approval_id: str, decision: str, *,
                      expected_payload_digest: str | None = None) -> ApprovalRequest | None:
        async with get_session() as db:
            result = await db.execute(
                select(ApprovalRequest).where(ApprovalRequest.id == approval_id)
            )
            request = result.scalars().first()
            if request is None:
                return None
            if request.status != "pending":
                db.expunge(request)
                return request
            _check_connector_send_decision(request, decision, expected_payload_digest)
            now = get_clock().now(timezone.utc)
            if _approval_is_expired(request.expires_at, now=now):
                transition = await db.execute(
                    update(ApprovalRequest)
                    .execution_options(synchronize_session=False)
                    .where(
                        ApprovalRequest.id == approval_id,
                        ApprovalRequest.status == "pending",
                    )
                    .values(status="expired", resolved_at=now)
                )
                if transition.rowcount == 1:
                    await db.refresh(request)
                db.expunge(request)
                return request

            # CAS prevents two decision callers from both resolving the same
            # pending row after a race or process restart.
            transition = await db.execute(
                update(ApprovalRequest)
                .execution_options(synchronize_session=False)
                .where(
                    ApprovalRequest.id == approval_id,
                    ApprovalRequest.status == "pending",
                    or_(ApprovalRequest.expires_at.is_(None), ApprovalRequest.expires_at > now),
                )
                .values(status=decision, resolved_at=now)
            )
            if transition.rowcount != 1:
                await db.refresh(request)
                db.expunge(request)
                return request
            await db.refresh(request)
            db.expunge(request)
            return request

    async def revoke_unconsumed(self, approval_id: str, *, expected_revision: int,
            owner_principal_id: str, operator_session_id: str) -> str:
        """CAS against consume; a spent receipt cannot claim effect undo."""
        async with get_session() as db:
            row = await db.get(ApprovalRequest, approval_id)
            if row is None or row.owner_principal_id != owner_principal_id or row.operator_session_id != operator_session_id:
                raise LookupError("approval_not_found")
            if row.status == "consumed":
                return "already_consumed"
            if approval_state_revision(row) != expected_revision or row.status not in {"pending", "approved"}:
                raise ValueError("approval_revision_stale")
            mutation = await db.execute(update(ApprovalRequest).where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.owner_principal_id == owner_principal_id,
                ApprovalRequest.operator_session_id == operator_session_id,
                ApprovalRequest.fingerprint == row.fingerprint,
                ApprovalRequest.status == row.status,
                ApprovalRequest.resolved_at == row.resolved_at,
            ).values(status="denied", resolved_at=get_clock().now(timezone.utc)).execution_options(synchronize_session=False))
            if mutation.rowcount != 1:
                await db.refresh(row)
                if row.status == "consumed":
                    return "already_consumed"
                raise ValueError("approval_revision_stale")
            return "revoked"

    async def merge_details(self, approval_id: str, details: dict[str, Any]) -> ApprovalRequest | None:
        """Merge additional metadata into an existing approval request."""
        async with get_session() as db:
            result = await db.execute(
                select(ApprovalRequest).where(ApprovalRequest.id == approval_id)
            )
            request = result.scalars().first()
            if request is None:
                return None

            details = dict(details)
            if "attachment_refs" in details or "attachments" in details:
                raw_attachment_refs = details.get("attachment_refs", details.get("attachments"))
                owner_principal_id = str(request.owner_principal_id or "").strip() or None
                if raw_attachment_refs:
                    if owner_principal_id is None:
                        raise ConversationIdentityError(
                            "conversation_owner_missing",
                            "Attachment approval metadata requires an owner principal.",
                        )
                    details["attachment_refs"] = validate_attachment_refs(
                        raw_attachment_refs,
                        owner_principal_id=owner_principal_id,
                    )
                else:
                    details["attachment_refs"] = []
                details.pop("attachments", None)
            existing = json.loads(request.details_json) if request.details_json else {}
            if not isinstance(existing, dict):
                existing = {}
            existing.update(details)
            request.details_json = json.dumps(existing)
            db.add(request)
            await db.flush()
            db.expunge(request)
            return request

    async def consume_approved(
        self,
        *,
        session_id: str | None,
        tool_name: str,
        fingerprint: str,
        owner_operator_session_id: str | None = None,
        owner_principal_id: str | None = None,
        approval_binding: Mapping[str, Any] | None = None,
        approval_id: str | None = None,
        admit: Callable[[], None] | None = None,
    ) -> dict[str, Any] | bool | None:
        """Consume one exact approved request (one use).

        ``admit`` (optional, synchronous) is the capability admission of the
        approved work (#1331): it runs inside this transaction after its last
        await and before the approved -> consumed update; raising refuses with
        the approval still approved and unconsumed.
        """
        async with get_session() as db:
            query = (
                select(ApprovalRequest)
                .where(ApprovalRequest.session_id == session_id)
                .where(ApprovalRequest.tool_name == tool_name)
                .where(ApprovalRequest.fingerprint == fingerprint)
                .where(ApprovalRequest.status == "approved")
            )
            if approval_id is not None:
                query = query.where(ApprovalRequest.id == approval_id)
            else:
                query = query.order_by(col(ApprovalRequest.created_at).desc())
            result = await db.execute(query)
            raw_requests = _approval_rows(result)
            requests = _select_exact_approval_rows(
                raw_requests,
                session_id=session_id,
                owner_operator_session_id=owner_operator_session_id,
                owner_principal_id=owner_principal_id,
                approval_binding=approval_binding,
            )
            now = get_clock().now(timezone.utc)
            current_requests: list[ApprovalRequest] = []
            for candidate in requests:
                if _approval_is_expired(candidate.expires_at, now=now):
                    await db.execute(
                        update(ApprovalRequest)
                        .execution_options(synchronize_session=False)
                        .where(
                            ApprovalRequest.id == candidate.id,
                            ApprovalRequest.status == "approved",
                        )
                        .values(status="expired", resolved_at=now)
                    )
                    continue
                current_requests.append(candidate)
            # Ambiguous approvals are never resolved by recency.  A caller can
            # retry after an operator explicitly fences the duplicate rows.
            if len(current_requests) != 1:
                return False
            request = current_requests[0]
            try:
                _validated_approval_attachment_refs(request)
            except ConversationIdentityError as exc:
                await _expire_approval_for_attachment_failure_in_session(
                    db,
                    request,
                    now=now,
                    error=exc,
                )
                return False
            if _approval_is_expired(request.expires_at, now=now):
                await db.execute(
                    update(ApprovalRequest)
                    .execution_options(synchronize_session=False)
                    .where(
                        ApprovalRequest.id == request.id,
                        ApprovalRequest.status == "approved",
                    )
                    .values(status="expired", resolved_at=now)
                )
                return False
            if admit is not None:
                admit()
            # Conditional update is the one-use fence. A concurrent caller
            # sees rowcount zero and cannot replay the approved action.
            consumed = await db.execute(
                update(ApprovalRequest)
                .execution_options(synchronize_session=False)
                .where(
                    ApprovalRequest.id == request.id,
                    ApprovalRequest.status == "approved",
                    or_(ApprovalRequest.expires_at.is_(None), ApprovalRequest.expires_at > now),
                )
                .values(status="consumed", resolved_at=now)
            )
            if consumed.rowcount != 1:
                return None
            details: dict[str, Any]
            try:
                parsed_details = json.loads(request.details_json) if request.details_json else {}
            except (TypeError, ValueError):
                parsed_details = {}
            details = dict(parsed_details) if isinstance(parsed_details, Mapping) else {}
            binding_payload = {
                "approval_id": str(request.id),
                "status": "consumed",
                "session_id": str(request.session_id or ""),
                # Native service jobs use the authenticated operator's
                # session as the approval row's conversation/session, while
                # the effect still executes under the service job session.
                # Keep both identities in the signed binding so the host can
                # verify the split instead of treating the approver as the
                # effect owner.
                "execution_session_id": str(
                    details.get("approval_execution_session_id")
                    or request.session_id
                    or ""
                ),
                "execution_owner_principal_id": str(
                    details.get("approval_execution_owner_principal_id")
                    or ""
                ),
                "approval_operator_principal_id": str(
                    details.get("approval_operator_principal_id")
                    or owner_principal_id
                    or ""
                ),
                "tool_name": str(request.tool_name),
                "fingerprint": str(request.fingerprint),
                "owner_operator_session_id": str(owner_operator_session_id or ""),
                "approval_expires_at": details.get("approval_expires_at"),
                "approval_context": (
                    dict(details["approval_context"])
                    if isinstance(details.get("approval_context"), Mapping)
                    else None
                ),
                "approval_resolved_at": now.isoformat(),
                "consumed_at": now.isoformat(),
            }
            repository_proof = hmac.new(
                _CAPABILITY_APPROVAL_KEY,
                _approval_repository_proof_bytes(binding_payload),
                hashlib.sha256,
            ).hexdigest()
            sealed = _seal_capability_approval(
                binding_payload,
                repository_proof=repository_proof,
            )
            return sealed

    async def consume_approved_for_resume(
        self,
        *,
        approval_id: str,
        owner_operator_session_id: str,
        operator_principal_id: str,
        job_id: str,
        owner_kind: str,
        owner_principal_id: str,
        service_id: str | None,
        approval_owner_principal_id: str | None = None,
        authority_digest: str,
        goal_id: str | None,
        goal_revision: int | None,
        plan_revision: int | None,
        capability_version: str,
        budget_digest: str,
        expires_at: float,
        session_id: str | None = None,
        conversation_id: str | None = None,
        criterion_id: str | None = None,
        candidate_id: str | None = None,
        db: Any | None = None,
    ) -> dict[str, Any] | None:
        """Consume one current, authenticated approval for durable resume.

        The durable resume route must use the actual ``ApprovalRequest`` row.
        Caller-supplied approval fields are only a proposed binding; every
        immutable job/authority field is compared with the typed details that
        were persisted on that row before the conditional approved->consumed
        write.  Missing durable fields fail closed instead of becoming a
        synthetic approval mapping.
        """
        if db is None:
            async with get_session() as session:
                return await self._consume_approved_for_resume_in_session(
                    session,
                    quarantine_in_separate_session=False,
                    approval_id=approval_id,
                    owner_operator_session_id=owner_operator_session_id,
                    operator_principal_id=operator_principal_id,
                    job_id=job_id,
                    owner_kind=owner_kind,
                    owner_principal_id=owner_principal_id,
                    service_id=service_id,
                    approval_owner_principal_id=approval_owner_principal_id,
                    authority_digest=authority_digest,
                    goal_id=goal_id,
                    goal_revision=goal_revision,
                    plan_revision=plan_revision,
                    capability_version=capability_version,
                    budget_digest=budget_digest,
                    expires_at=expires_at,
                    session_id=session_id,
                    conversation_id=conversation_id,
                    criterion_id=criterion_id,
                    candidate_id=candidate_id,
                )
        return await self._consume_approved_for_resume_in_session(
            db,
            quarantine_in_separate_session=True,
            approval_id=approval_id,
            owner_operator_session_id=owner_operator_session_id,
            operator_principal_id=operator_principal_id,
            job_id=job_id,
            owner_kind=owner_kind,
            owner_principal_id=owner_principal_id,
            service_id=service_id,
            approval_owner_principal_id=approval_owner_principal_id,
            authority_digest=authority_digest,
            goal_id=goal_id,
            goal_revision=goal_revision,
            plan_revision=plan_revision,
            capability_version=capability_version,
            budget_digest=budget_digest,
            expires_at=expires_at,
            session_id=session_id,
            conversation_id=conversation_id,
            criterion_id=criterion_id,
            candidate_id=candidate_id,
        )

    async def _consume_approved_for_resume_in_session(
        self,
        db: Any,
        *,
        quarantine_in_separate_session: bool,
        approval_id: str,
        owner_operator_session_id: str,
        operator_principal_id: str,
        job_id: str,
        owner_kind: str,
        owner_principal_id: str,
        service_id: str | None,
        approval_owner_principal_id: str | None,
        authority_digest: str,
        goal_id: str | None,
        goal_revision: int | None,
        plan_revision: int | None,
        capability_version: str,
        budget_digest: str,
        expires_at: float,
        session_id: str | None,
        conversation_id: str | None,
        criterion_id: str | None,
        candidate_id: str | None,
    ) -> dict[str, Any] | None:
        try:
            expires_at = float(expires_at)
        except (TypeError, ValueError, OverflowError):
            return None
        expected_session = str(session_id or "").strip()
        expected_conversation = str(conversation_id or "").strip()
        expected_owner_operator_session = str(owner_operator_session_id or "").strip()
        expected_operator_principal = str(operator_principal_id or "").strip()
        expected_owner_principal = str(owner_principal_id or "").strip()
        expected_approval_owner_principal = str(
            approval_owner_principal_id or owner_principal_id or ""
        ).strip()
        if (
            not approval_id
            or not expected_owner_operator_session
            or not expected_operator_principal
            or not expected_owner_principal
            or not expected_approval_owner_principal
        ):
            return None
        result = await db.execute(
            select(ApprovalRequest).where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.status == "approved",
            )
        )
        request = result.scalars().first()
        if request is None:
            return None
        # Older resume callers did not repeat the conversation fields because
        # the approval id already selected one durable row.  Bind omitted
        # values to that row before any comparison; owner principal and
        # operator-session identity remain mandatory caller assertions.
        if not expected_session:
            expected_session = str(getattr(request, "session_id", None) or "").strip()
        if not expected_conversation:
            expected_conversation = str(
                getattr(request, "conversation_id", None)
                or getattr(request, "session_id", None)
                or ""
            ).strip()
        if not expected_session or not expected_conversation:
            return None
        # Typed resume must consume the exact row bound to the durable run.
        # The row columns are canonical; details are only an additional
        # receipt and cannot repair missing or conflicting row identity.
        if (
            str(getattr(request, "session_id", None) or "").strip() != expected_session
            or str(
                getattr(request, "conversation_id", None)
                or getattr(request, "session_id", None)
                or ""
            ).strip() != expected_conversation
            or str(getattr(request, "operator_session_id", None) or "").strip() != expected_owner_operator_session
            or str(getattr(request, "owner_principal_id", None) or "").strip()
            != expected_approval_owner_principal
        ):
            return None
        now = get_clock().now(timezone.utc)
        try:
            _validated_approval_attachment_refs(request)
        except ConversationIdentityError as exc:
            if quarantine_in_separate_session:
                await _expire_approval_for_attachment_failure(
                    request,
                    now=now,
                    error=exc,
                )
            else:
                await _expire_approval_for_attachment_failure_in_session(
                    db,
                    request,
                    now=now,
                    error=exc,
                )
            return None
        if _approval_is_expired(request.expires_at, now=now):
            await db.execute(
                update(ApprovalRequest)
                .execution_options(synchronize_session=False)
                .where(
                    ApprovalRequest.id == approval_id,
                    ApprovalRequest.status == "approved",
                )
                .values(status="expired", resolved_at=now)
            )
            return None
        try:
            details = json.loads(request.details_json) if request.details_json else {}
        except (TypeError, ValueError):
            return None
        if not isinstance(details, Mapping):
            return None

        def detail(*names: str) -> Any:
            return _approval_detail_value(details, *names)

        def explicit_null_detail(*names: str) -> bool:
            values = [details[name] for name in names if name in details]
            nested_context = details.get("approval_context")
            if isinstance(nested_context, Mapping):
                values.extend(nested_context[name] for name in names if name in nested_context)
            return bool(values) and all(value is None for value in values)

        # These identities are part of the durable run contract even when
        # their values are absent.  Comparing the normalized pair makes a
        # candidate-present approval unable to authorize a candidate-absent
        # run, and rejects missing criterion/candidate receipts for a run that
        # declared them.
        def exact_optional_identity(
            expected: Any,
            *names: str,
            allow_missing: bool = False,
        ) -> bool:
            expected_value = str(expected).strip() if expected is not None else ""
            observed = detail(*names)
            if observed is None:
                return allow_missing or not expected_value
            observed_value = str(observed).strip() if observed is not None else ""
            return observed_value == expected_value

        if not exact_optional_identity(
            expected_conversation,
            "conversation_id",
            "approval_conversation_id",
            allow_missing=True,
        ):
            return None
        if not exact_optional_identity(
            expected_session,
            "session_id",
            "approval_session_id",
            allow_missing=True,
        ):
            return None
        if not exact_optional_identity(
            criterion_id,
            "criterion_id",
            "durable_criterion_id",
        ):
            return None
        if not exact_optional_identity(
            candidate_id,
            "candidate_id",
            "workflow_candidate_id",
            "durable_candidate_id",
        ):
            return None
        if not exact_optional_identity(
            expected_owner_operator_session,
            "operator_session_id",
            "approval_owner_operator_session_id",
            "approval_owner_auth_session_id",
            allow_missing=True,
        ):
            return None
        if not exact_optional_identity(
            expected_approval_owner_principal,
            "approval_owner_principal_id",
            "owner_principal_id",
            "durable_owner_principal_id",
            allow_missing=True,
        ):
            return None
        if not exact_optional_identity(
            expected_operator_principal,
            "approval_operator_principal_id",
            "operator_principal_id",
        ):
            return None

        required_bindings = (
            ("job_id", job_id, ("durable_job_id", "job_id")),
            ("owner_kind", owner_kind, ("durable_owner_kind", "owner_kind")),
            ("owner_principal_id", owner_principal_id, ("durable_owner_principal_id", "owner_principal_id")),
            ("service_id", service_id, ("durable_service_id", "service_id")),
            ("authority_digest", authority_digest, ("durable_authority_digest", "authority_digest")),
            ("goal_id", goal_id, ("durable_goal_id", "goal_id")),
            ("goal_revision", goal_revision, ("durable_goal_revision", "goal_revision")),
            ("plan_revision", plan_revision, ("durable_plan_revision", "plan_revision")),
            ("capability_version", capability_version, ("durable_capability_version", "capability_version")),
            ("budget_digest", budget_digest, ("durable_budget_digest", "budget_digest")),
        )
        for _field_name, expected, names in required_bindings:
            observed = detail(*names)
            if _field_name in {"goal_id", "goal_revision", "plan_revision"} and expected is None:
                if observed not in (None, ""):
                    return None
                continue
            if observed is None:
                # A user-owned run has no service id. Keep that explicit null
                # binding distinct from a missing field so an approval cannot
                # silently omit part of the durable execution identity.
                if (
                    _field_name == "service_id"
                    and expected is None
                    and explicit_null_detail(*names)
                ):
                    continue
                return None
            if _field_name in {"goal_revision", "plan_revision"}:
                if type(expected) is not int or expected <= 0:
                    return None
                if type(observed) is not int or observed <= 0:
                    return None
            if observed != expected:
                return None
        observed_operator = str(
            detail("approval_operator_principal_id", "operator_principal_id") or ""
        ).strip()
        if observed_operator != str(operator_principal_id).strip():
            return None
        observed_approval_id = str(detail("durable_approval_id", "approval_id") or "").strip()
        if observed_approval_id != approval_id:
            return None
        try:
            observed_expires = float(detail("approval_expires_at", "expires_at"))
        except (TypeError, ValueError, OverflowError):
            return None
        if observed_expires != expires_at or observed_expires <= get_clock().now(timezone.utc).timestamp():
            return None

        consumed = await db.execute(
            update(ApprovalRequest)
            .execution_options(synchronize_session=False)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.status == "approved",
                or_(ApprovalRequest.expires_at.is_(None), ApprovalRequest.expires_at > now),
            )
            .values(status="consumed", resolved_at=now)
        )
        if getattr(consumed, "rowcount", None) != 1:
            return None
        binding_payload = {
            "approval_id": str(request.id),
            "status": "consumed",
            "session_id": str(request.session_id or ""),
            "execution_session_id": str(
                detail("approval_execution_session_id", "execution_session_id")
                or request.session_id
                or ""
            ),
            "execution_owner_principal_id": str(
                detail(
                    "approval_execution_owner_principal_id",
                    "execution_owner_principal_id",
                )
                or ""
            ),
            "approval_operator_principal_id": str(
                detail("approval_operator_principal_id", "operator_principal_id")
                or operator_principal_id
                or ""
            ),
            "tool_name": str(request.tool_name),
            "fingerprint": str(request.fingerprint),
            "owner_operator_session_id": str(owner_operator_session_id or ""),
            "approval_expires_at": detail("approval_expires_at", "expires_at"),
            "approval_context": (
                dict(details["approval_context"])
                if isinstance(details.get("approval_context"), Mapping)
                else None
            ),
            "approval_resolved_at": now.isoformat(),
            "consumed_at": now.isoformat(),
        }
        repository_proof = hmac.new(
            _CAPABILITY_APPROVAL_KEY,
            _approval_repository_proof_bytes(binding_payload),
            hashlib.sha256,
        ).hexdigest()
        return _seal_capability_approval(
            binding_payload,
            repository_proof=repository_proof,
        )

    async def has_approved(
        self,
        *,
        session_id: str | None,
        tool_name: str,
        fingerprint: str,
        owner_operator_session_id: str | None = None,
        owner_principal_id: str | None = None,
        approval_binding: Mapping[str, Any] | None = None,
    ) -> bool:
        async with get_session() as db:
            result = await db.execute(
                select(ApprovalRequest)
                .where(ApprovalRequest.session_id == session_id)
                .where(ApprovalRequest.tool_name == tool_name)
                .where(ApprovalRequest.fingerprint == fingerprint)
                .where(ApprovalRequest.status == "approved")
            )
            requests = _select_exact_approval_rows(
                _approval_rows(result),
                session_id=session_id,
                owner_operator_session_id=owner_operator_session_id,
                owner_principal_id=owner_principal_id,
                approval_binding=approval_binding,
            )
            now = get_clock().now(timezone.utc)
            current_requests: list[ApprovalRequest] = []
            for request in requests:
                if _approval_is_expired(request.expires_at, now=now):
                    await db.execute(
                        update(ApprovalRequest)
                        .execution_options(synchronize_session=False)
                        .where(
                            ApprovalRequest.id == request.id,
                            ApprovalRequest.status == "approved",
                        )
                        .values(status="expired", resolved_at=now)
                    )
                    continue
                current_requests.append(request)
            if len(current_requests) != 1:
                return False
            return True

    async def list_pending(
        self,
        *,
        session_id: str | None = None,
        approval_id: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        limit = min(max(limit, 1), 100)
        async with get_session() as db:
            stmt = (
                select(ApprovalRequest)
                .where(ApprovalRequest.status == "pending")
                .order_by(col(ApprovalRequest.created_at).desc())
                .limit(limit)
            )
            if session_id is not None:
                stmt = stmt.where(ApprovalRequest.session_id == session_id)
            if approval_id is not None:
                stmt = stmt.where(ApprovalRequest.id == approval_id)

            result = await db.execute(stmt)
            requests = result.scalars().all()
            output: list[dict[str, Any]] = []
            expired_ids: list[str] = []
            for request in requests:
                if _approval_is_expired(request.expires_at):
                    # Never shown as pending; persisted below if the lock allows.
                    expired_ids.append(request.id)
                    continue
                try:
                    details = json.loads(request.details_json) if request.details_json else {}
                except (TypeError, ValueError):
                    details = {}
                if not isinstance(details, dict):
                    details = {}
                owner_principal_id = request.owner_principal_id or details.get("approval_owner_principal_id")
                if "attachment_refs" in details:
                    try:
                        details["attachment_refs"] = validate_attachment_refs(
                            details["attachment_refs"],
                            owner_principal_id=owner_principal_id,
                        )
                    except ConversationIdentityError as exc:
                        details["attachment_refs"] = []
                        details["attachment_refs_status"] = (
                            "expired" if exc.code == "attachment_receipt_expired" else "unavailable"
                        )
                conversation_id = request.conversation_id or details.get("approval_conversation_id") or request.session_id
                thread_id = request.thread_id or details.get("thread_id") or conversation_id
                operator_session_id = (
                    request.operator_session_id
                    or details.get("approval_owner_operator_session_id")
                    or details.get("approval_owner_auth_session_id")
                )
                attachment_refs = _approval_attachment_refs(request)
                if not attachment_refs and "attachment_refs" in details:
                    attachment_refs = details["attachment_refs"]
                # Server-owned lineage wins over caller-provided detail keys.
                output.append(
                    {
                        **details,
                        "id": request.id,
                        "session_id": request.session_id,
                        "tool_name": request.tool_name,
                        "risk_level": request.risk_level,
                        "status": request.status,
                        "fingerprint": request.fingerprint,
                        "decision_digest": approval_decision_digest(request),
                        "summary": request.summary,
                        "conversation_id": conversation_id,
                        "thread_id": thread_id,
                        "owner_principal_id": owner_principal_id,
                        "operator_session_id": operator_session_id,
                        "device_id": request.device_id or details.get("device_id"),
                        "channel": request.channel or details.get("channel") or "web",
                        "transport": request.transport or details.get("transport") or "rest",
                        "correlation_id": request.correlation_id or details.get("correlation_id"),
                        "causation_id": request.causation_id or details.get("causation_id"),
                        "attachment_refs": attachment_refs,
                        "challenge": request.challenge or details.get("challenge"),
                        "action": request.action or details.get("action"),
                        "expires_at": _approval_timestamp(request.expires_at if request.expires_at is not None else details.get("expires_at")),
                        "created_at": _approval_timestamp(request.created_at),
                    }
                )
            if expired_ids:
                await _persist_read_expiry(db, expired_ids)
            return output


# The cockpit's pending-approval read waits at most this long to persist the
# expiry it already applied to its answer (#1074).
_READ_EXPIRY_WAIT_MS = 250


async def _persist_read_expiry(db, expired_ids: list[str]) -> None:
    await bound_lock_wait(db, _READ_EXPIRY_WAIT_MS)
    try:
        await db.execute(
            update(ApprovalRequest)
            .execution_options(synchronize_session=False)
            .where(
                ApprovalRequest.id.in_(expired_ids),
                ApprovalRequest.status == "pending",
            )
            .values(status="expired", resolved_at=get_clock().now(timezone.utc))
        )
        await db.commit()
    except OperationalError as exc:
        if not is_database_locked(exc):
            raise
        # Expiry is time-derived, so every later read and resolution sees it
        # regardless; the status column catches up on the next free read.
        await db.rollback()


approval_repository = ApprovalRepository()


def approval_decision_digest(row) -> str:
    """Exact decision snapshot; raw details are never exposed by this digest."""
    material = [row.id, row.owner_principal_id, row.operator_session_id, row.session_id,
                row.conversation_id, row.thread_id, row.fingerprint, row.status,
                str(row.resolved_at), str(row.expires_at), row.details_json,
                row.action, row.tool_name, row.risk_level]
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def approval_state_revision(row) -> int:
    payload=[row.id,row.fingerprint,row.status,str(row.resolved_at),str(row.expires_at)]
    return int(hashlib.sha256(json.dumps(payload).encode()).hexdigest()[:12],16)

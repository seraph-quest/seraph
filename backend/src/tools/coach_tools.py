"""Native Coach tools for the single unified Seraph chat (#1623)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
from collections.abc import Coroutine
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from smolagents import tool  # type: ignore[import-untyped]

from src.approval.runtime import (
    get_current_operator,
    get_current_session_id,
    get_current_trust_principal,
)
from src.auth.service import AuthFailure, AuthenticatedOperator, authenticate_session, local_root_marker_valid
from src.coach.journal import CoachImportConflict, CoachJournalAccessDenied
from src.coach.journal_contracts import JournalRecordKind, ManualExerciseInput, RecordInput
from src.coach.record_tools import (
    DecisionInput,
    EventInput,
    IssueInput,
    PrincipleInput,
    SearchRecordsInput,
    SelfImageInput,
)
from src.runtime_plugins.capability_seams import CapabilityUnavailable
from src.runtime_plugins.coach_seam import coach_seam
from src.security.trust_contract import AuthorityGrant, PrincipalType

_T = TypeVar("_T")

COACH_TOOL_NAMES: tuple[str, ...] = (
    "coach_search_records",
    "coach_save_pain",
    "coach_save_issue",
    "coach_save_principle",
    "coach_save_decision",
    "coach_save_self_image",
    "coach_save_win",
    "coach_log_exercise",
    "coach_keep_draft",
)


def _run(coro: Coroutine[object, object, _T]) -> _T:
    """Run an async coroutine in a dedicated worker thread while preserving contextvars."""
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


def _valid_operator_principal(principal: object, *, expected_operator_session_id: str | None = None) -> bool:
    if principal is None:
        return False
    principal_type = getattr(principal, "principal_type", None)
    is_operator = (
        principal_type is PrincipalType.OPERATOR
        if isinstance(principal_type, PrincipalType)
        else str(principal_type or "").lower() == PrincipalType.OPERATOR.value
    )
    grants = {str(getattr(grant, "value", grant)) for grant in (getattr(principal, "grants", ()) or ())}
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    principal_op_session = str(getattr(principal, "operator_session_id", "") or "").strip()
    if not (
        is_operator
        and bool(getattr(principal, "authenticated", False))
        and not bool(getattr(principal, "revoked", False))
        and principal_id
        and AuthorityGrant.CAPABILITY_EXECUTE.value in grants
    ):
        return False
    if expected_operator_session_id and principal_op_session and principal_op_session != expected_operator_session_id:
        return False
    return True


async def _bind_live_operator_token_hash(operator: AuthenticatedOperator) -> AuthenticatedOperator:
    """Bind a WS/session-authenticated operator's live DB token hash so Coach ownership checks succeed."""
    if getattr(operator, "_token_hash", None):
        return operator
    from src.db.engine import get_session
    from src.db.models import OperatorSession

    async with get_session() as db:
        root = await db.get(OperatorSession, operator.session_id, populate_existing=True)
    if root is None:
        raise PermissionError("coach tools operator session is not active")
    now = datetime.now(timezone.utc)
    idle_exp = root.idle_expires_at if root.idle_expires_at.tzinfo else root.idle_expires_at.replace(tzinfo=timezone.utc)
    abs_exp = root.absolute_expires_at if root.absolute_expires_at.tzinfo else root.absolute_expires_at.replace(tzinfo=timezone.utc)
    if (
        root.principal_id != operator.principal.principal_id
        or root.is_bearer_tombstone
        or root.revoked_at is not None
        or now >= idle_exp
        or now >= abs_exp
        or not local_root_marker_valid(root.token_hash)
    ):
        raise PermissionError("coach tools operator session has been revoked")
    return replace(operator, _token_hash=root.token_hash)


async def _resolve_authenticated_operator() -> AuthenticatedOperator:
    current_principal = get_current_trust_principal()
    if not _valid_operator_principal(current_principal):
        raise PermissionError("coach tools require an authenticated operator execution context")
    expected_op_session = str(getattr(current_principal, "operator_session_id", "") or "").strip() or None
    expected_principal_id = str(getattr(current_principal, "principal_id", "") or "").strip() or None

    bound = get_current_operator()
    if isinstance(bound, AuthenticatedOperator):
        if expected_principal_id and str(getattr(bound.principal, "principal_id", "") or "").strip() != expected_principal_id:
            raise PermissionError("coach tools operator identity mismatch")
        if expected_op_session and bound.session_id != expected_op_session:
            raise PermissionError("coach tools operator session binding is stale")
        if not _valid_operator_principal(bound.principal, expected_operator_session_id=expected_op_session):
            raise PermissionError("coach tools operator binding is invalid")
        return await _bind_live_operator_token_hash(bound)

    owner_session = expected_op_session or str(
        getattr(current_principal, "session_id", "") or get_current_session_id() or ""
    ).strip()
    if not owner_session:
        raise PermissionError("coach tools require a live operator session")
    try:
        live = await authenticate_session(owner_session, touch=False)
    except Exception as exc:
        raise PermissionError("coach tools could not verify live operator session") from exc
    if not isinstance(live, AuthenticatedOperator) or not _valid_operator_principal(
        live.principal, expected_operator_session_id=expected_op_session
    ):
        raise PermissionError("coach tools operator session is not active")
    if str(getattr(live.principal, "principal_id", "") or "").strip() != str(expected_principal_id or ""):
        raise PermissionError("coach tools operator identity mismatch")
    return await _bind_live_operator_token_hash(live)


async def _coach_access_block_reason() -> str | None:
    from src.coach.conversation import conversation_status

    status = await conversation_status()
    if not status.available:
        return status.reason or "coach_unavailable"
    if status.privacy != "own_server":
        return "coach_near_attestation_required"
    return None


def _execute_coach(fn):
    async def runner():
        operator = await _resolve_authenticated_operator()
        if reason := await _coach_access_block_reason():
            return (
                f"Blocked: Coach privacy/runtime gate refused ({reason}). "
                "Coach tools require Coach enabled and active chat routed through Own Server."
            )
        return await fn(operator)

    try:
        return _run(runner())
    except PermissionError:
        raise
    except CapabilityUnavailable as exc:
        return f"Blocked: Coach capability is unavailable ({exc.block.reason})."
    except (CoachJournalAccessDenied, AuthFailure) as exc:
        raise PermissionError(str(exc)) from exc
    except CoachImportConflict as exc:
        return f"Coach journal could not complete action ({exc})."


@tool
def coach_search_records(query: str, kind: str = "", limit: int = 5) -> str:
    """Search the user's saved Coach journal records (pains, issues, principles, decisions, self-images, wins).

    Args:
        query: Keywords or phrase to search in the Coach journal.
        kind: Optional record kind filter: pain, issue, principle, decision, self_image, or win.
        limit: Maximum number of records to return (1-10).

    Returns:
        Matching Coach records with IDs, kinds, confirmation state, and titles.
    """
    normalized_kind = kind.strip() or None
    try:
        parsed = SearchRecordsInput.model_validate({"query": query, "kind": normalized_kind, "limit": limit})
    except ValidationError as exc:
        return f"Invalid Coach search parameters: {exc}"

    async def action(operator: AuthenticatedOperator) -> str:
        journal = coach_seam.journal()
        fetch_limit = 100 if parsed.kind else parsed.limit
        records = await journal.search_records(operator, parsed.query, limit=fetch_limit)
        if parsed.kind:
            records = [item for item in records if item.type == parsed.kind]
        records = records[: parsed.limit]
        if not records:
            return "No matching Coach records found."
        lines = []
        for item in records:
            state = "saved" if item.confirmed else "draft"
            lines.append(f"- [{item.type} · {item.status} · {state}] {item.title} (id={item.id})")
        return "\n".join(lines)

    return _execute_coach(action)


def _create_coach_record(
    record_type: JournalRecordKind,
    status: str,
    validated: BaseModel,
    extra_data: dict[str, Any] | None = None,
) -> str:
    payload = validated.model_dump()
    title = str(next(iter(payload.values())))
    data = {} if record_type == "issue" else (extra_data if extra_data is not None else payload)
    request = RecordInput(type=record_type, status=status, title=title, data=data)

    async def action(operator: AuthenticatedOperator) -> str:
        view = await coach_seam.journal().create_record(operator, request)
        state = "saved" if view.record.confirmed else "draft"
        suffix = " Call coach_keep_draft with this id once the user confirms keeping it." if not view.record.confirmed else ""
        return f"Coach {view.record.type} {state}: '{view.record.title}' (id={view.record.id}, status={view.record.status}).{suffix}"

    return _execute_coach(action)


@tool
def coach_save_pain(what_happened: str) -> str:
    """Save a Coach pain reflection entry when the user describes a painful mistake, sting, or setback.

    Args:
        what_happened: Concise description in the user's own words of what hurt or went wrong.

    Returns:
        Confirmation with the saved pain record ID.
    """
    try:
        parsed = EventInput(what_happened=what_happened)
    except ValidationError as exc:
        return f"Invalid pain entry: {exc}"
    return _create_coach_record("pain", "unreflected", parsed)


@tool
def coach_save_issue(title: str) -> str:
    """Log an open issue in the Coach Issue Log after diagnosing a recurring problem or obstacle.

    Args:
        title: Clear, honest name of the issue or obstacle.

    Returns:
        Confirmation with the saved issue record ID.
    """
    try:
        parsed = IssueInput(title=title)
    except ValidationError as exc:
        return f"Invalid issue entry: {exc}"
    return _create_coach_record("issue", "open", parsed, extra_data={})


@tool
def coach_save_principle(if_trigger: str, then_action: str) -> str:
    """Draft an if -> then personal principle in the Coach journal (saved as a draft until the user keeps it).

    Args:
        if_trigger: The situation or trigger condition ('when ...').
        then_action: The concrete rule or response ('I will ...').

    Returns:
        Draft receipt with the principle record ID.
    """
    try:
        parsed = PrincipleInput(if_trigger=if_trigger, then_action=then_action)
    except ValidationError as exc:
        return f"Invalid principle entry: {exc}"
    return _create_coach_record("principle", "active", parsed)


@tool
def coach_save_decision(prediction: str, confidence_pct: int) -> str:
    """Draft a falsifiable decision entry with a concrete prediction and confidence % in the Coach journal.

    Args:
        prediction: What will happen and by when if this decision plays out.
        confidence_pct: Integer confidence percentage from 0 to 100.

    Returns:
        Draft receipt with the decision record ID.
    """
    try:
        parsed = DecisionInput(prediction=prediction, confidence_pct=confidence_pct)
    except ValidationError as exc:
        return f"Invalid decision entry: {exc}"
    return _create_coach_record("decision", "open", parsed)


@tool
def coach_save_self_image(statement: str) -> str:
    """Draft a self-image statement ('I am someone who ...') in the Coach journal.

    Args:
        statement: Positive identity statement grounded in evidence or rehearsal.

    Returns:
        Draft receipt with the self-image record ID.
    """
    try:
        parsed = SelfImageInput(statement=statement)
    except ValidationError as exc:
        return f"Invalid self-image entry: {exc}"
    return _create_coach_record("self_image", "forming", parsed)


@tool
def coach_save_win(what_happened: str) -> str:
    """Save a concrete win as evidence in the Coach journal and activity log.

    Args:
        what_happened: Concise description of the win or evidence of acting out a principle.

    Returns:
        Confirmation with the saved win record ID.
    """
    try:
        parsed = EventInput(what_happened=what_happened)
    except ValidationError as exc:
        return f"Invalid win entry: {exc}"
    return _create_coach_record("win", "logged", parsed)


@tool
def coach_log_exercise(exercise: str) -> str:
    """Log completion of a daily Coach mental/reflection exercise.

    Args:
        exercise: One of: quiet_room, acted_as, dry_run, pause, forgive, happiness.

    Returns:
        Confirmation of the logged Coach exercise.
    """
    try:
        parsed = ManualExerciseInput.model_validate({"exercise": exercise.strip()})
    except ValidationError as exc:
        return f"Invalid Coach exercise: {exc}"

    async def action(operator: AuthenticatedOperator) -> str:
        activity = await coach_seam.journal().mark_exercise_done(operator, parsed)
        return f"Logged Coach exercise '{activity.exercise}' for {activity.day} (id={activity.id})."

    return _execute_coach(action)


@tool
def coach_keep_draft(record_id: str) -> str:
    """Confirm and keep a previously drafted Coach principle, decision, or self-image once the user approves it.

    Args:
        record_id: The ID (e.g. 'coach_...') of the draft record to confirm.

    Returns:
        Confirmation that the draft was promoted to kept/active in the Coach journal.
    """
    target_id = (record_id or "").strip()
    if not target_id:
        return "Invalid record_id: provide the draft record ID to keep."

    async def action(operator: AuthenticatedOperator) -> str:
        journal = coach_seam.journal()
        view = await journal.record_view(operator, target_id)
        if view is None:
            return f"Coach draft '{target_id}' was not found."
        kept = await journal.keep_draft(operator, target_id, expected_revision=view.revision)
        if kept is None:
            return f"Coach draft '{target_id}' was not found."
        return f"Kept Coach {kept.type}: '{kept.title}' (id={kept.id})."

    return _execute_coach(action)

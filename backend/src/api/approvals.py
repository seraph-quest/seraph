from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError
from enum import StrEnum
import hmac
import json
import re

from src.approval.grant_scopes import (
    GrantScope,
    GrantScopeError,
    LowRiskActionKind,
    SessionLowRiskGrant,
    WriteRiskTier,
    coerce_low_risk_action,
    session_low_risk_grant_store,
    validate_session_grant_params,
)
from src.approval.repository import (
    EXACT_PAYLOAD_APPROVAL_TOOLS,
    approval_decision_digest,
    approval_repository,
)
from src.approval.metadata import approval_wire_metadata
from src.approval.surfaces import approval_surface_metadata
from src.agent.session import session_manager
from src.audit.repository import audit_repository
from src.auth.service import AuthFailure, authenticate_session
from src.conversation.identity import validate_attachment_refs
from src.extensions.capability_execution import _ADOPTED_CAPABILITIES
from src.observer.manager import context_manager
from src.tools.policy import get_current_tool_policy_mode

router = APIRouter()


def _require_approval_operator(request: Request):
    """Use the same authenticated operator gate as capability execution."""

    from src.api.capabilities import _require_authenticated_capability_operator

    return _require_authenticated_capability_operator(request)


def _approval_details(request) -> dict:
    if not request.details_json:
        return {}
    try:
        details = json.loads(request.details_json)
    except (TypeError, ValueError):
        return {}
    return details if isinstance(details, dict) else {}


_SAFE_PENDING_FIELDS = frozenset(
    {
        "id",
        "session_id",
        "tool_name",
        "risk_level",
        "status",
        "fingerprint",
        "decision_digest",
        "summary",
        "conversation_id",
        "thread_id",
        "owner_principal_id",
        "operator_session_id",
        "device_id",
        "channel",
        "transport",
        "correlation_id",
        "causation_id",
        "attachment_refs",
        "challenge",
        "action",
        "expires_at",
        "created_at",
        "resume_message",
        "extension_id",
        "extension_display_name",
        "extension_action",
        "package_path",
        "permissions",
    }
)


def _safe_approval_context(value) -> dict | None:
    """Keep only bounded display context; never return tool arguments."""

    if not isinstance(value, dict):
        return None
    allowed = {
        "risk_level",
        "execution_boundaries",
        "authenticated_source",
        "workflow_name",
        "requires_lifecycle_approval",
        "executor_kind",
        "executor_profile",
        "executor_posture_digest",
        "required_permissions",
        "local_host_execution_required",
        "preparation_ready",
        "execution_ready",
        "operator_visible",
        "require_exact_payload_digest",
        "payload_digest",
        "origin",
        "action_kind",
        "target",
        "value_sha256",
        "value_bytes",
    }
    result = {}
    typed = approval_wire_metadata(value)
    for key in allowed:
        item = value.get(key)
        if key in {
            "executor_kind",
            "executor_profile",
            "executor_posture_digest",
            "required_permissions",
            "local_host_execution_required",
            "preparation_ready",
            "execution_ready",
            "operator_visible",
            "require_exact_payload_digest",
            "payload_digest",
            "origin",
            "action_kind",
            "target",
            "value_sha256",
            "value_bytes",
        }:
            if key in typed:
                result[key] = typed[key]
            continue
        if isinstance(item, bool):
            result[key] = item
        elif isinstance(item, str) and len(item) <= 256:
            result[key] = item
        elif isinstance(item, list):
            strings = [entry for entry in item[:16] if isinstance(entry, str) and len(entry) <= 128]
            if len(strings) == len(item[:16]):
                result[key] = strings
    return result or None


_DESKTOP_APPROVAL_TOOL_NAME = "desktop_control.act"
_DESKTOP_APP_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_DESKTOP_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_DESKTOP_ALLOWED_ACTIONS = frozenset({"focus", "click", "type_text"})


def _safe_desktop_approval_fields(approval: dict) -> dict:
    """Expose bounded non-secret desktop approval binding fields (never raw typed text)."""
    if approval.get("tool_name") != _DESKTOP_APPROVAL_TOOL_NAME:
        return {}
    projected: dict[str, object] = {}
    app_id = approval.get("app_id")
    if isinstance(app_id, str) and _DESKTOP_APP_ID_RE.fullmatch(app_id):
        projected["app_id"] = app_id
    action_kind = approval.get("action_kind")
    if isinstance(action_kind, str) and action_kind in _DESKTOP_ALLOWED_ACTIONS:
        projected["action_kind"] = action_kind
    element_id = approval.get("element_id")
    if (
        isinstance(element_id, str)
        and 1 <= len(element_id) <= 128
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in element_id)
    ):
        projected["element_id"] = element_id
    text_sha256 = approval.get("text_sha256")
    if isinstance(text_sha256, str) and _DESKTOP_HEX64_RE.fullmatch(text_sha256):
        projected["text_sha256"] = text_sha256
    idempotency_key = approval.get("idempotency_key")
    if isinstance(idempotency_key, str) and _DESKTOP_APP_ID_RE.fullmatch(idempotency_key):
        projected["idempotency_key"] = idempotency_key
    destructive = approval.get("destructive")
    if type(destructive) is bool:
        projected["destructive"] = destructive
    preview_sha = approval.get("screenshot_preview_sha256")
    if preview_sha is None:
        projected["screenshot_preview_sha256"] = None
    elif isinstance(preview_sha, str) and _DESKTOP_HEX64_RE.fullmatch(preview_sha):
        projected["screenshot_preview_sha256"] = preview_sha
    return projected


def _safe_pending_approval(approval: dict, approval_metadata: dict) -> dict:
    """Project a pending row without spreading private details JSON."""

    safe = {key: approval.get(key) for key in _SAFE_PENDING_FIELDS if key in approval}
    safe.update(
        {
            "lifecycle_boundaries": approval_metadata["lifecycle_boundaries"],
            "requires_lifecycle_approval": approval_metadata["requires_lifecycle_approval"],
            "approval_scope": approval_metadata["approval_scope"],
            "approval_context": _safe_approval_context(approval_metadata["approval_context"]),
        }
    )
    safe.update(approval_wire_metadata(approval))
    safe.update(_safe_desktop_approval_fields(approval))
    return safe


def _approval_attachment_refs(request) -> list[dict]:
    """Read durable attachment metadata without exposing malformed legacy data."""
    try:
        parsed = json.loads(getattr(request, "attachment_refs_json", "[]") or "[]")
        owner_principal_id = str(
            getattr(request, "owner_principal_id", None) or ""
        ).strip() or None
        return validate_attachment_refs(parsed, owner_principal_id=owner_principal_id)
    except Exception:
        return []


def _require_approval_owner(request: Request, approval, operator) -> dict:
    """Bind a decision to its authenticated owner and conversation context.

    ``approval_owner_operator_session_id`` is the browser authentication
    session that created the request.  ``approval_conversation_id`` is only
    the execution context and is checked separately against the repository
    session id.  The old ``approval_owner_session_id`` field was ambiguous;
    it is accepted only for rows whose conversation id is exactly the same
    value, otherwise the decision fails closed.
    """

    details = _approval_details(approval)
    owner_operator_session_id = str(
        details.get("approval_owner_operator_session_id")
        or details.get("approval_owner_auth_session_id")
        or ""
    ).strip()
    legacy_owner_session_id = str(details.get("approval_owner_session_id") or "").strip()
    owner_principal_id = str(
        getattr(approval, "owner_principal_id", None)
        or details.get("approval_owner_principal_id")
        or ""
    ).strip()
    current_principal_id = str(
        getattr(getattr(operator, "principal", None), "principal_id", "") or ""
    ).strip()
    conversation_id = str(
        getattr(approval, "conversation_id", None)
        or details.get("approval_conversation_id")
        or approval.session_id
        or ""
    ).strip()
    model_operator_session_id = str(getattr(approval, "operator_session_id", None) or "").strip()
    if model_operator_session_id and not owner_operator_session_id:
        owner_operator_session_id = model_operator_session_id

    if conversation_id and conversation_id != str(approval.session_id or ""):
        allowed = False
    elif owner_operator_session_id:
        allowed = owner_operator_session_id == operator.session_id
    elif legacy_owner_session_id:
        # Migration rule for pre-contract rows: the legacy value can only be
        # treated as an auth session when it was also the repository session.
        allowed = (
            legacy_owner_session_id == operator.session_id
            and approval.session_id == operator.session_id
        )
    elif owner_principal_id:
        # Principal-only rows cannot prove which revocable browser session
        # authorized the request, so do not widen their authority.
        allowed = False
    else:
        # Older auth-session-only rows retain their exact repository session
        # binding.  Conversation-bound rows without migration metadata fail
        # closed because their owner cannot be established safely.
        allowed = bool(approval.session_id) and approval.session_id == operator.session_id

    if owner_principal_id and owner_principal_id != current_principal_id:
        allowed = False
    if not allowed:
        raise HTTPException(
            status_code=403,
            detail={"code": "approval_owner_mismatch"},
        )
    return details


@router.get("/approvals/pending")
async def list_pending_approvals(
    request: Request,
    session_id: str | None = Query(default=None),
    approval_id: str | None = Query(default=None, min_length=1, max_length=256),
    limit: int = Query(default=20, ge=1, le=100),
):
    """List pending approval requests."""
    from src.auth.coach_phone import CoachPhoneOperator, require_current_coach_phone_owner
    from src.db.engine import get_session

    operator = _require_approval_operator(request)
    if isinstance(operator, CoachPhoneOperator):
        try:
            async with get_session() as db:
                await require_current_coach_phone_owner(db, operator)
        except AuthFailure as exc:
            raise HTTPException(status_code=401, detail={"code": exc.code}) from None
    approvals = await approval_repository.list_pending(
        session_id=session_id,
        approval_id=approval_id,
        limit=limit,
    )
    session_titles = {
        str(session["id"]): str(session.get("title") or "Untitled session")
        for session in await session_manager.list_sessions(
            owner_principal_id=operator.principal.principal_id,
        )
        if isinstance(session, dict) and session.get("id")
    }
    owned_session_ids = set(session_titles)
    items = []
    for approval in approvals:
        # ``list_pending`` returns dictionaries for compatibility.  Explicit
        # owner fields are sufficient to filter here; legacy ownerless rows
        # remain visible only to the existing authenticated test/operator
        # session binding handled by the route's decision endpoint.
        owner_principal_id = str(approval.get("owner_principal_id") or "").strip()
        owner_operator_session_id = str(approval.get("operator_session_id") or "").strip()
        current_principal_id = str(
            getattr(getattr(operator, "principal", None), "principal_id", "") or ""
        ).strip()
        if owner_principal_id and owner_principal_id != current_principal_id:
            continue
        if owner_operator_session_id and owner_operator_session_id != operator.session_id:
            continue
        conversation_id = str(
            approval.get("conversation_id") or approval.get("session_id") or ""
        ).strip()
        if conversation_id and approval.get("session_id") and conversation_id != str(approval["session_id"]):
            continue
        # Ownerless legacy rows remain visible only when their canonical
        # session is already owned by this authenticated principal. A bound
        # row with no resolvable owner fails closed; truly ambient approvals
        # have no conversation/session binding and remain visible.
        if conversation_id and not owner_principal_id and conversation_id not in owned_session_ids:
            continue
        if conversation_id and owner_principal_id and conversation_id not in owned_session_ids:
            continue
        approval_metadata = approval_surface_metadata(approval)
        item = _safe_pending_approval(approval, approval_metadata)
        item.update(
            {
                "thread_id": approval.get("session_id"),
                "conversation_id": approval.get("conversation_id") or approval.get("session_id"),
                "owner_principal_id": approval.get("owner_principal_id"),
                "operator_session_id": approval.get("operator_session_id"),
                "device_id": approval.get("device_id"),
                "channel": approval.get("channel"),
                "transport": approval.get("transport"),
                "correlation_id": approval.get("correlation_id"),
                "causation_id": approval.get("causation_id"),
                "attachment_refs": approval.get("attachment_refs") or [],
                "thread_label": (
                    session_titles.get(str(approval["session_id"]))
                    if approval.get("session_id")
                    else None
                ),
                "extension_id": approval.get("extension_id"),
                "extension_display_name": approval.get("extension_display_name"),
                "extension_action": approval.get("action"),
                "package_path": approval.get("package_path"),
                "lifecycle_boundaries": approval_metadata["lifecycle_boundaries"],
                "permissions": approval.get("permissions"),
                "requires_lifecycle_approval": approval_metadata["requires_lifecycle_approval"],
                "approval_scope": approval_metadata["approval_scope"],
            }
        )
        item["approval_context"] = _safe_approval_context(approval_metadata["approval_context"])
        items.append(item)
    return items


class ApproveRequest(BaseModel):
    """Optional request payload for approving a pending approval request."""

    model_config = ConfigDict(extra="forbid")

    payload_digest: str | None = None
    activate_session_grant: StrictBool = False
    allowed_actions: list[LowRiskActionKind] | None = None
    note_vault_root: str | None = None


def _serialize_session_grant(grant: SessionLowRiskGrant) -> dict[str, object]:
    """Project non-secret ADR-044 session low-risk grant metadata for the owning session."""
    return {
        "grant_id": grant.grant_id,
        "grant_scope": GrantScope.SESSION_LOW_RISK.value,
        "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
        "owner_principal_id": grant.owner_principal_id,
        "operator_session_id": grant.operator_session_id,
        "allowed_actions": [action.value for action in grant.allowed_actions],
        "note_vault_root": grant.note_vault_root,
        "max_append_bytes": grant.max_append_bytes,
        "granted_at": grant.granted_at.isoformat(),
    }


def _resolve_low_risk_approval_binding(
    pending,
    details: dict,
) -> tuple[WriteRiskTier | None, LowRiskActionKind | None]:
    """Resolve canonical ADR-044 (risk_tier, action_kind) fail-closed from server-persisted details."""
    tool_name = str(getattr(pending, "tool_name", "") or "").strip()
    if (
        not tool_name
        or tool_name in EXACT_PAYLOAD_APPROVAL_TOOLS
        or tool_name in _ADOPTED_CAPABILITIES
        or tool_name.startswith("mcp_")
        or str(getattr(pending, "risk_level", "") or "").strip().lower() != "low"
    ):
        return None, None
    sources: list[dict] = []
    raw_card = details.get("action_approval_card")
    if isinstance(raw_card, dict):
        sources.append(raw_card)
    approval_ctx = details.get("approval_context")
    if isinstance(approval_ctx, dict):
        sources.append(approval_ctx)
    sources.append(details)

    tiers: set[str] = set()
    actions: set[str] = set()
    for source in sources:
        if "risk_tier" in source:
            raw_tier = source.get("risk_tier")
            if not isinstance(raw_tier, str) or not raw_tier.strip():
                return None, None
            tiers.add(raw_tier.strip())
        if "action_kind" in source:
            raw_action = source.get("action_kind")
            if not isinstance(raw_action, str) or not raw_action.strip():
                return None, None
            actions.add(raw_action.strip())

    if len(tiers) != 1 or len(actions) != 1:
        return None, None
    try:
        risk_tier = WriteRiskTier(next(iter(tiers)))
    except ValueError:
        return None, None
    action_kind = coerce_low_risk_action(next(iter(actions)))
    if risk_tier is not WriteRiskTier.LOW_RISK_REVERSIBLE or action_kind is None:
        return None, None
    return risk_tier, action_kind


async def _parse_approve_request(request: Request, *, exact_payload_tool: bool) -> ApproveRequest:
    try:
        raw = await request.body()
    except RuntimeError as exc:
        if not exact_payload_tool and str(exc) == "Receive channel has not been made available":
            return ApproveRequest()
        raise
    if not raw or not raw.strip():
        return ApproveRequest()
    try:
        parsed = json.loads(raw)
    except ValueError:
        if exact_payload_tool:
            return ApproveRequest()
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_approve_request"},
        )
    if not isinstance(parsed, dict):
        if exact_payload_tool:
            return ApproveRequest()
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_approve_request"},
        )
    try:
        return ApproveRequest.model_validate(parsed)
    except ValidationError as exc:
        code = "invalid_approve_request"
        for err in exc.errors():
            loc = err.get("loc", ())
            if loc and loc[0] == "allowed_actions":
                code = "session_grant_not_allowed"
                break
        raise HTTPException(
            status_code=400,
            detail={"code": code},
        ) from exc


@router.get("/approvals/session-grants")
async def get_session_low_risk_grant(request: Request):
    """Return non-secret active ADR-044 session low-risk grant metadata for this session."""
    operator = _require_approval_operator(request)
    grant = session_low_risk_grant_store.get_active_grant(
        operator.principal.principal_id,
        operator.session_id,
    )
    return {
        "active": grant is not None,
        "grant": _serialize_session_grant(grant) if grant is not None else None,
    }


@router.delete("/approvals/session-grants")
async def revoke_session_low_risk_grant(request: Request):
    """Revoke any active ADR-044 session low-risk grant for this authenticated session."""
    operator = _require_approval_operator(request)
    context_manager.update_last_interaction()
    existing = session_low_risk_grant_store.get_active_grant(
        operator.principal.principal_id,
        operator.session_id,
    )
    revoked = session_low_risk_grant_store.revoke_session(
        operator.principal.principal_id,
        operator.session_id,
    )
    if revoked:
        await audit_repository.log_event(
            session_id=None,
            actor="user",
            event_type="session_low_risk_grant_revoked",
            tool_name=None,
            risk_level=WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            policy_mode=get_current_tool_policy_mode(),
            summary="Revoked active session low-risk grant",
            details={
                "grant_id": existing.grant_id if existing is not None else None,
                "grant_scope": GrantScope.SESSION_LOW_RISK.value,
                "owner_principal_id": operator.principal.principal_id,
                "operator_session_id": operator.session_id,
            },
        )
    return {
        "revoked": revoked,
        "active": False,
        "grant": None,
    }


@router.post("/approvals/{approval_id}/approve")
async def approve_request(approval_id: str, request: Request):
    operator = _require_approval_operator(request)
    context_manager.update_last_interaction()
    # Resolve only after authentication and owner binding, so a cross-session
    # caller cannot consume a pending approval as a side effect of probing it.
    pending = await approval_repository.get(approval_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    details = _require_approval_owner(request, pending, operator)
    if pending.tool_name == "browser.forgejo-forms.v1":
        raise HTTPException(status_code=409, detail={"code": "forgejo_protected_literal_form_review_required"})
    require_exact_payload = (
        pending.tool_name in EXACT_PAYLOAD_APPROVAL_TOOLS
        or details.get("require_exact_payload_digest") is True
    )
    approve_body = await _parse_approve_request(
        request,
        exact_payload_tool=require_exact_payload,
    )
    expected_payload_digest = (
        approve_body.payload_digest
        if require_exact_payload
        else None
    )

    target_grant_actions: tuple[LowRiskActionKind, ...] | None = None
    canonical_note_root: str | None = None
    if approve_body.activate_session_grant:
        resolved_tier, resolved_action = _resolve_low_risk_approval_binding(pending, details)
        if resolved_tier is not WriteRiskTier.LOW_RISK_REVERSIBLE or resolved_action is None:
            raise HTTPException(
                status_code=403,
                detail={"code": "session_grant_not_allowed"},
            )
        requested_actions = (
            approve_body.allowed_actions
            if approve_body.allowed_actions is not None
            else [resolved_action]
        )
        if not requested_actions:
            raise HTTPException(
                status_code=400,
                detail={"code": "session_grant_actions_empty"},
            )
        if any(action is not resolved_action for action in requested_actions):
            raise HTTPException(
                status_code=403,
                detail={"code": "session_grant_not_allowed"},
            )
        try:
            target_grant_actions, canonical_note_root, _ = validate_session_grant_params(
                allowed_actions=requested_actions,
                note_vault_root=approve_body.note_vault_root,
                explicit_operator_opt_in=True,
            )
        except GrantScopeError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code},
            ) from exc

    try:
        resolved = await approval_repository.resolve_exact(approval_id, "approved",
            expected_digest=approval_decision_digest(pending),
            owner_principal_id=operator.principal.principal_id, operator_session_id=operator.session_id,
            expected_payload_digest=expected_payload_digest)
    except ValueError as exc:
        code = str(exc) if str(exc).startswith("connector_send_") else "approval_binding_changed"
        raise HTTPException(status_code=409, detail={"code": code}) from exc
    if resolved is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if resolved.status != "approved":
        raise HTTPException(
            status_code=409,
            detail={"code": "approval_expired", "status": resolved.status},
        )

    await audit_repository.log_event(
        session_id=resolved.session_id,
        actor="user",
        event_type="approval_approved",
        tool_name=resolved.tool_name,
        risk_level=resolved.risk_level,
        policy_mode=get_current_tool_policy_mode(),
        summary=f"Approved high-risk action for {resolved.tool_name}",
    )

    session_grant: SessionLowRiskGrant | None = None
    if approve_body.activate_session_grant and target_grant_actions is not None:
        try:
            session_grant = session_low_risk_grant_store.grant_session(
                owner_principal_id=operator.principal.principal_id,
                operator_session_id=operator.session_id,
                allowed_actions=target_grant_actions,
                note_vault_root=canonical_note_root,
                explicit_operator_opt_in=True,
            )
        except GrantScopeError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": exc.code},
            ) from exc
        # Recheck that the operator session was not concurrently revoked while
        # approving/activating so a logout race cannot resurrect a grant.
        try:
            await authenticate_session(operator.session_id, touch=False)
        except AuthFailure as exc:
            session_low_risk_grant_store.revoke_session(
                operator.principal.principal_id,
                operator.session_id,
            )
            raise HTTPException(
                status_code=401,
                detail={"code": "authentication_required"},
            ) from exc
        await audit_repository.log_event(
            session_id=resolved.session_id,
            actor="user",
            event_type="session_low_risk_grant_activated",
            tool_name=resolved.tool_name,
            risk_level=WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            policy_mode=get_current_tool_policy_mode(),
            summary=f"Activated session low-risk grant {session_grant.grant_id}",
            details={
                "grant_id": session_grant.grant_id,
                "grant_scope": GrantScope.SESSION_LOW_RISK.value,
                "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                "allowed_actions": [action.value for action in session_grant.allowed_actions],
                "note_vault_root_configured": bool(session_grant.note_vault_root),
                "max_append_bytes": session_grant.max_append_bytes,
                "operator_session_id": operator.session_id,
            },
        )

    details = details if isinstance(details, dict) else _approval_details(resolved)
    resume_message = details.get("resume_message")

    response = {
        "status": resolved.status,
        "id": resolved.id,
        "approval_id": resolved.id,
        "conversation_id": getattr(resolved, "conversation_id", None) or resolved.session_id,
        "thread_id": getattr(resolved, "thread_id", None) or resolved.session_id,
        "owner_principal_id": getattr(resolved, "owner_principal_id", None),
        "operator_session_id": getattr(resolved, "operator_session_id", None),
        "device_id": getattr(resolved, "device_id", None),
        "channel": getattr(resolved, "channel", None),
        "transport": getattr(resolved, "transport", None),
        "correlation_id": getattr(resolved, "correlation_id", None),
        "causation_id": getattr(resolved, "causation_id", None),
        "attachment_refs": _approval_attachment_refs(resolved),
    }
    if session_grant is not None:
        response["session_grant"] = _serialize_session_grant(session_grant)
    if resolved.session_id and resume_message:
        response["session_id"] = resolved.session_id
        response["resume_message"] = resume_message
    return response


@router.post("/approvals/{approval_id}/deny")
async def deny_request(approval_id: str, request: Request):
    operator = _require_approval_operator(request)
    context_manager.update_last_interaction()
    pending = await approval_repository.get(approval_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    _require_approval_owner(request, pending, operator)
    try:
        request = await approval_repository.resolve_exact(approval_id, "denied",
            expected_digest=approval_decision_digest(pending),
            owner_principal_id=operator.principal.principal_id, operator_session_id=operator.session_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"code": "approval_binding_changed"}) from exc
    if request is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if request.status != "denied":
        raise HTTPException(
            status_code=409,
            detail={"code": "approval_expired", "status": request.status},
        )

    await audit_repository.log_event(
        session_id=request.session_id,
        actor="user",
        event_type="approval_denied",
        tool_name=request.tool_name,
        risk_level=request.risk_level,
        policy_mode=get_current_tool_policy_mode(),
        summary=f"Denied high-risk action for {request.tool_name}",
    )
    return {
        "status": request.status,
        "id": request.id,
        "approval_id": request.id,
        "conversation_id": getattr(request, "conversation_id", None) or request.session_id,
        "thread_id": getattr(request, "thread_id", None) or request.session_id,
        "owner_principal_id": getattr(request, "owner_principal_id", None),
        "operator_session_id": getattr(request, "operator_session_id", None),
        "device_id": getattr(request, "device_id", None),
        "channel": getattr(request, "channel", None),
        "transport": getattr(request, "transport", None),
        "correlation_id": getattr(request, "correlation_id", None),
        "causation_id": getattr(request, "causation_id", None),
        "attachment_refs": _approval_attachment_refs(request),
    }


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    DENY = "deny"


class ApprovalDecideRequest(BaseModel):
    """Exact-digest approval decision contract (safe for scoped phone 1-tap approvals).

    Intentionally excludes ``activate_session_grant``: SESSION_LOW_RISK can never be
    activated through ``/decide`` or from a paired phone.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    decision: ApprovalDecision = Field(strict=False)
    expected_digest: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    payload_digest: str | None = Field(default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")


# Closed allowlist of tools eligible for phone 1-tap ``approve`` (phone may
# still ``deny`` any owned pending approval). All shell/process/patch/git/
# vault/settings/policy/memory/unknown tools stay cockpit-only.
_PHONE_APPROVE_ALLOWED_TOOLS = frozenset({
    "node_invoke",
})


def _is_phone_approve_forbidden(pending, details: dict) -> bool:
    """Fail-closed gate keeping non-allowlisted approvals cockpit-only for ``approve``."""
    tool_name = str(getattr(pending, "tool_name", "") or "").strip().lower()
    if tool_name not in _PHONE_APPROVE_ALLOWED_TOOLS:
        return True
    # When node_invoke carries an inner tool hint, fail closed on sensitive names too.
    inner_tool = str(details.get("tool_name") or "").strip().lower()
    if inner_tool in {"execute_code", "run_command", "start_process", "apply_workspace_patch", "engineering.repo-publication.v1"}:
        return True
    return False


@router.post("/approvals/{approval_id}/decide")
async def decide_approval(approval_id: str, body: ApprovalDecideRequest, request: Request):
    """Approve or deny a pending approval bound to its exact ``decision_digest``."""
    from src.auth.coach_phone import CoachPhoneOperator, require_current_coach_phone_owner
    from src.db.engine import get_session
    from src.work_board.repository import _begin_sqlite_immediate

    operator = _require_approval_operator(request)
    is_phone = isinstance(operator, CoachPhoneOperator)
    if is_phone:
        try:
            async with get_session() as db:
                await require_current_coach_phone_owner(db, operator)
        except AuthFailure as exc:
            raise HTTPException(status_code=401, detail={"code": exc.code}) from None

    context_manager.update_last_interaction()
    pending = await approval_repository.get(approval_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    details = _require_approval_owner(request, pending, operator)
    if pending.tool_name == "browser.forgejo-forms.v1":
        raise HTTPException(status_code=409, detail={"code": "forgejo_protected_literal_form_review_required"})
    if is_phone and body.decision is ApprovalDecision.APPROVE and _is_phone_approve_forbidden(pending, details):
        raise HTTPException(status_code=403, detail={"code": "coach_phone_approval_cockpit_required"})
    if not hmac.compare_digest(approval_decision_digest(pending), body.expected_digest):
        raise HTTPException(status_code=409, detail={"code": "approval_digest_mismatch"})

    require_exact_payload = (
        pending.tool_name in EXACT_PAYLOAD_APPROVAL_TOOLS
        or details.get("require_exact_payload_digest") is True
    )
    repo_decision = "approved" if body.decision is ApprovalDecision.APPROVE else "denied"
    expected_payload_digest = (
        body.payload_digest
        if (require_exact_payload and repo_decision == "approved")
        else None
    )

    try:
        if is_phone:
            async with get_session() as db:
                await _begin_sqlite_immediate(db)
                try:
                    await require_current_coach_phone_owner(db, operator)
                except AuthFailure as exc:
                    raise HTTPException(status_code=401, detail={"code": exc.code}) from None
                resolved = await approval_repository.resolve_exact_in_session(
                    db,
                    approval_id,
                    repo_decision,
                    expected_digest=body.expected_digest,
                    expected_payload_digest=expected_payload_digest,
                )
                if resolved is not None:
                    db.expunge(resolved)
        else:
            resolved = await approval_repository.resolve_exact(
                approval_id,
                repo_decision,
                expected_digest=body.expected_digest,
                owner_principal_id=operator.principal.principal_id,
                operator_session_id=operator.session_id,
                expected_payload_digest=expected_payload_digest,
            )
    except ValueError as exc:
        code = str(exc) if str(exc).startswith("connector_send_") else "approval_binding_changed"
        raise HTTPException(status_code=409, detail={"code": code}) from exc
    if resolved is None:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if resolved.status != repo_decision:
        raise HTTPException(
            status_code=409,
            detail={"code": "approval_expired", "status": resolved.status},
        )

    channel = "coach_phone" if is_phone else "web"
    await audit_repository.log_event(
        session_id=resolved.session_id,
        actor="user",
        event_type="approval_approved" if repo_decision == "approved" else "approval_denied",
        tool_name=resolved.tool_name,
        risk_level=resolved.risk_level,
        policy_mode=get_current_tool_policy_mode(),
        summary=f"{'Approved' if repo_decision == 'approved' else 'Denied'} exact-digest action for {resolved.tool_name}",
        details={"channel": channel, "exact_digest": True},
    )
    return {
        "status": resolved.status,
        "id": resolved.id,
        "approval_id": resolved.id,
        "decision_digest": body.expected_digest,
        "channel": channel,
        "conversation_id": getattr(resolved, "conversation_id", None) or resolved.session_id,
        "thread_id": getattr(resolved, "thread_id", None) or resolved.session_id,
        "owner_principal_id": getattr(resolved, "owner_principal_id", None),
        "operator_session_id": getattr(resolved, "operator_session_id", None),
    }


class ApprovalRevokeRequest(BaseModel):
    model_config=ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)

@router.post("/approvals/{approval_id}/revoke")
async def revoke_unconsumed_approval(approval_id: str, body: ApprovalRevokeRequest, request: Request):
    operator=_require_approval_operator(request)
    context_manager.update_last_interaction()
    row=await approval_repository.get(approval_id)
    if row is None:
        raise HTTPException(404,detail={"code":"approval_not_found"})
    _require_approval_owner(request,row,operator)
    try:
        outcome=await approval_repository.revoke_unconsumed(approval_id,expected_revision=body.expected_revision,
            owner_principal_id=operator.principal.principal_id,operator_session_id=operator.session_id)
    except LookupError as exc:
        raise HTTPException(404,detail={"code":"approval_not_found"}) from exc
    except ValueError as exc:
        raise HTTPException(409,detail={"code":"approval_revision_stale"}) from exc
    return {"approval_id":approval_id,"outcome":outcome,"effect_revocation":"not_confirmed","no_learning":True}

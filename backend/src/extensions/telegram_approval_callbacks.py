"""Deny-only Telegram inline-keyboard callbacks for pending ApprovalRequests.

Consistent with ``telegram_task_controls.py``, approving high-risk actions stays
in the cockpit with exact-digest review. Telegram callbacks only support ``deny``
and re-verify Telegram pairing/consent, operator authority, grant, session
binding, and decision digest inside the same SQLite writer transaction.

Callback format: ``appr:<approval_id>:deny:<digest_prefix12>``
"""

from __future__ import annotations

import hmac
import json
from datetime import datetime, timezone
from typing import Any

from src.approval.repository import approval_decision_digest, approval_repository
from src.auth.service import AuthFailure, authenticate_principal
from src.db import engine as db_engine
from src.db.models import ApprovalRequest, TelegramTransportState
from src.security.trust_contract import AuthorityGrant
from src.utils.clock import get_clock
from src.work_board.repository import _begin_sqlite_immediate

CALLBACK_PREFIX = "appr:"
_ALLOWED_DECISIONS = frozenset({"deny"})


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build_approval_reply_markup(approval_id: str, decision_digest: str) -> dict[str, Any]:
    """Build a deny-only Telegram InlineKeyboardMarkup for one pending approval."""
    aid = str(approval_id or "").strip()
    digest_prefix = str(decision_digest or "").strip()[:12]
    if not aid or len(digest_prefix) < 12 or ":" in aid:
        raise ValueError("invalid_approval_callback_binding")
    return {
        "inline_keyboard": [
            [
                {
                    "text": "Deny",
                    "callback_data": f"{CALLBACK_PREFIX}{aid}:deny:{digest_prefix}",
                }
            ]
        ]
    }


def is_approval_callback_data(data: object) -> bool:
    return isinstance(data, str) and data.startswith(CALLBACK_PREFIX)


def parse_approval_callback_data(data: str) -> tuple[str, str, str] | None:
    if not is_approval_callback_data(data):
        return None
    parts = data.split(":")
    if len(parts) != 4:
        return None
    _, approval_id, decision, digest_prefix = parts
    if not approval_id or decision not in _ALLOWED_DECISIONS or len(digest_prefix) != 12:
        return None
    return approval_id, decision, digest_prefix


def _connector_payload_digest(row: ApprovalRequest) -> str | None:
    if not row.details_json:
        return None
    try:
        details = json.loads(row.details_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if isinstance(details, dict) and isinstance(details.get("payload_digest"), str):
        return details["payload_digest"].strip() or None
    return None


async def handle_approval_callback(
    payload: dict[str, Any],
    *,
    owner_principal_id: str,
    operator_id: int,
    chat_id: int,
    expected_operator_id: int | None,
    expected_chat_id: int | None,
    expected_pairing_id: str | None = None,
) -> dict[str, Any]:
    """Validate authority and deny a pending ApprovalRequest from Telegram."""
    if (
        isinstance(operator_id, bool)
        or isinstance(chat_id, bool)
        or not isinstance(operator_id, int)
        or not isinstance(chat_id, int)
        or operator_id <= 0
        or chat_id <= 0
    ):
        return {"status": "blocked", "reason_code": "telegram_callback_invalid"}
    if expected_operator_id is None or expected_chat_id is None:
        return {"status": "blocked", "reason_code": "telegram_pairing_not_active"}
    if operator_id != expected_operator_id or chat_id != expected_chat_id:
        return {"status": "blocked", "reason_code": "telegram_identity_not_allowlisted"}

    query = payload.get("callback_query")
    if not isinstance(query, dict):
        return {"status": "blocked", "reason_code": "telegram_callback_invalid"}
    raw_data = query.get("data")
    if isinstance(raw_data, str) and raw_data.startswith(CALLBACK_PREFIX):
        parts = raw_data.split(":")
        if len(parts) == 4 and parts[2] == "approve":
            return {"status": "blocked", "reason_code": "approval_approve_cockpit_only"}
    parsed = parse_approval_callback_data(raw_data) if isinstance(raw_data, str) else None
    if parsed is None:
        return {"status": "blocked", "reason_code": "telegram_callback_invalid"}
    approval_id, decision, digest_prefix = parsed

    now = get_clock().now(timezone.utc)
    async with db_engine.get_session() as db:
        await _begin_sqlite_immediate(db)
        tg_state = await db.get(TelegramTransportState, "telegram")
        if tg_state is None or tg_state.pairing_state != "active" or tg_state.revoked_at is not None:
            return {"status": "blocked", "reason_code": "telegram_pairing_not_active"}
        if expected_pairing_id is not None and tg_state.pairing_id != expected_pairing_id:
            return {"status": "blocked", "reason_code": "telegram_pairing_changed"}
        if (
            tg_state.owner_principal_id != owner_principal_id
            or tg_state.operator_id != operator_id
            or tg_state.chat_id != chat_id
        ):
            return {"status": "blocked", "reason_code": "telegram_identity_not_allowlisted"}
        pairing_exp = _aware(tg_state.pairing_expires_at)
        if pairing_exp is not None and pairing_exp <= now:
            return {"status": "blocked", "reason_code": "telegram_pairing_expired"}
        consent_exp = _aware(tg_state.transit_consent_expires_at)
        if not tg_state.transit_consent_reference or consent_exp is None or consent_exp <= now:
            return {"status": "blocked", "reason_code": "consent_missing"}

        try:
            operator = await authenticate_principal(owner_principal_id, db=db)
        except AuthFailure:
            return {"status": "blocked", "reason_code": "approval_authority_changed"}
        grants = {str(getattr(item, "value", item)) for item in getattr(operator.principal, "grants", ())}
        if AuthorityGrant.CAPABILITY_EXECUTE.value not in grants:
            return {"status": "blocked", "reason_code": "approval_authority_forbidden"}

        row = await db.get(ApprovalRequest, approval_id)
        if row is None:
            return {"status": "blocked", "reason_code": "approval_not_found"}
        if str(getattr(row, "owner_principal_id", "") or "") != owner_principal_id:
            return {"status": "blocked", "reason_code": "approval_owner_mismatch"}
        if row.operator_session_id and operator.session_id != row.operator_session_id:
            return {"status": "blocked", "reason_code": "approval_session_mismatch"}
        if row.status != "pending":
            return {"status": "blocked", "reason_code": "approval_not_pending"}
        full_digest = approval_decision_digest(row)
        if not full_digest or not hmac.compare_digest(full_digest[:12], digest_prefix):
            return {"status": "blocked", "reason_code": "approval_digest_mismatch"}
        repo_decision = "denied"
        try:
            resolved = await approval_repository.resolve_exact_in_session(
                db,
                approval_id,
                repo_decision,
                expected_digest=full_digest,
                expected_payload_digest=_connector_payload_digest(row),
            )
        except ValueError:
            return {"status": "blocked", "reason_code": "approval_binding_changed"}
        if resolved is None:
            return {"status": "blocked", "reason_code": "approval_not_pending"}
        if resolved.status != "denied":
            return {
                "status": "blocked",
                "reason_code": f"approval_{resolved.status}",
                "approval_id": approval_id,
                "decision": resolved.status,
            }
        return {
            "status": "accepted",
            "reason_code": "approval_denied",
            "approval_id": approval_id,
            "decision": "denied",
        }

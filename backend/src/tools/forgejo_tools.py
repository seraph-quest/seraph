"""Read-only Forgejo connection status tool (zero external provider contact)."""

from __future__ import annotations

import json

from smolagents import tool  # type: ignore[import-untyped]

from src.api.forgejo import ForgejoOwner
from src.approval.runtime import get_current_operator
from src.browser.forgejo_issue_title import ForgejoError
from src.integrations.forgejo_controls import forgejo_service
from src.tools._personal_ops_auth import (
    ToolOutcomeStatus,
    require_operator_context,
    run_async,
)


async def _connection_status_async() -> str:
    context = require_operator_context("forgejo_connection_status")
    operator = get_current_operator()
    token_hash = getattr(operator, "_token_hash", None) if operator is not None else None
    if not token_hash or not isinstance(token_hash, str):
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "provider_contact": False,
                "reason": "forgejo_original_authenticated_root_inactive",
                "message": "An active verified operator login root is required to inspect Forgejo connection status.",
            },
            ensure_ascii=False,
        )
    owner = ForgejoOwner(
        principal_id=context.principal_id,
        session_id=context.operator_session_id,
        authenticated_token_hash=token_hash,
    )
    try:
        view = await forgejo_service.connection(owner)
    except ForgejoError as exc:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "provider_contact": False,
                "reason": exc.reason,
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "provider_contact": False,
            "configured": bool(view.get("configured", False)),
            "connection_id": view.get("connection_id"),
            "state": view.get("state"),
            "revision": view.get("revision"),
            "site_profile": view.get("site_profile"),
            "provider_login": view.get("provider_login") or "",
            "read_consent_active": bool(view.get("read_consent_active", False)),
            "read_consent_revision": view.get("read_consent_revision"),
            "reviewed_form_profile_ids": list(view.get("reviewed_form_profile_ids") or ()),
            "available": bool(view.get("available", False)),
        },
        ensure_ascii=False,
    )


@tool
def forgejo_connection_status() -> str:
    """Inspect the operator's Forgejo connection and consent status without contacting Forgejo."""
    return run_async(_connection_status_async())

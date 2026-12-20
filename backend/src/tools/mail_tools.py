"""Read-only Gmail connection and bound-message metadata tools (zero external contact)."""

from __future__ import annotations

import json
from datetime import timezone

from smolagents import tool  # type: ignore[import-untyped]
from sqlalchemy import func, select as sa_select
from sqlmodel import col, select

from src.db import engine as db_engine
from src.db.models import (
    GoogleServiceConnection,
    MailLabelBinding,
    MailMessageBinding,
    MailReadConsent,
)
from src.integrations.gmail_read import GMAIL_SERVICE
from src.tools._personal_ops_auth import (
    ToolOutcomeStatus,
    assert_live_operator_session,
    aware_utc,
    clamp_int,
    require_operator_context,
    run_async,
    safe_utc_iso,
)
from src.utils.clock import get_clock

_DEFAULT_MESSAGE_LIMIT = 10
_MIN_MESSAGE_LIMIT = 1
_MAX_MESSAGE_LIMIT = 25


async def _list_connections_async() -> str:
    context = require_operator_context("mail_list_connections")
    now = get_clock().now(timezone.utc)
    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "mail_list_connections")
        connections = (
            await db.execute(
                select(GoogleServiceConnection)
                .where(
                    col(GoogleServiceConnection.owner_principal_id) == context.principal_id,
                    col(GoogleServiceConnection.owner_session_id) == context.operator_session_id,
                    col(GoogleServiceConnection.service) == GMAIL_SERVICE,
                )
                .order_by(col(GoogleServiceConnection.created_at).desc())
                .limit(25)
            )
        ).scalars().all()
        if not connections:
            return json.dumps(
                {
                    "status": ToolOutcomeStatus.EMPTY.value,
                    "provider_contact": False,
                    "connections": [],
                    "message": "No Gmail connections found. Connect Gmail in Settings -> Connectors.",
                },
                ensure_ascii=False,
            )

        items = []
        for conn in connections:
            label_count = int(
                (
                    await db.execute(
                        select(func.count(col(MailLabelBinding.label_id))).where(
                            col(MailLabelBinding.owner_principal_id) == context.principal_id,
                            col(MailLabelBinding.owner_session_id) == context.operator_session_id,
                            col(MailLabelBinding.connection_id) == conn.connection_id,
                            col(MailLabelBinding.connection_revision) == conn.revision,
                            col(MailLabelBinding.state) == "active",
                        )
                    )
                ).scalar_one()
                or 0
            )
            consents = (
                await db.execute(
                    select(MailReadConsent).where(
                        col(MailReadConsent.owner_principal_id) == context.principal_id,
                        col(MailReadConsent.owner_session_id) == context.operator_session_id,
                        col(MailReadConsent.connection_id) == conn.connection_id,
                    )
                )
            ).scalars().all()
            active_expiries = [
                exp
                for row in consents
                if row.state == "active"
                and bool(row.source_read_allowed)
                and (exp := aware_utc(row.expires_at)) is not None
                and exp > now
            ]
            items.append(
                {
                    "connection_id": conn.connection_id,
                    "label": conn.label,
                    "state": conn.state,
                    "revision": conn.revision,
                    "scope_status": conn.scope_status or "scope_unverified",
                    "active_label_count": label_count,
                    "active_read_consent_count": len(active_expiries),
                    "latest_consent_expires_at": (
                        safe_utc_iso(max(active_expiries)) if active_expiries else None
                    ),
                    "updated_at": safe_utc_iso(conn.updated_at),
                }
            )
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "provider_contact": False,
            "count": len(items),
            "connections": items,
        },
        ensure_ascii=False,
    )


async def _list_messages_async(limit: int, connection_id: str) -> str:
    context = require_operator_context("mail_list_messages")
    now = get_clock().now(timezone.utc)
    clean_connection_id = connection_id.strip()

    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "mail_list_messages")
        conn_stmt = select(GoogleServiceConnection).where(
            col(GoogleServiceConnection.owner_principal_id) == context.principal_id,
            col(GoogleServiceConnection.owner_session_id) == context.operator_session_id,
            col(GoogleServiceConnection.service) == GMAIL_SERVICE,
            col(GoogleServiceConnection.state) == "active",
        )
        if clean_connection_id:
            conn_stmt = conn_stmt.where(col(GoogleServiceConnection.connection_id) == clean_connection_id)
        active_connections = (await db.execute(conn_stmt)).scalars().all()
        if not active_connections:
            return json.dumps(
                {
                    "status": ToolOutcomeStatus.REFUSED.value,
                    "provider_contact": False,
                    "reason": "mail_connection_not_active",
                    "message": "No active Gmail connection found. Connect and verify Gmail in Settings -> Connectors.",
                },
                ensure_ascii=False,
            )

        active_conn_ids = {row.connection_id for row in active_connections}
        consents = (
            await db.execute(
                select(MailReadConsent).where(
                    col(MailReadConsent.owner_principal_id) == context.principal_id,
                    col(MailReadConsent.owner_session_id) == context.operator_session_id,
                    col(MailReadConsent.connection_id).in_(active_conn_ids),
                    col(MailReadConsent.state) == "active",
                    col(MailReadConsent.source_read_allowed) == True,  # noqa: E712
                )
            )
        ).scalars().all()
        active_consent_ids = {
            row.consent_id
            for row in consents
            if (exp := aware_utc(row.expires_at)) is not None and exp > now
        }
        if not active_consent_ids:
            return json.dumps(
                {
                    "status": ToolOutcomeStatus.REFUSED.value,
                    "provider_contact": False,
                    "reason": "mail_read_consent_required",
                    "message": "Active Gmail read consent is required. Enable or renew consent in Settings -> Connectors.",
                },
                ensure_ascii=False,
            )

        # Project only non-secret binding metadata scoped to active consent IDs;
        # never select or return encrypted provider IDs or deleted/redacted bindings.
        rows = (
            await db.execute(
                sa_select(
                    col(MailMessageBinding.message_binding_id),
                    col(MailMessageBinding.connection_id),
                    col(MailMessageBinding.message_key),
                    col(MailMessageBinding.thread_key),
                    col(MailMessageBinding.received_at),
                    col(MailMessageBinding.fetched_at),
                    col(MailMessageBinding.status),
                )
                .where(
                    col(MailMessageBinding.owner_principal_id) == context.principal_id,
                    col(MailMessageBinding.owner_session_id) == context.operator_session_id,
                    col(MailMessageBinding.connection_id).in_(active_conn_ids),
                    col(MailMessageBinding.source_consent_id).in_(active_consent_ids),
                    col(MailMessageBinding.status).notin_(("deleted", "redacted")),
                )
                .order_by(
                    col(MailMessageBinding.received_at).desc(),
                    col(MailMessageBinding.fetched_at).desc(),
                )
                .limit(limit)
            )
        ).all()

    if not rows:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.EMPTY.value,
                "provider_contact": False,
                "messages": [],
                "message": "No locally bound Gmail messages found. Sync mail in Settings -> Connectors.",
            },
            ensure_ascii=False,
        )

    messages = [
        {
            "message_binding_id": row[0],
            "connection_id": row[1],
            "message_key": row[2],
            "thread_key": row[3],
            "received_at": safe_utc_iso(row[4]) if row[4] is not None else None,
            "fetched_at": safe_utc_iso(row[5]),
            "status": row[6],
        }
        for row in rows
    ]
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "provider_contact": False,
            "count": len(messages),
            "messages": messages,
        },
        ensure_ascii=False,
    )


@tool
def mail_list_connections() -> str:
    """List the operator's Gmail connections, label counts, and active read-consent status without contacting Gmail."""
    return run_async(_list_connections_async())


@tool
def mail_list_messages(limit: int = _DEFAULT_MESSAGE_LIMIT, connection_id: str = "") -> str:
    """List metadata for locally bound Gmail messages under active read consent without contacting Gmail.

    Args:
        limit: Maximum number of bound message metadata rows to return (clamped to 1-25, default 10).
        connection_id: Optional Gmail connection id to filter by.
    """
    clamped = clamp_int(
        limit,
        default=_DEFAULT_MESSAGE_LIMIT,
        minimum=_MIN_MESSAGE_LIMIT,
        maximum=_MAX_MESSAGE_LIMIT,
    )
    return run_async(_list_messages_async(clamped, str(connection_id or "")))

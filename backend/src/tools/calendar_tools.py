"""Read-only Google Calendar connection and bound-event metadata tools (zero external contact)."""

from __future__ import annotations

import json
from datetime import timezone

from smolagents import tool  # type: ignore[import-untyped]
from sqlalchemy import select as sa_select
from sqlmodel import col, select

from src.db import engine as db_engine
from src.db.models import (
    CalendarEventBinding,
    CalendarPrepReceipt,
    CalendarReadConsent,
    GoogleServiceConnection,
)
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

_CALENDAR_SERVICE = "calendar_readonly"
_DEFAULT_EVENT_LIMIT = 20
_MIN_EVENT_LIMIT = 1
_MAX_EVENT_LIMIT = 30


async def _list_connections_async() -> str:
    context = require_operator_context("calendar_list_connections")
    now = get_clock().now(timezone.utc)
    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "calendar_list_connections")
        connections = (
            await db.execute(
                select(GoogleServiceConnection)
                .where(
                    col(GoogleServiceConnection.owner_principal_id) == context.principal_id,
                    col(GoogleServiceConnection.owner_session_id) == context.operator_session_id,
                    col(GoogleServiceConnection.service) == _CALENDAR_SERVICE,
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
                    "message": "No Google Calendar connections found. Connect Calendar in Settings -> Connectors.",
                },
                ensure_ascii=False,
            )

        items = []
        for conn in connections:
            consents = (
                await db.execute(
                    select(CalendarReadConsent).where(
                        col(CalendarReadConsent.owner_principal_id) == context.principal_id,
                        col(CalendarReadConsent.owner_session_id) == context.operator_session_id,
                        col(CalendarReadConsent.connection_id) == conn.connection_id,
                    )
                )
            ).scalars().all()
            active_expiries = [
                exp
                for row in consents
                if row.state == "active"
                and (exp := aware_utc(row.expires_at)) is not None
                and exp > now
            ]
            items.append(
                {
                    "connection_id": conn.connection_id,
                    "label": conn.label,
                    "state": conn.state,
                    "revision": conn.revision,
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


async def _list_events_async(limit: int, connection_id: str) -> str:
    context = require_operator_context("calendar_list_events")
    now = get_clock().now(timezone.utc)
    clean_connection_id = connection_id.strip()

    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "calendar_list_events")
        conn_stmt = select(GoogleServiceConnection).where(
            col(GoogleServiceConnection.owner_principal_id) == context.principal_id,
            col(GoogleServiceConnection.owner_session_id) == context.operator_session_id,
            col(GoogleServiceConnection.service) == _CALENDAR_SERVICE,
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
                    "reason": "calendar_connection_not_active",
                    "message": "No active Google Calendar connection found. Connect and verify Calendar in Settings -> Connectors.",
                },
                ensure_ascii=False,
            )

        active_conn_ids = {row.connection_id for row in active_connections}
        consents = (
            await db.execute(
                select(CalendarReadConsent).where(
                    col(CalendarReadConsent.owner_principal_id) == context.principal_id,
                    col(CalendarReadConsent.owner_session_id) == context.operator_session_id,
                    col(CalendarReadConsent.connection_id).in_(active_conn_ids),
                    col(CalendarReadConsent.state) == "active",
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
                    "reason": "calendar_read_consent_required",
                    "message": "Active Google Calendar read consent is required. Enable or renew consent in Settings -> Connectors.",
                },
                ensure_ascii=False,
            )

        # Project only non-secret binding metadata scoped to active consent IDs;
        # never select or return *_private columns.
        rows = (
            await db.execute(
                sa_select(
                    col(CalendarEventBinding.event_binding_id),
                    col(CalendarEventBinding.connection_id),
                    col(CalendarEventBinding.consent_id),
                    col(CalendarEventBinding.event_key),
                    col(CalendarEventBinding.event_revision),
                    col(CalendarEventBinding.fetched_at),
                    col(CalendarEventBinding.state),
                    col(CalendarEventBinding.revision),
                )
                .where(
                    col(CalendarEventBinding.owner_principal_id) == context.principal_id,
                    col(CalendarEventBinding.owner_session_id) == context.operator_session_id,
                    col(CalendarEventBinding.connection_id).in_(active_conn_ids),
                    col(CalendarEventBinding.consent_id).in_(active_consent_ids),
                    col(CalendarEventBinding.state) != "revoked",
                )
                .order_by(col(CalendarEventBinding.fetched_at).desc())
                .limit(limit)
            )
        ).all()

        prep_status_by_binding: dict[str, str] = {}
        if rows:
            binding_ids = [row[0] for row in rows]
            receipt_rows = (
                await db.execute(
                    sa_select(
                        col(CalendarPrepReceipt.event_binding_id),
                        col(CalendarPrepReceipt.status),
                    )
                    .where(
                        col(CalendarPrepReceipt.owner_principal_id) == context.principal_id,
                        col(CalendarPrepReceipt.owner_session_id) == context.operator_session_id,
                        col(CalendarPrepReceipt.event_binding_id).in_(binding_ids),
                    )
                    .order_by(
                        col(CalendarPrepReceipt.created_at).desc(),
                        col(CalendarPrepReceipt.receipt_id).desc(),
                    )
                )
            ).all()
            for binding_id, receipt_status in receipt_rows:
                prep_status_by_binding.setdefault(str(binding_id), str(receipt_status))

    if not rows:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.EMPTY.value,
                "provider_contact": False,
                "events": [],
                "message": "No locally bound Google Calendar events found. Sync calendar events in Settings -> Connectors.",
            },
            ensure_ascii=False,
        )

    events = [
        {
            "event_binding_id": row[0],
            "connection_id": row[1],
            "consent_id": row[2],
            "event_key": row[3],
            "event_revision": row[4],
            "fetched_at": safe_utc_iso(row[5]),
            "state": row[6],
            "revision": row[7],
            "latest_prep_status": prep_status_by_binding.get(str(row[0])),
        }
        for row in rows
    ]
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "provider_contact": False,
            "count": len(events),
            "events": events,
        },
        ensure_ascii=False,
    )


@tool
def calendar_list_connections() -> str:
    """List the operator's Google Calendar connections and active read-consent status without contacting Google."""
    return run_async(_list_connections_async())


@tool
def calendar_list_events(limit: int = _DEFAULT_EVENT_LIMIT, connection_id: str = "") -> str:
    """List metadata for locally bound Google Calendar events under active read consent without contacting Google.

    Args:
        limit: Maximum number of bound event metadata rows to return (clamped to 1-30, default 20).
        connection_id: Optional Calendar connection id to filter by.
    """
    clamped = clamp_int(
        limit,
        default=_DEFAULT_EVENT_LIMIT,
        minimum=_MIN_EVENT_LIMIT,
        maximum=_MAX_EVENT_LIMIT,
    )
    return run_async(_list_events_async(clamped, str(connection_id or "")))

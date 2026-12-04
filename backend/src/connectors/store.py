"""Transaction helpers for ``ConnectorConnection`` rows (#1309, slice 2).

Every state change is one SQLite writer transaction (``BEGIN IMMEDIATE``)
that re-reads the row, decides and writes, and writes its audit row in the
same transaction, so the audit trail and the row can never disagree.
Audit details carry fixed names, ids and revisions only: never a vault key,
fingerprint, token, code or ``state`` value.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any

from sqlalchemy import text

from src.utils.clock import get_clock

STATES = ("preparing", "ready", "revoking", "revoked", "needs_reconnect")
AUDIT_TOOL = "connector_sdk"


@dataclass(frozen=True)
class ConnectorOwner:
    """Server-derived operator identity; never accepted from a browser body."""
    principal_id: str
    session_id: str


def now() -> datetime:
    return get_clock().now(timezone.utc)


def aware(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; every stored time is UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


async def begin_write(db: Any) -> None:
    """Take SQLite's writer lock before the first read, so read-decide-write is serialised."""
    if db.get_bind().dialect.name == "sqlite":
        if db.in_transaction():
            await db.commit()
        await db.execute(text("BEGIN IMMEDIATE"))


async def load_row(db: Any, connection_id: str) -> Any:
    from src.db.models import ConnectorConnection
    return await db.get(ConnectorConnection, connection_id, populate_existing=True)


def owned(row: Any, owner: ConnectorOwner) -> bool:
    return row is not None and row.owner_principal_id == owner.principal_id


def add_audit(db: Any, event_type: str, summary: str, details: dict[str, Any], *, actor: str,
              risk_level: str = "medium") -> None:
    """One audit row inside the caller's transaction."""
    from src.db.models import AuditEvent
    db.add(AuditEvent(actor=actor, event_type=event_type, tool_name=AUDIT_TOOL, risk_level=risk_level,
                      summary=summary, details_json=json.dumps(details, sort_keys=True)))


def audit_details(row: Any, **extra: Any) -> dict[str, Any]:
    return {"connector_id": row.connector_id, "connection_id": row.connection_id, **extra}


__all__ = ["AUDIT_TOOL", "STATES", "ConnectorOwner", "add_audit", "audit_details", "aware", "begin_write",
           "load_row", "now", "owned"]

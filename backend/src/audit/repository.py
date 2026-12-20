"""Persistence helpers for structured audit events."""

import json
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select, col

from src.coach.evidence import EvidenceReadGrant, SourceEvidence, require_evidence_read
from src.db.engine import bound_lock_wait, get_session
from src.db.models import AuditEvent
from src.db.session_refs import ensure_sessions_exist


class AuditRepository:
    async def coach_briefing_evidence(self, db: AsyncSession, grant: EvidenceReadGrant) -> SourceEvidence | None:
        # The briefing may contain screen-derived or message content. Only the
        # occurrence receipt is eligible for Coach, never its body or details.
        if not await require_evidence_read(db, grant, source="daily_briefing", owner_domain="seraph.audit.v1"):
            return None
        observed = await db.scalar(
            select(AuditEvent.created_at).where(
                AuditEvent.actor == "system",
                AuditEvent.event_type == "scheduler_job_succeeded",
                AuditEvent.tool_name == "daily_briefing",
            ).order_by(col(AuditEvent.created_at).desc()).limit(1)
        )
        return SourceEvidence(source="daily_briefing", observed_at=observed) if observed is not None else None

    async def log_event(
        self,
        *,
        event_type: str,
        summary: str,
        session_id: str | None = None,
        actor: str = "agent",
        tool_name: str | None = None,
        risk_level: str = "low",
        policy_mode: str = "full",
        details: dict[str, Any] | None = None,
        lock_wait_ms: int | None = None,
    ) -> AuditEvent:
        async with get_session() as db:
            if lock_wait_ms is not None:
                # Best-effort audits on read paths give up instead of queueing.
                await bound_lock_wait(db, lock_wait_ms)
            await ensure_sessions_exist(db, [session_id])
            event = AuditEvent(
                session_id=session_id,
                actor=actor,
                event_type=event_type,
                tool_name=tool_name,
                risk_level=risk_level,
                policy_mode=policy_mode,
                summary=summary,
                details_json=json.dumps(details) if details is not None else None,
            )
            db.add(event)
            await db.flush()
            db.expunge(event)
            return event

    async def list_events(
        self,
        *,
        limit: int = 20,
        session_id: str | None = None,
        since: datetime | None = None,
    ) -> list[dict]:
        limit = min(max(limit, 1), 500)
        async with get_session() as db:
            stmt = select(AuditEvent).order_by(col(AuditEvent.created_at).desc()).limit(limit)
            if session_id:
                stmt = stmt.where(AuditEvent.session_id == session_id)
            if since:
                stmt = stmt.where(AuditEvent.created_at >= since)

            result = await db.execute(stmt)
            events = result.scalars().all()
            return [
                {
                    "id": event.id,
                    "session_id": event.session_id,
                    "actor": event.actor,
                    "event_type": event.event_type,
                    "tool_name": event.tool_name,
                    "risk_level": event.risk_level,
                    "policy_mode": event.policy_mode,
                    "summary": event.summary,
                    "details": json.loads(event.details_json) if event.details_json else None,
                    "created_at": event.created_at.isoformat(),
                }
                for event in events
            ]


audit_repository = AuditRepository()

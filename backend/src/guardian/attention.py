"""Unified owner-fenced attention projection for the Guardian Inbox (#1638).

Projects active items from:
- ``guardian_inbox`` (``src.guardian.inbox.list_owned_items``)
- ``programme_digest`` (``src.guardian.programme_digest.list_digests``)
- ``guardian_opportunity`` (``src.guardian.opportunities.list_history``)
- ``coach_checkin`` (opaque due markers only — zero private Coach prose)
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from src.auth.service import AuthFailure, AuthenticatedOperator
from src.coach.checkin_delivery import held_id
from src.coach.checkins import CheckinKind
from src.db import engine as db_engine
from src.db.models import OperatorIdentity, OperatorSession, QueuedInsight
from src.guardian import inbox as inbox_service
from src.guardian import opportunities as opportunity_service
from src.guardian import programme_digest as programme_digest_service
from src.guardian.goal_programmes import GoalProgrammeError
from src.guardian.opportunity_contracts import OpportunityError
from src.work_board.repository import BoardError


class AttentionSourceKind(StrEnum):
    GUARDIAN_INBOX = "guardian_inbox"
    PROGRAMME_DIGEST = "programme_digest"
    GUARDIAN_OPPORTUNITY = "guardian_opportunity"
    COACH_CHECKIN = "coach_checkin"


def _parse_sort_ts(raw: Any) -> float:
    if isinstance(raw, datetime):
        dt = raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
        return dt.timestamp()
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _iso_or_none(raw: Any) -> str | None:
    if isinstance(raw, datetime):
        dt = raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
        return dt.isoformat()
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


async def build_attention_projection(
    *,
    operator: AuthenticatedOperator,
    limit: int = 50,
) -> dict[str, Any]:
    """Return one deduplicated, deterministically sorted owner-scoped attention feed."""
    bounded_limit = max(1, min(int(limit), 50))
    projected: list[dict[str, Any]] = []
    degraded_sources: list[str] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(item: dict[str, Any]) -> None:
        key = (str(item["source_kind"]), str(item["id"]))
        if key in seen_keys:
            return
        seen_keys.add(key)
        projected.append(item)

    # 1. Durable Guardian Inbox items
    try:
        inbox_payload = await inbox_service.list_owned_items(
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            limit=bounded_limit,
            operator=operator,
        )
        for raw in inbox_payload.get("items", []):
            if not isinstance(raw, dict):
                continue
            if str(raw.get("source_kind") or "") == AttentionSourceKind.GUARDIAN_OPPORTUNITY.value:
                continue
            item_id = str(raw.get("id") or raw.get("item_id") or "").strip()
            if not item_id:
                continue
            state = str(raw.get("state") or raw.get("status") or "open")
            if state in {"dismissed", "accepted", "completed", "archived", "resolved", "expired"}:
                continue
            allowed = raw.get("allowed_actions")
            _add(
                {
                    "id": item_id,
                    "source_kind": AttentionSourceKind.GUARDIAN_INBOX.value,
                    "title": str(raw.get("title") or raw.get("headline") or "Guardian Inbox Item"),
                    "summary": str(raw.get("summary") or raw.get("why_now") or ""),
                    "state": state,
                    "revision": int(raw.get("revision") or 1),
                    "created_at": _iso_or_none(raw.get("created_at")),
                    "updated_at": _iso_or_none(raw.get("updated_at") or raw.get("created_at")),
                    "available_actions": list(allowed) if isinstance(allowed, (list, tuple)) else [],
                }
            )
    except inbox_service.InboxError:
        degraded_sources.append(AttentionSourceKind.GUARDIAN_INBOX.value)

    # 2. Programme Digest actionable findings
    try:
        digest_payload = await programme_digest_service.list_digests(operator=operator)
        for digest_entry in digest_payload.get("digests", []):
            if not isinstance(digest_entry, dict):
                continue
            digest_created = _iso_or_none(digest_entry.get("created_at"))
            for finding in digest_entry.get("findings", []):
                if not isinstance(finding, dict) or not finding.get("actionable"):
                    continue
                finding_id = str(finding.get("id") or "").strip()
                if not finding_id:
                    continue
                _add(
                    {
                        "id": finding_id,
                        "source_kind": AttentionSourceKind.PROGRAMME_DIGEST.value,
                        "title": "Programme Digest Finding",
                        "summary": str(finding.get("text") or ""),
                        "state": "actionable",
                        "revision": int(finding.get("goal_revision") or 1),
                        "created_at": digest_created,
                        "updated_at": digest_created,
                        "available_actions": ["accept_followup", "dismiss"],
                    }
                )
    except (AuthFailure, GoalProgrammeError, BoardError):
        degraded_sources.append(AttentionSourceKind.PROGRAMME_DIGEST.value)

    # 3. Guardian Opportunities (list_history bounds limit <= 20)
    try:
        opp_payload = await opportunity_service.list_history(
            owner=operator.principal.principal_id,
            root_id=operator.session_id,
            limit=min(bounded_limit, 20),
            operator=operator,
        )
        for raw in opp_payload.get("items", []):
            if not isinstance(raw, dict):
                continue
            opp_id = str(raw.get("id") or raw.get("opportunity_id") or "").strip()
            if not opp_id:
                continue
            state = str(raw.get("state") or raw.get("status") or "proposed")
            if state in {"cancelled", "dismissed", "completed", "expired", "accepted", "silent"}:
                continue
            allowed = raw.get("allowed_actions")
            _add(
                {
                    "id": opp_id,
                    "source_kind": AttentionSourceKind.GUARDIAN_OPPORTUNITY.value,
                    "title": str(raw.get("title") or "Guardian Opportunity"),
                    "summary": str(raw.get("summary") or raw.get("why_now") or ""),
                    "state": state,
                    "revision": int(raw.get("revision") or 1),
                    "created_at": _iso_or_none(raw.get("created_at")),
                    "updated_at": _iso_or_none(raw.get("updated_at") or raw.get("created_at")),
                    "available_actions": list(allowed) if isinstance(allowed, (list, tuple)) else [],
                }
            )
    except OpportunityError:
        degraded_sources.append(AttentionSourceKind.GUARDIAN_OPPORTUNITY.value)

    # 4. Due Coach check-in opaque markers (NEVER read or project journal prose)
    from src.runtime_plugins.coach_seam import coach_seam

    if coach_seam.evaluate() is None:
        owner_identity_id = str(getattr(operator, "operator_identity_id", "") or "").strip()
        if not owner_identity_id and getattr(operator, "principal", None) is not None:
            async with db_engine.get_session() as db:
                sess = await db.get(OperatorSession, operator.session_id)
                if (
                    sess is not None
                    and sess.revoked_at is None
                    and not sess.is_bearer_tombstone
                    and sess.principal_id == operator.principal.principal_id
                ):
                    owner_identity_id = str(sess.operator_identity_id or "").strip()
        if owner_identity_id:
            async with db_engine.get_session() as db:
                identity = await db.get(OperatorIdentity, owner_identity_id)
                if identity is not None and identity.revoked_at is None:
                    for kind in CheckinKind:
                        held = await db.get(QueuedInsight, held_id(owner_identity_id, kind))
                        if held is None:
                            continue
                        created_iso = _iso_or_none(held.created_at)
                        _add(
                            {
                                "id": held.id,
                                "source_kind": AttentionSourceKind.COACH_CHECKIN.value,
                                "kind": kind.value,
                                "day": held.content,
                                "title": f"{kind.value.title()} check-in due",
                                "summary": "Due check-in ready for Sanctum.",
                                "state": "due",
                                "revision": 1,
                                "created_at": created_iso,
                                "updated_at": created_iso,
                                "available_actions": ["discuss"],
                            }
                        )

    projected.sort(
        key=lambda item: (
            -_parse_sort_ts(item.get("updated_at") or item.get("created_at")),
            str(item["source_kind"]),
            str(item["id"]),
        )
    )
    total_count = len(projected)
    counts: dict[str, int] = {kind.value: 0 for kind in AttentionSourceKind}
    for item in projected:
        counts[item["source_kind"]] = counts.get(item["source_kind"], 0) + 1
    items = projected[:bounded_limit]

    return {
        "items": items,
        "unread_count": total_count,
        "truncated": total_count > bounded_limit,
        "counts_by_source": counts,
        "degraded_sources": degraded_sources,
    }

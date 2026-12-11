"""Private Coach items parked in the existing held insight store."""

import hashlib
import json
from datetime import date, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from src.coach.checkins import CheckinKind, CheckinPlan, plan_checkin
from src.coach.journal_contracts import CheckinPreferences
from src.db.coach_models import CoachJournalItem
from src.db.models import NativeNotificationOutbox, OperatorIdentity, OperatorSession, QueuedInsight
from src.observer.user_state import InterruptionMode, UserState

HELD_TYPE = "coach_checkin"


def held_id(owner: str, kind: CheckinKind) -> str:
    scope = hashlib.sha256(f"{owner}:{kind.value}".encode()).hexdigest()
    return f"coach-checkin-{scope}"


async def answer_exists(db: AsyncSession, owner: str, kind: CheckinKind, day: date) -> bool:
    key = f"checkin:{kind.value}:{day.isoformat()}"
    return (
        await db.get(CoachJournalItem, (owner, "checkin_answers", key)) is not None
        or await db.get(CoachJournalItem, (owner, "kv", key)) is not None
    )


async def prepare_held(
    db: AsyncSession,
    owner: str,
    kind: CheckinKind,
    local_now: datetime,
    preferences: CheckinPreferences,
    *,
    present: bool = False,
    stage: bool = True,
) -> CheckinPlan:
    """Materialize or replace one bounded held item, inside the canonical writer."""
    identity = held_id(owner, kind)
    held = await db.get(QueuedInsight, identity)
    preferred = getattr(preferences, kind.value)
    if preferred is None:
        if held is not None:
            await db.delete(held)
        return CheckinPlan(None, False)

    last = await db.get(CoachJournalItem, (owner, "checkin_delivery", kind.value))
    held_day = date.fromisoformat(held.content) if held is not None else None
    plan = plan_checkin(
        local_now, preferred, held_day=held_day, last_answered_day=None,
        last_delivered_day=date.fromisoformat(json.loads(last.document_json)) if last is not None else None,
        # The trusted surface has already checked the central held presence gate.
        local_presence=present, state=UserState.available, mode=InterruptionMode.balanced,
    )
    if not stage and plan.day is not None and plan.day != held_day:
        return CheckinPlan(None, False)
    if plan.day is not None and await answer_exists(db, owner, kind, plan.day):
        plan = CheckinPlan(None, False)
    if plan.day is None:
        if held is not None:
            await db.delete(held)
    elif held is None:
        db.add(QueuedInsight(
            id=identity, content=plan.day.isoformat(), intervention_type=HELD_TYPE,
            urgency=1, created_at=local_now,
        ))
    else:
        held.content = plan.day.isoformat()
    return plan


async def settle_held(db: AsyncSession, owner: str, kind: CheckinKind, day: date) -> None:
    """Reserve this day's external handoff once, across processes and restarts."""
    held = await db.get(QueuedInsight, held_id(owner, kind))
    if held is not None:
        await db.delete(held)
    marker = await db.get(CoachJournalItem, (owner, "checkin_delivery", kind.value))
    if marker is None:
        db.add(CoachJournalItem(
            owner_identity_id=owner, collection="checkin_delivery", item_key=kind.value,
            document_json=json.dumps(day.isoformat()),
        ))
    else:
        marker.document_json = json.dumps(day.isoformat())
        marker.revision += 1


async def native_candidate(
    db: AsyncSession,
    notice: NativeNotificationOutbox,
) -> tuple[str, CheckinKind, date] | None:
    """Revalidate the pending activity day and current native recipient before a display."""
    from src.auth.service import local_root_marker_valid
    from src.coach.journal import _journal_zone
    from src.observer.manager import context_manager
    from src.runtime_plugins.capability_seams import CapabilityUnavailable
    from src.runtime_plugins.coach_seam import require_current
    from src.utils.clock import get_clock

    if not context_manager.held_presence_available() or not context_manager.is_daemon_connected():
        return None
    try:
        await require_current(db)
    except CapabilityUnavailable:
        return None
    if not notice.operator_session_id or not notice.owner_principal_id:
        return None
    root = await db.get(OperatorSession, notice.operator_session_id)
    if (
        root is None or root.revoked_at is not None or root.is_bearer_tombstone
        or root.principal_id != notice.owner_principal_id or not root.operator_identity_id
        or not local_root_marker_valid(root.token_hash)
    ):
        return None
    owner = await db.get(OperatorIdentity, root.operator_identity_id)
    if owner is None or owner.revoked_at is not None:
        return None
    saved = await db.get(CoachJournalItem, (owner.id, "settings", "checkin_preferences"))
    if saved is None:
        return None
    kind = next((value for value in CheckinKind if held_id(owner.id, value) == notice.causation_id), None)
    if kind is None:
        return None
    preferences = CheckinPreferences.model_validate_json(saved.document_json)
    plan = await prepare_held(
        db, owner.id, kind, get_clock().now(_journal_zone()), preferences, present=True, stage=False,
    )
    if plan.eligible and plan.day is not None and plan.day.isoformat() == notice.correlation_id:
        return owner.id, kind, plan.day
    return None

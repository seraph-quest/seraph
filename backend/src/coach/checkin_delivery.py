"""Private Coach items parked in the existing held insight store."""

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from src.coach.checkins import CheckinKind, CheckinPlan, plan_checkin
from src.coach.journal_contracts import CheckinPreferences
from src.db.coach_models import CoachJournalItem
from src.db.models import NativeNotificationOutbox, OperatorIdentity, OperatorSession, QueuedInsight
from src.observer.user_state import InterruptionMode, UserState

HELD_TYPE = "coach_checkin"


class CockpitHandoff(StrEnum):
    sent = "sent"
    ambiguous = "ambiguous"
    not_started = "not_started"


@dataclass(frozen=True)
class CockpitCheckinClaim:
    kind: CheckinKind
    day: date
    receipt: str
    previous: str | None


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
        last_delivered_day=date.fromisoformat(json.loads(last.document_json)["day"]) if last is not None else None,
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


async def settle_held(
    db: AsyncSession, owner: str, kind: CheckinKind, day: date, *, cockpit: bool = False,
) -> CockpitCheckinClaim | None:
    """Reserve this day's external handoff once, across processes and restarts."""
    held = await db.get(QueuedInsight, held_id(owner, kind))
    if held is not None:
        await db.delete(held)
    marker = await db.get(CoachJournalItem, (owner, "checkin_delivery", kind.value))
    previous = marker.document_json if marker is not None else None
    if cockpit and previous is not None:
        try:
            parsed_prev = json.loads(previous)
        except ValueError:
            parsed_prev = None
        if isinstance(parsed_prev, dict):
            if parsed_prev.get("state") == "reserved":
                inner = parsed_prev.get("previous")
                previous = inner if isinstance(inner, str) else None
            elif "previous" in parsed_prev:
                parsed_prev.pop("previous", None)
                previous = json.dumps(parsed_prev)
    receipt = uuid4().hex if cockpit else None
    payload = {
        "day": day.isoformat(),
        "state": "reserved" if cockpit else "native_display_attempted",
        "receipt": receipt,
    }
    if cockpit:
        payload["previous"] = previous
    document = json.dumps(payload)
    if marker is None:
        db.add(CoachJournalItem(
            owner_identity_id=owner, collection="checkin_delivery", item_key=kind.value,
            document_json=document,
        ))
    else:
        marker.document_json = document
        marker.revision += 1
    return CockpitCheckinClaim(kind, day, receipt, previous) if receipt is not None else None


async def finish_cockpit_claim(
    db: AsyncSession, owner: str, claim: CockpitCheckinClaim, outcome: CockpitHandoff, local_now: datetime,
) -> None:
    """An exact unused WS reservation may restore the held day."""
    marker = await db.get(CoachJournalItem, (owner, "checkin_delivery", claim.kind.value))
    current = json.loads(marker.document_json) if marker is not None else {}
    if marker is None or current.get("receipt") != claim.receipt or current.get("state") != "reserved":
        return
    if outcome is not CockpitHandoff.not_started:
        current.pop("previous", None)
        current["state"] = outcome.value
        marker.document_json = json.dumps(current)
        marker.revision += 1
        return

    if claim.previous is None:
        await db.delete(marker)
    else:
        marker.document_json = claim.previous
        marker.revision += 1
    identity = held_id(owner, claim.kind)
    if await db.get(QueuedInsight, identity) is None and not await answer_exists(db, owner, claim.kind, claim.day):
        db.add(QueuedInsight(
            id=identity, content=claim.day.isoformat(), intervention_type=HELD_TYPE,
            urgency=1, created_at=local_now,
        ))


async def finish_cockpit_receipt(
    db: AsyncSession,
    owner: str,
    *,
    kind: CheckinKind,
    day: date,
    receipt: str,
    outcome: CockpitHandoff,
    local_now: datetime,
) -> bool:
    """Verify server-stored reserved claim receipt and settle or restore authoritatively."""
    marker = await db.get(CoachJournalItem, (owner, "checkin_delivery", kind.value))
    if marker is None:
        return False
    try:
        current = json.loads(marker.document_json)
    except ValueError:
        return False
    if not isinstance(current, dict):
        return False
    stored_receipt = str(current.get("receipt") or "")
    if (
        current.get("state") != "reserved"
        or current.get("day") != day.isoformat()
        or not stored_receipt
        or not hmac.compare_digest(stored_receipt.encode("utf-8"), receipt.encode("utf-8"))
    ):
        return False
    previous = current.get("previous")
    claim = CockpitCheckinClaim(
        kind=kind,
        day=day,
        receipt=stored_receipt,
        previous=previous if isinstance(previous, str) else None,
    )
    await finish_cockpit_claim(db, owner, claim, outcome, local_now)
    return True


def paired_correlation(day: date, pairing_id: str) -> str:
    return f"{day.isoformat()}:{hashlib.sha256(pairing_id.encode()).hexdigest()}"


def matches_native_pairing(notice: NativeNotificationOutbox, device_id: str | None, pairing_id: str | None) -> bool:
    if notice.device_id != device_id or device_id is None or pairing_id is None or not notice.correlation_id:
        return False
    try:
        day = date.fromisoformat(notice.correlation_id.partition(":")[0])
    except ValueError:
        return False
    return notice.correlation_id == paired_correlation(day, pairing_id)


async def native_candidate(
    db: AsyncSession,
    notice: NativeNotificationOutbox,
    device_id: str | None,
    pairing_id: str | None,
) -> tuple[str, CheckinKind, date] | None:
    """Revalidate the pending activity day and current native recipient before a display."""
    from src.auth.service import local_root_marker_valid
    from src.coach.journal import _journal_zone
    from src.observer.manager import context_manager
    from src.runtime_plugins.capability_seams import CapabilityUnavailable
    from src.runtime_plugins.coach_seam import require_current
    from src.utils.clock import get_clock

    if (
        not matches_native_pairing(notice, device_id, pairing_id)
        or not context_manager.held_presence_available()
    ):
        return None
    if not notice.operator_session_id or not notice.owner_principal_id or not device_id or not pairing_id:
        return None
    if not context_manager.coach_paired_input_is_current(notice.owner_principal_id, device_id, pairing_id):
        return None
    try:
        await require_current(db)
    except CapabilityUnavailable:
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
    if plan.eligible and plan.day is not None and paired_correlation(plan.day, pairing_id) == notice.correlation_id:
        return owner.id, kind, plan.day
    return None

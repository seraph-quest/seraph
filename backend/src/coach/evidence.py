"""Operator-scoped, read-only work evidence for the selected Coach provider."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.coach_models import CoachJournalItem
from src.db.models import OperatorIdentity

if TYPE_CHECKING:
    from src.auth.service import AuthenticatedOperator
    from src.runtime_plugins.capability_seams import SeamActivation

EvidenceSource = Literal["goals", "work", "daily_briefing", "end_of_day_report", "calendar"]
SOURCES = get_args(EvidenceSource)
SETTING_KEY = "work_evidence"


class EvidencePreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    goals: bool = False
    work: bool = False
    daily_briefing: bool = False
    end_of_day_report: bool = False
    calendar: bool = False


class EvidenceFact(BaseModel):
    """Fixed labels and bounded numerical facts. No upstream text belongs here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: Literal[
        "Active goals", "Completed goals", "Goals past due", "Programme follow-through done",
        "Programme follow-through blocked", "Work runs done", "Work runs stuck", "Work runs stopped",
        "Recorded calendar busy minutes",
    ]
    count: int = Field(ge=0)


class SourceEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: EvidenceSource
    facts: tuple[EvidenceFact, ...] = ()
    observed_at: datetime | None = None

    @field_validator("observed_at")
    @classmethod
    def _utc_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class TurnWorkEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    purpose: Literal["principle_outcome", "decision_review", "reflection"]
    sources: tuple[SourceEvidence, ...] = Field(min_length=1, max_length=5)


def evidence_purpose(mode: str) -> Literal["principle_outcome", "decision_review", "reflection"] | None:
    if mode in {"principle", "rehearse"}:
        return "principle_outcome"
    if mode == "review":
        return "decision_review"
    if mode in {"reflect", "diagnose", "weekly", "evening", "guide"}:
        return "reflection"
    return None


@dataclass(frozen=True)
class EvidenceReadGrant:
    operator: AuthenticatedOperator
    owner_identity_id: str
    activation: SeamActivation
    source: EvidenceSource
    settings_revision: int


async def evidence_preferences(
    db: AsyncSession, owner: str,
) -> tuple[EvidencePreferences, CoachJournalItem | None]:
    row = await db.get(CoachJournalItem, (owner, "settings", SETTING_KEY))
    return (EvidencePreferences.model_validate_json(row.document_json), row) if row else (EvidencePreferences(), None)


async def require_evidence_read(
    db: AsyncSession, grant: EvidenceReadGrant, /, *, source: EvidenceSource, owner_domain: str,
) -> bool:
    """Recheck the specific read in the caller's canonical writer transaction."""

    from src.coach.journal import _current_owner
    from src.runtime_plugins.coach_seam import require_current
    from src.runtime_plugins.ownership import inventory

    if grant.source != source or await require_current(db) != grant.activation:
        return False
    if await _current_owner(db, grant.operator) != grant.owner_identity_id:
        return False
    preferences, row = await evidence_preferences(db, grant.owner_identity_id)
    if row is None or row.revision != grant.settings_revision or not getattr(preferences, source):
        return False
    owner = (await inventory(db)).get(owner_domain)
    if owner is None or owner.state != "ready":
        return False
    if source in {"daily_briefing", "end_of_day_report", "calendar"}:
        # Legacy delivery receipts and the observer calendar feed have no
        # operator attribution. Multiple identities make the scope ambiguous.
        other = await db.scalar(select(OperatorIdentity.id).where(
            OperatorIdentity.id != grant.owner_identity_id,
        ).limit(1))
        if other is not None:
            return False
    return True


async def collect_evidence(
    db: AsyncSession, operator: AuthenticatedOperator, owner: str, activation: SeamActivation,
) -> tuple[SourceEvidence, ...]:
    preferences, row = await evidence_preferences(db, owner)
    if row is None or not any(preferences.model_dump().values()):
        return ()

    from src.audit.repository import audit_repository
    from src.goals.repository import goal_repository
    from src.memory.repository import memory_repository
    from src.observer.manager import context_manager
    from src.work_board.repository import coach_work_evidence

    readers = (
        ("goals", goal_repository.coach_evidence),
        ("work", coach_work_evidence),
        ("daily_briefing", audit_repository.coach_briefing_evidence),
        ("end_of_day_report", memory_repository.coach_report_evidence),
        ("calendar", context_manager.coach_calendar_evidence),
    )
    results = []
    for source, read in readers:
        if getattr(preferences, source):
            evidence = await read(db, EvidenceReadGrant(operator, owner, activation, source, row.revision))
            if evidence is not None:
                results.append(evidence)
    return tuple(results)

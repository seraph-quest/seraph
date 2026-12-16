"""Typed manual Coach record and practice inputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from src.coach.checkins import CheckinKind
from src.coach.evidence import TurnWorkEvidence
from src.coach.journal_models import KeelPractice, KeelPrincipleOutcome, KeelRecord, KeelThread


JournalRecordKind = Literal["pain", "issue", "principle", "decision", "self_image", "win"]


class RecordInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True, str_strip_whitespace=True)

    type: JournalRecordKind
    title: str = Field(min_length=1, max_length=2048)
    status: str
    data: dict[str, JsonValue] = Field(default_factory=dict)
    due_at: int | None = None

    @model_validator(mode="after")
    def allowed_status(self) -> RecordInput:
        allowed = {
            "pain": ("unreflected", "reflected"),
            "issue": ("open", "diagnosed", "fixing", "verified"),
            "principle": ("active", "revise", "retired"),
            "decision": ("open", "reviewed"),
            "self_image": ("forming", "living", "retired"),
            "win": ("logged",),
        }
        if self.status not in allowed[self.type]:
            raise ValueError("status is not valid for this record kind")
        return self


class RecordUpdate(RecordInput):
    expected_revision: int = Field(ge=1)


@dataclass(frozen=True)
class RecordView:
    record: KeelRecord
    revision: int



@dataclass(frozen=True)
class RecordHistory:
    practice: list[KeelPractice]
    outcomes: list[KeelPrincipleOutcome]


class PracticeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    kind: Literal["rehearsal", "evidence"]
    note: str | None = Field(default=None, max_length=8192)


class PrincipleOutcomeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    worked: bool
    note: str | None = Field(default=None, max_length=8192)


CoachExercise = Literal[
    "morning", "evening", "reflect", "review", "weekly", "capture", "decide",
    "principle", "diagnose", "quiet_room", "rehearse", "acted_as", "win",
    "dry_run", "self_image", "pause", "forgive", "happiness",
]


class RhythmRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    per: Literal["day", "week", "off"]
    times: int | None = Field(default=None, ge=1, le=7)

    @model_validator(mode="after")
    def weekly_count(self) -> RhythmRule:
        if (self.per == "week") != (self.times is not None):
            raise ValueError("only weekly rhythms count days")
        return self


class RhythmSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    rules: dict[CoachExercise, RhythmRule]
    rest_days: tuple[Annotated[int, Field(ge=0, le=6, strict=True)], ...] = Field(max_length=7)

    @model_validator(mode="after")
    def validate_settings(self) -> RhythmSettings:
        if set(self.rules) & {"reflect", "review", "capture"} or len(set(self.rest_days)) != len(self.rest_days):
            raise ValueError("invalid rhythm settings")
        return self



class RhythmState(RhythmSettings):
    started: date | None = None
    since: dict[CoachExercise, date] = Field(default_factory=dict)



@dataclass(frozen=True)
class ThreadSummary:
    id: str
    title: str
    created_at: int
    updated_at: int
    mode: str | None
    about_record: str | None


@dataclass(frozen=True)
class ThreadView:
    thread: KeelThread
    revision: int
    work_evidence: dict[str, TurnWorkEvidence] | None = None


class ManualExerciseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    exercise: Literal["quiet_room", "acted_as", "dry_run", "pause", "forgive", "happiness"]


class CheckinPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    morning: time | None = None
    evening: time | None = None

    @model_validator(mode="after")
    def local_minutes(self) -> CheckinPreferences:
        for value in (self.morning, self.evening):
            if value is not None and (value.tzinfo is not None or value.second or value.microsecond):
                raise ValueError("check-in times use local hours and minutes")
        return self


@dataclass(frozen=True)
class CheckinAnswer:
    kind: CheckinKind
    day: date
    answered: bool


@dataclass(frozen=True)
class CoachMorningFocus:
    record_id: str
    kind: Literal["principle", "self_image"]
    title: str

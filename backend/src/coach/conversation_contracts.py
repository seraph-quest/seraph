"""Private Coach turn and exact operator-confirmation contracts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.coach.conversation_modes import CoachMode
from src.coach.evidence import TurnWorkEvidence
from src.coach.journal_contracts import RecordInput


class _PrivateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


_Reference = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")]
_Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class CoachTurnInput(_PrivateModel):
    thread_id: _Reference
    message_id: _Reference
    expected_revision: int = Field(ge=0)
    text: str = Field(min_length=1, max_length=12_000)

    pain_intensity: int | None = Field(default=None, ge=1, le=10)
    about_record_id: _Reference | None = None
    about_record_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_about_record(self) -> CoachTurnInput:
        if (self.about_record_id is None) != (self.about_record_revision is None) or (
            self.about_record_id is not None and self.expected_revision != 0
        ):
            raise ValueError("the opening turn requires an exact record and revision")
        return self


@dataclass(frozen=True)
class CoachMessage:
    role: Literal["user", "assistant"]
    text: str


@dataclass(frozen=True)
class CoachTurnContext:
    mode: CoachMode
    history: tuple[CoachMessage, ...]
    replay: CoachTurnResult | None = None
    about_record_title: str | None = None


@dataclass(frozen=True)
class CoachTurnAdoption:
    request: CoachTurnInput
    generated_reply: str
    proposed_record: RecordInput | None
    operator_opening: bool = False

    def output_digest(self) -> str:
        return canonical_digest({
            "reply": self.generated_reply,
            "operator_opening": self.operator_opening,
            "proposal": self.proposed_record.model_dump(mode="json") if self.proposed_record else None,
        })


class CoachProposal(_PrivateModel):
    proposal_id: _Reference
    confirmation_digest: _Digest
    record: RecordInput


class CoachTurnResult(_PrivateModel):
    thread_id: _Reference
    message_id: _Reference
    revision: int = Field(ge=1)
    mode: CoachMode
    reply: str
    proposal: CoachProposal | None = None
    record_id: _Reference | None = None
    work_evidence: TurnWorkEvidence | None = None


class CoachConfirmation(_PrivateModel):
    confirmation_digest: _Digest


class CoachProposalBinding(_PrivateModel):
    """Server-authored identity of a displayed proposal, never a request body."""

    proposal_id: _Reference
    thread_id: _Reference
    thread_revision: int
    message_id: _Reference
    message_digest: _Digest
    session_id: str
    principal_id: str
    owner_epoch: int
    composition_digest: _Digest
    record: RecordInput

    def digest(self) -> str:
        return canonical_digest(self.model_dump(mode="json"))


class StoredCoachProposal(_PrivateModel):
    binding: CoachProposalBinding
    record_id: str | None = None


class StoredCoachTurn(_PrivateModel):
    request_digest: _Digest
    result: CoachTurnResult


def canonical_digest(value: dict) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode()).hexdigest()

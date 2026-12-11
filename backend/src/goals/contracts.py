"""Typed contracts for the first goal-conditioned decision slice.

The contracts in this module are deliberately independent from the execution
runtime.  A candidate is a proposal, never a permission or a durable job.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator


class CriterionVerifierKind(str, Enum):
    """Supported verifier seams for a goal success criterion."""

    artifact_readback = "artifact_readback"
    external_readback = "external_readback"
    operator_attestation = "operator_attestation"


class GoalSuccessCriterion(BaseModel):
    """A bounded, inspectable condition that can establish goal progress."""

    model_config = ConfigDict(extra="forbid")

    criterion_id: str = Field(
        default="criterion-1",
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("criterion_id", "id"),
    )
    description: str = Field(min_length=1, max_length=1_000)
    verifier_kind: CriterionVerifierKind | None = Field(
        default=None,
        validation_alias=AliasChoices("verifier_kind", "verifier"),
    )
    target: str | dict[str, Any] = ""
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("criterion_id", "description", mode="before")
    @classmethod
    def _strip_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("evidence_refs", mode="before")
    @classmethod
    def _normalize_evidence_refs(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, (list, tuple, set)):
            raise TypeError("evidence_refs must be a list of strings")
        seen: set[str] = set()
        result: list[str] = []
        for item in value:
            ref = str(item or "").strip()
            if ref and ref not in seen:
                seen.add(ref)
                result.append(ref)
        return result

    @property
    def verifier_configured(self) -> bool:
        return self.verifier_kind is not None


class GoalAdmissionBudget(BaseModel):
    """Persisted limits required before a standing goal can admit work.

    A missing budget is intentionally different from a zero budget: legacy
    goals remain visible, but the strategist may only defer them until an
    operator supplies a reviewed grant and bounded limits.
    """

    model_config = ConfigDict(extra="forbid")

    reviewed_grant: bool = Field(
        default=False,
        validation_alias=AliasChoices("reviewed_grant", "reviewed"),
    )
    grant_id: str | None = Field(default=None, min_length=1, max_length=160)
    max_outstanding_jobs: int = Field(default=1, ge=1, le=16)
    max_attempts: int = Field(
        default=1,
        ge=1,
        le=3,
        validation_alias=AliasChoices("max_attempts", "max_attempts_per_job"),
    )
    max_runtime_seconds: int = Field(default=300, ge=1, le=900)
    notifications_per_day: int = Field(default=0, ge=0, le=100)
    period_started_at: datetime | None = None
    period_expires_at: datetime | None = None
    quiet_hours_start: int | None = Field(default=None, ge=0, le=23)
    quiet_hours_end: int | None = Field(default=None, ge=0, le=23)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)

    @model_validator(mode="after")
    def _validate_grant_and_window(self) -> "GoalAdmissionBudget":
        if self.reviewed_grant and not self.grant_id:
            raise ValueError("reviewed_grant requires grant_id")
        if (self.quiet_hours_start is None) != (self.quiet_hours_end is None):
            raise ValueError("quiet hours require both a start and end")
        if (
            self.period_started_at is not None
            and self.period_expires_at is not None
            and self.period_expires_at <= self.period_started_at
        ):
            raise ValueError("period_expires_at must be after period_started_at")
        return self


class GoalCandidateAction(str, Enum):
    """The bounded choices available to goal-conditioned planning."""

    act = "act"
    clarify = "clarify"
    defer = "defer"
    silent = "silent"


class GoalCandidateRequest(BaseModel):
    """Input for proposing a capability candidate for a goal."""

    model_config = ConfigDict(extra="forbid")

    capability_id: str = Field(min_length=1, max_length=160)
    capability_version: str = Field(default="1", min_length=1, max_length=80)
    inputs: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)
    reason: str = Field(default="", max_length=1_000)
    expected_outcome: str = Field(default="", max_length=1_000)
    expires_at: datetime | None = None

    @field_validator("capability_id", "capability_version", "reason", "expected_outcome", mode="before")
    @classmethod
    def _strip_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("evidence_refs", mode="before")
    @classmethod
    def _normalize_evidence_refs(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, (list, tuple, set)):
            raise TypeError("evidence_refs must be a list of strings")
        seen: set[str] = set()
        result: list[str] = []
        for item in value:
            ref = str(item or "").strip()
            if ref and ref not in seen:
                seen.add(ref)
                result.append(ref)
        return result


class GoalCandidateSetRequest(BaseModel):
    """Bounded ordered candidate set for an authenticated later decision."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=512)
    expected_task_revision: int = Field(ge=1)
    expected_goal_revision: int = Field(ge=1)
    candidates: list[GoalCandidateRequest] = Field(min_length=1, max_length=20)


class GoalCandidateDecision(BaseModel):
    """An inspectable candidate decision tied to one goal revision."""

    model_config = ConfigDict(extra="forbid")

    receipt_version: Literal["goal_conditioned_loop_v1"] = "goal_conditioned_loop_v1"
    proposal_only: Literal[True] = True
    candidate_id: str
    dedupe_key: str
    goal_id: str
    goal_revision: int = Field(ge=1)
    criterion_id: str | None = None
    action: GoalCandidateAction
    reason: str
    evidence_refs: list[str] = Field(default_factory=list)
    capability_id: str | None = None
    capability_version: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    expected_outcome: str = ""
    expires_at: datetime | None = None

    @property
    def dispatchable(self) -> bool:
        return self.action is GoalCandidateAction.act


class GoalExecutionResult(BaseModel):
    """Adapter result after governed execution and evidence readback."""

    model_config = ConfigDict(extra="forbid")

    execution_status: Literal["succeeded", "failed", "blocked"] = "succeeded"
    verification: Literal["passed", "failed", "unknown"] = "unknown"
    usefulness: Literal["helpful", "harmful", "ignored", "corrected", "unknown"] = "unknown"
    learning: Literal["applied", "proposed", "no_learning"] = "no_learning"
    learning_record_id: str | None = None
    artifact_ref: str | None = None
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)
    reason: str = Field(default="", max_length=1_000)


StrategyDeltaProvenance = Literal["verified", "unresolved", "not_present"]


class GoalOutcomeReceipt(BaseModel):
    """Separate execution, verification, usefulness, and learning axes.

    ``decision_input_digest`` and ``strategy_delta_id`` keep a later outcome
    inspectably linked to the bounded choice that produced it.  They are
    digests/identifiers only; raw inputs and correction content stay out of
    the durable receipt.
    """

    model_config = ConfigDict(extra="forbid")

    receipt_version: Literal["goal_conditioned_loop_v1"] = "goal_conditioned_loop_v1"
    receipt_type: Literal["outcome", "no_learning"]
    outcome_id: str
    candidate_id: str
    dedupe_key: str
    decision_input_digest: str | None = None
    strategy_delta_id: str | None = None
    strategy_delta_provenance: StrategyDeltaProvenance = "not_present"
    goal_id: str
    goal_revision: int = Field(ge=1)
    execution_status: Literal["succeeded", "failed", "blocked"]
    verification: Literal["passed", "failed", "unknown"]
    usefulness: Literal["helpful", "harmful", "ignored", "corrected", "unknown"]
    learning: Literal["applied", "proposed", "no_learning"]
    learning_record_id: str | None = None
    artifact_ref: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    reason: str = ""

    @model_validator(mode="after")
    def _clear_unverified_strategy_delta(self) -> "GoalOutcomeReceipt":
        """Never expose an ID without an explicit verified provenance state."""

        if self.strategy_delta_provenance != "verified":
            self.strategy_delta_id = None
        elif not self.strategy_delta_id:
            self.strategy_delta_provenance = "unresolved"
        return self


def normalized_evidence_refs(*refs: str | None) -> tuple[str, ...]:
    """Return stable, duplicate-free evidence references."""

    values: set[str] = set()
    for raw in refs:
        if raw is None:
            continue
        if isinstance(raw, str):
            candidates = [raw]
        else:
            candidates = [str(raw)]
        for value in candidates:
            item = value.strip()
            if item:
                values.add(item)
    return tuple(sorted(values))


def stable_candidate_key(
    *,
    goal_id: str,
    goal_revision: int,
    criterion_id: str | None,
    capability_id: str | None,
    capability_version: str | None,
    evidence_refs: list[str] | tuple[str, ...],
    expected_outcome: str,
    inputs: dict[str, Any] | None = None,
) -> str:
    """Build a deterministic key so unchanged inputs/evidence cannot re-admit work."""

    input_digest = hashlib.sha256(
        json.dumps(inputs or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")
    ).hexdigest()

    payload = {
        "goal_id": goal_id,
        "goal_revision": goal_revision,
        "criterion_id": criterion_id,
        "capability_id": capability_id,
        "capability_version": capability_version,
        "evidence_refs": sorted(set(evidence_refs)),
        "expected_outcome": expected_outcome.strip(),
        "input_digest": input_digest,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"gcl:{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:32]}"


class GoalProgrammeBudget(BaseModel):
    """Finite run ceiling; accounting remains owned by the inference broker.

    ADR-037 (#1284): ``max_inference_microusd`` is a legacy stored amount. It
    is parsed so stored programmes and their review digests stay valid, and is
    never compared. New programmes carry no amount (the key is omitted).
    """

    model_config = ConfigDict(extra="forbid")
    max_inference_microusd: int | None = Field(default=None, strict=True, ge=0)
    max_outstanding_runs: Literal[1] = 1

    @model_serializer(mode="wrap")
    def _omit_absent_amount(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("max_inference_microusd") is None:
            data.pop("max_inference_microusd", None)
        return data


class GoalProgrammeNotifications(BaseModel):
    model_config = ConfigDict(extra="forbid")
    per_day: int = Field(default=0, strict=True, ge=0, le=2)


class GoalProgrammeRequest(BaseModel):
    """Operator-supplied public content, never derived from private goal text."""

    model_config = ConfigDict(extra="forbid")
    expected_goal_revision: int = Field(strict=True, ge=1)
    expected_grant_revision: int = Field(default=0, strict=True, ge=0)
    public_brief: str = Field(min_length=1, max_length=2_000)
    duration_days: int = Field(default=7, strict=True, ge=1, le=7)
    budget: GoalProgrammeBudget = Field(default_factory=GoalProgrammeBudget)
    cadence: Literal["daily"] = "daily"
    notification_limits: GoalProgrammeNotifications = Field(default_factory=GoalProgrammeNotifications)

    @field_validator("public_brief")
    @classmethod
    def _public_brief(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value.encode("utf-8")) > 8_000:
            raise ValueError("bounded public brief required")
        return value

    @model_validator(mode="after")
    def _ignore_legacy_amount(self) -> "GoalProgrammeRequest":
        # ADR-037 (#1284): an old client may still send an inference amount.
        # It is accepted and dropped; a new programme has no allowance.
        if self.budget.max_inference_microusd is not None:
            self.budget = GoalProgrammeBudget(max_outstanding_runs=self.budget.max_outstanding_runs)
        return self


class GoalProgrammeAccept(GoalProgrammeRequest):
    review_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    public_web_acknowledged: Literal[True]
    local_artifacts_acknowledged: Literal[True]
    # ADR-037 (#1284): there is no inference ceiling to acknowledge. Older
    # clients still send it; it is accepted and ignored.
    inference_ceiling_acknowledged: bool | None = None

    @field_validator("public_web_acknowledged", "local_artifacts_acknowledged", mode="before")
    @classmethod
    def _literal_acknowledgment(cls, value: Any) -> bool:
        if value is not True:
            raise ValueError("explicit literal acknowledgment required")
        return value


class GoalProgrammeControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_grant_revision: int = Field(strict=True, ge=1)
    recover_owner_acknowledged: bool = Field(default=False, strict=True)


class GoalProgramme(BaseModel):
    """Service authority generation; renewal never changes an old generation."""

    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["GoalProgramme.v1"] = "GoalProgramme.v1"
    id: str
    goal_id: str
    goal_revision: int = Field(strict=True, ge=1)
    public_brief: str
    brief_digest: str
    grant_revision: int = Field(strict=True, ge=1)
    expires_at: datetime
    confirmed_at: datetime
    capability_ids: list[str]
    budget: GoalProgrammeBudget
    cadence: Literal["daily"] = "daily"
    notification_limits: GoalProgrammeNotifications
    state: Literal["active", "blocked", "paused", "revoked", "review_due"]
    reason_code: str | None = None
    artifact_prefix: str
    owner_identity_id: str
    issuer_root_id: str
    issuer_principal_id: str
    route_epoch: int = Field(strict=True, ge=1)
    route_digest: str
    review_digest: str

    @model_validator(mode="after")
    def _finite_binding(self) -> "GoalProgramme":
        if self.confirmed_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("programme timestamps must be timezone-aware")
        duration = (self.expires_at - self.confirmed_at).total_seconds()
        if not 0 < duration <= 7 * 86400:
            raise ValueError("programme grant must be finite and at most seven days")
        if hashlib.sha256(self.public_brief.encode()).hexdigest() != self.brief_digest:
            raise ValueError("programme public brief digest mismatch")
        return self


class GoalProgrammeAuthorityBinding(BaseModel):
    """Immutable preflight facts, consumed inside native effect/adoption CAS.

    Possession is not authority. The owner must validate the current canonical
    generation in the same transaction as its original attempt transition.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    goal_id: str
    goal_revision: int = Field(strict=True, ge=1)
    programme_id: str
    grant_revision: int = Field(strict=True, ge=1)
    owner_identity_id: str
    issuer_root_id: str
    issuer_principal_id: str
    brief_digest: str
    capability_id: str
    route_epoch: int = Field(strict=True, ge=1)
    route_digest: str
    expires_at: datetime
    # ADR-037 (#1284): legacy amount copied from a stored programme so its
    # binding still compares equal; never compared with spend.
    cost_ceiling_microusd: int | None = Field(default=None, strict=True, ge=0)

    @model_serializer(mode="wrap")
    def _omit_absent_amount(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("cost_ceiling_microusd") is None:
            data.pop("cost_ceiling_microusd", None)
        return data

    @classmethod
    def from_programme(cls, programme: GoalProgramme, capability_id: str) -> "GoalProgrammeAuthorityBinding":
        return cls(goal_id=programme.goal_id, goal_revision=programme.goal_revision,
            programme_id=programme.id, grant_revision=programme.grant_revision,
            owner_identity_id=programme.owner_identity_id, issuer_root_id=programme.issuer_root_id,
            issuer_principal_id=programme.issuer_principal_id, brief_digest=programme.brief_digest,
            capability_id=capability_id, route_epoch=programme.route_epoch, route_digest=programme.route_digest,
            expires_at=programme.expires_at, cost_ceiling_microusd=programme.budget.max_inference_microusd)


class CoachImportedGoal(BaseModel):
    """Goal fields projected by the reviewed operator-initiated Keel import."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source_id: str = Field(min_length=1)
    title: str
    status: Literal["active", "completed", "abandoned"]
    due_at: int | None
    created_at: int
    updated_at: int


class CoachGoalWriteGrant(BaseModel):
    """Exact, one-operation grant passed by the authenticated Coach import."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    purpose: Literal["coach_keel_import"] = "coach_keel_import"
    owner_identity_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    operator_session_id: str = Field(min_length=1)
    goals: tuple[CoachImportedGoal, ...]


class CoachGoalRestoreGrant(BaseModel):
    """The exact canonical Goal to restore from its original Coach import link."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    purpose: Literal["coach_keel_restore"] = "coach_keel_restore"
    owner_identity_id: str = Field(min_length=1)
    principal_id: str = Field(min_length=1)
    operator_session_id: str = Field(min_length=1)
    goal_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    expected_link_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    recovery_id: str | None = Field(default=None, min_length=1, max_length=128)
    status: Literal["active", "completed"]

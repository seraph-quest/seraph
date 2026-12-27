"""Owner-fenced promotion of Dreaming capability suggestions (#1637) and
nightly Drafted Judgment Rules (#1314).

Kept separate from ``src.memory.dreaming`` so the synthesis module remains
structurally isolated from ``src.evolution`` imports.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timezone
from enum import StrEnum
import hashlib
import hmac
import json
import re
from typing import Any
import uuid

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select

from src.audit.repository import audit_repository
from src.db.engine import commit_guard, get_session
from src.db.fact_models import MemoryFactProposal
from src.db.models import (
    ApprovalRequest,
    DreamingSuggestionDispositionRecord,
    GuardianInboxDisposition,
    GuardianIntervention,
    Memory,
    MemoryCategory,
    MemoryEpisode,
    MemoryEpisodeType,
    MemoryKind,
    MemoryStatus,
)
from src.db.session_refs import ensure_sessions_exist
from src.evolution.engine import (
    contains_secret_literal,
    create_dreaming_evolution_draft,
    remove_dreaming_evolution_draft,
)
from src.memory.dreaming import (
    ALLOWED_CAPABILITY_TARGET_TYPES,
    DreamingSuggestionAction,
    DreamingSuggestionDisposition,
    _DREAMING_TOOL_NAME,
    _parse_json_object,
    dreaming_suggestion_digest,
)
from src.memory.snapshots import invalidate_bounded_guardian_snapshot_cache
from src.utils.clock import get_clock
from src.work_board.repository import _begin_sqlite_immediate


async def set_dreaming_suggestion_disposition(
    *,
    owner_session_id: str,
    owner_principal_id: str,
    episode_id: str,
    suggestion_digest: str,
    action: DreamingSuggestionAction,
    expected_target_type: str | None = None,
    expected_objective: str | None = None,
    expected_rationale: str | None = None,
) -> dict[str, Any]:
    """Persist an owner-fenced draft or dismiss disposition for one Dreaming suggestion."""
    normalized_digest = str(suggestion_digest or "").strip().lower()
    async with get_session() as db:
        episode = await db.get(MemoryEpisode, episode_id)
        if (
            episode is None
            or episode.episode_type != MemoryEpisodeType.observer
            or episode.source_tool_name != _DREAMING_TOOL_NAME
            or episode.session_id != owner_session_id
        ):
            raise LookupError("dreaming_episode_not_found")
        payload = _parse_json_object(episode.content)

    raw_suggestions = payload.get("capability_suggestions")
    matched: dict[str, Any] | None = None
    matched_digest = ""
    if isinstance(raw_suggestions, list):
        for item in raw_suggestions:
            if not isinstance(item, dict):
                continue
            target_type = str(item.get("target_type") or "").strip().lower()
            objective = str(item.get("objective") or "")
            rationale = str(item.get("rationale") or "")
            computed = dreaming_suggestion_digest(
                target_type=target_type,
                objective=objective,
                rationale=rationale,
            )
            if hmac.compare_digest(computed, normalized_digest):
                matched = {
                    "target_type": target_type,
                    "objective": objective,
                    "rationale": rationale,
                }
                matched_digest = computed
                break

    if matched is None:
        raise ValueError("suggestion_digest_mismatch")

    if expected_target_type is not None and expected_target_type.strip().lower() != matched["target_type"]:
        raise ValueError("suggestion_tampered")
    if expected_objective is not None and expected_objective != matched["objective"]:
        raise ValueError("suggestion_tampered")
    if expected_rationale is not None and expected_rationale != matched["rationale"]:
        raise ValueError("suggestion_tampered")
    if matched["target_type"] not in ALLOWED_CAPABILITY_TARGET_TYPES:
        raise ValueError("suggestion_target_type_invalid")

    desired = (
        DreamingSuggestionDisposition.DRAFTED
        if action is DreamingSuggestionAction.DRAFT
        else DreamingSuggestionDisposition.DISMISSED
    )

    async with get_session() as db:
        existing = (
            await db.execute(
                select(DreamingSuggestionDispositionRecord)
                .where(DreamingSuggestionDispositionRecord.owner_session_id == owner_session_id)
                .where(DreamingSuggestionDispositionRecord.episode_id == episode_id)
                .where(DreamingSuggestionDispositionRecord.suggestion_digest == matched_digest)
            )
        ).scalars().first()
        if existing is not None:
            if existing.disposition == desired.value:
                return {
                    "episode_id": episode_id,
                    "suggestion_digest": matched_digest,
                    "target_type": existing.target_type,
                    "disposition": existing.disposition,
                    "proposal_id": existing.proposal_id,
                    "draft_handle": existing.draft_handle,
                    "idempotent": True,
                }
            raise RuntimeError("suggestion_disposition_conflict")

    proposal_id: str | None = None
    draft_handle: str | None = None
    if action is DreamingSuggestionAction.DRAFT:
        draft = create_dreaming_evolution_draft(
            target_type=matched["target_type"],
            objective=matched["objective"],
            rationale=matched["rationale"],
            episode_id=episode_id,
            suggestion_digest=matched_digest,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        proposal_id = draft["proposal_id"]
        draft_handle = draft["draft_handle"]

    now = get_clock().now(timezone.utc)
    record = DreamingSuggestionDispositionRecord(
        owner_session_id=owner_session_id,
        owner_principal_id=owner_principal_id,
        episode_id=episode_id,
        suggestion_digest=matched_digest,
        target_type=matched["target_type"],
        disposition=desired.value,
        proposal_id=proposal_id,
        draft_handle=draft_handle,
        created_at=now,
        updated_at=now,
    )
    try:
        async with get_session() as db:
            db.add(record)
            await db.commit()
    except IntegrityError:
        if draft_handle is not None:
            remove_dreaming_evolution_draft(draft_handle)
        async with get_session() as db:
            winner = (
                await db.execute(
                    select(DreamingSuggestionDispositionRecord)
                    .where(DreamingSuggestionDispositionRecord.owner_session_id == owner_session_id)
                    .where(DreamingSuggestionDispositionRecord.episode_id == episode_id)
                    .where(DreamingSuggestionDispositionRecord.suggestion_digest == matched_digest)
                )
            ).scalars().first()
        if winner is not None and winner.disposition == desired.value:
            return {
                "episode_id": episode_id,
                "suggestion_digest": matched_digest,
                "target_type": winner.target_type,
                "disposition": winner.disposition,
                "proposal_id": winner.proposal_id,
                "draft_handle": winner.draft_handle,
                "idempotent": True,
            }
        raise RuntimeError("suggestion_disposition_conflict")
    except Exception:
        if draft_handle is not None:
            remove_dreaming_evolution_draft(draft_handle)
        raise

    await audit_repository.log_event(
        actor=owner_principal_id,
        event_type=f"dreaming_suggestion_{desired.value}",
        tool_name=_DREAMING_TOOL_NAME,
        risk_level="low",
        policy_mode="operator_controlled",
        session_id=owner_session_id,
        summary=(
            f"Dreaming suggestion {desired.value} "
            f"(target={matched['target_type']}, episode={episode_id[:8]}"
            + (f", proposal={proposal_id}" if proposal_id else "")
            + ")"
        ),
        details={
            "episode_id": episode_id,
            "suggestion_digest": matched_digest,
            "target_type": matched["target_type"],
            "disposition": desired.value,
            "proposal_id": proposal_id,
        },
    )

    return {
        "episode_id": episode_id,
        "suggestion_digest": matched_digest,
        "target_type": matched["target_type"],
        "disposition": desired.value,
        "proposal_id": proposal_id,
        "draft_handle": draft_handle,
        "idempotent": False,
    }


# ─── Nightly Drafted Judgment Rules (#1314) ──────────────

_JUDGMENT_RULE_TOOL_NAME = "judgment_rule_draft"
_JUDGMENT_RULE_SCHEMA_VERSION = "judgment_rule_draft.v1"
_JUDGMENT_RULE_TEXT_MAX = 500
_JUDGMENT_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]+")
_MIN_REPEATED_CLUES = 2


class JudgmentClueKind(StrEnum):
    """Explicit operator rejection or correction signal kinds."""

    TRIAGE_DISMISSAL = "triage_dismissal"
    APPROVAL_DENIAL = "approval_denial"
    NOT_HELPFUL_FEEDBACK = "not_helpful_feedback"
    EXPLICIT_OPERATOR_CORRECTION = "explicit_operator_correction"


class JudgmentRuleStatus(StrEnum):
    """Lifecycle states of a drafted judgment rule (never silently activated)."""

    PENDING_REVIEW = "pending_review"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    REVERTED = "reverted"


class JudgmentRuleAction(StrEnum):
    """Explicit operator transitions on one judgment rule draft."""

    ACCEPT = "accept"
    EDIT_AND_ACCEPT = "edit_and_accept"
    REJECT = "reject"
    REVERT = "revert"


class JudgmentRuleEffect(StrEnum):
    """Deterministic routing decision produced by active accepted judgment rules."""

    ALLOW = "allow"
    DEPRIORITIZE = "deprioritize"
    SUPPRESS = "suppress"


@dataclass(frozen=True)
class JudgmentRuleDecision:
    """Deterministic outcome of evaluating accepted judgment rules for one scope."""

    effect: JudgmentRuleEffect
    matched_rule_ids: tuple[str, ...] = ()
    matched_scopes: tuple[str, ...] = ()
    reason: str = "no_matching_rule"

    def to_dict(self) -> dict[str, Any]:
        return {
            "effect": self.effect.value,
            "matched_rule_ids": list(self.matched_rule_ids),
            "matched_scopes": list(self.matched_scopes),
            "reason": self.reason,
        }


class JudgmentRuleError(ValueError):
    """Typed refusal for judgment rule review transitions."""

    def __init__(self, code: str, status_code: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class JudgmentClue:
    """One explicit operator rejection or correction clue."""

    clue_id: str
    kind: JudgmentClueKind
    scope: str
    summary: str
    explicit_correction: bool = False
    created_at: str | None = None


@dataclass(frozen=True)
class JudgmentRuleDraft:
    """Typed, owner-scoped drafted judgment rule awaiting explicit operator review."""

    draft_id: str
    cluster_key: str
    clue_kind: JudgmentClueKind
    scope: str
    proposed_rule_text: str
    accepted_rule_text: str | None
    evidence_ids: tuple[str, ...]
    clue_count: int
    status: JudgmentRuleStatus
    revision: int
    preview_digest: str
    active_memory_id: str | None
    owner_session_id: str
    owner_principal_id: str
    created_at: str
    updated_at: str
    owner_identity_id: str = ""
    history: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": _JUDGMENT_RULE_SCHEMA_VERSION,
            "draft_id": self.draft_id,
            "cluster_key": self.cluster_key,
            "clue_kind": self.clue_kind.value,
            "scope": self.scope,
            "proposed_rule_text": self.proposed_rule_text,
            "accepted_rule_text": self.accepted_rule_text,
            "evidence_ids": list(self.evidence_ids),
            "clue_count": self.clue_count,
            "status": self.status.value,
            "revision": self.revision,
            "preview_digest": self.preview_digest,
            "active_memory_id": self.active_memory_id,
            "auto_activated": False,
            "requires_operator_review": self.status is JudgmentRuleStatus.PENDING_REVIEW,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "history": [dict(item) for item in self.history],
        }


def _clean_judgment_text(value: str | None, *, limit: int = _JUDGMENT_RULE_TEXT_MAX) -> str:
    sanitized = _JUDGMENT_CONTROL_RE.sub(" ", str(value or ""))
    return " ".join(sanitized.split())[:limit]


def _normalize_judgment_scope(scope: str | None) -> str:
    cleaned = _clean_judgment_text(scope, limit=120).lower()
    cleaned = re.sub(r"[^a-z0-9._:/-]+", "-", cleaned).strip("-./:")
    if not cleaned or contains_secret_literal(cleaned):
        return "general"
    return cleaned


def _judgment_cluster_key(
    owner_session_id: str,
    kind: JudgmentClueKind,
    scope: str,
    *,
    owner_identity_id: str | None = None,
    owner_principal_id: str | None = None,
) -> str:
    clean_identity = str(owner_identity_id or "").strip()
    clean_principal = str(owner_principal_id or "").strip()
    if clean_identity:
        key_payload = {"owner_identity_id": clean_identity, "kind": kind.value, "scope": scope}
    elif clean_principal:
        key_payload = {"owner_principal_id": clean_principal, "kind": kind.value, "scope": scope}
    else:
        key_payload = {"owner_session_id": owner_session_id, "kind": kind.value, "scope": scope}
    canonical = json.dumps(
        key_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _draft_matches_owner(
    draft: JudgmentRuleDraft,
    *,
    owner_principal_id: str,
    owner_session_id: str = "",
    owner_identity_id: str | None = None,
) -> bool:
    """Match a rule draft by identity/principal first, falling back to session only for legacy rows."""
    clean_identity = str(owner_identity_id or "").strip()
    clean_principal = str(owner_principal_id or "").strip()
    clean_session = str(owner_session_id or "").strip()
    if draft.owner_identity_id:
        return bool(clean_identity and draft.owner_identity_id == clean_identity)
    if draft.owner_principal_id:
        return bool(clean_principal and draft.owner_principal_id == clean_principal)
    return bool(clean_session and draft.owner_session_id == clean_session)


def judgment_rule_preview_digest(
    *,
    draft_id: str,
    revision: int,
    scope: str,
    proposed_rule_text: str,
    evidence_ids: Sequence[str],
) -> str:
    """Bind operator review actions to the exact draft revision, text, and evidence."""
    canonical = json.dumps(
        {
            "draft_id": draft_id,
            "revision": revision,
            "scope": scope,
            "proposed_rule_text": proposed_rule_text,
            "evidence_ids": sorted(str(eid) for eid in evidence_ids),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _synthesize_rule_text(kind: JudgmentClueKind, scope: str, clues: Sequence[JudgmentClue]) -> str:
    sample_summary = _clean_judgment_text(clues[-1].summary if clues else "", limit=180)
    if sample_summary and contains_secret_literal(sample_summary):
        sample_summary = ""
    count = len(clues)
    if kind is JudgmentClueKind.TRIAGE_DISMISSAL:
        base = (
            f"Deprioritize or suppress recurring proactive items in scope '{scope}' "
            f"unless urgent ({count} operator dismissals)."
        )
    elif kind is JudgmentClueKind.APPROVAL_DENIAL:
        base = (
            f"Avoid proposing '{scope}' actions without explicit operator request "
            f"({count} approval denials)."
        )
    elif kind is JudgmentClueKind.NOT_HELPFUL_FEEDBACK:
        base = (
            f"Reduce frequency and tighten relevance for '{scope}' interventions "
            f"({count} not-helpful ratings)."
        )
    else:
        detail = f": {sample_summary}" if sample_summary else ""
        base = f"Apply operator correction for '{scope}'{detail}"
    cleaned = _clean_judgment_text(base, limit=_JUDGMENT_RULE_TEXT_MAX)
    if contains_secret_literal(cleaned):
        return _clean_judgment_text(
            f"Apply operator judgment guidance for scope '{scope}' ({count} clue(s)).",
            limit=_JUDGMENT_RULE_TEXT_MAX,
        )
    return cleaned


def _draft_from_episode(episode: MemoryEpisode) -> JudgmentRuleDraft | None:
    payload = _parse_json_object(episode.content)
    if payload.get("schema_version") != _JUDGMENT_RULE_SCHEMA_VERSION:
        return None
    try:
        clue_kind = JudgmentClueKind(str(payload.get("clue_kind") or ""))
        status = JudgmentRuleStatus(str(payload.get("status") or ""))
    except ValueError:
        return None
    raw_evidence = payload.get("evidence_ids")
    evidence_ids = tuple(str(item) for item in raw_evidence) if isinstance(raw_evidence, list) else ()
    raw_history = payload.get("history")
    history = tuple(item for item in raw_history if isinstance(item, dict)) if isinstance(raw_history, list) else ()
    draft_id = str(payload.get("draft_id") or episode.id)
    revision = int(payload.get("revision") or 1)
    scope = str(payload.get("scope") or "general")
    proposed_rule_text = str(payload.get("proposed_rule_text") or "")
    preview = str(payload.get("preview_digest") or "") or judgment_rule_preview_digest(
        draft_id=draft_id,
        revision=revision,
        scope=scope,
        proposed_rule_text=proposed_rule_text,
        evidence_ids=evidence_ids,
    )
    accepted_text = payload.get("accepted_rule_text")
    active_mem = payload.get("active_memory_id")
    return JudgmentRuleDraft(
        draft_id=draft_id,
        cluster_key=str(payload.get("cluster_key") or ""),
        clue_kind=clue_kind,
        scope=scope,
        proposed_rule_text=proposed_rule_text,
        accepted_rule_text=str(accepted_text) if isinstance(accepted_text, str) else None,
        evidence_ids=evidence_ids,
        clue_count=int(payload.get("clue_count") or len(evidence_ids)),
        status=status,
        revision=revision,
        preview_digest=preview,
        active_memory_id=str(active_mem) if isinstance(active_mem, str) and active_mem else None,
        owner_session_id=str(payload.get("owner_session_id") or episode.session_id or ""),
        owner_principal_id=str(payload.get("owner_principal_id") or ""),
        owner_identity_id=str(payload.get("owner_identity_id") or ""),
        created_at=str(payload.get("created_at") or episode.created_at.isoformat()),
        updated_at=str(payload.get("updated_at") or episode.observed_at.isoformat()),
        history=history,
    )


def _serialize_draft_payload(draft: JudgmentRuleDraft) -> str:
    payload = {
        **draft.to_dict(),
        "owner_session_id": draft.owner_session_id,
        "owner_principal_id": draft.owner_principal_id,
        "owner_identity_id": draft.owner_identity_id,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _draft_metadata_json(draft: JudgmentRuleDraft) -> str:
    return json.dumps(
        {
            "schema_version": _JUDGMENT_RULE_SCHEMA_VERSION,
            "owner_session_id": draft.owner_session_id,
            "owner_principal_id": draft.owner_principal_id,
            "owner_identity_id": draft.owner_identity_id,
            "cluster_key": draft.cluster_key,
            "clue_kind": draft.clue_kind.value,
            "scope": draft.scope,
            "status": draft.status.value,
            "revision": draft.revision,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


async def collect_judgment_clues_in_session(
    db: Any,
    *,
    owner_session_id: str,
    owner_principal_id: str,
    owner_identity_id: str | None = None,
) -> list[JudgmentClue]:
    """Collect explicit operator rejections and corrections scoped to this owner."""
    clues: list[JudgmentClue] = []

    dismissed_inbox = (
        await db.execute(
            select(GuardianInboxDisposition).where(
                col(GuardianInboxDisposition.owner_principal_id) == owner_principal_id,
                col(GuardianInboxDisposition.state) == "dismissed",
            )
        )
    ).scalars().all()
    for disp in dismissed_inbox:
        scope = _normalize_judgment_scope(f"triage:{disp.source_kind}:{disp.watch_id}")
        clues.append(
            JudgmentClue(
                clue_id=f"inbox_dismissal:{disp.id}",
                kind=JudgmentClueKind.TRIAGE_DISMISSAL,
                scope=scope,
                summary=f"Dismissed triage item for {disp.source_kind}",
                explicit_correction=False,
                created_at=disp.updated_at.isoformat() if disp.updated_at else None,
            )
        )

    denied_approvals = (
        await db.execute(
            select(ApprovalRequest).where(
                col(ApprovalRequest.status) == "denied",
                or_(
                    col(ApprovalRequest.owner_principal_id) == owner_principal_id,
                    (
                        col(ApprovalRequest.owner_principal_id).is_(None)
                        & (col(ApprovalRequest.operator_session_id) == owner_session_id)
                    ),
                ),
            )
        )
    ).scalars().all()
    for req in denied_approvals:
        scope = _normalize_judgment_scope(f"approval:{req.tool_name}")
        clues.append(
            JudgmentClue(
                clue_id=f"approval_denial:{req.id}",
                kind=JudgmentClueKind.APPROVAL_DENIAL,
                scope=scope,
                summary=_clean_judgment_text(req.summary or f"Denied approval for {req.tool_name}", limit=160),
                explicit_correction=False,
                created_at=(req.resolved_at or req.created_at).isoformat()
                if (req.resolved_at or req.created_at)
                else None,
            )
        )

    negative_interventions = (
        await db.execute(
            select(GuardianIntervention).where(
                col(GuardianIntervention.feedback_type) == "not_helpful",
                or_(
                    col(GuardianIntervention.owner_principal_id) == owner_principal_id,
                    (
                        col(GuardianIntervention.owner_principal_id).is_(None)
                        & (col(GuardianIntervention.session_id) == owner_session_id)
                    ),
                ),
            )
        )
    ).scalars().all()
    for item in negative_interventions:
        scope = _normalize_judgment_scope(f"intervention:{item.intervention_type}")
        clues.append(
            JudgmentClue(
                clue_id=f"not_helpful:{item.id}",
                kind=JudgmentClueKind.NOT_HELPFUL_FEEDBACK,
                scope=scope,
                summary=_clean_judgment_text(
                    item.feedback_note or item.content_excerpt or f"Marked {item.intervention_type} not helpful",
                    limit=160,
                ),
                explicit_correction=False,
                created_at=(item.feedback_at or item.updated_at).isoformat()
                if (item.feedback_at or item.updated_at)
                else None,
            )
        )

    if owner_identity_id:
        fact_corrections = (
            await db.execute(
                select(MemoryFactProposal).where(
                    col(MemoryFactProposal.owner_identity_id) == owner_identity_id,
                    col(MemoryFactProposal.status) == "accepted",
                    col(MemoryFactProposal.corrects_fact_id).is_not(None),
                )
            )
        ).scalars().all()
        for prop in fact_corrections:
            scope = _normalize_judgment_scope(f"fact:{prop.predicate}")
            clues.append(
                JudgmentClue(
                    clue_id=f"fact_correction:{prop.proposal_id}",
                    kind=JudgmentClueKind.EXPLICIT_OPERATOR_CORRECTION,
                    scope=scope,
                    summary=_clean_judgment_text(
                        f"Corrected {prop.predicate} fact to {prop.value_text}",
                        limit=160,
                    ),
                    explicit_correction=True,
                    created_at=(prop.reviewed_at or prop.updated_at).isoformat()
                    if (prop.reviewed_at or prop.updated_at)
                    else None,
                )
            )

    clues.sort(key=lambda item: (item.kind.value, item.scope, item.clue_id))
    return clues


def group_clues_into_rule_candidates(
    clues: Sequence[JudgmentClue],
) -> list[tuple[JudgmentClueKind, str, tuple[JudgmentClue, ...], str]]:
    """Group explicit rejections/corrections into reviewable draft rule candidates.

    Threshold: ``>= 2`` same-kind clues in the same scope, OR ``>= 1`` explicit
    operator correction. Never emits a draft from a single incidental dismissal.
    """
    grouped: dict[tuple[JudgmentClueKind, str], dict[str, JudgmentClue]] = {}
    for clue in clues:
        clean_id = _clean_judgment_text(clue.clue_id, limit=128)
        if not clean_id:
            continue
        norm_scope = _normalize_judgment_scope(clue.scope)
        key = (clue.kind, norm_scope)
        grouped.setdefault(key, {})[clean_id] = JudgmentClue(
            clue_id=clean_id,
            kind=clue.kind,
            scope=norm_scope,
            summary=_clean_judgment_text(clue.summary, limit=200),
            explicit_correction=bool(
                clue.explicit_correction or clue.kind is JudgmentClueKind.EXPLICIT_OPERATOR_CORRECTION
            ),
            created_at=clue.created_at,
        )

    candidates: list[tuple[JudgmentClueKind, str, tuple[JudgmentClue, ...], str]] = []
    for (kind, scope), by_id in sorted(grouped.items(), key=lambda entry: (entry[0][0].value, entry[0][1])):
        items = tuple(by_id[cid] for cid in sorted(by_id))
        has_explicit = any(item.explicit_correction for item in items)
        if len(items) < _MIN_REPEATED_CLUES and not has_explicit:
            continue
        rule_text = _synthesize_rule_text(kind, scope, items)
        candidates.append((kind, scope, items, rule_text))
    return candidates


async def draft_nightly_judgment_rules(
    *,
    owner_session_id: str,
    owner_principal_id: str,
    owner_identity_id: str | None = None,
    extra_clues: Sequence[JudgmentClue] = (),
) -> list[dict[str, Any]]:
    """Run a deterministic nightly judgment-rule sweep; drafts stay PENDING_REVIEW only."""
    now = get_clock().now(timezone.utc)
    now_iso = now.isoformat()
    created_or_updated: list[JudgmentRuleDraft] = []

    async with get_session() as db:
        await _begin_sqlite_immediate(db)
        db_clues = await collect_judgment_clues_in_session(
            db,
            owner_session_id=owner_session_id,
            owner_principal_id=owner_principal_id,
            owner_identity_id=owner_identity_id,
        )
        all_clues = [*db_clues, *extra_clues]
        candidates = group_clues_into_rule_candidates(all_clues)
        if not candidates:
            return []

        await ensure_sessions_exist(db, [owner_session_id])
        existing_episodes = (
            await db.execute(
                select(MemoryEpisode)
                .where(
                    col(MemoryEpisode.episode_type) == MemoryEpisodeType.decision,
                    col(MemoryEpisode.source_tool_name) == _JUDGMENT_RULE_TOOL_NAME,
                )
                .order_by(col(MemoryEpisode.observed_at).asc(), col(MemoryEpisode.id).asc())
            )
        ).scalars().all()

        existing_by_cluster: dict[str, tuple[MemoryEpisode, JudgmentRuleDraft]] = {}
        for ep in existing_episodes:
            parsed = _draft_from_episode(ep)
            if parsed is None or not _draft_matches_owner(
                parsed,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                owner_identity_id=owner_identity_id,
            ):
                continue
            current = existing_by_cluster.get(parsed.cluster_key)
            if current is None or parsed.updated_at >= current[1].updated_at:
                existing_by_cluster[parsed.cluster_key] = (ep, parsed)

        clean_identity_id = str(owner_identity_id or "").strip()
        for kind, scope, items, proposed_text in candidates:
            cluster_key = _judgment_cluster_key(
                owner_session_id,
                kind,
                scope,
                owner_identity_id=clean_identity_id or None,
                owner_principal_id=owner_principal_id,
            )
            evidence_ids = tuple(item.clue_id for item in items)
            prior = existing_by_cluster.get(cluster_key)
            if prior is not None:
                prior_ep, prior_draft = prior
                if prior_draft.status is JudgmentRuleStatus.PENDING_REVIEW:
                    merged_evidence = tuple(sorted(set(prior_draft.evidence_ids) | set(evidence_ids)))
                    if merged_evidence == prior_draft.evidence_ids and proposed_text == prior_draft.proposed_rule_text:
                        created_or_updated.append(prior_draft)
                        continue
                    next_rev = prior_draft.revision + 1
                    updated_draft = JudgmentRuleDraft(
                        draft_id=prior_draft.draft_id,
                        cluster_key=cluster_key,
                        clue_kind=kind,
                        scope=scope,
                        proposed_rule_text=proposed_text,
                        accepted_rule_text=None,
                        evidence_ids=merged_evidence,
                        clue_count=len(merged_evidence),
                        status=JudgmentRuleStatus.PENDING_REVIEW,
                        revision=next_rev,
                        preview_digest=judgment_rule_preview_digest(
                            draft_id=prior_draft.draft_id,
                            revision=next_rev,
                            scope=scope,
                            proposed_rule_text=proposed_text,
                            evidence_ids=merged_evidence,
                        ),
                        active_memory_id=None,
                        owner_session_id=owner_session_id,
                        owner_principal_id=owner_principal_id,
                        owner_identity_id=clean_identity_id or prior_draft.owner_identity_id,
                        created_at=prior_draft.created_at,
                        updated_at=now_iso,
                        history=(
                            *prior_draft.history,
                            {
                                "event": "refreshed_pending_draft",
                                "revision": next_rev,
                                "clue_count": len(merged_evidence),
                                "at": now_iso,
                            },
                        ),
                    )
                    prior_ep.summary = f"Judgment rule draft ({scope})"
                    prior_ep.content = _serialize_draft_payload(updated_draft)
                    prior_ep.metadata_json = _draft_metadata_json(updated_draft)
                    prior_ep.observed_at = now
                    db.add(prior_ep)
                    created_or_updated.append(updated_draft)
                    continue
                if set(evidence_ids).issubset(set(prior_draft.evidence_ids)):
                    # Already decided on the same evidence; never silently resurrect.
                    continue

            draft_id = uuid.uuid4().hex
            draft = JudgmentRuleDraft(
                draft_id=draft_id,
                cluster_key=cluster_key,
                clue_kind=kind,
                scope=scope,
                proposed_rule_text=proposed_text,
                accepted_rule_text=None,
                evidence_ids=evidence_ids,
                clue_count=len(evidence_ids),
                status=JudgmentRuleStatus.PENDING_REVIEW,
                revision=1,
                preview_digest=judgment_rule_preview_digest(
                    draft_id=draft_id,
                    revision=1,
                    scope=scope,
                    proposed_rule_text=proposed_text,
                    evidence_ids=evidence_ids,
                ),
                active_memory_id=None,
                owner_session_id=owner_session_id,
                owner_principal_id=owner_principal_id,
                owner_identity_id=clean_identity_id,
                created_at=now_iso,
                updated_at=now_iso,
                history=(
                    {
                        "event": "drafted",
                        "revision": 1,
                        "clue_count": len(evidence_ids),
                        "at": now_iso,
                    },
                ),
            )
            episode = MemoryEpisode(
                id=draft_id,
                session_id=owner_session_id,
                episode_type=MemoryEpisodeType.decision,
                source_tool_name=_JUDGMENT_RULE_TOOL_NAME,
                source_role="system",
                summary=f"Judgment rule draft ({scope})",
                content=_serialize_draft_payload(draft),
                metadata_json=_draft_metadata_json(draft),
                observed_at=now,
                created_at=now,
            )
            db.add(episode)
            created_or_updated.append(draft)

        await db.commit()

    if created_or_updated:
        with commit_guard(None):
            await audit_repository.log_event(
                actor=owner_principal_id,
                event_type="judgment_rule_drafts_created",
                tool_name=_JUDGMENT_RULE_TOOL_NAME,
                risk_level="low",
                policy_mode="operator_review",
                session_id=owner_session_id,
                summary=f"Drafted {len(created_or_updated)} pending judgment rule(s) for operator review",
                details={
                    "draft_ids": [item.draft_id for item in created_or_updated],
                    "count": len(created_or_updated),
                    "auto_activated": False,
                },
            )
    return [item.to_dict() for item in created_or_updated]


async def list_judgment_rule_drafts(
    *,
    owner_session_id: str,
    owner_principal_id: str,
    owner_identity_id: str | None = None,
    status: JudgmentRuleStatus | None = None,
) -> list[dict[str, Any]]:
    """List owner-scoped judgment rule drafts (identity/principal scoped, legacy session fallback)."""
    async with get_session() as db:
        episodes = (
            await db.execute(
                select(MemoryEpisode)
                .where(
                    col(MemoryEpisode.episode_type) == MemoryEpisodeType.decision,
                    col(MemoryEpisode.source_tool_name) == _JUDGMENT_RULE_TOOL_NAME,
                )
                .order_by(col(MemoryEpisode.observed_at).desc(), col(MemoryEpisode.id).asc())
            )
        ).scalars().all()

    results: list[dict[str, Any]] = []
    for ep in episodes:
        draft = _draft_from_episode(ep)
        if draft is None or not _draft_matches_owner(
            draft,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            owner_identity_id=owner_identity_id,
        ):
            continue
        if status is not None and draft.status is not status:
            continue
        results.append(draft.to_dict())
    return results


async def get_judgment_rule_draft(
    *,
    owner_session_id: str,
    owner_principal_id: str,
    draft_id: str,
    owner_identity_id: str | None = None,
) -> dict[str, Any]:
    async with get_session() as db:
        episode = await db.get(MemoryEpisode, draft_id)
        if (
            episode is None
            or episode.episode_type != MemoryEpisodeType.decision
            or episode.source_tool_name != _JUDGMENT_RULE_TOOL_NAME
        ):
            raise JudgmentRuleError("judgment_rule_not_found", 404)
        draft = _draft_from_episode(episode)
        if draft is None or not _draft_matches_owner(
            draft,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            owner_identity_id=owner_identity_id,
        ):
            raise JudgmentRuleError("judgment_rule_not_found", 404)
        return draft.to_dict()


async def transition_judgment_rule_draft(
    *,
    owner_session_id: str,
    owner_principal_id: str,
    draft_id: str,
    action: JudgmentRuleAction,
    expected_revision: int,
    expected_preview_digest: str,
    owner_identity_id: str | None = None,
    edited_rule_text: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Apply an explicit, reversible, owner-scoped operator transition on one rule draft."""
    now = get_clock().now(timezone.utc)
    now_iso = now.isoformat()
    safe_reason = _clean_judgment_text(reason, limit=200) if reason else None
    normalized_digest = str(expected_preview_digest or "").strip().lower()
    if len(normalized_digest) != 64 or not re.fullmatch(r"[0-9a-f]{64}", normalized_digest):
        raise JudgmentRuleError("judgment_rule_preview_digest_required", 422)
    snapshots_dirty = False

    async with get_session() as db:
        await _begin_sqlite_immediate(db)
        episode = await db.get(MemoryEpisode, draft_id)
        if (
            episode is None
            or episode.episode_type != MemoryEpisodeType.decision
            or episode.source_tool_name != _JUDGMENT_RULE_TOOL_NAME
        ):
            raise JudgmentRuleError("judgment_rule_not_found", 404)
        draft = _draft_from_episode(episode)
        if draft is None or not _draft_matches_owner(
            draft,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            owner_identity_id=owner_identity_id,
        ):
            raise JudgmentRuleError("judgment_rule_not_found", 404)

        if draft.revision != expected_revision:
            raise JudgmentRuleError("judgment_rule_changed", 409)
        if not hmac.compare_digest(draft.preview_digest.lower(), normalized_digest):
            raise JudgmentRuleError("judgment_rule_changed", 409)

        prior_content = episode.content
        next_rev = draft.revision + 1
        active_memory_id = draft.active_memory_id
        accepted_text = draft.accepted_rule_text
        memory_status = "no_learning"
        pending_rule_memory: Memory | None = None
        revert_memory_id: str | None = None

        if action in {JudgmentRuleAction.ACCEPT, JudgmentRuleAction.EDIT_AND_ACCEPT}:
            if draft.status is not JudgmentRuleStatus.PENDING_REVIEW:
                raise JudgmentRuleError("judgment_rule_transition_invalid", 409)
            if action is JudgmentRuleAction.EDIT_AND_ACCEPT:
                cleaned_edit = _clean_judgment_text(edited_rule_text, limit=_JUDGMENT_RULE_TEXT_MAX)
                if not cleaned_edit:
                    raise JudgmentRuleError("judgment_rule_text_invalid", 422)
                if contains_secret_literal(cleaned_edit):
                    raise JudgmentRuleError("judgment_rule_secret_forbidden", 422)
                accepted_text = cleaned_edit
            else:
                accepted_text = draft.proposed_rule_text
                if contains_secret_literal(accepted_text):
                    raise JudgmentRuleError("judgment_rule_secret_forbidden", 422)

            new_memory_id = uuid.uuid4().hex
            pending_rule_memory = Memory(
                id=new_memory_id,
                content=accepted_text,
                category=MemoryCategory.preference,
                kind=MemoryKind.procedural,
                summary=f"Judgment rule ({draft.scope}): {accepted_text[:160]}",
                confidence=0.95,
                importance=0.85,
                reinforcement=1.0,
                status=MemoryStatus.active,
                source_session_id=owner_session_id,
                scope_key=f"judgment_rule:{draft.draft_id}:r{next_rev}",
                metadata_json=json.dumps(
                    {
                        "writer": "judgment_rule_review",
                        "draft_id": draft.draft_id,
                        "clue_kind": draft.clue_kind.value,
                        "scope": draft.scope,
                        "evidence_ids": list(draft.evidence_ids),
                        "reviewed_by": owner_principal_id,
                        "action": action.value,
                    },
                    sort_keys=True,
                ),
                created_at=now,
                updated_at=now,
                last_confirmed_at=now,
            )
            active_memory_id = new_memory_id
            next_status = JudgmentRuleStatus.ACCEPTED
            memory_status = "reviewed_update"
            snapshots_dirty = True

        elif action is JudgmentRuleAction.REJECT:
            if draft.status is not JudgmentRuleStatus.PENDING_REVIEW:
                raise JudgmentRuleError("judgment_rule_transition_invalid", 409)
            next_status = JudgmentRuleStatus.REJECTED
            accepted_text = None
            active_memory_id = None
            memory_status = "no_learning"

        elif action is JudgmentRuleAction.REVERT:
            if draft.status is not JudgmentRuleStatus.ACCEPTED:
                raise JudgmentRuleError("judgment_rule_transition_invalid", 409)
            revert_memory_id = active_memory_id
            next_status = JudgmentRuleStatus.REVERTED
            memory_status = "reverted"
        else:
            raise JudgmentRuleError("judgment_rule_action_unknown", 422)

        updated_draft = JudgmentRuleDraft(
            draft_id=draft.draft_id,
            cluster_key=draft.cluster_key,
            clue_kind=draft.clue_kind,
            scope=draft.scope,
            proposed_rule_text=draft.proposed_rule_text,
            accepted_rule_text=accepted_text,
            evidence_ids=draft.evidence_ids,
            clue_count=draft.clue_count,
            status=next_status,
            revision=next_rev,
            preview_digest=judgment_rule_preview_digest(
                draft_id=draft.draft_id,
                revision=next_rev,
                scope=draft.scope,
                proposed_rule_text=accepted_text or draft.proposed_rule_text,
                evidence_ids=draft.evidence_ids,
            ),
            active_memory_id=active_memory_id if next_status is JudgmentRuleStatus.ACCEPTED else None,
            owner_session_id=draft.owner_session_id,
            owner_principal_id=draft.owner_principal_id,
            owner_identity_id=draft.owner_identity_id or str(owner_identity_id or "").strip(),
            created_at=draft.created_at,
            updated_at=now_iso,
            history=(
                *draft.history,
                {
                    "event": action.value,
                    "actor": owner_principal_id,
                    "revision": next_rev,
                    "status": next_status.value,
                    "reason": safe_reason,
                    "at": now_iso,
                },
            ),
        )
        new_content = _serialize_draft_payload(updated_draft)
        new_meta = _draft_metadata_json(updated_draft)
        update_result = await db.execute(
            update(MemoryEpisode)
            .where(
                col(MemoryEpisode.id) == draft_id,
                col(MemoryEpisode.content) == prior_content,
            )
            .values(
                content=new_content,
                metadata_json=new_meta,
                observed_at=now,
            )
        )
        if int(getattr(update_result, "rowcount", 0) or 0) != 1:
            raise JudgmentRuleError("judgment_rule_changed", 409)

        if pending_rule_memory is not None:
            db.add(pending_rule_memory)
        elif revert_memory_id:
            linked_memory = await db.get(Memory, revert_memory_id)
            if linked_memory is not None and (
                linked_memory.source_session_id == draft.owner_session_id
                or linked_memory.source_session_id == owner_session_id
            ):
                linked_memory.status = MemoryStatus.archived
                linked_memory.confidence = 0.0
                linked_memory.importance = 0.0
                linked_memory.reinforcement = 0.0
                linked_memory.updated_at = now
                meta = _parse_json_object(linked_memory.metadata_json)
                meta.update(
                    {
                        "archived_reason": "judgment_rule_reverted",
                        "reverted_by": owner_principal_id,
                        "reverted_at": now_iso,
                        "reverted_reason": safe_reason,
                    }
                )
                linked_memory.metadata_json = json.dumps(meta, sort_keys=True)
                db.add(linked_memory)
                snapshots_dirty = True
        await db.commit()

    if snapshots_dirty:
        invalidate_bounded_guardian_snapshot_cache()

    audit_event = await audit_repository.log_event(
        actor=owner_principal_id,
        event_type=f"judgment_rule_{action.value}",
        tool_name=_JUDGMENT_RULE_TOOL_NAME,
        risk_level="low",
        policy_mode="operator_review",
        session_id=owner_session_id,
        summary=f"Judgment rule {action.value} (draft={draft_id[:8]}, scope={updated_draft.scope})",
        details={
            "draft_id": draft_id,
            "action": action.value,
            "status": updated_draft.status.value,
            "revision": updated_draft.revision,
            "scope": updated_draft.scope,
            "active_memory_id": updated_draft.active_memory_id,
            "evidence_count": updated_draft.clue_count,
            "memory_status": memory_status,
        },
    )
    return {
        "draft": updated_draft.to_dict(),
        "memory_status": memory_status,
        "receipt_ref": audit_event.id,
    }


def _scope_matches(candidate_scope: str, rule_scope: str) -> bool:
    if not candidate_scope or not rule_scope:
        return False
    return candidate_scope == rule_scope or candidate_scope.startswith(f"{rule_scope}:")


async def evaluate_active_judgment_rules(
    *,
    owner_principal_id: str,
    scope: str,
    owner_session_id: str = "",
    owner_identity_id: str | None = None,
    urgent: bool = False,
    approval_required: bool = False,
) -> JudgmentRuleDecision:
    """Deterministically evaluate accepted judgment rules for an owner and scope."""
    if approval_required:
        return JudgmentRuleDecision(
            effect=JudgmentRuleEffect.ALLOW,
            reason="approval_required_bypass",
        )
    norm_scope = _normalize_judgment_scope(scope)
    if not norm_scope:
        return JudgmentRuleDecision(effect=JudgmentRuleEffect.ALLOW, reason="empty_scope")
    if norm_scope == "approval" or norm_scope.startswith("approval:"):
        return JudgmentRuleDecision(
            effect=JudgmentRuleEffect.ALLOW,
            reason="approval_scope_never_suppressed",
        )

    async with get_session() as db:
        episodes = (
            await db.execute(
                select(MemoryEpisode)
                .where(
                    col(MemoryEpisode.episode_type) == MemoryEpisodeType.decision,
                    col(MemoryEpisode.source_tool_name) == _JUDGMENT_RULE_TOOL_NAME,
                )
                .order_by(col(MemoryEpisode.observed_at).desc(), col(MemoryEpisode.id).asc())
            )
        ).scalars().all()

    matched: list[JudgmentRuleDraft] = []
    for ep in episodes:
        draft = _draft_from_episode(ep)
        if draft is None or draft.status is not JudgmentRuleStatus.ACCEPTED:
            continue
        if not _draft_matches_owner(
            draft,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            owner_identity_id=owner_identity_id,
        ):
            continue
        if _scope_matches(norm_scope, _normalize_judgment_scope(draft.scope)):
            matched.append(draft)

    if not matched:
        return JudgmentRuleDecision(effect=JudgmentRuleEffect.ALLOW, reason="no_matching_rule")

    matched.sort(key=lambda item: (item.scope, item.draft_id))
    matched_ids = tuple(item.draft_id for item in matched)
    matched_scopes = tuple(sorted({item.scope for item in matched}))

    should_suppress = False
    for draft in matched:
        text_lower = (draft.accepted_rule_text or draft.proposed_rule_text or "").strip().lower()
        if not urgent and (
            draft.clue_kind is JudgmentClueKind.TRIAGE_DISMISSAL
            or text_lower.startswith("suppress")
        ):
            should_suppress = True
            break

    if should_suppress:
        return JudgmentRuleDecision(
            effect=JudgmentRuleEffect.SUPPRESS,
            matched_rule_ids=matched_ids,
            matched_scopes=matched_scopes,
            reason="accepted_judgment_rule_suppress",
        )
    if urgent and all(item.clue_kind is JudgmentClueKind.TRIAGE_DISMISSAL for item in matched):
        return JudgmentRuleDecision(
            effect=JudgmentRuleEffect.ALLOW,
            matched_rule_ids=matched_ids,
            matched_scopes=matched_scopes,
            reason="urgent_override_triage_dismissal",
        )
    return JudgmentRuleDecision(
        effect=JudgmentRuleEffect.DEPRIORITIZE,
        matched_rule_ids=matched_ids,
        matched_scopes=matched_scopes,
        reason="accepted_judgment_rule_deprioritize",
    )

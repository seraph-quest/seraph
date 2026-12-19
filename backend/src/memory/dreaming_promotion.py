"""Owner-fenced promotion of Dreaming capability suggestions into inert evolution drafts (#1637).

Kept separate from ``src.memory.dreaming`` so the synthesis module remains
structurally isolated from ``src.evolution`` imports.
"""

from __future__ import annotations

import hmac
from datetime import timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from src.audit.repository import audit_repository
from src.db.engine import get_session
from src.db.models import (
    DreamingSuggestionDispositionRecord,
    MemoryEpisode,
    MemoryEpisodeType,
)
from src.evolution.engine import (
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
from src.utils.clock import get_clock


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

from __future__ import annotations

import asyncio
from enum import Enum
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import update
from sqlmodel import select

from src.db.engine import get_session as get_db
from src.db.models import UserProfile
from src.memory.soul import (
    default_soul_sections,
    get_soul_file_mtime,
    parse_soul_sections,
    read_soul_file_text,
    render_soul_text,
    write_soul,
)

logger = logging.getLogger(__name__)

_SOUL_PROFILE_SCHEMA_VERSION = 1
COMMUNICATION_STYLE_SECTION = "Communication Style"
_SOUL_PROJECTION_LOCK = asyncio.Lock()


class CommunicationTonePreset(str, Enum):
    calm_direct = "calm_direct"
    warm_coach = "warm_coach"
    light_rpg_companion = "light_rpg_companion"


COMMUNICATION_TONE_PRESET_TEXTS: dict[CommunicationTonePreset, str] = {
    CommunicationTonePreset.calm_direct: (
        "Tone: Calm & Direct. Lead with the clearest answer, keep replies concise and grounded, "
        "skip fluff, and flag trade-offs plainly."
    ),
    CommunicationTonePreset.warm_coach: (
        "Tone: Warm Coach. Stay encouraging, steady, and practical; break big goals into doable "
        "next steps and celebrate real progress without exaggeration."
    ),
    CommunicationTonePreset.light_rpg_companion: (
        "Tone: Light RPG Companion. Keep advice concrete and grounded while occasionally using "
        "gentle quest/sanctum flavor so planning feels engaging and upbeat."
    ),
}


class SoulRevisionConflictError(RuntimeError):
    """Raised when a CAS soul-section update receives a stale revision token."""

    def __init__(self, current_revision: str) -> None:
        super().__init__("Soul profile revision conflict")
        self.current_revision = current_revision


def infer_communication_tone_preset(style_text: str | None) -> str | None:
    if not isinstance(style_text, str):
        return None
    normalized = " ".join(style_text.strip().split())
    if not normalized:
        return None
    for preset, preset_text in COMMUNICATION_TONE_PRESET_TEXTS.items():
        if normalized == " ".join(preset_text.strip().split()):
            return preset.value
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_soul_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _soul_revision_for_profile(
    profile: UserProfile,
    sections: dict[str, str],
    projected_hash: str | None = None,
) -> str:
    soul_text = profile.soul_text or render_soul_text(sections)
    return projected_hash or _hash_soul_text(soul_text)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _project_soul_file(soul_text: str) -> None:
    try:
        write_soul(soul_text)
    except Exception:
        logger.warning("Failed to project structured soul state to soul.md", exc_info=True)


async def _project_latest_soul_file() -> None:
    async with _SOUL_PROJECTION_LOCK:
        async with get_db() as db:
            profile = await _get_or_create_profile_record(db)
            sections, _, _ = _load_soul_state(profile)
            latest_soul_text = profile.soul_text or render_soul_text(sections)
        if read_soul_file_text() != latest_soul_text:
            _project_soul_file(latest_soul_text)


def _serialize_soul_sections(
    sections: dict[str, str],
    projected_hash: str | None,
    soul_updated_at: datetime | None,
) -> str:
    return json.dumps(
        {
            "schema_version": _SOUL_PROFILE_SCHEMA_VERSION,
            "soul_sections": sections,
            "projected_hash": projected_hash,
            "soul_updated_at": (
                soul_updated_at.astimezone(timezone.utc).isoformat()
                if isinstance(soul_updated_at, datetime)
                else None
            ),
        },
        sort_keys=True,
    )


def _load_soul_state(
    profile: UserProfile,
) -> tuple[dict[str, str], str | None, datetime | None]:
    if isinstance(profile.preferences_json, str) and profile.preferences_json.strip():
        try:
            payload = json.loads(profile.preferences_json)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            raw_sections = payload.get("soul_sections")
            raw_hash = payload.get("projected_hash")
            raw_updated_at = payload.get("soul_updated_at")
            if isinstance(raw_sections, dict):
                parsed_sections = {
                    str(section): str(content)
                    for section, content in raw_sections.items()
                    if str(section).strip() and str(content).strip()
                }
                if parsed_sections:
                    return (
                        parsed_sections,
                        str(raw_hash).strip() if isinstance(raw_hash, str) else None,
                        _parse_timestamp(raw_updated_at),
                    )
    if isinstance(profile.soul_text, str) and profile.soul_text.strip():
        return (
            parse_soul_sections(profile.soul_text),
            _hash_soul_text(profile.soul_text),
            None,
        )
    rendered_default = render_soul_text(default_soul_sections())
    return default_soul_sections(), _hash_soul_text(rendered_default), None


async def _get_or_create_profile_record(db) -> UserProfile:
    result = await db.execute(
        select(UserProfile).where(UserProfile.id == "singleton")
    )
    profile = result.scalars().first()
    if profile is not None:
        return profile

    profile = UserProfile(id="singleton")
    db.add(profile)
    await db.flush()
    return profile


async def _persist_profile_sections(
    *,
    db,
    profile: UserProfile,
    sections: dict[str, str],
    soul_text: str,
    projected_hash: str | None = None,
    soul_updated_at: datetime | None = None,
) -> None:
    profile.preferences_json = _serialize_soul_sections(
        sections,
        projected_hash or _hash_soul_text(soul_text),
        soul_updated_at or _now(),
    )
    profile.soul_text = soul_text
    profile.updated_at = _now()
    db.add(profile)
    await db.flush()


async def _compare_and_swap_soul_sections(
    *,
    db,
    expected_preferences_json: str | None,
    sections: dict[str, str],
    soul_text: str,
    projected_hash: str,
    soul_updated_at: datetime,
) -> bool:
    statement = (
        update(UserProfile)
        .where(UserProfile.id == "singleton")
        .values(
            preferences_json=_serialize_soul_sections(
                sections,
                projected_hash,
                soul_updated_at,
            ),
            soul_text=soul_text,
            updated_at=_now(),
        )
    )
    if expected_preferences_json is None:
        statement = statement.where(UserProfile.preferences_json.is_(None))
    else:
        statement = statement.where(UserProfile.preferences_json == expected_preferences_json)
    result = await db.execute(statement)
    await db.flush()
    return int(result.rowcount or 0) == 1


async def get_or_create_profile() -> UserProfile:
    """Get the singleton user profile, creating it if needed."""
    async with get_db() as db:
        profile = await _get_or_create_profile_record(db)
    from src.observer.manager import context_manager

    try:
        await context_manager.restore_saved_modes(profile)
    except Exception:
        logger.warning("The saved modes were read but not applied; the next read tries again", exc_info=True)
    return profile


async def mark_onboarding_complete() -> None:
    """Mark onboarding as completed."""
    async with get_db() as db:
        profile = await _get_or_create_profile_record(db)
        profile.onboarding_completed = True
        profile.updated_at = _now()
        db.add(profile)


async def reset_onboarding() -> None:
    """Reset onboarding so the user goes through it again."""
    async with get_db() as db:
        profile = await _get_or_create_profile_record(db)
        profile.onboarding_completed = False
        profile.updated_at = _now()
        db.add(profile)


async def sync_soul_file_to_profile() -> dict[str, str]:
    """Best-effort reconciliation from the current soul file into structured profile state."""
    async with _SOUL_PROJECTION_LOCK:
        live_soul_text = read_soul_file_text()
        live_soul_mtime = get_soul_file_mtime()

        async with get_db() as db:
            profile = await _get_or_create_profile_record(db)
            current_sections, projected_hash, soul_updated_at = _load_soul_state(profile)
            stored_soul_text = profile.soul_text or render_soul_text(current_sections)
            stored_hash = projected_hash or _hash_soul_text(stored_soul_text)

            if live_soul_text is None:
                if profile.soul_text != stored_soul_text or projected_hash != stored_hash:
                    await _persist_profile_sections(
                        db=db,
                        profile=profile,
                        sections=current_sections,
                        soul_text=stored_soul_text,
                        projected_hash=stored_hash,
                        soul_updated_at=soul_updated_at,
                    )
                _project_soul_file(stored_soul_text)
                return current_sections

            live_hash = _hash_soul_text(live_soul_text)
            if live_hash == stored_hash:
                if profile.soul_text != live_soul_text or projected_hash != live_hash:
                    await _persist_profile_sections(
                        db=db,
                        profile=profile,
                        sections=parse_soul_sections(live_soul_text),
                        soul_text=live_soul_text,
                        projected_hash=live_hash,
                        soul_updated_at=_now(),
                    )
                return parse_soul_sections(live_soul_text)

            live_sections = parse_soul_sections(live_soul_text)
            if (
                (profile.soul_text is not None or profile.preferences_json is not None)
                and projected_hash is not None
                and soul_updated_at is not None
                and live_soul_mtime is not None
                and live_soul_mtime < soul_updated_at.timestamp()
            ):
                if profile.soul_text != stored_soul_text or projected_hash != stored_hash:
                    await _persist_profile_sections(
                        db=db,
                        profile=profile,
                        sections=current_sections,
                        soul_text=stored_soul_text,
                        projected_hash=stored_hash,
                        soul_updated_at=soul_updated_at,
                    )
                _project_soul_file(stored_soul_text)
                return current_sections

            if live_sections != current_sections or profile.soul_text != live_soul_text:
                await _persist_profile_sections(
                    db=db,
                    profile=profile,
                    sections=live_sections,
                    soul_text=live_soul_text,
                    projected_hash=live_hash,
                    soul_updated_at=_now(),
                )
            return live_sections


async def update_profile_soul_section(section: str, content: str) -> str:
    """Update one structured soul section, then rewrite the projected soul file."""
    normalized_section = " ".join(str(section).strip().split())
    if not normalized_section:
        raise ValueError("section must be non-empty")

    await sync_soul_file_to_profile()
    normalized_content = str(content).strip()
    for _ in range(3):
        swapped = False
        projected_soul = ""
        async with get_db() as db:
            profile = await _get_or_create_profile_record(db)
            sections, _, _ = _load_soul_state(profile)
            sections[normalized_section] = normalized_content
            projected_soul = render_soul_text(sections)
            projected_hash = _hash_soul_text(projected_soul)
            soul_updated_at = _now()
            swapped = await _compare_and_swap_soul_sections(
                db=db,
                expected_preferences_json=profile.preferences_json,
                sections=sections,
                soul_text=projected_soul,
                projected_hash=projected_hash,
                soul_updated_at=soul_updated_at,
            )
        if swapped:
            await _project_latest_soul_file()
            return projected_soul

    raise RuntimeError("Failed to update soul projection after concurrent modifications")


async def update_profile_soul_section_cas(
    section: str,
    content: str,
    expected_revision: str,
) -> dict[str, Any]:
    """Update one structured soul section using strict expected-revision CAS."""
    normalized_section = " ".join(str(section).strip().split())
    if not normalized_section:
        raise ValueError("section must be non-empty")
    normalized_expected = str(expected_revision).strip()
    if not normalized_expected:
        raise ValueError("expected_revision must be non-empty")

    await sync_soul_file_to_profile()
    normalized_content = str(content).strip()
    swapped = False
    async with get_db() as db:
        profile = await _get_or_create_profile_record(db)
        sections, projected_hash, _ = _load_soul_state(profile)
        current_revision = _soul_revision_for_profile(profile, sections, projected_hash)
        if not hmac.compare_digest(
            normalized_expected.encode("utf-8"),
            current_revision.encode("utf-8"),
        ):
            raise SoulRevisionConflictError(current_revision)

        updated_sections = dict(sections)
        updated_sections[normalized_section] = normalized_content
        projected_soul = render_soul_text(updated_sections)
        new_revision = _hash_soul_text(projected_soul)
        soul_updated_at = _now()
        swapped = await _compare_and_swap_soul_sections(
            db=db,
            expected_preferences_json=profile.preferences_json,
            sections=updated_sections,
            soul_text=projected_soul,
            projected_hash=new_revision,
            soul_updated_at=soul_updated_at,
        )
        name = profile.name
        onboarding_completed = profile.onboarding_completed

    if not swapped:
        # Exit the failed session so SQLAlchemy's identity map cannot return a stale row.
        async with get_db() as reload_db:
            reloaded = await _get_or_create_profile_record(reload_db)
            reloaded_sections, reloaded_hash, _ = _load_soul_state(reloaded)
            raise SoulRevisionConflictError(
                _soul_revision_for_profile(reloaded, reloaded_sections, reloaded_hash)
            )

    await _project_latest_soul_file()
    return {
        "name": name,
        "onboarding_completed": onboarding_completed,
        "soul_sections": updated_sections,
        "soul_text": projected_soul,
        "soul_revision": new_revision,
        "communication_tone_preset": infer_communication_tone_preset(
            updated_sections.get(COMMUNICATION_STYLE_SECTION)
        ),
    }


async def get_profile_snapshot() -> dict[str, Any]:
    """Return the structured profile payload exposed by the API."""
    sections = await sync_soul_file_to_profile()
    profile = await get_or_create_profile()
    stored_sections, projected_hash, _ = _load_soul_state(profile)
    soul_text = profile.soul_text or render_soul_text(sections)
    return {
        "name": profile.name,
        "onboarding_completed": profile.onboarding_completed,
        "soul_sections": sections,
        "soul_text": soul_text,
        "soul_revision": _soul_revision_for_profile(profile, stored_sections, projected_hash),
        "communication_tone_preset": infer_communication_tone_preset(
            sections.get(COMMUNICATION_STYLE_SECTION)
        ),
    }

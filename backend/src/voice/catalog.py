"""Friendly human-readable Kokoro voice metadata catalog (#1642)."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict


class VoiceMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    label: str
    accent: str
    tone: str
    primary_locale: str
    supported_locales: tuple[str, ...]


VOICE_CATALOG: dict[str, VoiceMetadata] = {
    "af_heart": VoiceMetadata(
        id="af_heart",
        label="Heart (Warm US)",
        accent="American",
        tone="Warm & expressive",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "af_bella": VoiceMetadata(
        id="af_bella",
        label="Bella (Bright US)",
        accent="American",
        tone="Bright & clear",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "af_nicole": VoiceMetadata(
        id="af_nicole",
        label="Nicole (Calm US)",
        accent="American",
        tone="Soft & calm",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "af_sarah": VoiceMetadata(
        id="af_sarah",
        label="Sarah (Steady US)",
        accent="American",
        tone="Balanced & conversational",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "af_sky": VoiceMetadata(
        id="af_sky",
        label="Sky (Light US)",
        accent="American",
        tone="Light & upbeat",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "am_adam": VoiceMetadata(
        id="am_adam",
        label="Adam (Grounded US)",
        accent="American",
        tone="Deep & steady",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "am_michael": VoiceMetadata(
        id="am_michael",
        label="Michael (Clear US)",
        accent="American",
        tone="Crisp & neutral",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "bf_emma": VoiceMetadata(
        id="bf_emma",
        label="Emma (Warm UK)",
        accent="British",
        tone="Warm & articulate",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "bf_isabella": VoiceMetadata(
        id="bf_isabella",
        label="Isabella (Gentle UK)",
        accent="British",
        tone="Gentle & composed",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "bm_george": VoiceMetadata(
        id="bm_george",
        label="George (Classic UK)",
        accent="British",
        tone="Rich & calm",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "bm_lewis": VoiceMetadata(
        id="bm_lewis",
        label="Lewis (Clear UK)",
        accent="British",
        tone="Direct & measured",
        primary_locale="en",
        supported_locales=("en",),
    ),
    "ff_siwis": VoiceMetadata(
        id="ff_siwis",
        label="Siwis (French)",
        accent="French",
        tone="Natural & smooth",
        primary_locale="fr",
        supported_locales=("fr",),
    ),
    "ef_dora": VoiceMetadata(
        id="ef_dora",
        label="Dora (Spanish)",
        accent="Spanish",
        tone="Warm & clear",
        primary_locale="es",
        supported_locales=("es",),
    ),
    "em_alex": VoiceMetadata(
        id="em_alex",
        label="Alex (Spanish)",
        accent="Spanish",
        tone="Steady & clear",
        primary_locale="es",
        supported_locales=("es",),
    ),
    "jf_alpha": VoiceMetadata(
        id="jf_alpha",
        label="Alpha (Japanese)",
        accent="Japanese",
        tone="Clear & polite",
        primary_locale="ja",
        supported_locales=("ja",),
    ),
    "zf_xiaobei": VoiceMetadata(
        id="zf_xiaobei",
        label="Xiaobei (Mandarin)",
        accent="Mandarin",
        tone="Bright & natural",
        primary_locale="zh",
        supported_locales=("zh",),
    ),
    "pf_dora": VoiceMetadata(
        id="pf_dora",
        label="Dora (Portuguese)",
        accent="Portuguese",
        tone="Warm & natural",
        primary_locale="pt",
        supported_locales=("pt",),
    ),
    "if_sara": VoiceMetadata(
        id="if_sara",
        label="Sara (Italian)",
        accent="Italian",
        tone="Clear & expressive",
        primary_locale="it",
        supported_locales=("it",),
    ),
}

_PREFIX_LOCALE_HINTS: dict[str, tuple[str, str]] = {
    "a": ("American", "en"),
    "b": ("British", "en"),
    "e": ("Spanish", "es"),
    "f": ("French", "fr"),
    "h": ("Hindi", "hi"),
    "i": ("Italian", "it"),
    "j": ("Japanese", "ja"),
    "p": ("Portuguese", "pt"),
    "z": ("Mandarin", "zh"),
}


def describe_voice(voice_id: str) -> VoiceMetadata:
    """Return curated metadata for a known Kokoro voice ID or a deterministic fallback."""
    normalized = voice_id.strip()
    known = VOICE_CATALOG.get(normalized)
    if known is not None:
        return known
    prefix = normalized[:1].lower()
    accent, locale = _PREFIX_LOCALE_HINTS.get(prefix, ("Voice", "en"))
    raw_name = normalized.split("_", 1)[-1].replace("-", " ").replace("_", " ").strip().title() or normalized
    return VoiceMetadata(
        id=normalized,
        label=f"{raw_name} ({accent})",
        accent=accent,
        tone="Standard",
        primary_locale=locale,
        supported_locales=(locale,),
    )


def build_voice_metadata(voices: Sequence[object]) -> list[dict[str, object]]:
    """Build ordered, deduplicated metadata entries matching the sidecar's advertised voice list."""
    seen: set[str] = set()
    items: list[dict[str, object]] = []
    for raw in voices:
        if not isinstance(raw, str):
            continue
        voice_id = raw.strip()
        if not voice_id or voice_id in seen:
            continue
        seen.add(voice_id)
        items.append(describe_voice(voice_id).model_dump(mode="json"))
    return items

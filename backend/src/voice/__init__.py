"""CPU-only voice helpers: sentence chunking for TTS streaming and local voice sidecar client."""
from __future__ import annotations

from .client import VoiceServiceClient, VoiceServiceError, voice_service_client
from .sentence_chunker import extract_speakable_sentences, sanitize_for_speech

__all__ = [
    "VoiceServiceClient",
    "VoiceServiceError",
    "extract_speakable_sentences",
    "sanitize_for_speech",
    "voice_service_client",
]

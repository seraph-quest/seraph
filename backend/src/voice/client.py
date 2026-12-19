"""HTTP client for Seraph's CPU-only local voice sidecar (faster-whisper + Kokoro)."""
from __future__ import annotations

import asyncio
import logging
import math
from urllib.parse import urlsplit

import httpx

from config.settings import settings
from src.utils.background import track_task

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_STT_AUDIO_BYTES = 15 * 1024 * 1024
MAX_TTS_TEXT_CHARS = 2000


class VoiceServiceError(RuntimeError):
    """Structured error from the local CPU voice sidecar."""

    def __init__(self, code: str, message: str, *, status_code: int = 503) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _validated_base_url(raw: str | None = None) -> str:
    candidate = (raw if raw is not None else settings.voice_service_url).strip().rstrip("/")
    if not candidate:
        raise VoiceServiceError("voice_service_unconfigured", "Local voice service URL is not configured.", status_code=503)
    parsed = urlsplit(candidate)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or hostname not in _LOOPBACK_HOSTS:
        raise VoiceServiceError(
            "voice_service_url_invalid",
            "Local voice service URL must point to loopback HTTP.",
            status_code=503,
        )
    return candidate


def _schedule_client_close(client: httpx.AsyncClient, name: str) -> None:
    track_task(client.aclose(), name=name)


class VoiceServiceClient:
    """Bounded async HTTP client talking strictly to the CPU-only local voice sidecar."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            stale = self._client
            stale_loop = self._client_loop
            if stale is not None and not stale.is_closed and stale_loop is not None and stale_loop.is_running():
                try:
                    stale_loop.call_soon_threadsafe(_schedule_client_close, stale, "voice_client_stale_close")
                except RuntimeError:
                    pass
            self._client = httpx.AsyncClient(trust_env=False)
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        client = self._client
        client_loop = self._client_loop
        self._client = None
        self._client_loop = None
        if client is None or client.is_closed:
            return
        running = asyncio.get_running_loop()
        if client_loop is None or client_loop is running:
            await client.aclose()
        elif client_loop.is_running():
            try:
                client_loop.call_soon_threadsafe(_schedule_client_close, client, "voice_client_close")
            except RuntimeError:
                pass

    async def status(self) -> dict[str, object]:
        try:
            base_url = _validated_base_url()
        except VoiceServiceError as exc:
            return {
                "available": False,
                "mode": "cpu_only",
                "gpu_vram_mib": 0,
                "service_url_configured": False,
                "detail": exc.message,
                "code": exc.code,
            }
        try:
            resp = await self._get_client().get(f"{base_url}/health", timeout=3.0)
        except (httpx.HTTPError, TimeoutError) as exc:
            return {
                "available": False,
                "mode": "cpu_only",
                "gpu_vram_mib": 0,
                "service_url_configured": True,
                "detail": f"Voice sidecar unreachable: {exc.__class__.__name__}",
                "code": "voice_service_unreachable",
            }
        if resp.status_code != 200:
            return {
                "available": False,
                "mode": "cpu_only",
                "gpu_vram_mib": 0,
                "service_url_configured": True,
                "detail": f"Voice sidecar returned HTTP {resp.status_code}",
                "code": "voice_service_error",
            }
        payload = resp.json()
        return {
            "available": bool(payload.get("ok", True)),
            "mode": str(payload.get("gpu_vram_mode") or "cpu_only"),
            "gpu_vram_mib": int(payload.get("gpu_vram_mib", 0)),
            "service_url_configured": True,
            "stt_model": str(payload.get("stt_model") or "faster-whisper-base-int8"),
            "tts_model": str(payload.get("tts_model") or "kokoro-v1.0-onnx"),
            "tts_voice": str(payload.get("tts_voice") or settings.voice_default_tts_voice),
            "voices": payload.get("voices") or [],
            "stt_loaded": bool(payload.get("stt_loaded")),
            "tts_loaded": bool(payload.get("tts_loaded")),
            "ready": bool(payload.get("ready")),
        }

    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "clip.webm",
        content_type: str = "audio/webm",
        language: str | None = None,
    ) -> dict[str, object]:
        if not audio_bytes or len(audio_bytes) > MAX_STT_AUDIO_BYTES:
            raise VoiceServiceError(
                "voice_audio_invalid",
                "Audio payload is empty or exceeds the 15 MB limit.",
                status_code=400,
            )
        base_url = _validated_base_url()
        data = {"language": language.strip()[:8]} if language and language.strip() else {}
        files = {"audio": (filename or "clip.webm", audio_bytes, content_type or "audio/webm")}
        try:
            resp = await self._get_client().post(f"{base_url}/stt", data=data, files=files, timeout=30.0)
        except TimeoutError as exc:
            raise VoiceServiceError("voice_stt_timeout", "Speech transcription timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            raise VoiceServiceError("voice_service_unreachable", f"Voice sidecar unreachable: {exc.__class__.__name__}", status_code=503) from exc
        if resp.status_code != 200:
            detail = _error_detail(resp, "Speech transcription failed.")
            status = 400 if resp.status_code == 400 else 503
            raise VoiceServiceError("voice_stt_failed", detail, status_code=status)
        body = resp.json()
        return {
            "text": str(body.get("text") or ""),
            "language": str(body.get("language") or language or "en"),
            "duration_ms": int(body.get("duration_ms") or body.get("durationMs") or 0),
        }

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float = 1.0,
        language: str | None = None,
    ) -> bytes:
        normalized = " ".join(text.split()).strip()
        if not normalized:
            raise VoiceServiceError("voice_text_empty", "Text to synthesize must not be empty.", status_code=400)
        if len(normalized) > MAX_TTS_TEXT_CHARS:
            normalized = normalized[:MAX_TTS_TEXT_CHARS]
        base_url = _validated_base_url()
        chosen_voice = (voice or settings.voice_default_tts_voice or "af_heart").strip()[:40]
        raw_speed = float(speed)
        clamped_speed = max(0.5, min(2.0, raw_speed)) if math.isfinite(raw_speed) else 1.0
        body: dict[str, object] = {
            "text": normalized,
            "voice": chosen_voice,
            "speed": clamped_speed,
        }
        cleaned_lang = (language or "").strip()[:16]
        if cleaned_lang and cleaned_lang.lower() != "auto":
            body["language"] = cleaned_lang
        try:
            resp = await self._get_client().post(
                f"{base_url}/tts",
                json=body,
                timeout=20.0,
            )
        except TimeoutError as exc:
            raise VoiceServiceError("voice_tts_timeout", "Speech synthesis timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            raise VoiceServiceError("voice_service_unreachable", f"Voice sidecar unreachable: {exc.__class__.__name__}", status_code=503) from exc
        if resp.status_code != 200:
            detail = _error_detail(resp, "Speech synthesis failed.")
            status = 400 if resp.status_code == 400 else 503
            raise VoiceServiceError("voice_tts_failed", detail, status_code=status)
        return bytes(resp.content)


def _error_detail(resp: httpx.Response, fallback: str) -> str:
    try:
        payload = resp.json()
        if isinstance(payload, dict) and isinstance(payload.get("detail"), str):
            return payload["detail"]
    except Exception:
        pass
    return fallback


voice_service_client = VoiceServiceClient()

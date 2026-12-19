"""CPU-only local Speech-to-Text (faster-whisper int8) & Neural TTS (kokoro-onnx).

Explicitly disables CUDA and GPU execution providers before importing ONNX Runtime
or CTranslate2 so 0 MiB of RTX 3090 VRAM is touched, reserving 100% GPU memory for Hangar.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["ORT_DISABLE_ALL_ACCELERATORS"] = "1"
os.environ["ONNX_PROVIDER"] = "CPUExecutionProvider"

import httpx
import numpy as np
import soundfile as sf
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

BASE_DIR = Path(__file__).resolve().parent
MODEL_DIR = Path(os.environ.get("SERAPH_VOICE_MODEL_DIR", str(BASE_DIR / ".models")))
WHISPER_MODEL_NAME = os.environ.get("SERAPH_STT_MODEL", "base")
WHISPER_THREADS = max(2, min(16, int(os.environ.get("SERAPH_WHISPER_THREADS", "8"))))
DEFAULT_TTS_VOICE = os.environ.get("SERAPH_TTS_VOICE", "af_heart")
MAX_AUDIO_BYTES = 15 * 1024 * 1024

AVAILABLE_VOICES = [
    "af_heart", "af_bella", "af_nova", "af_sarah", "af_sky", "af_aoede", "af_kore",
    "am_michael", "am_adam", "am_echo", "am_fenrir", "am_puck",
    "bf_emma", "bf_alice", "bf_isabella", "bf_lily",
    "bm_george", "bm_daniel", "bm_fable", "bm_lewis",
    "ff_siwis",
    "ef_dora", "em_alex",
    "if_sara",
    "pf_dora",
    "jf_alpha",
    "zf_xiaobei",
]

_KOKORO_PREFIX_LANG = {
    "af_": "en-us",
    "am_": "en-us",
    "bf_": "en-gb",
    "bm_": "en-gb",
    "ff_": "fr-fr",
    "fm_": "fr-fr",
    "ef_": "es",
    "em_": "es",
    "if_": "it",
    "im_": "it",
    "pf_": "pt-br",
    "pm_": "pt-br",
    "jf_": "ja",
    "jm_": "ja",
    "zf_": "cmn",
    "zm_": "cmn",
}

_REQUESTED_LANG_MAP = {
    "en": "en-us",
    "en-us": "en-us",
    "en-gb": "en-gb",
    "fr": "fr-fr",
    "fr-fr": "fr-fr",
    "es": "es",
    "it": "it",
    "pt": "pt-br",
    "pt-br": "pt-br",
    "ja": "ja",
    "zh": "cmn",
    "cmn": "cmn",
}


def _resolve_kokoro_lang(voice_name: str, requested_language: Optional[str] = None) -> str:
    if requested_language:
        cleaned = requested_language.strip().lower()
        if cleaned == "en" and voice_name.startswith(("bf_", "bm_")):
            return "en-gb"
        if cleaned in _REQUESTED_LANG_MAP:
            return _REQUESTED_LANG_MAP[cleaned]
    for prefix, lang in _KOKORO_PREFIX_LANG.items():
        if voice_name.startswith(prefix):
            return lang
    return "en-us"


def _available_voices_list() -> list[str]:
    model = _kokoro_model
    loaded_voices = getattr(model, "voices", None) if model is not None else None
    if isinstance(loaded_voices, Mapping) and loaded_voices:
        filtered = [v for v in AVAILABLE_VOICES if v in loaded_voices]
        if filtered:
            return filtered
    return list(AVAILABLE_VOICES)

KOKORO_MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
KOKORO_VOICES_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

_model_lock = threading.Lock()
_stt_lock = threading.Lock()
_tts_lock = threading.Lock()
_whisper_model = None
_kokoro_model = None
_stt_load_error: Optional[str] = None
_tts_load_error: Optional[str] = None


class TtsBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=2000)
    voice: str = Field(default=DEFAULT_TTS_VOICE, max_length=40)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    language: Optional[str] = Field(default=None, max_length=16)


def _download_if_missing(url: str, dest: Path) -> None:
    if dest.exists() and dest.stat().st_size > 1024:
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with httpx.Client(follow_redirects=True, timeout=180.0) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                    if chunk:
                        fh.write(chunk)
    tmp.replace(dest)


def _ensure_models_loaded(*, need_stt: bool = True, need_tts: bool = True) -> None:
    global _whisper_model, _kokoro_model, _stt_load_error, _tts_load_error
    if (not need_stt or _whisper_model is not None) and (not need_tts or _kokoro_model is not None):
        return
    with _model_lock:
        if (not need_stt or _whisper_model is not None) and (not need_tts or _kokoro_model is not None):
            return
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        if need_stt and _whisper_model is None:
            try:
                from faster_whisper import WhisperModel

                _whisper_model = WhisperModel(
                    WHISPER_MODEL_NAME,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=WHISPER_THREADS,
                    download_root=str(MODEL_DIR / "whisper"),
                )
                _stt_load_error = None
            except Exception as exc:
                _stt_load_error = str(exc)
                raise
        if need_tts and _kokoro_model is None:
            try:
                from kokoro_onnx import Kokoro

                onnx_path = MODEL_DIR / "kokoro-v1.0.onnx"
                voices_path = MODEL_DIR / "voices-v1.0.bin"
                _download_if_missing(KOKORO_MODEL_URL, onnx_path)
                _download_if_missing(KOKORO_VOICES_URL, voices_path)
                _kokoro_model = Kokoro(str(onnx_path), str(voices_path))
                _tts_load_error = None
            except Exception as exc:
                _tts_load_error = str(exc)
                raise


def _decode_audio_to_16k_mono_float(raw_bytes: bytes, suffix: str) -> np.ndarray:
    if suffix == ".wav":
        try:
            data, sr = sf.read(io.BytesIO(raw_bytes), dtype="float32")
            if data.ndim > 1:
                data = np.mean(data, axis=1)
            if sr == 16000:
                return data
        except Exception:
            pass

    with tempfile.NamedTemporaryFile(suffix=suffix or ".webm") as src_tmp, tempfile.NamedTemporaryFile(
        suffix=".wav"
    ) as wav_tmp:
        src_tmp.write(raw_bytes)
        src_tmp.flush()
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    src_tmp.name,
                    "-t",
                    "180",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-f",
                    "wav",
                    wav_tmp.name,
                ],
                capture_output=True,
                timeout=15,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail="Audio decoding timed out.") from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=500, detail="Audio decoder binary missing.") from exc
        if proc.returncode != 0:
            raise HTTPException(status_code=400, detail="Unsupported or corrupted audio stream.")
        data, _ = sf.read(wav_tmp.name, dtype="float32")
        if data.ndim > 1:
            data = np.mean(data, axis=1)
        return data


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if os.environ.get("SERAPH_VOICE_PRELOAD", "true").lower() != "false":
        threading.Thread(target=_ensure_models_loaded, daemon=True).start()
    yield


app = FastAPI(title="Seraph Local Voice (CPU-only)", version="0.1.0", lifespan=_lifespan)


@app.get("/health")
def health():
    stt_loaded = _whisper_model is not None
    tts_loaded = _kokoro_model is not None
    ready = stt_loaded and tts_loaded
    load_error = _stt_load_error or _tts_load_error
    models_cached = (MODEL_DIR / "kokoro-v1.0.onnx").exists() and (MODEL_DIR / "voices-v1.0.bin").exists()
    return {
        "status": "ok" if load_error is None else "degraded",
        "ok": load_error is None,
        "gpu_vram_mode": "cpu_only",
        "gpu_vram_mib": 0,
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES", ""),
        "stt_model": f"faster-whisper-{WHISPER_MODEL_NAME}-int8",
        "tts_model": "kokoro-v1.0-onnx",
        "tts_voice": DEFAULT_TTS_VOICE if DEFAULT_TTS_VOICE in AVAILABLE_VOICES else "af_heart",
        "voices": _available_voices_list(),
        "stt_loaded": stt_loaded,
        "tts_loaded": tts_loaded,
        "ready": load_error is None and (ready or models_cached),
        "error": load_error,
    }


@app.post("/stt")
def speech_to_text(
    audio: UploadFile = File(...),
    language: Optional[str] = Form(default=None),
):
    raw = audio.file.read(MAX_AUDIO_BYTES + 1)
    if not raw or len(raw) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=400, detail="Audio file empty or exceeds 15MB limit.")

    try:
        _ensure_models_loaded(need_stt=True, need_tts=False)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Local STT initialization failed: {exc}") from exc

    t0 = time.perf_counter()
    filename = (audio.filename or "clip.webm").replace("\x00", "")
    raw_ext = Path(filename).suffix.lower() if Path(filename).suffix else ".webm"
    ext = raw_ext if re.fullmatch(r"\.[a-z0-9]{1,8}", raw_ext) else ".webm"
    samples = _decode_audio_to_16k_mono_float(raw, ext)
    if len(samples) < 1600:
        return {"text": "", "language": language or "en", "duration_ms": 0}

    with _stt_lock:
        segments, info = _whisper_model.transcribe(
            samples,
            language=(language.strip()[:8] if language and language.strip() else None),
            vad_filter=True,
            beam_size=1,
        )
        transcript = " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip()).strip()
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "text": transcript,
        "language": getattr(info, "language", None) or language or "en",
        "duration_ms": elapsed_ms,
    }


@app.post("/tts")
def text_to_speech(body: TtsBody):
    try:
        _ensure_models_loaded(need_stt=False, need_tts=True)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Local TTS initialization failed: {exc}") from exc

    voices = _available_voices_list()
    voice_name = body.voice if body.voice in voices else DEFAULT_TTS_VOICE
    if voice_name not in voices:
        voice_name = voices[0] if voices else "af_heart"
    lang = _resolve_kokoro_lang(voice_name, body.language)
    t0 = time.perf_counter()
    with _tts_lock:
        try:
            samples, sample_rate = _kokoro_model.create(
                body.text.strip(),
                voice=voice_name,
                speed=float(body.speed),
                lang=lang,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid TTS input: {exc}") from exc
    if samples is None or len(samples) == 0:
        raise HTTPException(status_code=400, detail="Text produced no synthesizable audio.")
    buf = io.BytesIO()
    sf.write(buf, samples, sample_rate, format="WAV")
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return Response(
        content=buf.getvalue(),
        media_type="audio/wav",
        headers={"X-Seraph-TTS-Ms": str(elapsed_ms)},
    )

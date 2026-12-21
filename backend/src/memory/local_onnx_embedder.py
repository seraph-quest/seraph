"""Local CPU ONNX embedding provider (zero network, zero provider egress).

Bundles consist of ``model.onnx`` and ``tokenizer.json`` stored strictly below
the canonical workspace ONNX root (``<workspace>/models/local_onnx``) and pinned
by a deterministic length-framed SHA-256 digest.

Security & performance invariants:
- Every directory segment below ``allowed_root`` is walked with
  ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW`` via ``dir_fd`` so intermediate
  symlinks or out-of-root escapes fail closed without TOCTOU races.
- ``model.onnx`` and ``tokenizer.json`` are opened via ``dir_fd`` with
  ``O_NOFOLLOW``, verified as regular files with bounded size, read directly
  from the open file descriptors, hashed, and passed in-memory to
  ``onnxruntime.InferenceSession`` and ``Tokenizer.from_buffer`` so verified
  bytes and loaded bytes are identical.
- Verified bundle stat fingerprints and loaded CPU sessions are cached in-memory
  so repeated embeddings/queries do not re-hash hundreds of megabytes on disk,
  while any on-disk modification immediately invalidates the cache and surfaces
  a loud ``LocalOnnxIntegrityError``.
- Optional runtime libraries (``onnxruntime``, ``tokenizers``, ``numpy``) are
  imported lazily on first encode so CPU-core installs incur zero import-time
  side effects.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import errno
from enum import Enum
import hashlib
import hmac
import importlib.util
import math
import os
from pathlib import Path
import re
import stat
import threading
from types import MappingProxyType
from typing import Any, Protocol

from config.settings import settings
from src.memory.embedder import (
    EMBEDDING_SCHEMA_VERSION,
    EmbeddingConfigurationError,
    EmbeddingMetadata,
    EmbeddingResponseError,
    EmbeddingUnavailableError,
)
from src.model_fabric.configuration import (
    LOCAL_ONNX_EMBEDDING_ALLOWLIST,
    LOCAL_ONNX_PROVIDER_KIND,
    LocalOnnxEmbeddingSlot,
    ModelFabricConfiguration,
    read_model_fabric_configuration,
    slot_provider,
    validate_local_onnx_embedding_slot,
)
from src.workspace import canonical_workspace_root

LOCAL_ONNX_MAX_BATCH_SIZE = 64
LOCAL_ONNX_MAX_TEXT_CHARS = 16_000
LOCAL_ONNX_MAX_MODEL_BYTES = 1024 * 1024 * 1024  # 1 GiB upper safety cap
LOCAL_ONNX_MAX_TOKENIZER_BYTES = 64 * 1024 * 1024  # 64 MiB upper safety cap
LOCAL_ONNX_BUNDLE_DIGEST_HEADER = b"seraph.local_onnx.bundle.v1\n"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HASH_CHUNK_BYTES = 65_536
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)

_FileStatFingerprint = tuple[int, int, int, int, int]


class LocalOnnxNotInstalledError(EmbeddingConfigurationError):
    """Raised when a configured local ONNX bundle is genuinely absent (no tamper)."""


class LocalOnnxIntegrityError(EmbeddingConfigurationError):
    """Raised on bundle tamper, symlink, traversal, root escape, or policy violation."""


class LocalOnnxInstallState(str, Enum):
    """Read-only install state projection for local CPU ONNX bundles."""

    NOT_CONFIGURED = "not_configured"
    NOT_INSTALLED = "not_installed"
    INVALID_BUNDLE = "invalid_bundle"
    READY = "ready"
    RUNTIME_UNAVAILABLE = "runtime_unavailable"


@dataclass(frozen=True)
class LocalModelBundleSpec:
    """Single canonical reviewed metadata source for ``local_onnx`` bundles."""

    model_id: str
    dimension: int
    max_tokens: int
    expected_sha256: str | None
    license_id: str
    approx_bytes: int
    pad_token: str
    pad_id: int
    bundle_slug: str = ""
    display_name: str = ""
    model_url: str = ""
    model_sha256: str | None = None
    model_max_bytes: int = 0
    tokenizer_url: str = ""
    tokenizer_sha256: str | None = None
    tokenizer_max_bytes: int = 0


@dataclass(frozen=True)
class _ReviewedOnnxCatalogEntry:
    """Typed reviewed manifest fields paired 1:1 with ``LOCAL_ONNX_EMBEDDING_ALLOWLIST``."""

    license_id: str
    approx_bytes: int
    pad_token: str
    pad_id: int
    bundle_slug: str
    display_name: str
    model_url: str
    model_sha256: str | None
    model_max_bytes: int
    tokenizer_url: str
    tokenizer_sha256: str | None
    tokenizer_max_bytes: int
    expected_sha256: str | None


def _build_model_specs() -> Mapping[str, LocalModelBundleSpec]:
    reviewed_catalog: dict[str, _ReviewedOnnxCatalogEntry] = {
        "BAAI/bge-small-en-v1.5": _ReviewedOnnxCatalogEntry(
            license_id="MIT",
            approx_bytes=133_000_000,
            pad_token="[PAD]",
            pad_id=0,
            bundle_slug="baai-bge-small-en-v1.5",
            display_name="BGE Small EN v1.5 (CPU ONNX, 384-dim)",
            model_url="https://huggingface.co/BAAI/bge-small-en-v1.5/resolve/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a/onnx/model.onnx",
            model_sha256=None,
            model_max_bytes=160 * 1024 * 1024,
            tokenizer_url="https://huggingface.co/BAAI/bge-small-en-v1.5/resolve/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a/tokenizer.json",
            tokenizer_sha256=None,
            tokenizer_max_bytes=16 * 1024 * 1024,
            expected_sha256=None,
        ),
        "intfloat/multilingual-e5-small": _ReviewedOnnxCatalogEntry(
            license_id="MIT",
            approx_bytes=470_000_000,
            pad_token="<pad>",
            pad_id=1,
            bundle_slug="intfloat-multilingual-e5-small",
            display_name="Multilingual E5 Small (CPU ONNX, 384-dim)",
            model_url="https://huggingface.co/intfloat/multilingual-e5-small/resolve/e4ce9877abf3edfe10b0d82785e83bdcb973e22e/onnx/model.onnx",
            model_sha256=None,
            model_max_bytes=520 * 1024 * 1024,
            tokenizer_url="https://huggingface.co/intfloat/multilingual-e5-small/resolve/e4ce9877abf3edfe10b0d82785e83bdcb973e22e/tokenizer.json",
            tokenizer_sha256=None,
            tokenizer_max_bytes=32 * 1024 * 1024,
            expected_sha256=None,
        ),
    }
    if set(reviewed_catalog) != set(LOCAL_ONNX_EMBEDDING_ALLOWLIST):
        raise RuntimeError("LOCAL_ONNX_MODEL_SPECS must align 1:1 with LOCAL_ONNX_EMBEDDING_ALLOWLIST")
    specs: dict[str, LocalModelBundleSpec] = {}
    for model_id, (dimension, max_tokens) in LOCAL_ONNX_EMBEDDING_ALLOWLIST.items():
        meta = reviewed_catalog[model_id]
        specs[model_id] = LocalModelBundleSpec(
            model_id=model_id,
            dimension=dimension,
            max_tokens=max_tokens,
            expected_sha256=meta.expected_sha256,
            license_id=meta.license_id,
            approx_bytes=meta.approx_bytes,
            pad_token=meta.pad_token,
            pad_id=meta.pad_id,
            bundle_slug=meta.bundle_slug,
            display_name=meta.display_name,
            model_url=meta.model_url,
            model_sha256=meta.model_sha256,
            model_max_bytes=meta.model_max_bytes,
            tokenizer_url=meta.tokenizer_url,
            tokenizer_sha256=meta.tokenizer_sha256,
            tokenizer_max_bytes=meta.tokenizer_max_bytes,
        )
    return MappingProxyType(specs)


LOCAL_ONNX_MODEL_SPECS: Mapping[str, LocalModelBundleSpec] = _build_model_specs()


class LocalOnnxBackend(Protocol):
    """Narrow encoding seam implemented by LazyOnnxSessionLoader and test doubles."""

    def encode(self, texts: list[str]) -> list[list[float]]: ...


@dataclass(frozen=True)
class _VerifiedBundleEntry:
    model_stat: _FileStatFingerprint
    tokenizer_stat: _FileStatFingerprint
    metadata: EmbeddingMetadata
    loader: LazyOnnxSessionLoader | None


_loader_lock = threading.Lock()
_cached_sessions: dict[tuple[str, str, str], _VerifiedBundleEntry] = {}
_test_backend: LocalOnnxBackend | None = None


def canonical_local_onnx_root() -> Path:
    """Canonical workspace-scoped root for local CPU ONNX embedding bundles."""
    return canonical_workspace_root(settings.workspace_dir) / "models" / "local_onnx"


def set_test_backend(backend: LocalOnnxBackend | None) -> LocalOnnxBackend | None:
    """Install a test encoding backend (returning the previous value)."""
    global _test_backend
    with _loader_lock:
        previous = _test_backend
        _test_backend = backend
        return previous


def reset_local_onnx_cache() -> None:
    """Clear cached ONNX verification/session entries and any injected test backend."""
    global _test_backend
    with _loader_lock:
        _cached_sessions.clear()
        _test_backend = None


def runtime_available() -> bool:
    """Return True when optional ONNX CPU runtime dependencies are importable."""
    return all(
        importlib.util.find_spec(module_name) is not None
        for module_name in ("onnxruntime", "tokenizers", "numpy")
    )


def _stat_fingerprint(st: os.stat_result) -> _FileStatFingerprint:
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _read_regular_fd(
    fd: int,
    *,
    label: str,
    max_bytes: int,
    hasher: "hashlib._Hash",
    capture_bytes: bool,
) -> bytes | None:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise LocalOnnxIntegrityError("local_onnx_not_regular_file", stage="configuration")
    if st.st_size > max_bytes:
        raise LocalOnnxIntegrityError("local_onnx_bundle_too_large", stage="configuration")
    hasher.update(f"{label}:{st.st_size}\n".encode("ascii"))
    chunks: list[bytes] = []
    total_read = 0
    while True:
        chunk = os.read(fd, _HASH_CHUNK_BYTES)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > max_bytes:
            raise LocalOnnxIntegrityError("local_onnx_bundle_too_large", stage="configuration")
        hasher.update(chunk)
        if capture_bytes:
            chunks.append(chunk)
    if total_read != st.st_size:
        raise LocalOnnxIntegrityError("local_onnx_bundle_changed_during_read", stage="configuration")
    hasher.update(b"\n")
    return b"".join(chunks) if capture_bytes else None


def compute_model_bundle_sha256(model_onnx_path: Path, tokenizer_json_path: Path) -> str:
    """Compute the deterministic length-framed SHA-256 of an ONNX bundle.

    Digest format (``seraph.local_onnx.bundle.v1``):
        header + ``model.onnx:<size>\\n<bytes>\\n`` + ``tokenizer.json:<size>\\n<bytes>\\n``
    """
    hasher = hashlib.sha256()
    hasher.update(LOCAL_ONNX_BUNDLE_DIGEST_HEADER)
    flags = os.O_RDONLY | _O_NOFOLLOW
    for label, file_path, max_bytes in (
        ("model.onnx", Path(model_onnx_path), LOCAL_ONNX_MAX_MODEL_BYTES),
        ("tokenizer.json", Path(tokenizer_json_path), LOCAL_ONNX_MAX_TOKENIZER_BYTES),
    ):
        try:
            fd = os.open(file_path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LocalOnnxIntegrityError("local_onnx_symlink_rejected", stage="configuration") from exc
            if exc.errno == errno.ENOENT:
                raise LocalOnnxNotInstalledError("local_onnx_bundle_missing", stage="configuration") from exc
            raise LocalOnnxIntegrityError("local_onnx_symlink_or_unreadable", stage="configuration") from exc
        try:
            _read_regular_fd(fd, label=label, max_bytes=max_bytes, hasher=hasher, capture_bytes=False)
        finally:
            os.close(fd)
    return hasher.hexdigest()


def compute_bundle_sha256(model_dir: Path) -> str:
    """Compute the deterministic SHA-256 digest for ``model_dir``."""
    directory = Path(model_dir)
    return compute_model_bundle_sha256(directory / "model.onnx", directory / "tokenizer.json")


def _extract_relative_parts_under_root(model_dir: Path, allowed_root: Path) -> tuple[str, ...]:
    raw_text = str(model_dir)
    if not raw_text.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_text):
        raise LocalOnnxIntegrityError("local_onnx_invalid_path", stage="configuration")

    raw_dir = Path(model_dir)
    if ".." in raw_dir.parts:
        raise LocalOnnxIntegrityError("local_onnx_path_traversal", stage="configuration")

    root_path = Path(allowed_root)
    if root_path.is_symlink():
        raise LocalOnnxIntegrityError("local_onnx_symlink_rejected", stage="configuration")

    if not raw_dir.is_absolute():
        return tuple(part for part in raw_dir.parts if part not in ("", "."))

    # Accept absolute paths lexically below allowed_root (or its resolved OS
    # root alias, e.g. macOS /var <-> /private/var) while rejecting any escape.
    root_candidates = [root_path]
    try:
        resolved_root = root_path.resolve(strict=False)
    except OSError:
        resolved_root = root_path
    if resolved_root != root_path:
        root_candidates.append(resolved_root)

    for base in root_candidates:
        try:
            rel = raw_dir.relative_to(base)
        except ValueError:
            continue
        return tuple(part for part in rel.parts if part not in ("", "."))

    raise LocalOnnxIntegrityError("local_onnx_outside_allowed_root", stage="configuration")


def _open_bundle_dir_fd(model_dir: Path, allowed_root: Path) -> tuple[int, Path]:
    """Walk every segment strictly below ``allowed_root`` via ``dir_fd`` + ``O_NOFOLLOW``."""
    rel_parts = _extract_relative_parts_under_root(model_dir, allowed_root)
    root_path = Path(allowed_root)
    if root_path.is_symlink():
        raise LocalOnnxIntegrityError("local_onnx_symlink_rejected", stage="configuration")

    dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
    try:
        cur_fd = os.open(root_path, dir_flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise LocalOnnxNotInstalledError("local_onnx_bundle_missing", stage="configuration") from exc
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise LocalOnnxIntegrityError("local_onnx_symlink_rejected", stage="configuration") from exc
        raise LocalOnnxIntegrityError("local_onnx_root_unavailable", stage="configuration") from exc

    resolved_cursor = root_path.resolve(strict=False)
    try:
        for part in rel_parts:
            if part == "..":
                raise LocalOnnxIntegrityError("local_onnx_path_traversal", stage="configuration")
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    raise LocalOnnxNotInstalledError("local_onnx_bundle_missing", stage="configuration") from exc
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise LocalOnnxIntegrityError("local_onnx_symlink_rejected", stage="configuration") from exc
                raise LocalOnnxIntegrityError("local_onnx_symlink_or_unreadable", stage="configuration") from exc
            os.close(cur_fd)
            cur_fd = next_fd
            resolved_cursor = resolved_cursor / part
    except BaseException:
        os.close(cur_fd)
        raise

    return cur_fd, resolved_cursor


def _open_bundle_file_fds(dir_fd: int) -> tuple[int, int, _FileStatFingerprint, _FileStatFingerprint]:
    """Open ``model.onnx`` and ``tokenizer.json`` via ``dir_fd`` + ``O_NOFOLLOW``."""
    file_flags = os.O_RDONLY | _O_NOFOLLOW
    fds: dict[str, int] = {}
    missing: set[str] = set()
    try:
        for filename in ("model.onnx", "tokenizer.json"):
            try:
                fds[filename] = os.open(filename, file_flags, dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    missing.add(filename)
                    continue
                if exc.errno == errno.ELOOP:
                    raise LocalOnnxIntegrityError("local_onnx_symlink_rejected", stage="configuration") from exc
                raise LocalOnnxIntegrityError("local_onnx_symlink_or_unreadable", stage="configuration") from exc

        if len(missing) == 2:
            raise LocalOnnxNotInstalledError("local_onnx_bundle_missing", stage="configuration")
        if len(missing) == 1:
            raise LocalOnnxIntegrityError("local_onnx_bundle_incomplete", stage="configuration")

        model_fd = fds["model.onnx"]
        tokenizer_fd = fds["tokenizer.json"]
        model_st = os.fstat(model_fd)
        tokenizer_st = os.fstat(tokenizer_fd)
        if not stat.S_ISREG(model_st.st_mode) or not stat.S_ISREG(tokenizer_st.st_mode):
            raise LocalOnnxIntegrityError("local_onnx_not_regular_file", stage="configuration")
        if model_st.st_size > LOCAL_ONNX_MAX_MODEL_BYTES or tokenizer_st.st_size > LOCAL_ONNX_MAX_TOKENIZER_BYTES:
            raise LocalOnnxIntegrityError("local_onnx_bundle_too_large", stage="configuration")
        return model_fd, tokenizer_fd, _stat_fingerprint(model_st), _stat_fingerprint(tokenizer_st)
    except BaseException:
        for fd in fds.values():
            os.close(fd)
        raise


def _verify_open_fds_and_read(
    model_fd: int,
    tokenizer_fd: int,
    *,
    expected_sha256: str,
    capture_bytes: bool,
) -> tuple[bytes | None, bytes | None]:
    hasher = hashlib.sha256()
    hasher.update(LOCAL_ONNX_BUNDLE_DIGEST_HEADER)
    model_bytes = _read_regular_fd(
        model_fd,
        label="model.onnx",
        max_bytes=LOCAL_ONNX_MAX_MODEL_BYTES,
        hasher=hasher,
        capture_bytes=capture_bytes,
    )
    tokenizer_bytes = _read_regular_fd(
        tokenizer_fd,
        label="tokenizer.json",
        max_bytes=LOCAL_ONNX_MAX_TOKENIZER_BYTES,
        hasher=hasher,
        capture_bytes=capture_bytes,
    )
    actual_sha256 = hasher.hexdigest()
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        raise LocalOnnxIntegrityError("local_onnx_sha256_mismatch", stage="configuration")
    return model_bytes, tokenizer_bytes


def verify_model_bundle(
    model_dir: Path,
    expected_sha256: str,
    *,
    allowed_root: Path | None = None,
) -> tuple[Path, Path]:
    """Verify bundle containment, symlink safety, presence, and SHA-256 via ``dir_fd``.

    Always enforces containment strictly below ``allowed_root`` (defaulting to
    ``canonical_local_onnx_root()``). Raises ``LocalOnnxNotInstalledError`` only
    when the bundle directory or both bundle files are cleanly absent inside the
    allowed root; raises ``LocalOnnxIntegrityError`` for all security, path,
    completeness, or digest violations.
    """
    if not isinstance(expected_sha256, str) or _SHA256_RE.fullmatch(expected_sha256) is None:
        raise LocalOnnxIntegrityError("local_onnx_invalid_sha256", stage="configuration")

    effective_root = canonical_local_onnx_root() if allowed_root is None else Path(allowed_root)
    dir_fd, resolved_dir = _open_bundle_dir_fd(Path(model_dir), effective_root)
    try:
        model_fd, tokenizer_fd, _model_stat, _tokenizer_stat = _open_bundle_file_fds(dir_fd)
        try:
            _verify_open_fds_and_read(
                model_fd,
                tokenizer_fd,
                expected_sha256=expected_sha256,
                capture_bytes=False,
            )
        finally:
            os.close(model_fd)
            os.close(tokenizer_fd)
    finally:
        os.close(dir_fd)

    return resolved_dir / "model.onnx", resolved_dir / "tokenizer.json"


def install_status(
    slot: LocalOnnxEmbeddingSlot | None,
    *,
    allowed_root: Path | None = None,
) -> LocalOnnxInstallState:
    """Project local ONNX bundle install state without downloading or loading."""
    if slot is None or not slot.enabled:
        return LocalOnnxInstallState.NOT_CONFIGURED
    try:
        validate_local_onnx_embedding_slot(slot)
    except ValueError:
        return LocalOnnxInstallState.INVALID_BUNDLE
    if not slot.model_dir:
        return LocalOnnxInstallState.NOT_INSTALLED

    effective_root = canonical_local_onnx_root() if allowed_root is None else Path(allowed_root)
    raw_dir = Path(slot.model_dir)
    # Check root containment, path traversal, and symlink/file presence BEFORE
    # returning NOT_INSTALLED so out-of-root or tampered paths never mask as uninstalled.
    try:
        dir_fd, _resolved_dir = _open_bundle_dir_fd(raw_dir, effective_root)
    except LocalOnnxNotInstalledError:
        return LocalOnnxInstallState.NOT_INSTALLED
    except LocalOnnxIntegrityError:
        return LocalOnnxInstallState.INVALID_BUNDLE

    try:
        model_fd, tokenizer_fd, _model_stat, _tokenizer_stat = _open_bundle_file_fds(dir_fd)
        try:
            if not slot.expected_sha256:
                return LocalOnnxInstallState.INVALID_BUNDLE
            _verify_open_fds_and_read(
                model_fd,
                tokenizer_fd,
                expected_sha256=slot.expected_sha256,
                capture_bytes=False,
            )
        finally:
            os.close(model_fd)
            os.close(tokenizer_fd)
    except LocalOnnxNotInstalledError:
        return LocalOnnxInstallState.NOT_INSTALLED
    except LocalOnnxIntegrityError:
        return LocalOnnxInstallState.INVALID_BUNDLE
    finally:
        os.close(dir_fd)

    with _loader_lock:
        has_test_backend = _test_backend is not None
    if has_test_backend or runtime_available():
        return LocalOnnxInstallState.READY
    return LocalOnnxInstallState.RUNTIME_UNAVAILABLE


class LazyOnnxSessionLoader:
    """CPU-pinned ONNX Runtime + HuggingFace tokenizers encoder over verified bytes."""

    def __init__(
        self,
        *,
        model_bytes: bytes,
        tokenizer_bytes: bytes,
        max_tokens: int = 512,
        pad_token: str = "[PAD]",
        pad_id: int = 0,
    ) -> None:
        self._model_bytes: bytes | None = model_bytes
        self._tokenizer_bytes: bytes | None = tokenizer_bytes
        self._max_tokens = int(max_tokens)
        self._pad_token = pad_token
        self._pad_id = int(pad_id)
        self._init_lock = threading.Lock()
        self._session: Any = None
        self._tokenizer: Any = None
        self._input_names: frozenset[str] = frozenset()

    def _ensure_loaded(self) -> tuple[Any, Any, Any]:
        try:
            import numpy as np
            import onnxruntime as ort  # type: ignore[import-not-found]
            from tokenizers import Tokenizer  # type: ignore[import-untyped]
        except ImportError as exc:
            raise EmbeddingConfigurationError(
                "local_onnx_runtime_unavailable",
                stage="configuration",
            ) from exc

        if self._session is None or self._tokenizer is None:
            with self._init_lock:
                if self._session is None or self._tokenizer is None:
                    if self._model_bytes is None or self._tokenizer_bytes is None:
                        raise LocalOnnxIntegrityError("local_onnx_bundle_unloaded", stage="configuration")
                    sess_options = ort.SessionOptions()
                    sess_options.intra_op_num_threads = min(4, os.cpu_count() or 1)
                    session = ort.InferenceSession(
                        self._model_bytes,
                        sess_options=sess_options,
                        providers=["CPUExecutionProvider"],
                    )
                    tokenizer = Tokenizer.from_buffer(self._tokenizer_bytes)
                    tokenizer.enable_truncation(max_length=self._max_tokens)
                    resolved_pad_id = tokenizer.token_to_id(self._pad_token)
                    if resolved_pad_id is None:
                        resolved_pad_id = self._pad_id
                    tokenizer.enable_padding(pad_id=int(resolved_pad_id), pad_token=self._pad_token)
                    self._input_names = frozenset(inp.name for inp in session.get_inputs())
                    self._session = session
                    self._tokenizer = tokenizer
                    self._model_bytes = None
                    self._tokenizer_bytes = None
        return np, self._session, self._tokenizer

    def encode(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if len(texts) > LOCAL_ONNX_MAX_BATCH_SIZE:
            raise EmbeddingUnavailableError("batch_size_exceeded", stage="validation")
        if any(not isinstance(text, str) or len(text) > LOCAL_ONNX_MAX_TEXT_CHARS for text in texts):
            raise EmbeddingUnavailableError("input_length_exceeded", stage="validation")

        np, session, tokenizer = self._ensure_loaded()
        encodings = tokenizer.encode_batch(texts)
        input_ids = np.asarray([enc.ids for enc in encodings], dtype=np.int64)
        attention_mask = np.asarray([enc.attention_mask for enc in encodings], dtype=np.int64)
        feeds: dict[str, Any] = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
        }
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.asarray(
                [enc.type_ids for enc in encodings],
                dtype=np.int64,
            )
        outputs = session.run(None, feeds)
        if not outputs:
            raise EmbeddingResponseError("local_onnx_empty_output", stage="response")
        token_embeddings = np.asarray(outputs[0], dtype=np.float32)
        if token_embeddings.ndim == 3:
            mask_expanded = attention_mask[:, :, None].astype(np.float32)
            summed = (token_embeddings * mask_expanded).sum(axis=1)
            counts = np.clip(mask_expanded.sum(axis=1), a_min=1e-9, a_max=None)
            pooled = summed / counts
        elif token_embeddings.ndim == 2:
            pooled = token_embeddings
        else:
            raise EmbeddingResponseError("local_onnx_output_rank_invalid", stage="response")

        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        norms = np.where(norms > 0.0, norms, 1.0)
        normalized = pooled / norms
        return [[float(val) for val in row] for row in normalized.tolist()]


def _resolve_verified_bundle(
    slot: LocalOnnxEmbeddingSlot,
    *,
    allowed_root: Path | None,
    need_loader: bool,
) -> tuple[EmbeddingMetadata, LazyOnnxSessionLoader | None]:
    """Verify bundle with O(1) stat-checked caching; load exact verified bytes on miss."""
    try:
        validate_local_onnx_embedding_slot(slot)
    except ValueError as exc:
        raise LocalOnnxIntegrityError(str(exc), stage="configuration") from exc
    if not slot.model_dir:
        raise LocalOnnxNotInstalledError("local_onnx_bundle_missing", stage="configuration")

    effective_root = canonical_local_onnx_root() if allowed_root is None else Path(allowed_root)
    dir_fd, resolved_dir = _open_bundle_dir_fd(Path(slot.model_dir), effective_root)
    try:
        model_fd, tokenizer_fd, model_stat, tokenizer_stat = _open_bundle_file_fds(dir_fd)
        try:
            if not slot.expected_sha256:
                raise LocalOnnxIntegrityError("local_onnx_invalid_sha256", stage="configuration")
            expected_sha256 = slot.expected_sha256
            cache_key = (str(resolved_dir), slot.model_id, expected_sha256)
            with _loader_lock:
                cached = _cached_sessions.get(cache_key)
                if (
                    cached is not None
                    and cached.model_stat == model_stat
                    and cached.tokenizer_stat == tokenizer_stat
                    and (not need_loader or cached.loader is not None)
                ):
                    return cached.metadata, cached.loader

            try:
                model_bytes, tokenizer_bytes = _verify_open_fds_and_read(
                    model_fd,
                    tokenizer_fd,
                    expected_sha256=expected_sha256,
                    capture_bytes=need_loader,
                )
            except LocalOnnxIntegrityError:
                with _loader_lock:
                    _cached_sessions.pop(cache_key, None)
                raise

            spec = LOCAL_ONNX_MODEL_SPECS[slot.model_id]
            metadata = EmbeddingMetadata(
                schema_version=EMBEDDING_SCHEMA_VERSION,
                provider=f"{LOCAL_ONNX_PROVIDER_KIND}:{expected_sha256[:8]}",
                model=slot.model_id,
                dimension=spec.dimension,
            )
            loader: LazyOnnxSessionLoader | None = None
            if need_loader:
                assert model_bytes is not None and tokenizer_bytes is not None
                loader = LazyOnnxSessionLoader(
                    model_bytes=model_bytes,
                    tokenizer_bytes=tokenizer_bytes,
                    max_tokens=spec.max_tokens,
                    pad_token=spec.pad_token,
                    pad_id=spec.pad_id,
                )
            with _loader_lock:
                existing = _cached_sessions.get(cache_key)
                if (
                    loader is None
                    and existing is not None
                    and existing.model_stat == model_stat
                    and existing.tokenizer_stat == tokenizer_stat
                    and existing.loader is not None
                ):
                    loader = existing.loader
                _cached_sessions[cache_key] = _VerifiedBundleEntry(
                    model_stat=model_stat,
                    tokenizer_stat=tokenizer_stat,
                    metadata=metadata,
                    loader=loader,
                )
            return metadata, loader
        finally:
            os.close(model_fd)
            os.close(tokenizer_fd)
    finally:
        os.close(dir_fd)


def local_onnx_embedding_metadata(
    cfg: ModelFabricConfiguration | None = None,
    *,
    allowed_root: Path | None = None,
) -> EmbeddingMetadata | None:
    """Return verified local ONNX metadata, ``None`` if unconfigured/uninstalled, or raise on tamper."""
    configured = read_model_fabric_configuration() if cfg is None else cfg
    if configured.status != "ready":
        return None
    if slot_provider(configured, "embedding") != LOCAL_ONNX_PROVIDER_KIND:
        return None
    slot = configured.local_onnx_embedding
    if slot is None or not slot.enabled:
        return None
    try:
        metadata, _loader = _resolve_verified_bundle(
            slot,
            allowed_root=allowed_root,
            need_loader=False,
        )
        return metadata
    except LocalOnnxNotInstalledError:
        return None


def _validate_texts(texts: list[str]) -> None:
    if not isinstance(texts, list):
        raise EmbeddingUnavailableError("input_must_be_list", stage="validation")
    if not texts:
        raise EmbeddingUnavailableError("input_required", stage="validation")
    if len(texts) > LOCAL_ONNX_MAX_BATCH_SIZE:
        raise EmbeddingUnavailableError("batch_size_exceeded", stage="validation")
    for text in texts:
        if not isinstance(text, str):
            raise EmbeddingUnavailableError("input_must_be_text", stage="validation")
        if len(text) > LOCAL_ONNX_MAX_TEXT_CHARS:
            raise EmbeddingUnavailableError("input_length_exceeded", stage="validation")


def _validate_and_normalize_vectors(
    raw_vectors: object,
    *,
    expected_count: int,
    expected_dim: int,
) -> list[list[float]]:
    if not isinstance(raw_vectors, list) or len(raw_vectors) != expected_count:
        raise EmbeddingResponseError("local_onnx_output_count_mismatch", stage="response")
    normalized: list[list[float]] = []
    for row in raw_vectors:
        if not isinstance(row, list) or len(row) != expected_dim:
            raise EmbeddingResponseError("local_onnx_dimension_mismatch", stage="response")
        numeric: list[float] = []
        for value in row:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise EmbeddingResponseError("local_onnx_non_finite_vector", stage="response")
            as_float = float(value)
            if not math.isfinite(as_float):
                raise EmbeddingResponseError("local_onnx_non_finite_vector", stage="response")
            numeric.append(as_float)
        norm = math.sqrt(sum(v * v for v in numeric))
        if not math.isfinite(norm) or norm <= 0.0:
            raise EmbeddingResponseError("local_onnx_zero_vector", stage="response")
        normalized.append([v / norm for v in numeric])
    return normalized


def embed_batch_local_onnx(
    texts: list[str],
    *,
    backend: LocalOnnxBackend | None = None,
    configuration: ModelFabricConfiguration | None = None,
    allowed_root: Path | None = None,
) -> tuple[list[list[float]], EmbeddingMetadata]:
    """Embed a bounded batch locally on CPU with zero network or broker contact."""
    _validate_texts(texts)
    configured = read_model_fabric_configuration() if configuration is None else configuration
    if configured.status != "ready":
        raise EmbeddingConfigurationError("configuration_unreadable", stage="configuration")
    if slot_provider(configured, "embedding") != LOCAL_ONNX_PROVIDER_KIND:
        raise EmbeddingConfigurationError("local_onnx_slot_not_selected", stage="configuration")
    slot = configured.local_onnx_embedding
    if slot is None or not slot.enabled:
        raise EmbeddingConfigurationError("local_onnx_slot_disabled", stage="configuration")

    with _loader_lock:
        injected_backend = backend if backend is not None else _test_backend

    metadata, loader = _resolve_verified_bundle(
        slot,
        allowed_root=allowed_root,
        need_loader=injected_backend is None,
    )
    active_backend: LocalOnnxBackend
    if injected_backend is not None:
        active_backend = injected_backend
    else:
        assert loader is not None
        active_backend = loader

    chunk_size = min(slot.batch_size, LOCAL_ONNX_MAX_BATCH_SIZE)
    raw_vectors: list[list[float]] = []
    for start in range(0, len(texts), chunk_size):
        chunk = texts[start : start + chunk_size]
        chunk_out = active_backend.encode(chunk)
        if not isinstance(chunk_out, list):
            raise EmbeddingResponseError("local_onnx_output_count_mismatch", stage="response")
        raw_vectors.extend(chunk_out)

    vectors = _validate_and_normalize_vectors(
        raw_vectors,
        expected_count=len(texts),
        expected_dim=metadata.dimension,
    )
    return vectors, metadata


__all__ = [
    "LOCAL_ONNX_BUNDLE_DIGEST_HEADER",
    "LOCAL_ONNX_MAX_BATCH_SIZE",
    "LOCAL_ONNX_MAX_MODEL_BYTES",
    "LOCAL_ONNX_MAX_TEXT_CHARS",
    "LOCAL_ONNX_MAX_TOKENIZER_BYTES",
    "LOCAL_ONNX_MODEL_SPECS",
    "LazyOnnxSessionLoader",
    "LocalModelBundleSpec",
    "LocalOnnxBackend",
    "LocalOnnxInstallState",
    "LocalOnnxIntegrityError",
    "LocalOnnxNotInstalledError",
    "canonical_local_onnx_root",
    "compute_bundle_sha256",
    "compute_model_bundle_sha256",
    "embed_batch_local_onnx",
    "install_status",
    "local_onnx_embedding_metadata",
    "reset_local_onnx_cache",
    "runtime_available",
    "set_test_backend",
    "verify_model_bundle",
]

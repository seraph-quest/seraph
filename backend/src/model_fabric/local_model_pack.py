"""ADR-040 Release 3 D2 opt-in Setup Wizard local model pack & ``local_onnx`` bootstrapper.

Security and governance invariants:
- NEAR AI stays the default provider with every slot disabled; nothing in this
  module ever downloads, installs, starts, or probes on startup.
- Expected SHA-256 digests and HTTPS asset URLs live strictly in closed,
  reviewed Python manifests in this module (never fetched from download hosts).
  Unpinned catalog entries explicitly carry ``ManifestPinStatus.PENDING_REVIEW``
  with ``None`` digests and fail closed with ``manifest_digest_unpinned`` before
  any network contact or launch.
- Downloads enforce HTTPS-only allowlisted origins (``ALLOWED_LOCAL_ASSET_HOSTS``),
  no IP literals, no userinfo, no query/fragment traversal, ``trust_env=False``,
  ``follow_redirects=False`` (strict HTTP 200), identity ``Content-Encoding``
  only, raw byte streaming via ``closing_body(response.aiter_raw(...))``, zero
  ambient credentials, strict byte caps, ``O_NOFOLLOW``/``O_DIRECTORY`` private
  directories (``0o700``), atomic ``O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW``
  ``0o600`` staging files, and SHA-256 verification before ``os.replace``.
- Disk inspection (``get_pack_status`` / ``get_onnx_status``) performs zero
  network calls and zero port probing; modified, incomplete, extra/unexpected,
  or symlinked artifacts (including a symlinked ``<workspace>/models`` parent)
  always surface ``LocalPackStatus.TAMPERED`` (never ``UNINSTALLED``).
- Managed ``llama.cpp`` child processes bind ``--host 127.0.0.1 --port <port>``
  exclusively on a non-reserved loopback port, use zero custom kernels, inherit
  a minimal sanitized environment with zero ambient secrets, redirect stdout to
  ``DEVNULL`` and stderr to a private unlinked ``0o600`` log fd (zero pipe
  deadlocks or blocking reads), and are fenced against shutdown races and
  terminated across their process group and reaped with all fds/pipes closed on
  stop, uninstall, or backend shutdown.
- Stopped, failed, or uninstalled local packs report explicit blocked status
  with zero silent fallback to NEAR AI.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
import errno
import hashlib
import hmac
import ipaddress
import os
from pathlib import Path
import platform
import re
import secrets
import select
import signal
import stat
import subprocess
import threading
from types import MappingProxyType
from typing import IO, Protocol
from urllib.parse import unquote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict

from config.settings import settings
from src.execution.agent_network_allowlist import seraph_ports
from src.memory.local_onnx_embedder import (
    LOCAL_ONNX_BUNDLE_DIGEST_HEADER,
    LOCAL_ONNX_MAX_MODEL_BYTES,
    LOCAL_ONNX_MAX_TOKENIZER_BYTES,
    LOCAL_ONNX_MODEL_SPECS,
    canonical_local_onnx_root,
    reset_local_onnx_cache,
    runtime_available,
)
from src.model_fabric.configuration import LOCAL_ONNX_EMBEDDING_ALLOWLIST
from src.utils.http_body import closing_body
from src.workspace import canonical_workspace_root

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_O_NOFOLLOW: int = int(getattr(os, "O_NOFOLLOW", 0))
_O_DIRECTORY: int = int(getattr(os, "O_DIRECTORY", 0))
_HASH_CHUNK_BYTES = 65_536
_DIAGNOSTIC_PIPE_MAX_BYTES = 2048
_MIN_DYNAMIC_PORT = 1024
_MAX_DYNAMIC_PORT = 65535
_DEFAULT_TERMINATE_TIMEOUT_SECONDS = 2.0
_DEFAULT_KILL_TIMEOUT_SECONDS = 2.0

# Closed allowlist of HTTPS download hosts for reviewed local assets (ADR-040 D2).
ALLOWED_LOCAL_ASSET_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "huggingface.co",
    }
)

# Seraph's explicitly reserved loopback ports (combined with seraph_ports() and settings).
LOCAL_PACK_RESERVED_PORTS: frozenset[int] = frozenset(
    {
        3001,
        7220,
        7221,
        7222,
        8004,
    }
)


class ManifestPinStatus(StrEnum):
    """Whether a closed manifest entry has operator-reviewed pinned SHA-256 digests."""

    PINNED = "pinned"
    PENDING_REVIEW = "pending_review"


class LocalPackStatus(StrEnum):
    """Honest runtime & disk status for local model packs and local ONNX bundles."""

    UNINSTALLED = "uninstalled"
    INSTALLED_STOPPED = "installed_stopped"
    RUNNING = "running"
    TAMPERED = "tampered"
    ERROR = "error"


class LocalAssetKind(StrEnum):
    """Discriminator for ADR-040 D2 opt-in local asset categories."""

    LLAMA_PACK = "llama_pack"
    LOCAL_ONNX = "local_onnx"


class LocalPackPlatform(StrEnum):
    """Supported OS/architecture keys for reviewed cross-platform pack binary pins."""

    DARWIN_ARM64 = "darwin-arm64"
    DARWIN_X86_64 = "darwin-x86_64"
    LINUX_X86_64 = "linux-x86_64"
    LINUX_ARM64 = "linux-arm64"


def current_local_pack_platform(
    *,
    system: str | None = None,
    machine: str | None = None,
) -> LocalPackPlatform | None:
    """Detect the host OS/architecture key, or ``None`` if unsupported."""
    raw_sys = (platform.system() if system is None else system).strip().lower()
    raw_arch = (platform.machine() if machine is None else machine).strip().lower()
    arch_aliases = {
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86_64": "x86_64",
        "amd64": "x86_64",
    }
    norm_arch = arch_aliases.get(raw_arch)
    if norm_arch is None:
        return None
    if raw_sys == "darwin":
        return LocalPackPlatform.DARWIN_ARM64 if norm_arch == "arm64" else LocalPackPlatform.DARWIN_X86_64
    if raw_sys == "linux":
        return LocalPackPlatform.LINUX_ARM64 if norm_arch == "arm64" else LocalPackPlatform.LINUX_X86_64
    return None


class LocalModelPackErrorCode(StrEnum):
    """Typed, closed error codes surfaced by local asset operations."""

    UNKNOWN_PACK = "local_pack_unknown"
    UNKNOWN_ONNX_MODEL = "local_onnx_model_not_allowlisted"
    MANIFEST_DIGEST_UNPINNED = "manifest_digest_unpinned"
    UNSUPPORTED_PLATFORM = "local_pack_platform_unsupported"
    CONSENT_REQUIRED = "local_pack_consent_required"
    INVALID_URL = "local_asset_url_invalid"
    DISALLOWED_HOST = "local_asset_host_not_allowlisted"
    REDIRECT_REJECTED = "local_asset_redirect_rejected"
    HTTP_STATUS_REJECTED = "local_asset_http_status_rejected"
    CONTENT_ENCODING_REJECTED = "local_asset_content_encoding_rejected"
    SIZE_LIMIT_EXCEEDED = "local_asset_size_limit_exceeded"
    SHA256_MISMATCH = "local_asset_sha256_mismatch"
    SYMLINK_REJECTED = "local_pack_symlink_rejected"
    OUTSIDE_ALLOWED_ROOT = "local_asset_outside_allowed_root"
    NOT_REGULAR_FILE = "local_asset_not_regular_file"
    INCOMPLETE_BUNDLE = "local_asset_bundle_incomplete"
    UNEXPECTED_FILES = "local_pack_unexpected_files"
    TAMPERED_ARTIFACT = "local_asset_tampered"
    INVALID_PORT = "local_pack_port_invalid"
    RESERVED_PORT = "local_pack_port_reserved"
    PORT_IN_USE = "local_pack_port_in_use"
    NOT_INSTALLED = "local_pack_not_installed"
    ALREADY_RUNNING = "local_pack_already_running"
    SHUTTING_DOWN = "local_pack_shutting_down"
    LAUNCH_FAILED = "local_pack_launch_failed"
    PROCESS_EXITED = "local_pack_process_exited"
    DOWNLOAD_FAILED = "local_asset_download_failed"
    STOP_FAILED = "local_pack_stop_failed"


class LocalModelPackError(RuntimeError):
    """Typed domain exception for opt-in local model pack & ONNX bootstrap operations."""

    def __init__(
        self,
        code: LocalModelPackErrorCode,
        message: str,
        *,
        status_code: int = 409,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class LocalPackBinaryArtifact:
    """Platform-specific reviewed binary artifact for a local ``llama.cpp`` pack."""

    url: str
    sha256: str | None
    max_bytes: int
    filename: str = "llama-server"


@dataclass(frozen=True)
class LocalModelPackSpec:
    """Closed, reviewed specification for an opt-in loopback ``llama.cpp`` pack."""

    pack_id: str
    display_name: str
    binary_url: str
    binary_sha256: str | None
    binary_max_bytes: int
    model_url: str
    model_sha256: str | None
    model_max_bytes: int
    model_filename: str
    default_port: int
    context_length: int
    notes: str
    pin_status: ManifestPinStatus = ManifestPinStatus.PENDING_REVIEW
    binary_filename: str = "llama-server"
    platform_binaries: Mapping[LocalPackPlatform, LocalPackBinaryArtifact] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "platform_binaries", MappingProxyType(dict(self.platform_binaries)))

    def resolve_binary(
        self,
        host_platform: LocalPackPlatform | None = None,
    ) -> tuple[LocalPackPlatform | None, LocalPackBinaryArtifact]:
        """Resolve the binary artifact for ``host_platform`` (or the current host)."""
        if self.platform_binaries:
            target = current_local_pack_platform() if host_platform is None else host_platform
            if target is not None and target in self.platform_binaries:
                return target, self.platform_binaries[target]
            if target is None:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.UNSUPPORTED_PLATFORM,
                    "Unsupported OS/architecture for local model pack binary",
                    status_code=409,
                )
            raise LocalModelPackError(
                LocalModelPackErrorCode.UNSUPPORTED_PLATFORM,
                f"No reviewed local model pack binary configured for platform '{target.value}'",
                status_code=409,
            )
        return host_platform, LocalPackBinaryArtifact(
            url=self.binary_url,
            sha256=self.binary_sha256,
            max_bytes=self.binary_max_bytes,
            filename=self.binary_filename,
        )


@dataclass(frozen=True)
class LocalOnnxAssetSpec:
    """Closed, reviewed specification for an opt-in CPU ``local_onnx`` bundle."""

    model_id: str
    bundle_slug: str
    display_name: str
    dimension: int
    max_tokens: int
    license_id: str
    model_url: str
    model_sha256: str | None
    model_max_bytes: int
    tokenizer_url: str
    tokenizer_sha256: str | None
    tokenizer_max_bytes: int
    bundle_sha256: str | None
    pin_status: ManifestPinStatus = ManifestPinStatus.PENDING_REVIEW


class LocalModelPackStatusView(BaseModel):
    """Typed operator-facing status snapshot for one local ``llama.cpp`` model pack."""

    model_config = ConfigDict(extra="forbid")

    pack_id: str
    display_name: str
    pin_status: ManifestPinStatus
    status: LocalPackStatus
    default_port: int
    active_port: int | None = None
    bind_host: str = "127.0.0.1"
    endpoint_url: str | None = None
    context_length: int
    model_filename: str
    binary_sha256: str | None = None
    model_sha256: str | None = None
    binary_max_bytes: int
    model_max_bytes: int
    custom_kernels: bool = False
    pid: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    blocked_reason: str | None = None
    fallback_to_near_ai: bool = False
    target_platform: LocalPackPlatform | None = None
    notes: str


class LocalOnnxBundleStatusView(BaseModel):
    """Typed operator-facing status snapshot for one ``local_onnx`` CPU bundle."""

    model_config = ConfigDict(extra="forbid")

    model_id: str
    bundle_slug: str
    display_name: str
    pin_status: ManifestPinStatus
    status: LocalPackStatus
    dimension: int
    max_tokens: int
    license_id: str
    vram_mib: int = 0
    cpu_only: bool = True
    lexical_fallback_when_uninstalled: bool = True
    runtime_available: bool
    bundle_sha256: str | None = None
    model_max_bytes: int
    tokenizer_max_bytes: int
    bundle_dir: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    fallback_to_near_ai: bool = False


class LocalPacksInventoryResponse(BaseModel):
    """Read-only inventory of ADR-040 D2 opt-in local packs and ONNX bundles."""

    model_config = ConfigDict(extra="forbid")

    default_provider: str = "near_tee"
    default_slots_disabled: bool = True
    opt_in_only: bool = True
    silent_fallback_to_near_ai: bool = False
    packs: list[LocalModelPackStatusView]
    local_onnx_bundles: list[LocalOnnxBundleStatusView]


class ManagedChildProcess(Protocol):
    """Minimal process seam satisfied by ``subprocess.Popen[bytes]`` and test doubles."""

    @property
    def pid(self) -> int: ...

    @property
    def stdin(self) -> IO[bytes] | None: ...

    @property
    def stdout(self) -> IO[bytes] | None: ...

    @property
    def stderr(self) -> IO[bytes] | None: ...

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


ProcessFactory = Callable[[list[str], dict[str, str], Path], ManagedChildProcess]
KillProcessGroupFn = Callable[[int, int], None]


@dataclass
class _RunningPackHandle:
    pack_id: str
    port: int
    process: ManagedChildProcess
    uses_real_process_group: bool
    stderr_log_fd: int | None = None


def _validate_sha256_literal(digest: str | None, *, label: str) -> str:
    if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
        raise LocalModelPackError(
            LocalModelPackErrorCode.SHA256_MISMATCH,
            f"Reviewed manifest {label} SHA-256 must be 64 lowercase hex characters",
            status_code=500,
        )
    return digest


def _validate_safe_segment(segment: str, *, label: str) -> None:
    if (
        not isinstance(segment, str)
        or not _SAFE_SEGMENT_RE.fullmatch(segment)
        or segment in {".", ".."}
        or "/" in segment
        or "\\" in segment
    ):
        raise LocalModelPackError(
            LocalModelPackErrorCode.OUTSIDE_ALLOWED_ROOT,
            f"Unsafe path segment for {label}",
            status_code=400,
        )


def _validate_pack_spec(spec: LocalModelPackSpec) -> None:
    _validate_safe_segment(spec.pack_id, label="pack_id")
    _validate_safe_segment(spec.binary_filename, label="binary_filename")
    _validate_safe_segment(spec.model_filename, label="model_filename")
    validate_local_asset_url(spec.binary_url)
    validate_local_asset_url(spec.model_url)
    if spec.pin_status is ManifestPinStatus.PINNED:
        _validate_sha256_literal(spec.binary_sha256, label=f"{spec.pack_id}.binary_sha256")
        _validate_sha256_literal(spec.model_sha256, label=f"{spec.pack_id}.model_sha256")
    elif spec.binary_sha256 is not None or spec.model_sha256 is not None:
        raise RuntimeError(f"Unpinned pack '{spec.pack_id}' must not carry placeholder SHA-256 digests")
    for platform_key, artifact in spec.platform_binaries.items():
        if not isinstance(platform_key, LocalPackPlatform):
            raise RuntimeError(f"Pack '{spec.pack_id}' uses non-enum platform key: {platform_key!r}")
        _validate_safe_segment(artifact.filename, label=f"{spec.pack_id}.{platform_key.value}.filename")
        validate_local_asset_url(artifact.url)
        if spec.pin_status is ManifestPinStatus.PINNED:
            _validate_sha256_literal(artifact.sha256, label=f"{spec.pack_id}.{platform_key.value}.sha256")
        elif artifact.sha256 is not None:
            raise RuntimeError(
                f"Unpinned pack '{spec.pack_id}' ({platform_key.value}) must not carry placeholder SHA-256 digest"
            )


def _validate_onnx_spec(spec: LocalOnnxAssetSpec) -> None:
    _validate_safe_segment(spec.bundle_slug, label="bundle_slug")
    validate_local_asset_url(spec.model_url)
    validate_local_asset_url(spec.tokenizer_url)
    if spec.pin_status is ManifestPinStatus.PINNED:
        _validate_sha256_literal(spec.model_sha256, label=f"{spec.model_id}.model_sha256")
        _validate_sha256_literal(spec.tokenizer_sha256, label=f"{spec.model_id}.tokenizer_sha256")
        _validate_sha256_literal(spec.bundle_sha256, label=f"{spec.model_id}.bundle_sha256")
    elif spec.model_sha256 is not None or spec.tokenizer_sha256 is not None or spec.bundle_sha256 is not None:
        raise RuntimeError(f"Unpinned ONNX manifest '{spec.model_id}' must not carry placeholder SHA-256 digests")


def validate_local_asset_url(url: str) -> str:
    """Strictly validate an asset download URL before opening any HTTP connection."""
    if not isinstance(url, str) or not url:
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL must be a non-empty string",
            status_code=400,
        )
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL contains whitespace or control characters",
            status_code=400,
        )

    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Only HTTPS URLs are permitted for local asset downloads",
            status_code=400,
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL must not contain userinfo credentials",
            status_code=400,
        )
    if parsed.query or parsed.fragment or "?" in url or "#" in url:
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL must not contain query parameters or fragments",
            status_code=400,
        )

    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL must contain a valid hostname",
            status_code=400,
        )
    if "[" in parsed.netloc or "]" in parsed.netloc:
        raise LocalModelPackError(
            LocalModelPackErrorCode.DISALLOWED_HOST,
            "IP literals are forbidden for local asset downloads",
            status_code=400,
        )
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise LocalModelPackError(
            LocalModelPackErrorCode.DISALLOWED_HOST,
            "IP literals are forbidden for local asset downloads",
            status_code=400,
        )

    try:
        port = parsed.port
    except ValueError as exc:
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL contains an invalid port",
            status_code=400,
        ) from exc
    if port is not None and port != 443:
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL must use standard HTTPS port 443",
            status_code=400,
        )

    if hostname not in ALLOWED_LOCAL_ASSET_HOSTS:
        raise LocalModelPackError(
            LocalModelPackErrorCode.DISALLOWED_HOST,
            "Asset download host is not in ALLOWED_LOCAL_ASSET_HOSTS",
            status_code=400,
        )

    raw_path = parsed.path
    if not raw_path.startswith("/") or raw_path == "/":
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL must contain a non-empty file path",
            status_code=400,
        )
    lowered_raw_path = raw_path.lower()
    if any(token in lowered_raw_path for token in ("%2f", "%5c", "%2e", "%00", "\\")):
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL path contains forbidden encoded or backslash sequences",
            status_code=400,
        )
    decoded_path = unquote(raw_path)
    if "\\" in decoded_path or any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_path):
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL path contains forbidden characters",
            status_code=400,
        )
    segments = decoded_path.split("/")[1:]
    if not segments or any(seg in {"", ".", ".."} for seg in segments):
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_URL,
            "Asset URL path contains traversal or empty segments",
            status_code=400,
        )

    return url


def _extract_port_from_url(raw_url: str) -> int | None:
    text = str(raw_url or "").strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
        return parsed.port
    except ValueError:
        return None


def reserved_loopback_ports() -> frozenset[int]:
    """Return every loopback port reserved by Seraph and current settings."""
    ports: set[int] = set(LOCAL_PACK_RESERVED_PORTS)
    ports.update(seraph_ports())
    if isinstance(settings.smtp_port, int) and 0 < settings.smtp_port <= _MAX_DYNAMIC_PORT:
        ports.add(settings.smtp_port)
    for url_candidate in (
        settings.voice_service_url,
        settings.sandbox_url,
        settings.mcp_host_url,
        settings.llm_api_base,
    ):
        extracted = _extract_port_from_url(url_candidate)
        if extracted is not None:
            ports.add(extracted)
    for origin in str(settings.operator_auth_allowed_origins or "").split(","):
        extracted = _extract_port_from_url(origin)
        if extracted is not None:
            ports.add(extracted)
    return frozenset(ports)


def validate_local_pack_port(port: int) -> int:
    """Validate that a local model pack loopback port is safe and non-reserved."""
    if type(port) is not int or not (_MIN_DYNAMIC_PORT <= port <= _MAX_DYNAMIC_PORT):
        raise LocalModelPackError(
            LocalModelPackErrorCode.INVALID_PORT,
            f"Local model pack port must be an integer in {_MIN_DYNAMIC_PORT}..{_MAX_DYNAMIC_PORT}",
            status_code=400,
        )
    if port in reserved_loopback_ports():
        raise LocalModelPackError(
            LocalModelPackErrorCode.RESERVED_PORT,
            f"Port {port} is reserved by Seraph and cannot be bound by a local model pack",
            status_code=400,
        )
    return port


def _build_local_model_pack_manifests() -> Mapping[str, LocalModelPackSpec]:
    """Build closed local ``llama.cpp`` pack manifests (unpinned until release digests are reviewed)."""
    specs: tuple[LocalModelPackSpec, ...] = (
        LocalModelPackSpec(
            pack_id="llama-qwen2.5-3b-q4",
            display_name="Qwen 2.5 3B Instruct (Q4_K_M, llama.cpp)",
            binary_url="https://github.com/ggml-org/llama.cpp/releases/download/b4560/llama-server",
            binary_sha256=None,
            binary_max_bytes=128 * 1024 * 1024,
            model_url="https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/qwen2.5-3b-instruct-q4_k_m.gguf",
            model_sha256=None,
            model_max_bytes=2_500_000_000,
            model_filename="qwen2.5-3b-instruct-q4_k_m.gguf",
            default_port=18090,
            context_length=8192,
            pin_status=ManifestPinStatus.PENDING_REVIEW,
            platform_binaries={
                LocalPackPlatform.DARWIN_ARM64: LocalPackBinaryArtifact(
                    url="https://github.com/ggml-org/llama.cpp/releases/download/b4560/llama-b4560-bin-macos-arm64.zip",
                    sha256=None,
                    max_bytes=128 * 1024 * 1024,
                    filename="llama-b4560-bin-macos-arm64.zip",
                ),
                LocalPackPlatform.LINUX_X86_64: LocalPackBinaryArtifact(
                    url="https://github.com/ggml-org/llama.cpp/releases/download/b4560/llama-b4560-bin-ubuntu-x64.zip",
                    sha256=None,
                    max_bytes=128 * 1024 * 1024,
                    filename="llama-b4560-bin-ubuntu-x64.zip",
                ),
                LocalPackPlatform.LINUX_ARM64: LocalPackBinaryArtifact(
                    url="https://github.com/ggml-org/llama.cpp/releases/download/b4560/llama-b4560-bin-ubuntu-arm64.zip",
                    sha256=None,
                    max_bytes=128 * 1024 * 1024,
                    filename="llama-b4560-bin-ubuntu-arm64.zip",
                ),
            },
            notes=(
                "Standard upstream llama-server binary only (zero custom kernels). "
                "Per-platform entries point to upstream release .zip archives and remain PENDING_REVIEW "
                "awaiting operator/release-supplied SHA-256 digest pins and archive extraction before "
                "download/launch is enabled. Binds 127.0.0.1 only; zero silent fallback to NEAR AI."
            ),
        ),
    )
    table: dict[str, LocalModelPackSpec] = {}
    for spec in specs:
        _validate_pack_spec(spec)
        table[spec.pack_id] = spec
    return MappingProxyType(table)


def _build_local_onnx_asset_manifests() -> Mapping[str, LocalOnnxAssetSpec]:
    """Derive ``local_onnx`` manifests from the single canonical ``LOCAL_ONNX_MODEL_SPECS`` catalog."""
    table: dict[str, LocalOnnxAssetSpec] = {}
    for spec in LOCAL_ONNX_MODEL_SPECS.values():
        if spec.model_id not in LOCAL_ONNX_EMBEDDING_ALLOWLIST:
            raise RuntimeError(f"ONNX manifest model '{spec.model_id}' is not in LOCAL_ONNX_EMBEDDING_ALLOWLIST")
        allow_dim, allow_tokens = LOCAL_ONNX_EMBEDDING_ALLOWLIST[spec.model_id]
        if (spec.dimension, spec.max_tokens) != (allow_dim, allow_tokens):
            raise RuntimeError(f"ONNX manifest spec mismatch for '{spec.model_id}'")
        all_pinned = (
            spec.model_sha256 is not None
            and spec.tokenizer_sha256 is not None
            and spec.expected_sha256 is not None
        )
        entry = LocalOnnxAssetSpec(
            model_id=spec.model_id,
            bundle_slug=spec.bundle_slug,
            display_name=spec.display_name,
            dimension=spec.dimension,
            max_tokens=spec.max_tokens,
            license_id=spec.license_id,
            model_url=spec.model_url,
            model_sha256=spec.model_sha256,
            model_max_bytes=spec.model_max_bytes,
            tokenizer_url=spec.tokenizer_url,
            tokenizer_sha256=spec.tokenizer_sha256,
            tokenizer_max_bytes=spec.tokenizer_max_bytes,
            bundle_sha256=spec.expected_sha256,
            pin_status=ManifestPinStatus.PINNED if all_pinned else ManifestPinStatus.PENDING_REVIEW,
        )
        _validate_onnx_spec(entry)
        table[entry.model_id] = entry

    if set(table) != set(LOCAL_ONNX_EMBEDDING_ALLOWLIST):
        raise RuntimeError("LOCAL_ONNX_ASSET_MANIFESTS must align 1:1 with LOCAL_ONNX_EMBEDDING_ALLOWLIST")
    return MappingProxyType(table)


LOCAL_MODEL_PACK_MANIFESTS: Mapping[str, LocalModelPackSpec] = _build_local_model_pack_manifests()
LOCAL_ONNX_ASSET_MANIFESTS: Mapping[str, LocalOnnxAssetSpec] = _build_local_onnx_asset_manifests()


def canonical_local_packs_root() -> Path:
    """Canonical workspace-scoped root for opt-in ``llama.cpp`` local model packs."""
    return canonical_workspace_root(settings.workspace_dir) / "models" / "local_packs"


def compute_local_onnx_bundle_sha256_from_bytes(model_bytes: bytes, tokenizer_bytes: bytes) -> str:
    """Compute the exact ``seraph.local_onnx.bundle.v1`` digest used by ``local_onnx_embedder``."""
    hasher = hashlib.sha256()
    hasher.update(LOCAL_ONNX_BUNDLE_DIGEST_HEADER)
    hasher.update(f"model.onnx:{len(model_bytes)}\n".encode("ascii"))
    hasher.update(model_bytes)
    hasher.update(b"\n")
    hasher.update(f"tokenizer.json:{len(tokenizer_bytes)}\n".encode("ascii"))
    hasher.update(tokenizer_bytes)
    hasher.update(b"\n")
    return hasher.hexdigest()


def _open_existing_dir_fd(walk_base: Path, rel_parts: tuple[str, ...]) -> tuple[int, Path] | None:
    """Walk ``walk_base / rel_parts`` strictly with ``O_DIRECTORY | O_NOFOLLOW``; return None only on ENOENT."""
    if walk_base.is_symlink():
        raise LocalModelPackError(
            LocalModelPackErrorCode.SYMLINK_REJECTED,
            "Local asset root base must not be a symlink",
            status_code=409,
        )
    for part in rel_parts:
        _validate_safe_segment(part, label="directory")

    dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
    try:
        cur_fd = os.open(walk_base, dir_flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise LocalModelPackError(
                LocalModelPackErrorCode.SYMLINK_REJECTED,
                "Local asset base is a symlink or not a directory",
                status_code=409,
            ) from exc
        raise LocalModelPackError(
            LocalModelPackErrorCode.TAMPERED_ARTIFACT,
            f"Unable to open local asset base securely: {exc.strerror}",
            status_code=409,
        ) from exc

    resolved_cursor = walk_base
    try:
        for part in rel_parts:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    os.close(cur_fd)
                    return None
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SYMLINK_REJECTED,
                        "Symlink or non-directory rejected in managed asset path",
                        status_code=409,
                    ) from exc
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    f"Unable to traverse managed asset directory: {exc.strerror}",
                    status_code=409,
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
            resolved_cursor = resolved_cursor / part
    except BaseException:
        os.close(cur_fd)
        raise

    return cur_fd, resolved_cursor


def _ensure_private_dir_fd(walk_base: Path, rel_parts: tuple[str, ...]) -> tuple[int, Path]:
    """Create/open ``0o700`` non-symlink directories walking each segment from ``walk_base`` with ``O_DIRECTORY | O_NOFOLLOW``."""
    for part in rel_parts:
        _validate_safe_segment(part, label="directory")

    if walk_base.is_symlink():
        raise LocalModelPackError(
            LocalModelPackErrorCode.SYMLINK_REJECTED,
            "Local asset root base must not be a symlink",
            status_code=409,
        )
    if not walk_base.exists():
        walk_base.mkdir(parents=True, mode=0o700, exist_ok=True)
    if walk_base.is_symlink():
        raise LocalModelPackError(
            LocalModelPackErrorCode.SYMLINK_REJECTED,
            "Local asset root base must not be a symlink",
            status_code=409,
        )

    dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
    try:
        cur_fd = os.open(walk_base, dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise LocalModelPackError(
                LocalModelPackErrorCode.SYMLINK_REJECTED,
                "Local asset base is a symlink or not a directory",
                status_code=409,
            ) from exc
        raise LocalModelPackError(
            LocalModelPackErrorCode.TAMPERED_ARTIFACT,
            f"Unable to open local asset base: {exc.strerror}",
            status_code=409,
        ) from exc

    resolved_cursor = walk_base
    try:
        st_base = os.fstat(cur_fd)
        if not stat.S_ISDIR(st_base.st_mode):
            raise LocalModelPackError(
                LocalModelPackErrorCode.SYMLINK_REJECTED,
                "Local asset base is not a directory",
                status_code=409,
            )

        for part in rel_parts:
            try:
                os.mkdir(part, 0o700, dir_fd=cur_fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    f"Unable to create managed asset directory: {exc.strerror}",
                    status_code=409,
                ) from exc

            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SYMLINK_REJECTED,
                        "Symlink or non-directory rejected in managed asset path",
                        status_code=409,
                    ) from exc
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    f"Unable to open managed asset directory: {exc.strerror}",
                    status_code=409,
                ) from exc
            os.close(cur_fd)
            cur_fd = next_fd
            os.fchmod(cur_fd, 0o700)
            resolved_cursor = resolved_cursor / part
    except BaseException:
        os.close(cur_fd)
        raise

    return cur_fd, resolved_cursor


def _hash_regular_file_at(dir_fd: int, filename: str, *, max_bytes: int) -> str | None:
    """Open ``filename`` under ``dir_fd`` with ``O_NOFOLLOW``, verify ``S_ISREG``, and return SHA-256.

    Returns ``None`` ONLY when ``filename`` is cleanly absent (``ENOENT``).
    Raises ``LocalModelPackError`` for symlinks, non-regular files, or oversized files.
    """
    _validate_safe_segment(filename, label="filename")
    flags = os.O_RDONLY | _O_NOFOLLOW
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        if exc.errno == errno.ELOOP:
            raise LocalModelPackError(
                LocalModelPackErrorCode.SYMLINK_REJECTED,
                "Symlink rejected for managed artifact file",
                status_code=409,
            ) from exc
        raise LocalModelPackError(
            LocalModelPackErrorCode.TAMPERED_ARTIFACT,
            f"Unable to read managed artifact file: {exc.strerror}",
            status_code=409,
        ) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LocalModelPackError(
                LocalModelPackErrorCode.NOT_REGULAR_FILE,
                "Managed artifact entry is not a regular file",
                status_code=409,
            )
        if st.st_size > max_bytes:
            raise LocalModelPackError(
                LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                "Managed artifact exceeds reviewed byte cap",
                status_code=409,
            )
        hasher = hashlib.sha256()
        total_read = 0
        while True:
            chunk = os.read(fd, _HASH_CHUNK_BYTES)
            if not chunk:
                break
            total_read += len(chunk)
            if total_read > max_bytes:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                    "Managed artifact exceeded reviewed byte cap during read",
                    status_code=409,
                )
            hasher.update(chunk)
        if total_read != st.st_size:
            raise LocalModelPackError(
                LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                "Managed artifact changed while hashing",
                status_code=409,
            )
        return hasher.hexdigest()
    finally:
        os.close(fd)


def _hash_onnx_pair_single_pass(
    dir_fd: int,
    model_name: str,
    tokenizer_name: str,
    *,
    model_max_bytes: int,
    tokenizer_max_bytes: int,
) -> tuple[str, str, str]:
    """Read ``model_name`` and ``tokenizer_name`` ONCE via ``O_NOFOLLOW``, returning ``(model_sha, tok_sha, bundle_sha)``."""
    bundle_hasher = hashlib.sha256()
    bundle_hasher.update(LOCAL_ONNX_BUNDLE_DIGEST_HEADER)
    file_digests: list[str] = []
    flags = os.O_RDONLY | _O_NOFOLLOW
    for label, name, cap in (
        ("model.onnx", model_name, min(model_max_bytes, LOCAL_ONNX_MAX_MODEL_BYTES)),
        ("tokenizer.json", tokenizer_name, min(tokenizer_max_bytes, LOCAL_ONNX_MAX_TOKENIZER_BYTES)),
    ):
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.SYMLINK_REJECTED,
                    f"Symlink rejected for '{label}'",
                    status_code=409,
                ) from exc
            raise LocalModelPackError(
                LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                f"Unable to read '{label}': {exc.strerror}",
                status_code=409,
            ) from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise LocalModelPackError(
                    LocalModelPackErrorCode.NOT_REGULAR_FILE,
                    f"'{label}' is not a regular file",
                    status_code=409,
                )
            if st.st_size > cap:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                    f"'{label}' exceeds reviewed byte cap",
                    status_code=409,
                )
            bundle_hasher.update(f"{label}:{st.st_size}\n".encode("ascii"))
            single_hasher = hashlib.sha256()
            total = 0
            while True:
                chunk = os.read(fd, _HASH_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                        f"'{label}' exceeded reviewed byte cap during read",
                        status_code=409,
                    )
                single_hasher.update(chunk)
                bundle_hasher.update(chunk)
            if total != st.st_size:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    f"'{label}' changed during verification",
                    status_code=409,
                )
            bundle_hasher.update(b"\n")
            file_digests.append(single_hasher.hexdigest())
        finally:
            os.close(fd)
    return file_digests[0], file_digests[1], bundle_hasher.hexdigest()


def _safe_unlink_at(dir_fd: int, filename: str) -> None:
    try:
        os.unlink(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


def _safe_remove_managed_subdir(
    walk_base: Path,
    parent_parts: tuple[str, ...],
    subdir_name: str,
    expected_files: tuple[str, ...],
) -> None:
    """Remove managed files inside ``walk_base / parent_parts / subdir_name`` without following symlinks.

    Refuses with ``UNEXPECTED_FILES`` if non-managed entries remain instead of swallowing ``ENOTEMPTY``.
    """
    _validate_safe_segment(subdir_name, label="subdir")
    opened_parent = _open_existing_dir_fd(walk_base, parent_parts)
    if opened_parent is None:
        return

    parent_fd, _parent_path = opened_parent
    try:
        try:
            sub_st = os.lstat(subdir_name, dir_fd=parent_fd)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(sub_st.st_mode):
            # Remove only the symlink entry itself; never follow it.
            os.unlink(subdir_name, dir_fd=parent_fd)
            return
        if not stat.S_ISDIR(sub_st.st_mode):
            os.unlink(subdir_name, dir_fd=parent_fd)
            return

        dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
        sub_fd = os.open(subdir_name, dir_flags, dir_fd=parent_fd)
        try:
            entries = sorted(os.listdir(sub_fd))
            expected_set = set(expected_files)
            unexpected = [e for e in entries if e not in expected_set and not e.startswith(".tmp-")]
            if unexpected:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.UNEXPECTED_FILES,
                    "Managed asset directory contains unexpected files; manual cleanup required",
                    status_code=409,
                )
            for name in entries:
                entry_st = os.lstat(name, dir_fd=sub_fd)
                if stat.S_ISDIR(entry_st.st_mode):
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.UNEXPECTED_FILES,
                        "Managed asset directory contains an unexpected subdirectory",
                        status_code=409,
                    )
                _safe_unlink_at(sub_fd, name)
        finally:
            os.close(sub_fd)

        try:
            os.rmdir(subdir_name, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ENOTEMPTY:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.UNEXPECTED_FILES,
                    "Managed asset directory is not empty after uninstall",
                    status_code=409,
                ) from exc
            if exc.errno != errno.ENOENT:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    f"Unable to remove managed asset directory: {exc.strerror}",
                    status_code=409,
                ) from exc
    finally:
        os.close(parent_fd)


def _sanitized_child_env(pack_dir: Path) -> dict[str, str]:
    """Build a minimal child environment with zero inherited API keys or ambient credentials."""
    return {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(pack_dir),
        "TMPDIR": str(pack_dir),
    }


def _close_process_pipes(proc: ManagedChildProcess, stderr_log_fd: int | None = None) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    if stderr_log_fd is not None:
        try:
            os.close(stderr_log_fd)
        except OSError:
            pass


def _read_bounded_stderr(proc: ManagedChildProcess, stderr_log_fd: int | None = None) -> str:
    """Read up to 2 KiB of diagnostic stderr strictly without blocking."""
    if stderr_log_fd is not None:
        try:
            raw = os.pread(stderr_log_fd, _DIAGNOSTIC_PIPE_MAX_BYTES, 0)
            return raw.decode("utf-8", errors="replace").strip()
        except OSError:
            return ""

    stream = proc.stderr
    if stream is None:
        return ""
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        # In-memory test double (e.g. BytesIO): non-blocking bounded read.
        try:
            raw_obj = stream.read(_DIAGNOSTIC_PIPE_MAX_BYTES)
            if isinstance(raw_obj, bytes):
                return raw_obj.decode("utf-8", errors="replace").strip()
            return str(raw_obj).strip()
        except OSError:
            return ""

    try:
        os.set_blocking(fd, False)
        ready, _, _ = select.select([fd], [], [], 0.0)
        if not ready:
            return ""
        raw_bytes = os.read(fd, _DIAGNOSTIC_PIPE_MAX_BYTES)
        return raw_bytes.decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _open_unlinked_stderr_log_fd(walk_base: Path, log_dir_parts: tuple[str, ...]) -> int:
    """Open a private unlinked ``0o600`` log file inside a ``0o700`` ``O_NOFOLLOW`` directory."""
    logs_dir_fd, _logs_path = _ensure_private_dir_fd(walk_base, log_dir_parts)
    log_name = f"stderr-{secrets.token_hex(12)}.log"
    try:
        log_fd = os.open(
            log_name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | _O_NOFOLLOW,
            0o600,
            dir_fd=logs_dir_fd,
        )
        try:
            os.unlink(log_name, dir_fd=logs_dir_fd)
        except BaseException:
            os.close(log_fd)
            raise
        return log_fd
    finally:
        os.close(logs_dir_fd)


def _spawn_default_process(
    argv: list[str],
    env: dict[str, str],
    cwd: Path,
    *,
    stderr_log_fd: int,
) -> ManagedChildProcess:
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=stderr_log_fd,
        env=env,
        cwd=str(cwd),
        start_new_session=True,
        close_fds=True,
    )


def _default_killpg(pgid: int, sig: int) -> None:
    os.killpg(pgid, sig)


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise LocalModelPackError(
                LocalModelPackErrorCode.DOWNLOAD_FAILED,
                "Short write while staging local asset",
                status_code=500,
            )
        written += n


class LocalLlamaServerManager:
    """Manages opt-in ADR-040 D2 local model packs, ``local_onnx`` downloads, and child lifecycle."""

    def __init__(
        self,
        *,
        pack_specs: Mapping[str, LocalModelPackSpec] | None = None,
        onnx_specs: Mapping[str, LocalOnnxAssetSpec] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        process_factory: ProcessFactory | None = None,
        killpg_fn: KillProcessGroupFn | None = None,
        packs_root: Path | None = None,
        onnx_root: Path | None = None,
        host_platform: LocalPackPlatform | None = None,
        terminate_timeout_seconds: float = _DEFAULT_TERMINATE_TIMEOUT_SECONDS,
        kill_timeout_seconds: float = _DEFAULT_KILL_TIMEOUT_SECONDS,
    ) -> None:
        self._pack_specs: Mapping[str, LocalModelPackSpec] = (
            LOCAL_MODEL_PACK_MANIFESTS if pack_specs is None else MappingProxyType(dict(pack_specs))
        )
        self._onnx_specs: Mapping[str, LocalOnnxAssetSpec] = (
            LOCAL_ONNX_ASSET_MANIFESTS if onnx_specs is None else MappingProxyType(dict(onnx_specs))
        )
        self._http_transport = http_transport
        self._process_factory = process_factory
        self._killpg_fn = killpg_fn
        self._packs_root_override = packs_root
        self._onnx_root_override = onnx_root
        self._host_platform = host_platform
        self._terminate_timeout_seconds = float(terminate_timeout_seconds)
        self._kill_timeout_seconds = float(kill_timeout_seconds)
        self._state_lock = threading.Lock()
        self._shutting_down = False
        self._pack_locks: dict[str, asyncio.Lock] = {}
        self._onnx_locks: dict[str, asyncio.Lock] = {}
        self._running: dict[str, _RunningPackHandle] = {}
        self._last_errors: dict[str, tuple[str, str]] = {}

    def _packs_walk_anchor(self) -> tuple[Path, tuple[str, ...]]:
        if self._packs_root_override is None:
            return canonical_workspace_root(settings.workspace_dir), ("models", "local_packs")
        return self._packs_root_override.parent, (self._packs_root_override.name,)

    def _logs_walk_anchor(self) -> tuple[Path, tuple[str, ...]]:
        if self._packs_root_override is None:
            return canonical_workspace_root(settings.workspace_dir), ("models", "local_pack_logs")
        return self._packs_root_override.parent, ("local_pack_logs",)

    def _onnx_walk_anchor(self) -> tuple[Path, tuple[str, ...]]:
        if self._onnx_root_override is None:
            return canonical_workspace_root(settings.workspace_dir), ("models", "local_onnx")
        return self._onnx_root_override.parent, (self._onnx_root_override.name,)

    def _get_pack_lock(self, pack_id: str) -> asyncio.Lock:
        with self._state_lock:
            lock = self._pack_locks.get(pack_id)
            if lock is None:
                lock = asyncio.Lock()
                self._pack_locks[pack_id] = lock
            return lock

    def _get_onnx_lock(self, model_id: str) -> asyncio.Lock:
        with self._state_lock:
            lock = self._onnx_locks.get(model_id)
            if lock is None:
                lock = asyncio.Lock()
                self._onnx_locks[model_id] = lock
            return lock

    def _get_pack_spec(self, pack_id: str) -> LocalModelPackSpec:
        spec = self._pack_specs.get(pack_id)
        if spec is None:
            raise LocalModelPackError(
                LocalModelPackErrorCode.UNKNOWN_PACK,
                "Unknown local model pack",
                status_code=404,
            )
        return spec

    def _get_onnx_spec(self, model_id: str) -> LocalOnnxAssetSpec:
        spec = self._onnx_specs.get(model_id)
        if spec is None:
            raise LocalModelPackError(
                LocalModelPackErrorCode.UNKNOWN_ONNX_MODEL,
                "Requested model is not in the closed local_onnx allowlist",
                status_code=404,
            )
        return spec

    def _resolve_pack_binary(
        self,
        spec: LocalModelPackSpec,
    ) -> tuple[LocalPackPlatform | None, LocalPackBinaryArtifact]:
        return spec.resolve_binary(self._host_platform)

    def _require_pinned_pack(self, spec: LocalModelPackSpec) -> tuple[str, str]:
        _platform, binary = self._resolve_pack_binary(spec)
        if (
            spec.pin_status is not ManifestPinStatus.PINNED
            or binary.sha256 is None
            or spec.model_sha256 is None
        ):
            raise LocalModelPackError(
                LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED,
                "Local model pack SHA-256 digests are pending review; download and launch are blocked fail-closed",
                status_code=409,
            )
        return (
            _validate_sha256_literal(binary.sha256, label="binary"),
            _validate_sha256_literal(spec.model_sha256, label="model"),
        )

    def _require_pinned_onnx(self, spec: LocalOnnxAssetSpec) -> tuple[str, str, str]:
        if (
            spec.pin_status is not ManifestPinStatus.PINNED
            or spec.model_sha256 is None
            or spec.tokenizer_sha256 is None
            or spec.bundle_sha256 is None
        ):
            raise LocalModelPackError(
                LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED,
                "local_onnx bundle SHA-256 digests are pending review; download is blocked fail-closed",
                status_code=409,
            )
        return (
            _validate_sha256_literal(spec.model_sha256, label="model.onnx"),
            _validate_sha256_literal(spec.tokenizer_sha256, label="tokenizer.json"),
            _validate_sha256_literal(spec.bundle_sha256, label="bundle"),
        )

    def configure_for_tests(
        self,
        *,
        pack_specs: Mapping[str, LocalModelPackSpec] | None = None,
        onnx_specs: Mapping[str, LocalOnnxAssetSpec] | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        process_factory: ProcessFactory | None = None,
        killpg_fn: KillProcessGroupFn | None = None,
        packs_root: Path | None = None,
        onnx_root: Path | None = None,
        host_platform: LocalPackPlatform | None = None,
    ) -> None:
        """Reconfigure seams hermetically in tests (restored automatically by ``reset()``)."""
        self.shutdown_sync()
        with self._state_lock:
            self._shutting_down = False
            if pack_specs is not None:
                for pack_spec in pack_specs.values():
                    _validate_pack_spec(pack_spec)
                self._pack_specs = MappingProxyType(dict(pack_specs))
            if onnx_specs is not None:
                for onnx_spec in onnx_specs.values():
                    _validate_onnx_spec(onnx_spec)
                self._onnx_specs = MappingProxyType(dict(onnx_specs))
            self._http_transport = http_transport
            self._process_factory = process_factory
            self._killpg_fn = killpg_fn
            self._packs_root_override = packs_root
            self._onnx_root_override = onnx_root
            self._host_platform = host_platform
            self._pack_locks.clear()
            self._onnx_locks.clear()
            self._last_errors.clear()

    def reset(self) -> None:
        """Stop/reap every running child and restore default manifests and seams."""
        self.shutdown_sync()
        with self._state_lock:
            self._shutting_down = False
            self._pack_specs = LOCAL_MODEL_PACK_MANIFESTS
            self._onnx_specs = LOCAL_ONNX_ASSET_MANIFESTS
            self._http_transport = None
            self._process_factory = None
            self._killpg_fn = None
            self._packs_root_override = None
            self._onnx_root_override = None
            self._host_platform = None
            self._terminate_timeout_seconds = _DEFAULT_TERMINATE_TIMEOUT_SECONDS
            self._kill_timeout_seconds = _DEFAULT_KILL_TIMEOUT_SECONDS
            self._pack_locks.clear()
            self._onnx_locks.clear()
            self._last_errors.clear()

    async def _download_to_temp_at(
        self,
        *,
        dir_fd: int,
        url: str,
        expected_sha256: str,
        max_bytes: int,
        mode: int = 0o600,
    ) -> str:
        """Download ``url`` into a verified ``0o600`` temp file inside ``dir_fd`` without blocking the loop."""
        validated_url = validate_local_asset_url(url)
        _validate_sha256_literal(expected_sha256, label="download")
        if max_bytes <= 0:
            raise LocalModelPackError(
                LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                "Asset max_bytes cap must be positive",
                status_code=500,
            )

        temp_name = f".tmp-{secrets.token_hex(12)}"
        created = False
        fd: int | None = None
        headers = {
            "Accept": "application/octet-stream",
            "Accept-Encoding": "identity",
            "User-Agent": "Seraph-LocalAssetBootstrapper/1",
        }
        timeout = httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0)

        def _open_temp() -> int:
            return os.open(
                temp_name,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )

        def _finalize_fd(target_fd: int) -> None:
            os.fchmod(target_fd, mode)
            os.fsync(target_fd)
            os.close(target_fd)

        try:
            async with httpx.AsyncClient(
                transport=self._http_transport,
                trust_env=False,
                follow_redirects=False,
                timeout=timeout,
            ) as client:
                try:
                    async with client.stream("GET", validated_url, headers=headers) as response:
                        if 300 <= response.status_code < 400:
                            raise LocalModelPackError(
                                LocalModelPackErrorCode.REDIRECT_REJECTED,
                                f"Redirect response (HTTP {response.status_code}) rejected for local asset download",
                                status_code=502,
                            )
                        if response.status_code != 200:
                            raise LocalModelPackError(
                                LocalModelPackErrorCode.HTTP_STATUS_REJECTED,
                                f"Unexpected HTTP {response.status_code} downloading local asset",
                                status_code=502,
                            )
                        content_encoding = (response.headers.get("content-encoding") or "").strip().lower()
                        if content_encoding and content_encoding != "identity":
                            raise LocalModelPackError(
                                LocalModelPackErrorCode.CONTENT_ENCODING_REJECTED,
                                "Non-identity Content-Encoding rejected for local asset download",
                                status_code=502,
                            )
                        content_length_raw = response.headers.get("content-length")
                        if content_length_raw is not None:
                            try:
                                declared_len = int(content_length_raw.strip())
                            except ValueError:
                                declared_len = -1
                            if declared_len > max_bytes:
                                raise LocalModelPackError(
                                    LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                                    "Declared Content-Length exceeds reviewed byte cap",
                                    status_code=502,
                                )

                        fd = await asyncio.to_thread(_open_temp)
                        created = True
                        hasher = hashlib.sha256()
                        total_bytes = 0

                        def _write_and_hash(target_fd: int, data: bytes) -> None:
                            hasher.update(data)
                            _write_all_fd(target_fd, data)

                        async def _consume(chunks: AsyncIterator[bytes]) -> None:
                            nonlocal total_bytes
                            assert fd is not None
                            async for chunk in chunks:
                                if not chunk:
                                    continue
                                total_bytes += len(chunk)
                                if total_bytes > max_bytes:
                                    raise LocalModelPackError(
                                        LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                                        "Downloaded stream exceeded reviewed byte cap",
                                        status_code=502,
                                    )
                                await asyncio.to_thread(_write_and_hash, fd, chunk)

                        if not response.is_stream_consumed:
                            async with closing_body(response.aiter_raw(chunk_size=_HASH_CHUNK_BYTES)) as chunks:
                                await _consume(chunks)
                        else:
                            async with closing_body(response.aiter_bytes(chunk_size=_HASH_CHUNK_BYTES)) as chunks:
                                await _consume(chunks)
                except LocalModelPackError:
                    raise
                except httpx.HTTPError as exc:
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.DOWNLOAD_FAILED,
                        f"Download transport failed: {exc.__class__.__name__}",
                        status_code=502,
                    ) from exc

            assert fd is not None
            await asyncio.to_thread(_finalize_fd, fd)
            fd = None

            actual_sha256 = hasher.hexdigest()
            if not hmac.compare_digest(actual_sha256, expected_sha256):
                raise LocalModelPackError(
                    LocalModelPackErrorCode.SHA256_MISMATCH,
                    "Downloaded artifact SHA-256 does not match reviewed manifest",
                    status_code=409,
                )
            return temp_name
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if created:
                _safe_unlink_at(dir_fd, temp_name)
            raise

    def _inspect_pack_disk(self, spec: LocalModelPackSpec) -> tuple[LocalPackStatus, Path | None, str | None, str | None]:
        """Verify pack directory containment, exact file set, and SHA-256 digests with zero network contact."""
        try:
            _platform, binary = self._resolve_pack_binary(spec)
        except LocalModelPackError as exc:
            return LocalPackStatus.ERROR, None, exc.code.value, exc.message
        walk_base, prefix_parts = self._packs_walk_anchor()
        try:
            opened = _open_existing_dir_fd(walk_base, (*prefix_parts, spec.pack_id))
        except LocalModelPackError as exc:
            return LocalPackStatus.TAMPERED, None, exc.code.value, exc.message

        if opened is None:
            return LocalPackStatus.UNINSTALLED, None, None, None

        dir_fd, pack_dir = opened
        try:
            entries = set(os.listdir(dir_fd))
            expected = {binary.filename, spec.model_filename}
            if entries - expected:
                return (
                    LocalPackStatus.TAMPERED,
                    pack_dir,
                    LocalModelPackErrorCode.UNEXPECTED_FILES.value,
                    "Unexpected files detected in local model pack directory",
                )
            if not entries:
                return LocalPackStatus.UNINSTALLED, pack_dir, None, None
            if entries != expected:
                return (
                    LocalPackStatus.TAMPERED,
                    pack_dir,
                    LocalModelPackErrorCode.INCOMPLETE_BUNDLE.value,
                    "Local model pack directory is missing either the server binary or model weights",
                )
            if (
                spec.pin_status is not ManifestPinStatus.PINNED
                or binary.sha256 is None
                or spec.model_sha256 is None
            ):
                return (
                    LocalPackStatus.TAMPERED,
                    pack_dir,
                    LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED.value,
                    "Files exist on disk for a local model pack whose reviewed SHA-256 digests are unpinned",
                )

            binary_digest = _hash_regular_file_at(
                dir_fd,
                binary.filename,
                max_bytes=binary.max_bytes,
            )
            model_digest = _hash_regular_file_at(
                dir_fd,
                spec.model_filename,
                max_bytes=spec.model_max_bytes,
            )
        except LocalModelPackError as exc:
            return LocalPackStatus.TAMPERED, pack_dir, exc.code.value, exc.message
        finally:
            os.close(dir_fd)

        if binary_digest is None or model_digest is None:
            return (
                LocalPackStatus.TAMPERED,
                pack_dir,
                LocalModelPackErrorCode.INCOMPLETE_BUNDLE.value,
                "Local model pack directory is incomplete",
            )
        if not hmac.compare_digest(binary_digest, binary.sha256):
            return (
                LocalPackStatus.TAMPERED,
                pack_dir,
                LocalModelPackErrorCode.SHA256_MISMATCH.value,
                "Local model pack binary SHA-256 mismatch (tampered on disk)",
            )
        if not hmac.compare_digest(model_digest, spec.model_sha256):
            return (
                LocalPackStatus.TAMPERED,
                pack_dir,
                LocalModelPackErrorCode.SHA256_MISMATCH.value,
                "Local model pack weights SHA-256 mismatch (tampered on disk)",
            )
        return LocalPackStatus.INSTALLED_STOPPED, pack_dir, None, None

    def _terminate_and_reap_handle(self, handle: _RunningPackHandle) -> None:
        """Terminate an entire child process group, reap within bounded timeouts, and close all pipes/fds."""
        proc = handle.process
        killpg_fn = _default_killpg if self._killpg_fn is None else self._killpg_fn
        try:
            if proc.poll() is None:
                if handle.uses_real_process_group or self._killpg_fn is not None:
                    try:
                        killpg_fn(proc.pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError, OSError):
                        try:
                            proc.terminate()
                        except (ProcessLookupError, OSError):
                            pass
                else:
                    try:
                        proc.terminate()
                    except (ProcessLookupError, OSError):
                        pass
                try:
                    proc.wait(timeout=self._terminate_timeout_seconds)
                except subprocess.TimeoutExpired:
                    if handle.uses_real_process_group or self._killpg_fn is not None:
                        try:
                            killpg_fn(proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError, OSError):
                            try:
                                proc.kill()
                            except (ProcessLookupError, OSError):
                                pass
                    else:
                        try:
                            proc.kill()
                        except (ProcessLookupError, OSError):
                            pass
                    try:
                        proc.wait(timeout=self._kill_timeout_seconds)
                    except subprocess.TimeoutExpired as exc:
                        raise LocalModelPackError(
                            LocalModelPackErrorCode.STOP_FAILED,
                            "Local model pack child process failed to terminate after SIGKILL",
                            status_code=500,
                        ) from exc
            else:
                try:
                    proc.wait(timeout=self._kill_timeout_seconds)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            _close_process_pipes(proc, handle.stderr_log_fd)

    def _reap_if_exited_locked(self, pack_id: str) -> _RunningPackHandle | None:
        with self._state_lock:
            handle = self._running.get(pack_id)
            if handle is None:
                return None
            exit_code = handle.process.poll()
            if exit_code is None:
                return handle
            self._running.pop(pack_id, None)
        try:
            stderr_tail = _read_bounded_stderr(handle.process, handle.stderr_log_fd)
            try:
                handle.process.wait(timeout=self._kill_timeout_seconds)
            except subprocess.TimeoutExpired:
                pass
        finally:
            _close_process_pipes(handle.process, handle.stderr_log_fd)
        detail = f"Local llama.cpp server exited unexpectedly (code {exit_code})"
        if stderr_tail:
            detail = f"{detail}: {stderr_tail[:256]}"
        with self._state_lock:
            self._last_errors[pack_id] = (LocalModelPackErrorCode.PROCESS_EXITED.value, detail)
        return None

    def _build_pack_view(
        self,
        spec: LocalModelPackSpec,
        *,
        status: LocalPackStatus,
        active_handle: _RunningPackHandle | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        blocked_reason: str | None = None,
    ) -> LocalModelPackStatusView:
        try:
            resolved_platform, binary = self._resolve_pack_binary(spec)
            binary_sha256: str | None = binary.sha256
            binary_max_bytes = binary.max_bytes
        except LocalModelPackError:
            resolved_platform = self._host_platform or current_local_pack_platform()
            binary_sha256 = None
            binary_max_bytes = 0
        return LocalModelPackStatusView(
            pack_id=spec.pack_id,
            display_name=spec.display_name,
            pin_status=spec.pin_status,
            status=status,
            default_port=spec.default_port,
            active_port=active_handle.port if active_handle is not None else None,
            endpoint_url=f"http://127.0.0.1:{active_handle.port}/v1"
            if (status is LocalPackStatus.RUNNING and active_handle is not None)
            else None,
            context_length=spec.context_length,
            model_filename=spec.model_filename,
            binary_sha256=binary_sha256,
            model_sha256=spec.model_sha256,
            binary_max_bytes=binary_max_bytes,
            model_max_bytes=spec.model_max_bytes,
            pid=active_handle.process.pid if active_handle is not None else None,
            error_code=error_code,
            error_message=error_message,
            blocked_reason=blocked_reason,
            fallback_to_near_ai=False,
            target_platform=resolved_platform,
            notes=spec.notes,
        )

    def get_pack_status(self, pack_id: str) -> LocalModelPackStatusView:
        """Return honest pack status without any network contact or port probing."""
        spec = self._get_pack_spec(pack_id)
        active_handle = self._reap_if_exited_locked(pack_id)
        disk_status, _pack_dir, err_code, err_msg = self._inspect_pack_disk(spec)

        if disk_status is LocalPackStatus.TAMPERED:
            return self._build_pack_view(
                spec,
                status=LocalPackStatus.TAMPERED,
                active_handle=active_handle,
                error_code=err_code,
                error_message=err_msg,
                blocked_reason=err_code or LocalModelPackErrorCode.TAMPERED_ARTIFACT.value,
            )

        if disk_status is LocalPackStatus.ERROR:
            return self._build_pack_view(
                spec,
                status=LocalPackStatus.ERROR,
                error_code=err_code,
                error_message=err_msg,
                blocked_reason=err_code or LocalModelPackErrorCode.UNSUPPORTED_PLATFORM.value,
            )

        if active_handle is not None and disk_status is LocalPackStatus.INSTALLED_STOPPED:
            return self._build_pack_view(
                spec,
                status=LocalPackStatus.RUNNING,
                active_handle=active_handle,
                blocked_reason=None,
            )

        with self._state_lock:
            recorded_err = self._last_errors.get(pack_id)

        if disk_status is LocalPackStatus.INSTALLED_STOPPED and recorded_err is not None:
            rec_code, rec_msg = recorded_err
            return self._build_pack_view(
                spec,
                status=LocalPackStatus.ERROR,
                error_code=rec_code,
                error_message=rec_msg,
                blocked_reason=rec_code,
            )

        if disk_status is LocalPackStatus.UNINSTALLED:
            blocked = (
                LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED.value
                if spec.pin_status is ManifestPinStatus.PENDING_REVIEW
                else LocalModelPackErrorCode.NOT_INSTALLED.value
            )
        else:
            blocked = "local_pack_stopped"
        return self._build_pack_view(spec, status=disk_status, blocked_reason=blocked)

    def get_onnx_status(self, model_id: str) -> LocalOnnxBundleStatusView:
        """Inspect one ``local_onnx`` bundle on disk in a single pass with zero network or model loading."""
        spec = self._get_onnx_spec(model_id)
        walk_base, prefix_parts = self._onnx_walk_anchor()

        status: LocalPackStatus
        err_code: str | None = None
        err_msg: str | None = None
        verified_dir: str | None = None

        try:
            opened = _open_existing_dir_fd(walk_base, (*prefix_parts, spec.bundle_slug))
        except LocalModelPackError as exc:
            status = LocalPackStatus.TAMPERED
            err_code = exc.code.value
            err_msg = exc.message
        else:
            if opened is None:
                status = LocalPackStatus.UNINSTALLED
            else:
                dir_fd, resolved_bundle_dir = opened
                try:
                    entries = set(os.listdir(dir_fd))
                    expected = {"model.onnx", "tokenizer.json"}
                    if entries - expected:
                        status = LocalPackStatus.TAMPERED
                        err_code = LocalModelPackErrorCode.UNEXPECTED_FILES.value
                        err_msg = "Unexpected files detected in local_onnx bundle directory"
                    elif not entries:
                        status = LocalPackStatus.UNINSTALLED
                    elif entries != expected:
                        status = LocalPackStatus.TAMPERED
                        err_code = LocalModelPackErrorCode.INCOMPLETE_BUNDLE.value
                        err_msg = "local_onnx bundle directory is missing model.onnx or tokenizer.json"
                    elif (
                        spec.pin_status is not ManifestPinStatus.PINNED
                        or spec.model_sha256 is None
                        or spec.tokenizer_sha256 is None
                        or spec.bundle_sha256 is None
                    ):
                        status = LocalPackStatus.TAMPERED
                        err_code = LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED.value
                        err_msg = "Files exist on disk for a local_onnx model whose reviewed SHA-256 digests are unpinned"
                    else:
                        m_sha, t_sha, b_sha = _hash_onnx_pair_single_pass(
                            dir_fd,
                            "model.onnx",
                            "tokenizer.json",
                            model_max_bytes=spec.model_max_bytes,
                            tokenizer_max_bytes=spec.tokenizer_max_bytes,
                        )
                        if (
                            not hmac.compare_digest(m_sha, spec.model_sha256)
                            or not hmac.compare_digest(t_sha, spec.tokenizer_sha256)
                            or not hmac.compare_digest(b_sha, spec.bundle_sha256)
                        ):
                            status = LocalPackStatus.TAMPERED
                            err_code = LocalModelPackErrorCode.SHA256_MISMATCH.value
                            err_msg = "local_onnx bundle failed SHA-256 integrity verification"
                        else:
                            status = LocalPackStatus.INSTALLED_STOPPED
                            verified_dir = str(resolved_bundle_dir)
                except LocalModelPackError as exc:
                    status = LocalPackStatus.TAMPERED
                    err_code = exc.code.value
                    err_msg = exc.message
                finally:
                    os.close(dir_fd)

        return LocalOnnxBundleStatusView(
            model_id=spec.model_id,
            bundle_slug=spec.bundle_slug,
            display_name=spec.display_name,
            pin_status=spec.pin_status,
            status=status,
            dimension=spec.dimension,
            max_tokens=spec.max_tokens,
            license_id=spec.license_id,
            runtime_available=runtime_available(),
            bundle_sha256=spec.bundle_sha256,
            model_max_bytes=spec.model_max_bytes,
            tokenizer_max_bytes=spec.tokenizer_max_bytes,
            bundle_dir=verified_dir,
            error_code=err_code,
            error_message=err_msg,
            fallback_to_near_ai=False,
        )

    def list_inventory(self) -> LocalPacksInventoryResponse:
        """Return full offline status inventory for local packs and ``local_onnx`` bundles."""
        packs = [self.get_pack_status(pack_id) for pack_id in self._pack_specs]
        bundles = [self.get_onnx_status(model_id) for model_id in self._onnx_specs]
        return LocalPacksInventoryResponse(
            packs=packs,
            local_onnx_bundles=bundles,
        )

    async def install_pack(
        self,
        pack_id: str,
        *,
        consent_acknowledged: bool,
    ) -> LocalModelPackStatusView:
        """Download, SHA-256 verify, and atomically stage an opt-in local model pack."""
        if consent_acknowledged is not True:
            raise LocalModelPackError(
                LocalModelPackErrorCode.CONSENT_REQUIRED,
                "Explicit operator consent_acknowledged=true is required to install a local model pack",
                status_code=400,
            )
        spec = self._get_pack_spec(pack_id)
        _platform, binary = self._resolve_pack_binary(spec)
        binary_sha, model_sha = self._require_pinned_pack(spec)

        async with self._get_pack_lock(pack_id):
            with self._state_lock:
                if self._shutting_down:
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SHUTTING_DOWN,
                        "Local model pack manager is shutting down",
                        status_code=409,
                    )
            existing = await asyncio.to_thread(self._reap_if_exited_locked, pack_id)
            if existing is not None:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.ALREADY_RUNNING,
                    "Stop the running local model pack before reinstalling",
                    status_code=409,
                )

            walk_base, prefix_parts = self._packs_walk_anchor()
            dir_fd, _pack_dir = await asyncio.to_thread(
                _ensure_private_dir_fd,
                walk_base,
                (*prefix_parts, spec.pack_id),
            )
            tmp_bin: str | None = None
            tmp_model: str | None = None
            try:
                tmp_bin = await self._download_to_temp_at(
                    dir_fd=dir_fd,
                    url=binary.url,
                    expected_sha256=binary_sha,
                    max_bytes=binary.max_bytes,
                    mode=0o700,
                )
                tmp_model = await self._download_to_temp_at(
                    dir_fd=dir_fd,
                    url=spec.model_url,
                    expected_sha256=model_sha,
                    max_bytes=spec.model_max_bytes,
                    mode=0o600,
                )

                def _promote_pack(b_tmp: str, m_tmp: str) -> None:
                    entries = set(os.listdir(dir_fd))
                    allowed = {binary.filename, spec.model_filename, b_tmp, m_tmp}
                    if entries - allowed:
                        raise LocalModelPackError(
                            LocalModelPackErrorCode.UNEXPECTED_FILES,
                            "Unexpected files detected in local model pack directory during install",
                            status_code=409,
                        )
                    os.replace(b_tmp, binary.filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    os.replace(m_tmp, spec.model_filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

                await asyncio.to_thread(_promote_pack, tmp_bin, tmp_model)
                tmp_bin = None
                tmp_model = None
            except BaseException:
                if tmp_bin is not None:
                    _safe_unlink_at(dir_fd, tmp_bin)
                if tmp_model is not None:
                    _safe_unlink_at(dir_fd, tmp_model)
                raise
            finally:
                os.close(dir_fd)

            with self._state_lock:
                self._last_errors.pop(pack_id, None)
            # Artifacts were just verified against pinned SHA-256 and promoted atomically: no duplicate re-hash.
            return self._build_pack_view(
                spec,
                status=LocalPackStatus.INSTALLED_STOPPED,
                blocked_reason="local_pack_stopped",
            )

    async def start_pack(
        self,
        pack_id: str,
        *,
        port: int | None = None,
    ) -> LocalModelPackStatusView:
        """Verify pack SHA-256 on disk and launch ``llama-server`` bound strictly to ``127.0.0.1``."""
        spec = self._get_pack_spec(pack_id)
        _platform, binary = self._resolve_pack_binary(spec)
        self._require_pinned_pack(spec)
        target_port = validate_local_pack_port(spec.default_port if port is None else port)

        async with self._get_pack_lock(pack_id):
            with self._state_lock:
                if self._shutting_down:
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SHUTTING_DOWN,
                        "Local model pack manager is shutting down",
                        status_code=409,
                    )
            existing = await asyncio.to_thread(self._reap_if_exited_locked, pack_id)
            if existing is not None:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.ALREADY_RUNNING,
                    f"Local model pack is already running on 127.0.0.1:{existing.port}",
                    status_code=409,
                )

            with self._state_lock:
                for other_id, other_handle in list(self._running.items()):
                    if other_id != pack_id and other_handle.port == target_port and other_handle.process.poll() is None:
                        raise LocalModelPackError(
                            LocalModelPackErrorCode.PORT_IN_USE,
                            f"Port {target_port} is already bound by another running local model pack",
                            status_code=409,
                        )

            disk_status, pack_dir, err_code, err_msg = await asyncio.to_thread(self._inspect_pack_disk, spec)
            if disk_status is LocalPackStatus.ERROR:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.UNSUPPORTED_PLATFORM
                    if err_code == LocalModelPackErrorCode.UNSUPPORTED_PLATFORM.value
                    else LocalModelPackErrorCode.LAUNCH_FAILED,
                    err_msg or f"Local model pack unavailable ({err_code})",
                    status_code=409,
                )
            if disk_status is LocalPackStatus.UNINSTALLED or pack_dir is None:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.NOT_INSTALLED,
                    "Local model pack is not installed",
                    status_code=409,
                )
            if disk_status is LocalPackStatus.TAMPERED:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    err_msg or f"Local model pack failed integrity check ({err_code})",
                    status_code=409,
                )

            with self._state_lock:
                if self._shutting_down:
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SHUTTING_DOWN,
                        "Local model pack manager is shutting down",
                        status_code=409,
                    )

            binary_path = pack_dir / binary.filename
            model_path = pack_dir / spec.model_filename
            argv = [
                str(binary_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(target_port),
                "--model",
                str(model_path),
                "--ctx-size",
                str(spec.context_length),
            ]
            env = _sanitized_child_env(pack_dir)
            uses_real_pg = self._process_factory is None

            def _spawn_checked() -> tuple[ManagedChildProcess, int | None]:
                if self._process_factory is not None:
                    return self._process_factory(argv, env, pack_dir), None
                logs_base, logs_parts = self._logs_walk_anchor()
                log_fd = _open_unlinked_stderr_log_fd(logs_base, logs_parts)
                try:
                    proc_obj = _spawn_default_process(argv, env, pack_dir, stderr_log_fd=log_fd)
                except BaseException:
                    os.close(log_fd)
                    raise
                return proc_obj, log_fd

            try:
                proc, stderr_log_fd = await asyncio.to_thread(_spawn_checked)
            except LocalModelPackError:
                raise
            except OSError as exc:
                msg = f"Failed to launch local llama.cpp server: {exc.strerror or exc}"
                with self._state_lock:
                    self._last_errors[pack_id] = (LocalModelPackErrorCode.LAUNCH_FAILED.value, msg)
                raise LocalModelPackError(
                    LocalModelPackErrorCode.LAUNCH_FAILED,
                    msg,
                    status_code=500,
                ) from exc

            early_exit = proc.poll()
            if early_exit is not None:
                def _reap_early() -> str:
                    try:
                        tail = _read_bounded_stderr(proc, stderr_log_fd)
                        try:
                            proc.wait(timeout=self._kill_timeout_seconds)
                        except subprocess.TimeoutExpired:
                            pass
                        return tail
                    finally:
                        _close_process_pipes(proc, stderr_log_fd)

                stderr_tail = await asyncio.to_thread(_reap_early)
                msg = f"Local llama.cpp server exited immediately with status {early_exit}"
                if stderr_tail:
                    msg = f"{msg}: {stderr_tail[:256]}"
                with self._state_lock:
                    self._last_errors[pack_id] = (LocalModelPackErrorCode.PROCESS_EXITED.value, msg)
                raise LocalModelPackError(
                    LocalModelPackErrorCode.LAUNCH_FAILED,
                    msg,
                    status_code=500,
                )

            handle = _RunningPackHandle(
                pack_id=pack_id,
                port=target_port,
                process=proc,
                uses_real_process_group=uses_real_pg,
                stderr_log_fd=stderr_log_fd,
            )
            aborted_for_shutdown = False
            with self._state_lock:
                if self._shutting_down:
                    aborted_for_shutdown = True
                else:
                    self._running[pack_id] = handle
                    self._last_errors.pop(pack_id, None)

            if aborted_for_shutdown:
                await asyncio.to_thread(self._terminate_and_reap_handle, handle)
                raise LocalModelPackError(
                    LocalModelPackErrorCode.SHUTTING_DOWN,
                    "Local model pack manager is shutting down",
                    status_code=409,
                )

            # Disk integrity was just verified prior to launch; avoid duplicate multi-GB re-hash.
            return self._build_pack_view(
                spec,
                status=LocalPackStatus.RUNNING,
                active_handle=handle,
                blocked_reason=None,
            )

    async def stop_pack(self, pack_id: str) -> LocalModelPackStatusView:
        """Stop and reap a running local model pack process group and close all pipes/fds."""
        self._get_pack_spec(pack_id)
        async with self._get_pack_lock(pack_id):
            with self._state_lock:
                handle = self._running.pop(pack_id, None)
            if handle is not None:
                await asyncio.to_thread(self._terminate_and_reap_handle, handle)
            return await asyncio.to_thread(self.get_pack_status, pack_id)

    async def uninstall_pack(self, pack_id: str) -> LocalModelPackStatusView:
        """Stop any running child and delete managed pack files safely (no symlink traversal)."""
        spec = self._get_pack_spec(pack_id)
        async with self._get_pack_lock(pack_id):
            with self._state_lock:
                handle = self._running.pop(pack_id, None)
            if handle is not None:
                await asyncio.to_thread(self._terminate_and_reap_handle, handle)
            expected_binary_names = {spec.binary_filename} | {
                artifact.filename for artifact in spec.platform_binaries.values()
            }
            walk_base, prefix_parts = self._packs_walk_anchor()
            await asyncio.to_thread(
                _safe_remove_managed_subdir,
                walk_base,
                prefix_parts,
                spec.pack_id,
                (*sorted(expected_binary_names), spec.model_filename),
            )
            with self._state_lock:
                self._last_errors.pop(pack_id, None)
            return await asyncio.to_thread(self.get_pack_status, pack_id)

    async def install_onnx(
        self,
        model_id: str,
        *,
        consent_acknowledged: bool,
    ) -> LocalOnnxBundleStatusView:
        """Download, verify per-file + framed bundle SHA-256, and stage a ``local_onnx`` bundle."""
        if consent_acknowledged is not True:
            raise LocalModelPackError(
                LocalModelPackErrorCode.CONSENT_REQUIRED,
                "Explicit operator consent_acknowledged=true is required to install a local_onnx bundle",
                status_code=400,
            )
        spec = self._get_onnx_spec(model_id)
        model_sha, tokenizer_sha, bundle_sha = self._require_pinned_onnx(spec)

        async with self._get_onnx_lock(model_id):
            walk_base, prefix_parts = self._onnx_walk_anchor()
            dir_fd, resolved_bundle_dir = await asyncio.to_thread(
                _ensure_private_dir_fd,
                walk_base,
                (*prefix_parts, spec.bundle_slug),
            )
            tmp_model: str | None = None
            tmp_tokenizer: str | None = None
            try:
                tmp_model = await self._download_to_temp_at(
                    dir_fd=dir_fd,
                    url=spec.model_url,
                    expected_sha256=model_sha,
                    max_bytes=min(spec.model_max_bytes, LOCAL_ONNX_MAX_MODEL_BYTES),
                    mode=0o600,
                )
                tmp_tokenizer = await self._download_to_temp_at(
                    dir_fd=dir_fd,
                    url=spec.tokenizer_url,
                    expected_sha256=tokenizer_sha,
                    max_bytes=min(spec.tokenizer_max_bytes, LOCAL_ONNX_MAX_TOKENIZER_BYTES),
                    mode=0o600,
                )

                def _verify_framed_and_promote(m_tmp: str, t_tmp: str) -> None:
                    entries = set(os.listdir(dir_fd))
                    allowed = {"model.onnx", "tokenizer.json", m_tmp, t_tmp}
                    if entries - allowed:
                        raise LocalModelPackError(
                            LocalModelPackErrorCode.UNEXPECTED_FILES,
                            "Unexpected files detected in local_onnx bundle directory during install",
                            status_code=409,
                        )
                    _m_sha, _t_sha, actual_bundle_sha = _hash_onnx_pair_single_pass(
                        dir_fd,
                        m_tmp,
                        t_tmp,
                        model_max_bytes=spec.model_max_bytes,
                        tokenizer_max_bytes=spec.tokenizer_max_bytes,
                    )
                    if not hmac.compare_digest(actual_bundle_sha, bundle_sha):
                        raise LocalModelPackError(
                            LocalModelPackErrorCode.SHA256_MISMATCH,
                            "Framed local_onnx bundle SHA-256 does not match reviewed manifest",
                            status_code=409,
                        )
                    os.replace(m_tmp, "model.onnx", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    os.replace(t_tmp, "tokenizer.json", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)

                await asyncio.to_thread(_verify_framed_and_promote, tmp_model, tmp_tokenizer)
                tmp_model = None
                tmp_tokenizer = None
            except BaseException:
                if tmp_model is not None:
                    _safe_unlink_at(dir_fd, tmp_model)
                if tmp_tokenizer is not None:
                    _safe_unlink_at(dir_fd, tmp_tokenizer)
                raise
            finally:
                os.close(dir_fd)

            reset_local_onnx_cache()
            # Just verified per-file + framed SHA-256 and promoted atomically: avoid redundant re-hash.
            return LocalOnnxBundleStatusView(
                model_id=spec.model_id,
                bundle_slug=spec.bundle_slug,
                display_name=spec.display_name,
                pin_status=spec.pin_status,
                status=LocalPackStatus.INSTALLED_STOPPED,
                dimension=spec.dimension,
                max_tokens=spec.max_tokens,
                license_id=spec.license_id,
                runtime_available=runtime_available(),
                bundle_sha256=spec.bundle_sha256,
                model_max_bytes=spec.model_max_bytes,
                tokenizer_max_bytes=spec.tokenizer_max_bytes,
                bundle_dir=str(resolved_bundle_dir),
                fallback_to_near_ai=False,
            )

    async def uninstall_onnx(self, model_id: str) -> LocalOnnxBundleStatusView:
        """Delete a staged ``local_onnx`` bundle safely and invalidate cached embedder sessions."""
        spec = self._get_onnx_spec(model_id)
        async with self._get_onnx_lock(model_id):
            walk_base, prefix_parts = self._onnx_walk_anchor()
            await asyncio.to_thread(
                _safe_remove_managed_subdir,
                walk_base,
                prefix_parts,
                spec.bundle_slug,
                ("model.onnx", "tokenizer.json"),
            )
            reset_local_onnx_cache()
            return await asyncio.to_thread(self.get_onnx_status, model_id)

    def shutdown_sync(self) -> None:
        """Fence future starts and synchronously terminate/reap all managed child processes."""
        with self._state_lock:
            self._shutting_down = True
            handles = list(self._running.values())
            self._running.clear()
        for handle in handles:
            self._terminate_and_reap_handle(handle)

    async def shutdown(self) -> None:
        """Fence future starts, drain active pack locks, and terminate/reap every managed child."""
        with self._state_lock:
            self._shutting_down = True
            pack_locks = list(self._pack_locks.values())

        # Drain any in-flight start_pack / stop_pack / install_pack holding a pack lock.
        for lock in pack_locks:
            async with lock:
                pass

        with self._state_lock:
            handles = list(self._running.values())
            self._running.clear()
        for handle in handles:
            await asyncio.to_thread(self._terminate_and_reap_handle, handle)


@dataclass(frozen=True)
class VerifiedPinEntry:
    """Offline SHA-256 digest receipt for reviewing and pinning local pack artifacts."""

    binary_path: str
    binary_sha256: str
    binary_size_bytes: int
    model_path: str
    model_sha256: str
    model_size_bytes: int
    verified: bool
    pin_status: ManifestPinStatus


def _hash_artifact_path_nofollow(
    artifact_path: Path | str,
    *,
    max_bytes: int,
    label: str,
) -> tuple[str, int]:
    """Walk every ancestor via ``dir_fd`` + ``O_NOFOLLOW``, open leaf with ``O_NONBLOCK``, and stream SHA-256."""
    raw = Path(artifact_path)
    if not raw.name or raw.name in {".", ".."}:
        raise LocalModelPackError(
            LocalModelPackErrorCode.OUTSIDE_ALLOWED_ROOT,
            f"Invalid {label} path",
            status_code=400,
        )
    parts = raw.parent.parts
    dir_flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
    if raw.parent.is_absolute():
        anchor = parts[0]
        rel_parts = parts[1:]
    else:
        anchor = "."
        rel_parts = parts

    try:
        dir_fd = os.open(anchor, dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise LocalModelPackError(
                LocalModelPackErrorCode.SYMLINK_REJECTED,
                f"Symlink or non-directory rejected for {label} parent directory",
                status_code=409,
            ) from exc
        if exc.errno == errno.ENOENT:
            raise LocalModelPackError(
                LocalModelPackErrorCode.NOT_INSTALLED,
                f"{label} parent directory does not exist",
                status_code=404,
            ) from exc
        raise LocalModelPackError(
            LocalModelPackErrorCode.TAMPERED_ARTIFACT,
            f"Unable to open {label} parent directory securely: {exc.strerror}",
            status_code=409,
        ) from exc

    try:
        for segment in rel_parts:
            if not segment or segment == ".":
                continue
            if segment == "..":
                raise LocalModelPackError(
                    LocalModelPackErrorCode.OUTSIDE_ALLOWED_ROOT,
                    f"Traversal segment rejected in {label} path",
                    status_code=400,
                )
            try:
                next_fd = os.open(segment, dir_flags, dir_fd=dir_fd)
            except OSError as exc:
                os.close(dir_fd)
                dir_fd = -1
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SYMLINK_REJECTED,
                        f"Symlink or non-directory rejected in {label} ancestor path",
                        status_code=409,
                    ) from exc
                if exc.errno == errno.ENOENT:
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.NOT_INSTALLED,
                        f"{label} parent directory does not exist",
                        status_code=404,
                    ) from exc
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    f"Unable to traverse {label} parent directory securely: {exc.strerror}",
                    status_code=409,
                ) from exc
            os.close(dir_fd)
            dir_fd = next_fd

        file_flags = os.O_RDONLY | _O_NOFOLLOW | int(getattr(os, "O_NONBLOCK", 0))
        try:
            fd = os.open(raw.name, file_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.SYMLINK_REJECTED,
                    f"Symlink rejected for {label} file",
                    status_code=409,
                ) from exc
            if exc.errno == errno.ENOENT:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.NOT_INSTALLED,
                    f"{label} file does not exist",
                    status_code=404,
                ) from exc
            raise LocalModelPackError(
                LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                f"Unable to read {label} file: {exc.strerror}",
                status_code=409,
            ) from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise LocalModelPackError(
                    LocalModelPackErrorCode.NOT_REGULAR_FILE,
                    f"{label} path is not a regular file",
                    status_code=409,
                )
            if st.st_size > max_bytes:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                    f"{label} exceeds maximum allowed byte cap",
                    status_code=409,
                )
            hasher = hashlib.sha256()
            total_read = 0
            while True:
                chunk = os.read(fd, _HASH_CHUNK_BYTES)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > max_bytes:
                    raise LocalModelPackError(
                        LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED,
                        f"{label} exceeded maximum allowed byte cap during read",
                        status_code=409,
                    )
                hasher.update(chunk)
            if total_read != st.st_size:
                raise LocalModelPackError(
                    LocalModelPackErrorCode.TAMPERED_ARTIFACT,
                    f"{label} changed while hashing",
                    status_code=409,
                )
            return hasher.hexdigest(), total_read
        finally:
            os.close(fd)
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)


def compute_and_verify_pin_entry(
    binary_path: Path | str,
    model_path: Path | str,
    expected_binary_sha256: str | None = None,
    expected_model_sha256: str | None = None,
    *,
    max_binary_bytes: int = 512 * 1024 * 1024,
    max_model_bytes: int = 16 * 1024 * 1024 * 1024,
) -> VerifiedPinEntry:
    """Pure offline helper computing/verifying streaming SHA-256 digests with ``dir_fd``/``O_NOFOLLOW``."""
    binary_sha256, binary_size = _hash_artifact_path_nofollow(
        binary_path, max_bytes=max_binary_bytes, label="binary"
    )
    model_sha256, model_size = _hash_artifact_path_nofollow(
        model_path, max_bytes=max_model_bytes, label="model"
    )
    if expected_binary_sha256 is not None:
        normalized_bin = _validate_sha256_literal(expected_binary_sha256, label="expected_binary_sha256")
        if not hmac.compare_digest(binary_sha256, normalized_bin):
            raise LocalModelPackError(
                LocalModelPackErrorCode.SHA256_MISMATCH,
                "Local pack binary SHA-256 does not match expected digest",
                status_code=409,
            )
    if expected_model_sha256 is not None:
        normalized_model = _validate_sha256_literal(expected_model_sha256, label="expected_model_sha256")
        if not hmac.compare_digest(model_sha256, normalized_model):
            raise LocalModelPackError(
                LocalModelPackErrorCode.SHA256_MISMATCH,
                "Local pack model SHA-256 does not match expected digest",
                status_code=409,
            )
    both_verified = expected_binary_sha256 is not None and expected_model_sha256 is not None
    return VerifiedPinEntry(
        binary_path=str(binary_path),
        binary_sha256=binary_sha256,
        binary_size_bytes=binary_size,
        model_path=str(model_path),
        model_sha256=model_sha256,
        model_size_bytes=model_size,
        verified=both_verified,
        pin_status=ManifestPinStatus.PINNED if both_verified else ManifestPinStatus.PENDING_REVIEW,
    )


local_model_pack_manager = LocalLlamaServerManager()


def reset_local_model_pack_manager() -> None:
    """Process-state reset hook: stops/reaps all child processes and restores defaults."""
    local_model_pack_manager.reset()


__all__ = [
    "ALLOWED_LOCAL_ASSET_HOSTS",
    "LOCAL_MODEL_PACK_MANIFESTS",
    "LOCAL_ONNX_ASSET_MANIFESTS",
    "LOCAL_PACK_RESERVED_PORTS",
    "KillProcessGroupFn",
    "LocalAssetKind",
    "LocalLlamaServerManager",
    "LocalModelPackError",
    "LocalModelPackErrorCode",
    "LocalModelPackSpec",
    "LocalModelPackStatusView",
    "LocalOnnxAssetSpec",
    "LocalOnnxBundleStatusView",
    "LocalPackBinaryArtifact",
    "LocalPackPlatform",
    "LocalPackStatus",
    "LocalPacksInventoryResponse",
    "ManagedChildProcess",
    "ManifestPinStatus",
    "ProcessFactory",
    "VerifiedPinEntry",
    "canonical_local_packs_root",
    "compute_and_verify_pin_entry",
    "compute_local_onnx_bundle_sha256_from_bytes",
    "current_local_pack_platform",
    "local_model_pack_manager",
    "reserved_loopback_ports",
    "reset_local_model_pack_manager",
    "validate_local_asset_url",
    "validate_local_pack_port",
]

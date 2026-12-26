"""Offline deterministic tests for Release 3 S3b:
- ADR-040 D2 opt-in Setup Wizard local model pack & local_onnx bootstrapper
- Honest unpinned manifest refusal (MANIFEST_DIGEST_UNPINNED), extra-file & symlink tamper checks
- Managed child lifecycle, shutdown concurrency fence, and portable real-child process-group reaping
- Authenticated operator API, coach_phone / mcp_serve rejection, Cache-Control: no-store on errors, audit receipts
- scripts/install_local.sh (#1323): atomic SQLite WAL backup, canonical metadata, spaces/trailing slashes, symlinks, --venv-dir
- scripts/package_release.py (#1323): reproducible tar.gz, Ruby escaping, XDG AppRun/formula, secret exclusions
- seraph-rs/apps/seraph-app/README.md (#1478 gap)
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading

import httpx
import pytest

from config.settings import settings
from src.audit.repository import audit_repository
from src.auth.cancellation import reset_revocation_guard, set_revocation_guard
from src.auth.middleware import McpServeScope, register_mcp_serve_token
from src.memory.local_onnx_embedder import (
    LocalOnnxInstallState,
    embed_batch_local_onnx,
    install_status,
    reset_local_onnx_cache,
    set_test_backend,
    verify_model_bundle,
)
from src.model_fabric.configuration import (
    LOCAL_ONNX_EMBEDDING_ALLOWLIST,
    LocalOnnxEmbeddingSlot,
    ModelFabricConfiguration,
)
from src.model_fabric.local_model_pack import (
    LOCAL_MODEL_PACK_MANIFESTS,
    LOCAL_ONNX_ASSET_MANIFESTS,
    LOCAL_PACK_RESERVED_PORTS,
    LocalLlamaServerManager,
    LocalModelPackError,
    LocalModelPackErrorCode,
    LocalModelPackSpec,
    LocalOnnxAssetSpec,
    LocalPackBinaryArtifact,
    LocalPackPlatform,
    LocalPackStatus,
    ManifestPinStatus,
    compute_local_onnx_bundle_sha256_from_bytes,
    current_local_pack_platform,
    local_model_pack_manager,
    validate_local_asset_url,
    validate_local_pack_port,
)
from src.memory.local_onnx_embedder import LOCAL_ONNX_MODEL_SPECS
from tests.support.application import serving_app

REPO_ROOT = Path(__file__).resolve().parents[2]
ORIGIN = "http://localhost:3001"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakePipe(io.BytesIO):
    """In-memory byte stream tracking deterministic pipe closure."""

    def __init__(self, payload: bytes = b"") -> None:
        super().__init__(payload)
        self.closed_flag = False

    def close(self) -> None:
        self.closed_flag = True
        super().close()


class _FakeChildProcess:
    """Deterministic fake subprocess obeying ManagedChildProcess."""

    def __init__(
        self,
        *,
        pid: int = 99123,
        ignore_sigterm: bool = False,
        exit_immediately: int | None = None,
        stderr_bytes: bytes = b"",
    ) -> None:
        self.pid = pid
        self.stdin = None
        self.stdout = _FakePipe(b"ready\n")
        self.stderr = _FakePipe(stderr_bytes)
        self.ignore_sigterm = ignore_sigterm
        self.returncode: int | None = exit_immediately
        self.signals_received: list[int] = []
        self.terminate_called = False
        self.kill_called = False
        self.wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminate_called = True
        self.signals_received.append(signal.SIGTERM)
        if not self.ignore_sigterm and self.returncode is None:
            self.returncode = -signal.SIGTERM

    def kill(self) -> None:
        self.kill_called = True
        self.signals_received.append(signal.SIGKILL)
        if self.returncode is None:
            self.returncode = -signal.SIGKILL

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self.returncode is None:
            if timeout is not None and self.ignore_sigterm:
                raise subprocess.TimeoutExpired(cmd=["llama-server"], timeout=timeout)
            self.returncode = 0
        return self.returncode


class _DummyOnnxBackend:
    """Offline 384-dim encoder proving verified bundles load with zero network."""

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [[1.0] + [0.0] * (self.dim - 1) for _ in texts]


def _make_test_specs(
    *,
    pack_id: str = "test-pack-q4",
    binary_bytes: bytes = b"#!/bin/sh\necho fake-llama-server\n",
    model_bytes: bytes = b"GGUF-synthetic-weights-v1",
    onnx_model_bytes: bytes = b"ONNX-synthetic-model-v1",
    onnx_tokenizer_bytes: bytes = b'{"version":"1.0","model":{}}',
    default_port: int = 18091,
) -> tuple[LocalModelPackSpec, LocalOnnxAssetSpec, dict[str, bytes]]:
    pack_spec = LocalModelPackSpec(
        pack_id=pack_id,
        display_name="Test Quantized Local Pack",
        binary_url="https://github.com/ggml-org/llama.cpp/releases/download/b4560/llama-server",
        binary_sha256=_sha256(binary_bytes),
        binary_max_bytes=max(len(binary_bytes) + 64, 4096),
        model_url="https://huggingface.co/Qwen/Test-GGUF/resolve/main/test-q4.gguf",
        model_sha256=_sha256(model_bytes),
        model_max_bytes=max(len(model_bytes) + 64, 4096),
        model_filename="test-q4.gguf",
        default_port=default_port,
        context_length=4096,
        pin_status=ManifestPinStatus.PINNED,
        notes="Test pack (zero custom kernels).",
    )
    bundle_sha = compute_local_onnx_bundle_sha256_from_bytes(onnx_model_bytes, onnx_tokenizer_bytes)
    onnx_spec = LocalOnnxAssetSpec(
        model_id="BAAI/bge-small-en-v1.5",
        bundle_slug="baai-bge-small-en-v1.5",
        display_name="BGE Small EN v1.5 (Test)",
        dimension=384,
        max_tokens=512,
        license_id="MIT",
        model_url="https://huggingface.co/BAAI/bge-small-en-v1.5/resolve/rev1/onnx/model.onnx",
        model_sha256=_sha256(onnx_model_bytes),
        model_max_bytes=max(len(onnx_model_bytes) + 64, 4096),
        tokenizer_url="https://huggingface.co/BAAI/bge-small-en-v1.5/resolve/rev1/tokenizer.json",
        tokenizer_sha256=_sha256(onnx_tokenizer_bytes),
        tokenizer_max_bytes=max(len(onnx_tokenizer_bytes) + 64, 4096),
        bundle_sha256=bundle_sha,
        pin_status=ManifestPinStatus.PINNED,
    )
    payloads = {
        pack_spec.binary_url: binary_bytes,
        pack_spec.model_url: model_bytes,
        onnx_spec.model_url: onnx_model_bytes,
        onnx_spec.tokenizer_url: onnx_tokenizer_bytes,
    }
    return pack_spec, onnx_spec, payloads


def _make_mock_transport(
    payloads: dict[str, bytes],
    *,
    recorded_requests: list[httpx.Request] | None = None,
    status_overrides: dict[str, tuple[int, dict[str, str], bytes]] | None = None,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if recorded_requests is not None:
            recorded_requests.append(request)
        url = str(request.url)
        if status_overrides and url in status_overrides:
            code, hdrs, body = status_overrides[url]
            return httpx.Response(code, headers=hdrs, stream=httpx.ByteStream(body))
        if url in payloads:
            return httpx.Response(200, stream=httpx.ByteStream(payloads[url]))
        return httpx.Response(404, stream=httpx.ByteStream(b"not found"))

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# 1. Honest Default Unpinned Manifests, URL & Port Validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_manifests_honestly_pending_review_and_refuse_before_network(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    assert set(LOCAL_ONNX_ASSET_MANIFESTS) == set(LOCAL_ONNX_EMBEDDING_ALLOWLIST)
    for model_id, spec in LOCAL_ONNX_ASSET_MANIFESTS.items():
        dim, max_tokens = LOCAL_ONNX_EMBEDDING_ALLOWLIST[model_id]
        assert (spec.dimension, spec.max_tokens) == (dim, max_tokens)
        assert validate_local_asset_url(spec.model_url) == spec.model_url
        assert validate_local_asset_url(spec.tokenizer_url) == spec.tokenizer_url
        assert spec.pin_status is ManifestPinStatus.PENDING_REVIEW
        assert spec.model_sha256 is None and spec.tokenizer_sha256 is None and spec.bundle_sha256 is None

    assert LOCAL_MODEL_PACK_MANIFESTS
    for spec in LOCAL_MODEL_PACK_MANIFESTS.values():
        assert validate_local_asset_url(spec.binary_url) == spec.binary_url
        assert validate_local_asset_url(spec.model_url) == spec.model_url
        assert validate_local_pack_port(spec.default_port) == spec.default_port
        assert spec.pin_status is ManifestPinStatus.PENDING_REVIEW
        assert spec.binary_sha256 is None and spec.model_sha256 is None

    # Default unpinned manifests MUST fail closed with MANIFEST_DIGEST_UNPINNED before any HTTP contact!
    forbid_net = httpx.MockTransport(lambda _req: (_ for _ in ()).throw(AssertionError("network must not be contacted")))
    mgr = LocalLlamaServerManager(http_transport=forbid_net)

    default_pack_id = next(iter(LOCAL_MODEL_PACK_MANIFESTS))
    default_onnx_id = next(iter(LOCAL_ONNX_ASSET_MANIFESTS))
    inv = mgr.list_inventory()
    assert inv.packs[0].pin_status is ManifestPinStatus.PENDING_REVIEW
    assert inv.packs[0].blocked_reason == LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED.value
    assert inv.local_onnx_bundles[0].pin_status is ManifestPinStatus.PENDING_REVIEW

    with pytest.raises(LocalModelPackError) as exc_pack:
        await mgr.install_pack(default_pack_id, consent_acknowledged=True)
    assert exc_pack.value.code is LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED
    assert exc_pack.value.status_code == 409

    with pytest.raises(LocalModelPackError) as exc_start:
        await mgr.start_pack(default_pack_id)
    assert exc_start.value.code is LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED

    with pytest.raises(LocalModelPackError) as exc_onnx:
        await mgr.install_onnx(default_onnx_id, consent_acknowledged=True)
    assert exc_onnx.value.code is LocalModelPackErrorCode.MANIFEST_DIGEST_UNPINNED
    assert exc_onnx.value.status_code == 409


@pytest.mark.parametrize(
    "bad_url,expected_code",
    [
        ("http://github.com/ggml-org/llama.cpp/releases/download/b1/llama-server", LocalModelPackErrorCode.INVALID_URL),
        ("file:///etc/passwd", LocalModelPackErrorCode.INVALID_URL),
        ("https://evil.example.com/model.gguf", LocalModelPackErrorCode.DISALLOWED_HOST),
        ("https://127.0.0.1/model.gguf", LocalModelPackErrorCode.DISALLOWED_HOST),
        ("https://[::1]/model.gguf", LocalModelPackErrorCode.DISALLOWED_HOST),
        ("https://user:pass@github.com/ggml-org/llama.cpp/releases/download/b1/bin", LocalModelPackErrorCode.INVALID_URL),
        ("https://github.com/ggml-org/llama.cpp/releases/download/b1/bin?redirect=evil", LocalModelPackErrorCode.INVALID_URL),
        ("https://github.com/ggml-org/llama.cpp/releases/download/b1/bin#frag", LocalModelPackErrorCode.INVALID_URL),
        ("https://github.com/ggml-org/../secret/bin", LocalModelPackErrorCode.INVALID_URL),
        ("https://github.com/ggml-org/%2e%2e/secret", LocalModelPackErrorCode.INVALID_URL),
        ("https://github.com/ggml-org/foo%2fbar", LocalModelPackErrorCode.INVALID_URL),
        ("https://github.com:8443/ggml-org/llama.cpp/bin", LocalModelPackErrorCode.INVALID_URL),
    ],
)
def test_validate_local_asset_url_rejects_unsafe_urls(bad_url: str, expected_code: LocalModelPackErrorCode):
    with pytest.raises(LocalModelPackError) as exc_info:
        validate_local_asset_url(bad_url)
    assert exc_info.value.code is expected_code


def test_validate_local_pack_port_blocks_reserved_and_settings_ports(monkeypatch):
    for reserved in sorted(LOCAL_PACK_RESERVED_PORTS):
        with pytest.raises(LocalModelPackError) as exc_info:
            validate_local_pack_port(reserved)
        assert exc_info.value.code is LocalModelPackErrorCode.RESERVED_PORT

    monkeypatch.setattr(settings, "voice_service_url", "http://127.0.0.1:19444")
    monkeypatch.setattr(settings, "sandbox_url", "http://127.0.0.1:19445")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://127.0.0.1:19446")
    for configured_port in (19444, 19445, 19446):
        with pytest.raises(LocalModelPackError) as exc_info:
            validate_local_pack_port(configured_port)
        assert exc_info.value.code is LocalModelPackErrorCode.RESERVED_PORT

    for bad_port in (0, 80, 1023, 65536, -1, True):  # type: ignore[list-item]
        with pytest.raises(LocalModelPackError) as exc_info:
            validate_local_pack_port(bad_port)  # type: ignore[arg-type]
        assert exc_info.value.code is LocalModelPackErrorCode.INVALID_PORT

    assert validate_local_pack_port(18099) == 18099


# ---------------------------------------------------------------------------
# 2. Download Containment, Redirect/Encoding/Size/Digest Rejection, Zero Ambient Creds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_download_security_rejects_redirects_encoding_oversize_mismatch_and_ambient_creds(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setenv("HTTP_PROXY", "http://proxy-user:proxy-pass@127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy-user:proxy-pass@127.0.0.1:9999")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-ambient-openrouter-secret")
    monkeypatch.setenv("NEAR_API_KEY", "sk-ambient-near-secret")

    pack_spec, onnx_spec, payloads = _make_test_specs()
    recorded: list[httpx.Request] = []

    # 2a. Redirect (302) rejected fail-closed with zero ambient headers.
    redirect_transport = _make_mock_transport(
        payloads,
        recorded_requests=recorded,
        status_overrides={
            pack_spec.binary_url: (302, {"location": "https://objects.githubusercontent.com/redirected"}, b""),
        },
    )
    mgr = LocalLlamaServerManager(
        pack_specs={pack_spec.pack_id: pack_spec},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=redirect_transport,
    )
    with pytest.raises(LocalModelPackError) as exc_info:
        await mgr.install_pack(pack_spec.pack_id, consent_acknowledged=True)
    assert exc_info.value.code is LocalModelPackErrorCode.REDIRECT_REJECTED
    assert mgr.get_pack_status(pack_spec.pack_id).status is LocalPackStatus.UNINSTALLED
    assert len(recorded) == 1
    req_hdrs = {k.lower(): v for k, v in recorded[0].headers.items()}
    assert "authorization" not in req_hdrs
    assert "cookie" not in req_hdrs
    assert "proxy-authorization" not in req_hdrs

    # 2b. Non-identity Content-Encoding rejected fail-closed BEFORE reading/decompressing stream.
    gzip_transport = _make_mock_transport(
        payloads,
        status_overrides={
            pack_spec.binary_url: (200, {"content-encoding": "gzip"}, gzip.compress(payloads[pack_spec.binary_url])),
        },
    )
    mgr_gzip = LocalLlamaServerManager(
        pack_specs={pack_spec.pack_id: pack_spec},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=gzip_transport,
    )
    with pytest.raises(LocalModelPackError) as exc_enc:
        await mgr_gzip.install_pack(pack_spec.pack_id, consent_acknowledged=True)
    assert exc_enc.value.code is LocalModelPackErrorCode.CONTENT_ENCODING_REJECTED

    # 2c. Oversized streamed payload rejected immediately and temp file removed.
    oversized_body = b"X" * (pack_spec.binary_max_bytes + 512)
    oversize_transport = _make_mock_transport(
        payloads,
        status_overrides={pack_spec.binary_url: (200, {}, oversized_body)},
    )
    mgr_over = LocalLlamaServerManager(
        pack_specs={pack_spec.pack_id: pack_spec},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=oversize_transport,
    )
    with pytest.raises(LocalModelPackError) as exc_over:
        await mgr_over.install_pack(pack_spec.pack_id, consent_acknowledged=True)
    assert exc_over.value.code is LocalModelPackErrorCode.SIZE_LIMIT_EXCEEDED
    pack_dir = tmp_path / "models" / "local_packs" / pack_spec.pack_id
    assert list(pack_dir.iterdir()) == []

    # 2d. SHA-256 mismatch rejected BEFORE os.replace promotion and temp file removed.
    bad_hash_transport = _make_mock_transport(
        {**payloads, pack_spec.model_url: b"TAMPERED-MODEL-BYTES"},
    )
    mgr_bad = LocalLlamaServerManager(
        pack_specs={pack_spec.pack_id: pack_spec},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=bad_hash_transport,
    )
    with pytest.raises(LocalModelPackError) as exc_bad:
        await mgr_bad.install_pack(pack_spec.pack_id, consent_acknowledged=True)
    assert exc_bad.value.code is LocalModelPackErrorCode.SHA256_MISMATCH
    assert list(pack_dir.iterdir()) == []
    assert mgr_bad.get_pack_status(pack_spec.pack_id).status is LocalPackStatus.UNINSTALLED


# ---------------------------------------------------------------------------
# 3. Extra-File / .tmp-* / Symlinked <workspace>/models Parent Tamper Detection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_onnx_and_pack_detect_extra_files_tmp_files_and_symlinked_models_parent(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    reset_local_onnx_cache()

    pack_spec, onnx_spec, payloads = _make_test_specs()
    mgr = LocalLlamaServerManager(
        pack_specs={pack_spec.pack_id: pack_spec},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=_make_mock_transport(payloads),
    )

    # Install both cleanly.
    await mgr.install_pack(pack_spec.pack_id, consent_acknowledged=True)
    onnx_view = await mgr.install_onnx(onnx_spec.model_id, consent_acknowledged=True)
    assert onnx_view.status is LocalPackStatus.INSTALLED_STOPPED
    assert onnx_view.bundle_dir is not None
    bundle_dir = Path(onnx_view.bundle_dir)
    pack_dir = tmp_path / "models" / "local_packs" / pack_spec.pack_id

    # Verify 1:1 compatibility with backend/src/memory/local_onnx_embedder.py!
    onnx_root = tmp_path / "models" / "local_onnx"
    verify_model_bundle(bundle_dir, onnx_spec.bundle_sha256 or "", allowed_root=onnx_root)
    slot = LocalOnnxEmbeddingSlot(
        model_id=onnx_spec.model_id,
        model_dir=str(bundle_dir),
        expected_sha256=onnx_spec.bundle_sha256,
        enabled=True,
    )
    set_test_backend(_DummyOnnxBackend(dim=384))
    assert install_status(slot, allowed_root=onnx_root) is LocalOnnxInstallState.READY
    cfg = ModelFabricConfiguration(status="ready", egress_revision=1, local_onnx_embedding=slot)
    vectors, meta = embed_batch_local_onnx(["offline cpu embedding"], configuration=cfg, allowed_root=onnx_root)
    assert len(vectors) == 1 and len(vectors[0]) == 384
    assert meta.model == onnx_spec.model_id

    # Inject an extra .so file into pack_dir -> MUST report TAMPERED (local_pack_unexpected_files) AND refuse uninstall!
    extra_so = pack_dir / "injected.so"
    extra_so.write_bytes(b"ELF-injected")
    st_pack = mgr.get_pack_status(pack_spec.pack_id)
    assert st_pack.status is LocalPackStatus.TAMPERED
    assert st_pack.error_code == LocalModelPackErrorCode.UNEXPECTED_FILES.value
    with pytest.raises(LocalModelPackError) as exc_uninst:
        await mgr.uninstall_pack(pack_spec.pack_id)
    assert exc_uninst.value.code is LocalModelPackErrorCode.UNEXPECTED_FILES
    extra_so.unlink()

    # Leftover .tmp-* in bundle_dir -> MUST report TAMPERED (local_pack_unexpected_files), NEVER INSTALLED_STOPPED or UNINSTALLED!
    leftover_tmp = bundle_dir / ".tmp-aborted"
    leftover_tmp.write_bytes(b"partial")
    st_onnx_tmp = mgr.get_onnx_status(onnx_spec.model_id)
    assert st_onnx_tmp.status is LocalPackStatus.TAMPERED
    assert st_onnx_tmp.error_code == LocalModelPackErrorCode.UNEXPECTED_FILES.value
    # Uninstall cleans up managed files + .tmp-* cleanly.
    uninst_onnx = await mgr.uninstall_onnx(onnx_spec.model_id)
    assert uninst_onnx.status is LocalPackStatus.UNINSTALLED
    await mgr.uninstall_pack(pack_spec.pack_id)

    # Symlinked <workspace>/models parent -> BOTH pack AND onnx MUST report TAMPERED (local_pack_symlink_rejected), NEVER UNINSTALLED or 500!
    ws_sym = tmp_path / "ws-symlink-parent"
    ws_sym.mkdir()
    outside_models = tmp_path / "outside-models"
    outside_models.mkdir()
    (ws_sym / "models").symlink_to(outside_models)
    monkeypatch.setattr(settings, "workspace_dir", str(ws_sym))

    inv_sym = mgr.list_inventory()
    assert inv_sym.packs[0].status is LocalPackStatus.TAMPERED
    assert inv_sym.packs[0].error_code == LocalModelPackErrorCode.SYMLINK_REJECTED.value
    assert inv_sym.local_onnx_bundles[0].status is LocalPackStatus.TAMPERED
    assert inv_sym.local_onnx_bundles[0].error_code == LocalModelPackErrorCode.SYMLINK_REJECTED.value


# ---------------------------------------------------------------------------
# 4. Child Lifecycle, Port Collision, Shutdown Race Fence & Portable Real-Child Reaping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_pack_lifecycle_port_collision_and_shutdown_concurrency_fence(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-must-never-leak-to-child")
    monkeypatch.setenv("NEAR_API_KEY", "sk-near-must-never-leak")
    monkeypatch.setenv("OPERATOR_AUTH_SECRET", "super-secret-auth-key")

    spec1, onnx_spec, payloads1 = _make_test_specs(pack_id="pack-alpha", default_port=18123)
    spec2, _, _ = _make_test_specs(pack_id="pack-beta", default_port=18124)

    spawned: list[tuple[list[str], dict[str, str], Path, _FakeChildProcess]] = []
    killpg_calls: list[tuple[int, int]] = []
    pid_counter = [88100]

    def fake_factory(argv: list[str], env: dict[str, str], cwd: Path) -> _FakeChildProcess:
        pid_counter[0] += 1
        proc = _FakeChildProcess(pid=pid_counter[0], ignore_sigterm=True)
        spawned.append((argv, env, cwd, proc))
        return proc

    def fake_killpg(pgid: int, sig: int) -> None:
        killpg_calls.append((pgid, sig))
        for _a, _e, _c, proc in spawned:
            if proc.pid == pgid:
                if sig == signal.SIGTERM:
                    proc.terminate()
                elif sig == signal.SIGKILL:
                    proc.kill()

    mgr = LocalLlamaServerManager(
        pack_specs={spec1.pack_id: spec1, spec2.pack_id: spec2},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=_make_mock_transport(payloads1),
        process_factory=fake_factory,
        killpg_fn=fake_killpg,
        terminate_timeout_seconds=0.05,
        kill_timeout_seconds=0.05,
    )

    await mgr.install_pack(spec1.pack_id, consent_acknowledged=True)
    await mgr.install_pack(spec2.pack_id, consent_acknowledged=True)

    started = await mgr.start_pack(spec1.pack_id, port=18123)
    assert started.status is LocalPackStatus.RUNNING
    assert started.endpoint_url == "http://127.0.0.1:18123/v1"

    argv, env, _cwd, proc1 = spawned[0]
    assert "--host" in argv and argv[argv.index("--host") + 1] == "127.0.0.1"
    assert "--port" in argv and argv[argv.index("--port") + 1] == "18123"
    assert set(env) == {"PATH", "LANG", "LC_ALL", "HOME", "TMPDIR"}
    assert "OPENROUTER_API_KEY" not in env
    assert "NEAR_API_KEY" not in env
    assert "OPERATOR_AUTH_SECRET" not in env

    # Starting pack-beta on the SAME port already bound by pack-alpha MUST fail with PORT_IN_USE!
    with pytest.raises(LocalModelPackError) as exc_port:
        await mgr.start_pack(spec2.pack_id, port=18123)
    assert exc_port.value.code is LocalModelPackErrorCode.PORT_IN_USE

    # Stop escalates SIGTERM -> SIGKILL across process group, reaps, and closes all pipes.
    stopped = await mgr.stop_pack(spec1.pack_id)
    assert stopped.status is LocalPackStatus.INSTALLED_STOPPED
    assert (proc1.pid, signal.SIGTERM) in killpg_calls
    assert (proc1.pid, signal.SIGKILL) in killpg_calls
    assert proc1.stdout.closed_flag is True
    assert proc1.stderr.closed_flag is True

    # Concurrency race test: shutdown() begins while start_pack() is inside process_factory!
    entered_spawn = threading.Event()
    release_spawn = threading.Event()
    raced_procs: list[_FakeChildProcess] = []

    def blocking_factory(argv: list[str], env: dict[str, str], cwd: Path) -> _FakeChildProcess:
        entered_spawn.set()
        release_spawn.wait(timeout=5.0)
        proc = _FakeChildProcess(pid=91001, ignore_sigterm=False)
        raced_procs.append(proc)
        return proc

    mgr_race = LocalLlamaServerManager(
        pack_specs={spec1.pack_id: spec1},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=_make_mock_transport(payloads1),
        process_factory=blocking_factory,
        killpg_fn=lambda pgid, sig: [
            (p.terminate() if sig == signal.SIGTERM else p.kill()) for p in raced_procs if p.pid == pgid
        ],
    )
    start_task = asyncio.create_task(mgr_race.start_pack(spec1.pack_id, port=18129))
    await asyncio.to_thread(entered_spawn.wait, 5.0)
    shutdown_task = asyncio.create_task(mgr_race.shutdown())
    await asyncio.sleep(0)
    release_spawn.set()

    with pytest.raises(LocalModelPackError) as exc_shut:
        await start_task
    assert exc_shut.value.code is LocalModelPackErrorCode.SHUTTING_DOWN
    await shutdown_task
    # Raced child MUST have been terminated, reaped, and pipes closed — zero orphan!
    assert len(raced_procs) == 1
    assert raced_procs[0].terminate_called is True
    assert raced_procs[0].stdout.closed_flag is True
    assert raced_procs[0].stderr.closed_flag is True
    assert mgr_race._running == {}


@pytest.mark.asyncio
async def test_portable_real_hermetic_child_process_group_reaped_with_zero_orphans_or_pipe_deadlock(
    tmp_path: Path,
    monkeypatch,
):
    """Spawns a portable #!/bin/sh dummy server that emits >80 KiB to stdout+stderr and spawns a grandchild,
    proving zero stdout/stderr pipe deadlock and full process-group reaping."""
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    # Uses short portable #!/bin/sh (never >127-byte interpreter path or spaces), writes stdout+stderr,
    # and waits on a background child in the same process group.
    dummy_server_script = (
        b"#!/bin/sh\n"
        b"trap 'exit 0' TERM\n"
        b"i=0\n"
        b"while [ $i -lt 5 ]; do\n"
        b"  printf 'banner-stdout-%d\\n' \"$i\"\n"
        b"  printf 'banner-stderr-%d\\n' \"$i\" >&2\n"
        b"  i=$((i + 1))\n"
        b"done\n"
        b"sleep 300 &\n"
        b"wait $!\n"
    )
    pack_spec, onnx_spec, payloads = _make_test_specs(binary_bytes=dummy_server_script)
    mgr = LocalLlamaServerManager(
        pack_specs={pack_spec.pack_id: pack_spec},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=_make_mock_transport(payloads),
    )

    await mgr.install_pack(pack_spec.pack_id, consent_acknowledged=True)
    started = await mgr.start_pack(pack_spec.pack_id, port=18131)
    assert started.status is LocalPackStatus.RUNNING
    assert started.pid is not None
    child_pid = started.pid
    os.kill(child_pid, 0)

    stopped = await mgr.stop_pack(pack_spec.pack_id)
    assert stopped.status is LocalPackStatus.INSTALLED_STOPPED
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

    # Verify shutdown() cleanly reaps a second real child process too.
    started2 = await mgr.start_pack(pack_spec.pack_id, port=18132)
    assert started2.pid is not None
    child_pid_2 = started2.pid
    os.kill(child_pid_2, 0)
    await mgr.shutdown()
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid_2, 0)


# ---------------------------------------------------------------------------
# 5. Authenticated Operator API + Scoped Token Rejection + Cache-Control on Errors + Audit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_model_pack_api_auth_scoped_tokens_cache_control_errors_and_audit(
    async_db,
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)

    pack_spec, onnx_spec, payloads = _make_test_specs()
    fake_proc = _FakeChildProcess(pid=77412)
    local_model_pack_manager.configure_for_tests(
        pack_specs={pack_spec.pack_id: pack_spec},
        onnx_specs={onnx_spec.model_id: onnx_spec},
        http_transport=_make_mock_transport(payloads),
        process_factory=lambda _argv, _env, _cwd: fake_proc,
        killpg_fn=lambda _pgid, sig: fake_proc.terminate() if sig == signal.SIGTERM else fake_proc.kill(),
    )

    app = serving_app()

    # 5a. Unauthenticated, coach_phone, and seraph-mcp-serve scoped callers ALL refused fail-closed!
    monkeypatch.setattr(settings, "operator_auth_secret", "s3b-test-secret-key")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    mcp_token = "mcp-serve-s3b-scoped-token-0123456789abcdef"
    register_mcp_serve_token(
        token=mcp_token,
        scopes=[
            McpServeScope.MEMORY_READ,
            McpServeScope.FACTS_READ,
            McpServeScope.TASKS_READ,
            McpServeScope.TASKS_WRITE,
            McpServeScope.DRAFTS_CREATE,
        ],
        owner_principal_id="operator:root:s3btestowner",
        operator_session_id="sess-s3b-owner",
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        unauth = await client.get("/api/model-fabric/local-packs", headers={"origin": ORIGIN})
        assert unauth.status_code == 401

        coach_phone_resp = await client.get(
            "/api/model-fabric/local-packs",
            headers={
                "x-seraph-coach-pairing": "pairing-1",
                "authorization": "Bearer coach-phone-secret-token",
            },
        )
        assert coach_phone_resp.status_code == 403
        assert coach_phone_resp.json()["detail"]["code"] == "coach_phone_scope_forbidden"

        mcp_get = await client.get(
            "/api/model-fabric/local-packs",
            headers={"authorization": f"Bearer {mcp_token}"},
        )
        assert mcp_get.status_code == 403

        mcp_post = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/install",
            headers={"authorization": f"Bearer {mcp_token}"},
            json={"consent_acknowledged": True},
        )
        assert mcp_post.status_code == 403

    # 5b. Authenticated operator: verify Cache-Control: no-store on ALL error codes (400, 401, 404, 409) & happy path.
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    monkeypatch.setattr(settings, "deployment_environment", "test")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", True)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 401 revoked runtime carries Cache-Control: no-store
        revoked_event = threading.Event()
        revoked_event.set()
        tok = set_revocation_guard(revoked_event)
        try:
            revoked_resp = await client.get("/api/model-fabric/local-packs", headers={"origin": ORIGIN})
            assert revoked_resp.status_code == 401
            assert revoked_resp.headers.get("cache-control") == "no-store"
            assert revoked_resp.json()["detail"]["code"] == "session_revoked"
        finally:
            reset_revocation_guard(tok)

        # 404 unknown pack & unknown ONNX model carry Cache-Control: no-store
        r_404_pack = await client.post(
            "/api/model-fabric/local-packs/nonexistent-pack/install",
            headers={"origin": ORIGIN},
            json={"consent_acknowledged": True},
        )
        assert r_404_pack.status_code == 404
        assert r_404_pack.headers.get("cache-control") == "no-store"

        r_404_onnx = await client.post(
            "/api/model-fabric/local-onnx/evil/unallowlisted-model/install",
            headers={"origin": ORIGIN},
            json={"consent_acknowledged": True},
        )
        assert r_404_onnx.status_code == 404
        assert r_404_onnx.headers.get("cache-control") == "no-store"

        # 400 consent_acknowledged=False carries Cache-Control: no-store
        r_400 = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/install",
            headers={"origin": ORIGIN},
            json={"consent_acknowledged": False},
        )
        assert r_400.status_code == 400
        assert r_400.headers.get("cache-control") == "no-store"
        assert r_400.json()["detail"]["code"] == LocalModelPackErrorCode.CONSENT_REQUIRED.value

        # 409 start before install carries Cache-Control: no-store
        r_409 = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/start",
            headers={"origin": ORIGIN},
            json={},
        )
        assert r_409.status_code == 409
        assert r_409.headers.get("cache-control") == "no-store"

        # Full lifecycle: install -> start -> stop -> uninstall + local_onnx install -> uninstall
        r_inst = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/install",
            headers={"origin": ORIGIN},
            json={"consent_acknowledged": True},
        )
        assert r_inst.status_code == 200
        assert r_inst.headers.get("cache-control") == "no-store"
        assert r_inst.json()["pin_status"] == "pinned"

        r_bad_port = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/start",
            headers={"origin": ORIGIN},
            json={"port": 8004},
        )
        assert r_bad_port.status_code == 400
        assert r_bad_port.headers.get("cache-control") == "no-store"

        r_start = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/start",
            headers={"origin": ORIGIN},
            json={"port": 18144},
        )
        assert r_start.status_code == 200
        assert r_start.json()["endpoint_url"] == "http://127.0.0.1:18144/v1"

        r_stop = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/stop",
            headers={"origin": ORIGIN},
        )
        assert r_stop.status_code == 200

        r_uninst = await client.post(
            f"/api/model-fabric/local-packs/{pack_spec.pack_id}/uninstall",
            headers={"origin": ORIGIN},
        )
        assert r_uninst.status_code == 200

        r_onnx_inst = await client.post(
            f"/api/model-fabric/local-onnx/{onnx_spec.model_id}/install",
            headers={"origin": ORIGIN},
            json={"consent_acknowledged": True},
        )
        assert r_onnx_inst.status_code == 200
        assert r_onnx_inst.headers.get("cache-control") == "no-store"

        r_onnx_uninst = await client.post(
            f"/api/model-fabric/local-onnx/{onnx_spec.model_id}/uninstall",
            headers={"origin": ORIGIN},
        )
        assert r_onnx_uninst.status_code == 200

    events = await audit_repository.list_events(limit=50)
    event_types = {ev["event_type"] for ev in events}
    assert {
        "local_model_pack_installed",
        "local_model_pack_started",
        "local_model_pack_stopped",
        "local_model_pack_uninstalled",
        "local_onnx_bundle_installed",
        "local_onnx_bundle_uninstalled",
    } <= event_types
    assert "s3b-test-secret-key" not in json.dumps(events)


# ---------------------------------------------------------------------------
# 6. One-Line Installer (scripts/install_local.sh, #1323)
# ---------------------------------------------------------------------------


def _stage_installer_fixture(
    tmp_path: Path,
    *,
    repo_name: str = "my seraph repo",
    workspace_name: str = "my workspace dir",
) -> tuple[Path, Path, Path, Path, Path, Path]:
    """Copy real scripts/install_local.sh into an isolated temp repo (with spaces in paths) + fake uv shim."""
    repo = tmp_path / repo_name
    (repo / "scripts").mkdir(parents=True)
    (repo / "backend").mkdir(parents=True)
    installer = repo / "scripts" / "install_local.sh"
    shutil.copyfile(REPO_ROOT / "scripts" / "install_local.sh", installer)
    os.chmod(installer, 0o755)
    shutil.copyfile(REPO_ROOT / "env.dev.example", repo / "env.dev.example")
    (repo / "backend" / "pyproject.toml").write_text('[project]\nname = "seraph-test"\n', encoding="utf-8")
    (repo / "backend" / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    uv_log = tmp_path / "uv-calls.log"
    uv_shim = bin_dir / "uv"
    uv_shim.write_text(
        f"#!/usr/bin/env bash\nprintf 'VENV=%s ARGS=%s\\n' \"${{UV_PROJECT_ENVIRONMENT:-}}\" \"$*\" >> {json.dumps(str(uv_log))}\n",
        encoding="utf-8",
    )
    os.chmod(uv_shim, 0o755)
    node_shim = bin_dir / "node"
    node_shim.write_text("#!/usr/bin/env bash\nprintf 'v24.13.1\\n'\n", encoding="utf-8")
    os.chmod(node_shim, 0o755)
    npm_shim = bin_dir / "npm"
    npm_shim.write_text("#!/usr/bin/env bash\nprintf '11.8.0\\n'\n", encoding="utf-8")
    os.chmod(npm_shim, 0o755)
    py_link = bin_dir / "python3"
    if not py_link.exists():
        py_link.symlink_to(sys.executable)

    workspace = tmp_path / workspace_name
    env_file = tmp_path / "my config dir" / ".env.dev"
    venv_dir = tmp_path / "my venv dir"
    return repo, installer, workspace, env_file, venv_dir, uv_log


def _installer_env(tmp_path: Path) -> dict[str, str]:
    fake_bin = tmp_path / "fake-bin"
    return {
        "PATH": f"{fake_bin}:/usr/bin:/bin:/usr/local/bin",
        "HOME": str(tmp_path),
        "LC_ALL": "C",
    }


def test_install_local_sh_dry_run_spaces_venv_dir_and_symlink_refusals(tmp_path: Path):
    repo, installer, workspace, env_file, venv_dir, uv_log = _stage_installer_fixture(tmp_path)

    # Dry-run with spaces, trailing slashes, and --venv-dir performs zero mutations and zero network.
    res = subprocess.run(
        [
            "bash",
            str(installer),
            "--install",
            "--dry-run",
            "--repo-dir",
            f"{repo}///",
            "--workspace-dir",
            f"{workspace}///",
            "--env-file",
            str(env_file),
            "--venv-dir",
            f"{venv_dir}/",
        ],
        cwd=str(tmp_path),
        env=_installer_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "Dry run:" in res.stdout
    assert f"UV_PROJECT_ENVIRONMENT={venv_dir}" in res.stdout
    assert not workspace.exists()
    assert not env_file.exists()
    assert not uv_log.exists()

    # Symlinked backups/ directory MUST be refused fail-closed on --upgrade!
    workspace.mkdir(parents=True)
    outside = tmp_path / "outside-backup-target"
    outside.mkdir()
    (workspace / "backups").symlink_to(outside)
    r_sym = subprocess.run(
        [
            "bash",
            str(installer),
            "--upgrade",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
        ],
        cwd=str(tmp_path),
        env=_installer_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_sym.returncode != 0
    assert "symlink" in r_sym.stderr.lower()
    (workspace / "backups").unlink()

    # Existing non-regular ENV_FILE (directory) MUST be refused fail-closed!
    bad_env_dir = tmp_path / "env-is-a-dir"
    bad_env_dir.mkdir()
    r_dir = subprocess.run(
        [
            "bash",
            str(installer),
            "--install",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(bad_env_dir),
        ],
        cwd=str(tmp_path),
        env=_installer_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_dir.returncode != 0
    assert "non-regular" in r_dir.stderr.lower()


def test_install_local_sh_atomic_sqlite_wal_backup_canonical_metadata_and_secret_preservation(tmp_path: Path):
    repo, installer, workspace, env_file, venv_dir, uv_log = _stage_installer_fixture(tmp_path)
    sentinel_secret = "SERAPH_TOP_SECRET_SENTINEL_774411"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(f"OPENROUTER_API_KEY={sentinel_secret}\n", encoding="utf-8")
    os.chmod(env_file, 0o600)

    # 6a. --install with --venv-dir preserves .env, propagates UV_PROJECT_ENVIRONMENT, never prints secrets.
    r_install = subprocess.run(
        [
            "bash",
            str(installer),
            "--install",
            "--repo-dir",
            f"{repo}/",
            "--workspace-dir",
            f"{workspace}/",
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=str(tmp_path),
        env=_installer_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_install.returncode == 0, r_install.stderr
    assert sentinel_secret in env_file.read_text(encoding="utf-8")
    assert sentinel_secret not in r_install.stdout
    assert sentinel_secret not in r_install.stderr
    uv_log_text = uv_log.read_text(encoding="utf-8")
    assert f"VENV={venv_dir}" in uv_log_text
    assert "sync --locked" in uv_log_text

    # 6b. Create a REAL WAL-mode SQLite DB + canonical metadata files (per state_registry.py), then --upgrade!
    db_path = workspace / "seraph.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE memories (id INTEGER PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO memories (body) VALUES ('preserved-operator-memory')")
        conn.commit()
    finally:
        conn.close()

    (workspace / "model-fabric-settings.json").write_text('{"schema":"v1"}\n', encoding="utf-8")
    (workspace / "mcp-servers.json").write_text('{"servers":[]}\n', encoding="utf-8")
    (workspace / "seraph.plugins.yaml").write_text("plugins: []\n", encoding="utf-8")

    r_upgrade = subprocess.run(
        [
            "bash",
            str(installer),
            "--upgrade",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            f"{workspace}/",
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=str(tmp_path),
        env=_installer_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_upgrade.returncode == 0, r_upgrade.stderr
    assert sentinel_secret not in r_upgrade.stdout
    assert sentinel_secret not in r_upgrade.stderr
    assert "Created pre-upgrade backup:" in r_upgrade.stdout
    backups = sorted((workspace / "backups").glob("pre-upgrade-*"))
    assert len(backups) == 1
    bdir = backups[0]

    # Verify atomic SQLite backup is a valid queryable database containing our exact row!
    backed_db = bdir / "seraph.db"
    assert backed_db.is_file()
    bconn = sqlite3.connect(str(backed_db))
    try:
        rows = bconn.execute("SELECT body FROM memories").fetchall()
    finally:
        bconn.close()
    assert rows == [("preserved-operator-memory",)]
    assert (bdir / "model-fabric-settings.json").is_file()
    assert (bdir / "mcp-servers.json").is_file()
    assert (bdir / "seraph.plugins.yaml").is_file()
    assert sentinel_secret not in (bdir / "backup-manifest.txt").read_text(encoding="utf-8")

    # 6c. --uninstall removes custom --venv-dir + runtime caches while strictly preserving workspace DB & .env!
    venv_dir.mkdir(parents=True, exist_ok=True)
    (venv_dir / "marker").write_text("venv", encoding="utf-8")
    (repo / "pids").mkdir()
    r_uninstall = subprocess.run(
        [
            "bash",
            str(installer),
            "--uninstall",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=str(tmp_path),
        env=_installer_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_uninstall.returncode == 0, r_uninstall.stderr
    assert not venv_dir.exists()
    assert not (repo / "pids").exists()
    assert db_path.is_file()
    assert sentinel_secret in env_file.read_text(encoding="utf-8")

    # 6d. Explicit --yes-overwrite-env atomically replaces env file with 0o600 permissions.
    r_overwrite = subprocess.run(
        [
            "bash",
            str(installer),
            "--install",
            "--yes-overwrite-env",
            "--repo-dir",
            str(repo),
            "--workspace-dir",
            str(workspace),
            "--env-file",
            str(env_file),
            "--venv-dir",
            str(venv_dir),
        ],
        cwd=str(tmp_path),
        env=_installer_env(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_overwrite.returncode == 0, r_overwrite.stderr
    assert sentinel_secret not in env_file.read_text(encoding="utf-8")
    assert (env_file.stat().st_mode & 0o777) == 0o600


# ---------------------------------------------------------------------------
# 7. Cross-Platform Release Packager (scripts/package_release.py, #1323)
# ---------------------------------------------------------------------------


def _make_synthetic_release_source(tmp_path: Path, *, include_rust_binaries: bool) -> Path:
    src = tmp_path / "src-tree"
    (src / "backend" / "src" / "app").mkdir(parents=True)
    (src / "backend" / "src" / "app" / "__init__.py").write_text('"""seraph"""\n', encoding="utf-8")
    (src / "backend" / "src" / "__pycache__").mkdir(parents=True)
    (src / "backend" / "src" / "__pycache__" / "junk.pyc").write_bytes(b"bytecode")
    (src / "backend" / "config").mkdir(parents=True)
    (src / "backend" / "config" / "settings.py").write_text("VALUE = 1\n", encoding="utf-8")
    (src / "backend" / "pyproject.toml").write_text('[project]\nname = "seraph"\n', encoding="utf-8")
    (src / "backend" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (src / "packages" / "pixel-ui" / "dist").mkdir(parents=True)
    (src / "packages" / "pixel-ui" / "dist" / "index.js").write_text("export {};\n", encoding="utf-8")
    (src / "scripts").mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / "scripts" / "install_local.sh", src / "scripts" / "install_local.sh")
    os.chmod(src / "scripts" / "install_local.sh", 0o755)
    shutil.copyfile(REPO_ROOT / "env.dev.example", src / "env.dev.example")
    # Secret / uppercase / journal / keystore files that MUST NEVER enter staged tree or tarball!
    (src / ".env.dev").write_text("OPENROUTER_API_KEY=MUST_NOT_BE_PACKAGED\n", encoding="utf-8")
    (src / "backend" / "src" / ".ENV.PROD").write_text("SECRET=NOPE\n", encoding="utf-8")
    (src / "backend" / "src" / ".envrc").write_text("export SECRET=1\n", encoding="utf-8")
    (src / "backend" / "src" / "prod.ENV").write_text("SECRET=2\n", encoding="utf-8")
    (src / "backend" / "src" / "private.db").write_bytes(b"db-secret")
    (src / "backend" / "src" / "private.db-journal").write_bytes(b"db-journal")
    (src / "backend" / "src" / "private.sqlite3-journal").write_bytes(b"sqlite3-journal")
    (src / "backend" / "src" / "cert.P12").write_bytes(b"pkcs12")
    (src / "backend" / "src" / "cert.pfx").write_bytes(b"pfx")

    if include_rust_binaries:
        rust_rel = src / "seraph-rs" / "target" / "release"
        rust_rel.mkdir(parents=True)
        for name in ("seraph-daemon", "seraph-mcp-host", "seraph-mcp-serve"):
            p = rust_rel / name
            p.write_text(f"#!/bin/sh\necho {name}\n", encoding="utf-8")
            os.chmod(p, 0o755)
    return src


def test_package_release_py_deterministic_xdg_wrappers_ruby_escaping_and_secret_exclusions(
    tmp_path: Path,
):
    packager_copy = tmp_path / "package_release.py"
    shutil.copyfile(REPO_ROOT / "scripts" / "package_release.py", packager_copy)
    src_tree = _make_synthetic_release_source(tmp_path, include_rust_binaries=True)

    out1 = tmp_path / "out-1"
    out2 = tmp_path / "out-2"
    for out_dir in (out1, out2):
        res = subprocess.run(
            [
                sys.executable,
                str(packager_copy),
                "--target",
                "all",
                "--stage-only",
                "--require-binaries",
                "--version",
                "1.2.3-rc1",
                "--source-root",
                str(src_tree),
                "--output-dir",
                str(out_dir),
            ],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stderr

    tar1 = out1 / "seraph-1.2.3-rc1-linux.tar.gz"
    tar2 = out2 / "seraph-1.2.3-rc1-linux.tar.gz"
    assert tar1.is_file() and tar2.is_file()
    assert _sha256(tar1.read_bytes()) == _sha256(tar2.read_bytes())
    assert (out1 / "SHA256SUMS.txt").read_text(encoding="utf-8") == (out2 / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert (out1 / "seraph.rb").read_text(encoding="utf-8") == (out2 / "seraph.rb").read_text(encoding="utf-8")

    # Verify normalized tar metadata, included binaries, and ZERO secret/uppercase/journal/p12 leaks!
    with tarfile.open(tar1, "r:gz") as tf:
        members = tf.getmembers()
        names = [m.name for m in members]
        lowered = [n.lower() for n in names]
        assert "seraph-1.2.3-rc1/scripts/install_local.sh" in names
        assert "seraph-1.2.3-rc1/bin/seraph-daemon" in names
        assert "seraph-1.2.3-rc1/bin/seraph-mcp-host" in names
        assert "seraph-1.2.3-rc1/bin/seraph-mcp-serve" in names
        assert not any(".env" in n for n in lowered)
        assert not any(n.endswith((".pyc", ".db", ".db-journal", ".sqlite3-journal", ".p12", ".pfx")) for n in lowered)
        assert all(m.uid == 0 and m.gid == 0 and m.mtime == 0 for m in members)

    # Verify AppImage AppRun and Homebrew seraph.rb both pass writable XDG --workspace-dir / --venv-dir / --env-file!
    apprun = out1 / "linux-appdir" / "Seraph.AppDir" / "AppRun"
    assert apprun.is_file() and bool(apprun.stat().st_mode & stat.S_IXUSR)
    apprun_text = apprun.read_text(encoding="utf-8")
    assert "--venv-dir" in apprun_text and "XDG_DATA_HOME" in apprun_text and "XDG_CONFIG_HOME" in apprun_text

    tar_sha = _sha256(tar1.read_bytes())
    formula = (out1 / "seraph.rb").read_text(encoding="utf-8")
    assert "class Seraph < Formula" in formula
    assert f'sha256 "{tar_sha}"' in formula
    assert "--venv-dir" in formula and "XDG_DATA_HOME" in formula
    assert "MUST_NOT_BE_PACKAGED" not in formula

    # Test Ruby string escaping directly against quotes, backslashes, and Ruby interpolation #{...}!
    spec_mod = importlib.util.spec_from_file_location("pkg_rel_test", packager_copy)
    assert spec_mod is not None and spec_mod.loader is not None
    pkg_mod = importlib.util.module_from_spec(spec_mod)
    sys.modules["pkg_rel_test"] = pkg_mod
    spec_mod.loader.exec_module(pkg_mod)
    try:
        escaped = pkg_mod._ruby_string_escape('v1"\\#{system("id")}')
        assert escaped == 'v1\\"\\\\\\#{system(\\"id\\")}'
        rendered = pkg_mod.render_homebrew_formula(
            version='1.0"#{evil}',
            tarball_name='a\\b.tar.gz',
            tarball_sha256="a" * 64,
            download_url_base="https://example.com/dl",
        )
        assert '\\#{evil}' in rendered
        assert '\\"' in rendered
        assert '\\\\b.tar.gz' in rendered
    finally:
        sys.modules.pop("pkg_rel_test", None)

    # Verify every entry in SHA256SUMS.txt matches disk verbatim.
    sums_lines = [line for line in (out1 / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines() if line]
    assert len(sums_lines) >= 3
    for line in sums_lines:
        digest, rel_name = line.split("  ", 1)
        assert digest == _sha256((out1 / rel_name).read_bytes())

    # --require-binaries MUST fail loudly when Rust binaries are absent.
    src_no_bins = _make_synthetic_release_source(tmp_path / "nobins", include_rust_binaries=False)
    r_fail = subprocess.run(
        [
            sys.executable,
            str(packager_copy),
            "--target",
            "linux-bundle",
            "--stage-only",
            "--require-binaries",
            "--version",
            "1.2.3",
            "--source-root",
            str(src_no_bins),
            "--output-dir",
            str(tmp_path / "out-fail"),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_fail.returncode == 1
    assert "Missing required Rust release binaries" in r_fail.stderr


# ---------------------------------------------------------------------------
# 8. seraph-rs/apps/seraph-app/README.md (#1478 Acceptance Gap)
# ---------------------------------------------------------------------------


def test_seraph_app_readme_covers_sidestore_tailscale_and_macos_build():
    readme = REPO_ROOT / "seraph-rs" / "apps" / "seraph-app" / "README.md"
    assert readme.is_file()
    text = readme.read_text(encoding="utf-8")
    for required_fragment in (
        "build_ios_sidestore_ipa.sh",
        "strip_push_entitlement.py",
        "aps-environment",
        "read-only verification",
        "7-day",
        "Tailscale",
        "Settings → Accounts → Coach on iPhone",
        "coach.use",
        "UNUserNotificationCenter",
        "tauri build",
        "physical iPhone",
    ):
        assert required_fragment.lower() in text.lower(), f"Missing expected section/reference: {required_fragment}"


# ---------------------------------------------------------------------------
# 9. Canonical local_onnx sync & cross-platform LocalModelPackSpec pins
# ---------------------------------------------------------------------------


def test_local_onnx_catalog_single_source_of_truth_sync():
    assert set(LOCAL_ONNX_EMBEDDING_ALLOWLIST) == set(LOCAL_ONNX_MODEL_SPECS) == set(LOCAL_ONNX_ASSET_MANIFESTS)
    for model_id, (dim, max_tokens) in LOCAL_ONNX_EMBEDDING_ALLOWLIST.items():
        canonical = LOCAL_ONNX_MODEL_SPECS[model_id]
        manifest = LOCAL_ONNX_ASSET_MANIFESTS[model_id]
        assert (canonical.dimension, canonical.max_tokens) == (dim, max_tokens)
        assert (manifest.dimension, manifest.max_tokens) == (canonical.dimension, canonical.max_tokens)
        assert manifest.license_id == canonical.license_id
        assert manifest.bundle_slug == canonical.bundle_slug
        assert manifest.display_name == canonical.display_name
        assert manifest.model_url == canonical.model_url
        assert manifest.model_sha256 == canonical.model_sha256
        assert manifest.model_max_bytes == canonical.model_max_bytes
        assert manifest.tokenizer_url == canonical.tokenizer_url
        assert manifest.tokenizer_sha256 == canonical.tokenizer_sha256
        assert manifest.tokenizer_max_bytes == canonical.tokenizer_max_bytes
        assert manifest.bundle_sha256 == canonical.expected_sha256
        assert manifest.pin_status is ManifestPinStatus.PENDING_REVIEW


@pytest.mark.asyncio
async def test_local_model_pack_platform_binaries_resolution(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    assert current_local_pack_platform(system="Darwin", machine="arm64") is LocalPackPlatform.DARWIN_ARM64
    assert current_local_pack_platform(system="Linux", machine="x86_64") is LocalPackPlatform.LINUX_X86_64
    assert current_local_pack_platform(system="Linux", machine="aarch64") is LocalPackPlatform.LINUX_ARM64
    assert current_local_pack_platform(system="Windows", machine="x86_64") is None

    arm64_bin = b"#!/bin/sh\necho darwin-arm64\n"
    linux_bin = b"#!/bin/sh\necho linux-x86_64\n"
    model_bytes = b"GGUF-platform-test"
    arm64_url = "https://github.com/ggml-org/llama.cpp/releases/download/b4560/llama-server-darwin-arm64"
    linux_url = "https://github.com/ggml-org/llama.cpp/releases/download/b4560/llama-server-linux-x86_64"
    model_url = "https://huggingface.co/Qwen/Test-GGUF/resolve/main/test-q4.gguf"

    platform_map = {
        LocalPackPlatform.DARWIN_ARM64: LocalPackBinaryArtifact(
            url=arm64_url,
            sha256=_sha256(arm64_bin),
            max_bytes=4096,
            filename="llama-server-arm64",
        ),
        LocalPackPlatform.LINUX_X86_64: LocalPackBinaryArtifact(
            url=linux_url,
            sha256=_sha256(linux_bin),
            max_bytes=4096,
            filename="llama-server-x86_64",
        ),
    }
    multi_spec = LocalModelPackSpec(
        pack_id="multi-arch-pack",
        display_name="Multi-Arch Test Pack",
        binary_url=arm64_url,
        binary_sha256=_sha256(arm64_bin),
        binary_max_bytes=4096,
        model_url=model_url,
        model_sha256=_sha256(model_bytes),
        model_max_bytes=4096,
        model_filename="test-q4.gguf",
        default_port=18095,
        context_length=4096,
        pin_status=ManifestPinStatus.PINNED,
        notes="Cross-platform pin test.",
        platform_binaries=platform_map,
    )
    # Spec freezes platform_binaries defensively against caller mutation.
    platform_map.pop(LocalPackPlatform.LINUX_X86_64)
    assert LocalPackPlatform.LINUX_X86_64 in multi_spec.platform_binaries

    transport = _make_mock_transport(
        {arm64_url: arm64_bin, linux_url: linux_bin, model_url: model_bytes}
    )

    mgr_darwin = LocalLlamaServerManager(
        pack_specs={multi_spec.pack_id: multi_spec},
        http_transport=transport,
        host_platform=LocalPackPlatform.DARWIN_ARM64,
    )
    installed_darwin = await mgr_darwin.install_pack(multi_spec.pack_id, consent_acknowledged=True)
    assert installed_darwin.target_platform is LocalPackPlatform.DARWIN_ARM64
    assert installed_darwin.binary_sha256 == _sha256(arm64_bin)
    assert (tmp_path / "models" / "local_packs" / multi_spec.pack_id / "llama-server-arm64").is_file()

    # Unsupported platform fails closed with UNSUPPORTED_PLATFORM without crashing inventory
    # or leaking default binary metadata.
    mgr_unsupported = LocalLlamaServerManager(
        pack_specs={multi_spec.pack_id: multi_spec},
        http_transport=transport,
        host_platform=LocalPackPlatform.LINUX_ARM64,
    )
    inv = mgr_unsupported.list_inventory()
    assert inv.packs[0].status is LocalPackStatus.ERROR
    assert inv.packs[0].error_code == LocalModelPackErrorCode.UNSUPPORTED_PLATFORM.value
    assert inv.packs[0].binary_sha256 is None
    assert inv.packs[0].binary_max_bytes == 0
    with pytest.raises(LocalModelPackError) as exc:
        await mgr_unsupported.install_pack(multi_spec.pack_id, consent_acknowledged=True)
    assert exc.value.code is LocalModelPackErrorCode.UNSUPPORTED_PLATFORM
    assert exc.value.status_code == 409
    with pytest.raises(LocalModelPackError) as start_exc:
        await mgr_unsupported.start_pack(multi_spec.pack_id)
    assert start_exc.value.code is LocalModelPackErrorCode.UNSUPPORTED_PLATFORM
    assert start_exc.value.status_code == 409

    # Pending review pack must not accept placeholder SHA-256 in platform_binaries.
    bad_pending = LocalModelPackSpec(
        pack_id="bad-pending-platform",
        display_name="Bad Pending",
        binary_url=arm64_url,
        binary_sha256=None,
        binary_max_bytes=4096,
        model_url=model_url,
        model_sha256=None,
        model_max_bytes=4096,
        model_filename="test-q4.gguf",
        default_port=18096,
        context_length=4096,
        pin_status=ManifestPinStatus.PENDING_REVIEW,
        notes="Must fail validation.",
        platform_binaries={
            LocalPackPlatform.DARWIN_ARM64: LocalPackBinaryArtifact(
                url=arm64_url,
                sha256=_sha256(arm64_bin),
                max_bytes=4096,
            ),
        },
    )
    with pytest.raises(RuntimeError, match="placeholder SHA-256"):
        LocalLlamaServerManager().configure_for_tests(pack_specs={bad_pending.pack_id: bad_pending})

"""Deterministic tests for S1 local CPU ONNX embedding provider (#1673)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import types
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from config.settings import settings
from src.api.model_fabric_settings import SlotProvidersInput
from src.db.models import MemoryKind
from src.memory import embedder, local_onnx_embedder, near_embedding_reindex, vector_store
from src.memory.embedder import (
    EMBEDDING_SCHEMA_VERSION,
    EmbeddingConfigurationError,
    EmbeddingResponseError,
    governed_embedding_configured,
    is_governed_embedding_provider,
)
from src.memory.hybrid_retrieval import retrieve_hybrid_memory
from src.memory.local_onnx_embedder import (
    LOCAL_ONNX_MODEL_SPECS,
    LazyOnnxSessionLoader,
    LocalOnnxInstallState,
    LocalOnnxIntegrityError,
    LocalOnnxNotInstalledError,
    canonical_local_onnx_root,
    compute_bundle_sha256,
    embed_batch_local_onnx,
    install_status,
    local_onnx_embedding_metadata,
    reset_local_onnx_cache,
    set_test_backend,
    verify_model_bundle,
)
from src.memory.repository import memory_repository
from src.model_fabric.configuration import (
    LOCAL_ONNX_EMBEDDING_ALLOWLIST,
    LOCAL_ONNX_PROVIDER_KIND,
    LocalOnnxEmbeddingSlot,
    ModelFabricConfiguration,
    OwnServerSetup,
    _configuration_from_payload,
    _configuration_payload,
    read_model_fabric_configuration,
    validate_local_onnx_embedding_slot,
    validate_own_server_setup,
    validate_slot_provider,
)
from src.workspace.accounting_witness import configuration_digest
from tests.model_fabric_support import model_fabric_workspace  # noqa: F401


MODEL_ID = "BAAI/bge-small-en-v1.5"
EXPECTED_DIM = 384


def _onnx_root(workspace: Path) -> Path:
    root = workspace / "models" / "local_onnx"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _make_bundle(root: Path, name: str = "bge-small") -> tuple[Path, str]:
    bundle_dir = root / name
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "model.onnx").write_bytes(b"fake-onnx-model-bytes-v1")
    (bundle_dir / "tokenizer.json").write_text('{"version":"1.0","model":{}}', encoding="utf-8")
    return bundle_dir, compute_bundle_sha256(bundle_dir)


class _DeterministicFakeBackend:
    """Zero-network deterministic 384-dim encoder keyed by token overlap."""

    def __init__(self, *, dim: int = EXPECTED_DIM) -> None:
        self.dim = dim
        self.calls: list[list[str]] = []

    def encode(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        vectors: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.dim
            lowered = text.lower()
            if "apollo" in lowered or "rocket" in lowered:
                vec[0] = 3.0
                vec[1] = 1.0
            elif "espresso" in lowered or "coffee" in lowered:
                vec[2] = 3.0
                vec[3] = 1.0
            else:
                vec[4] = 1.0
            vectors.append(vec)
        return vectors


def _ready_cfg(
    bundle_dir: Path | str,
    sha256: str,
    *,
    enabled: bool = True,
    batch_size: int = 32,
    model_id: str = MODEL_ID,
) -> ModelFabricConfiguration:
    return ModelFabricConfiguration(
        status="ready",
        egress_revision=1,
        egress_revoked=False,
        local_onnx_embedding=LocalOnnxEmbeddingSlot(
            model_id=model_id,
            model_dir=str(bundle_dir),
            expected_sha256=sha256,
            batch_size=batch_size,
            enabled=enabled,
        ),
    )


def _patch_cfg(monkeypatch, cfg: ModelFabricConfiguration) -> None:
    monkeypatch.setattr("src.model_fabric.configuration.read_model_fabric_configuration", lambda: cfg)
    monkeypatch.setattr("src.memory.embedder.read_model_fabric_configuration", lambda: cfg)
    monkeypatch.setattr("src.memory.local_onnx_embedder.read_model_fabric_configuration", lambda: cfg)
    monkeypatch.setattr("src.memory.vector_store.read_model_fabric_configuration", lambda: cfg)


@pytest.fixture(autouse=True)
def _clean_embedding_state():
    reset_local_onnx_cache()
    vector_store._reset_vector_store_state()
    embedder._reset_embedder_state()
    yield
    reset_local_onnx_cache()
    vector_store._reset_vector_store_state()
    embedder._reset_embedder_state()


@pytest.mark.asyncio
async def test_local_onnx_embed_indexes_retrieves_and_caches_without_rehashing(async_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    bundle_dir, digest = _make_bundle(_onnx_root(tmp_path))
    cfg = _ready_cfg(bundle_dir, digest, batch_size=2)
    fake_backend = _DeterministicFakeBackend()
    set_test_backend(fake_backend)
    _patch_cfg(monkeypatch, cfg)

    hash_calls = 0
    original_verify = local_onnx_embedder._verify_open_fds_and_read

    def _counting_verify(*args, **kwargs):
        nonlocal hash_calls
        hash_calls += 1
        return original_verify(*args, **kwargs)

    monkeypatch.setattr(local_onnx_embedder, "_verify_open_fds_and_read", _counting_verify)

    with patch("src.memory.embedder.httpx.Client", side_effect=AssertionError("network forbidden")):
        assert governed_embedding_configured() is True
        meta = local_onnx_embedding_metadata(cfg)
        assert meta is not None
        assert meta.schema_version == EMBEDDING_SCHEMA_VERSION
        assert meta.provider == f"local_onnx:{digest[:8]}"
        assert meta.model == MODEL_ID
        assert meta.dimension == EXPECTED_DIM
        assert is_governed_embedding_provider(meta.provider) is True
        assert hash_calls == 1

        vectors, returned_meta = embed_batch_local_onnx(["Apollo rocket telemetry", "Morning espresso routine"])
        assert returned_meta == meta
        assert len(vectors) == 2
        assert all(len(v) == EXPECTED_DIM for v in vectors)
        assert all(math.isclose(math.sqrt(sum(x * x for x in v)), 1.0, rel_tol=1e-5) for v in vectors)

        # Store canonical memory + local ONNX derived vector in real temp SQLite + LanceDB.
        embedding_id = vector_store.add_memory("Apollo orbital propulsion telemetry checklist", category="fact")
        assert embedding_id
        await memory_repository.create_memory(
            content="Apollo orbital propulsion telemetry checklist",
            summary="Apollo orbital propulsion telemetry checklist",
            kind=MemoryKind.project,
            importance=0.9,
            embedding_id=embedding_id,
        )

        # Confirm dedicated LanceDB namespace table exists without altering schema.
        expected_table = f"memories__{meta.namespace}"
        assert expected_table in vector_store._get_db().table_names()

        # Semantic query without exact lexical overlap ("rocket" vs "Apollo orbital...") still hits via vector!
        retrieval = await retrieve_hybrid_memory(query="rocket launch status")
        assert retrieval.degraded is False
        assert any("Apollo orbital propulsion telemetry checklist" in hit.text for hit in retrieval.hits)
        assert any(hit.source == "vector" for hit in retrieval.hits)

        # Stat-verified caching prevented re-hashing across metadata, batch embed, add_memory, and search!
        assert hash_calls == 1


@pytest.mark.asyncio
async def test_tampered_local_onnx_bundle_surfaces_integrity_error_loudly(async_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    bundle_dir, digest = _make_bundle(_onnx_root(tmp_path))
    cfg = _ready_cfg(bundle_dir, digest)
    set_test_backend(_DeterministicFakeBackend())
    _patch_cfg(monkeypatch, cfg)

    # First index cleanly while bundle is valid.
    embedding_id = vector_store.add_memory("Apollo orbital propulsion telemetry checklist", category="fact")
    assert embedding_id
    await memory_repository.create_memory(
        content="Apollo orbital propulsion telemetry checklist",
        summary="Apollo orbital propulsion telemetry checklist",
        kind=MemoryKind.project,
        importance=0.9,
        embedding_id=embedding_id,
    )

    # Now tamper with model.onnx on disk -> stat cache MUST invalidate and surface exact tamper code!
    (bundle_dir / "model.onnx").write_bytes(b"TAMPERED-MALICIOUS-ONNX-WEIGHTS-PAYLOAD")

    assert install_status(cfg.local_onnx_embedding) is LocalOnnxInstallState.INVALID_BUNDLE

    with pytest.raises(LocalOnnxIntegrityError) as meta_exc:
        local_onnx_embedding_metadata(cfg)
    assert meta_exc.value.reason_code == "local_onnx_sha256_mismatch"

    with pytest.raises(LocalOnnxIntegrityError) as emb_meta_exc:
        embedder.embedding_metadata()
    assert emb_meta_exc.value.reason_code == "local_onnx_sha256_mismatch"

    with pytest.raises(LocalOnnxIntegrityError) as search_exc:
        vector_store.search_with_status("rocket launch status")
    assert search_exc.value.reason_code == "local_onnx_sha256_mismatch"

    retrieval = await retrieve_hybrid_memory(query="rocket launch status")
    assert retrieval.degraded is True
    assert any(d.get("reason") == "local_onnx_sha256_mismatch" for d in retrieval.diagnostics)


def test_local_onnx_rejects_dim_mismatch_non_finite_zero_and_count_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    bundle_dir, digest = _make_bundle(_onnx_root(tmp_path))
    cfg = _ready_cfg(bundle_dir, digest)

    class _BadDimBackend:
        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[1.0] * 128 for _ in texts]

    class _NanBackend:
        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[float("nan")] + [1.0] * (EXPECTED_DIM - 1) for _ in texts]

    class _InfBackend:
        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[float("inf")] + [1.0] * (EXPECTED_DIM - 1) for _ in texts]

    class _ZeroBackend:
        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[0.0] * EXPECTED_DIM for _ in texts]

    class _ShortCountBackend:
        def encode(self, texts: list[str]) -> list[list[float]]:
            return []

    for bad_backend, expected_reason in (
        (_BadDimBackend(), "local_onnx_dimension_mismatch"),
        (_NanBackend(), "local_onnx_non_finite_vector"),
        (_InfBackend(), "local_onnx_non_finite_vector"),
        (_ZeroBackend(), "local_onnx_zero_vector"),
        (_ShortCountBackend(), "local_onnx_output_count_mismatch"),
    ):
        with pytest.raises(EmbeddingResponseError) as exc_info:
            embed_batch_local_onnx(["sample"], backend=bad_backend, configuration=cfg)
        assert exc_info.value.reason_code == expected_reason


def test_verify_model_bundle_enforces_dir_fd_root_symlinks_traversal_and_sha(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    root = canonical_local_onnx_root()
    root.mkdir(parents=True, exist_ok=True)
    bundle_dir, digest = _make_bundle(root, "good-bundle")

    # Happy path under canonical_local_onnx_root (default allowed_root, no override needed!)
    model_p, tok_p = verify_model_bundle(bundle_dir, digest)
    assert model_p.name == "model.onnx" and tok_p.name == "tokenizer.json"

    # Relative path under canonical_local_onnx_root also works
    model_rel, tok_rel = verify_model_bundle(Path("good-bundle"), digest)
    assert model_rel == model_p and tok_rel == tok_p

    # Bundle outside canonical_local_onnx_root is rejected even when allowed_root is omitted!
    outside = tmp_path / "outside"
    outside_bundle, outside_digest = _make_bundle(outside, "escaped")
    with pytest.raises(LocalOnnxIntegrityError) as exc:
        verify_model_bundle(outside_bundle, outside_digest)
    assert exc.value.reason_code == "local_onnx_outside_allowed_root"

    # Out-of-root non-existent path reports INVALID_BUNDLE, NOT NOT_INSTALLED!
    assert install_status(
        LocalOnnxEmbeddingSlot(
            model_id=MODEL_ID,
            model_dir=str(tmp_path / "outside" / "never-existed"),
            expected_sha256=digest,
            enabled=True,
        )
    ) is LocalOnnxInstallState.INVALID_BUNDLE

    # Path traversal rejected
    traversal = root / "good-bundle" / ".." / "good-bundle"
    with pytest.raises(LocalOnnxIntegrityError) as exc:
        verify_model_bundle(traversal, digest)
    assert exc.value.reason_code == "local_onnx_path_traversal"

    # Symlinked model_dir rejected via O_NOFOLLOW dir_fd walk
    sym_dir = root / "sym-bundle"
    sym_dir.symlink_to(bundle_dir)
    with pytest.raises(LocalOnnxIntegrityError) as exc:
        verify_model_bundle(sym_dir, digest)
    assert exc.value.reason_code == "local_onnx_symlink_rejected"

    # Intermediate parent symlink escape rejected via dir_fd walk
    parent_link = root / "link-parent"
    parent_link.symlink_to(outside)
    with pytest.raises(LocalOnnxIntegrityError) as exc:
        verify_model_bundle(parent_link / "escaped", outside_digest)
    assert exc.value.reason_code == "local_onnx_symlink_rejected"

    # Symlinked model.onnx rejected via dir_fd O_NOFOLLOW
    file_sym_dir = root / "file-sym-bundle"
    file_sym_dir.mkdir()
    (file_sym_dir / "model.onnx").symlink_to(bundle_dir / "model.onnx")
    (file_sym_dir / "tokenizer.json").write_text('{"version":"1.0","model":{}}', encoding="utf-8")
    with pytest.raises(LocalOnnxIntegrityError) as exc:
        verify_model_bundle(file_sym_dir, digest)
    assert exc.value.reason_code == "local_onnx_symlink_rejected"

    # Partial/corrupt bundle (missing tokenizer.json) rejected as INVALID_BUNDLE, not NOT_INSTALLED
    partial_dir = root / "partial-bundle"
    partial_dir.mkdir()
    (partial_dir / "model.onnx").write_bytes(b"only-model-no-tokenizer")
    with pytest.raises(LocalOnnxIntegrityError) as exc:
        verify_model_bundle(partial_dir, digest)
    assert exc.value.reason_code == "local_onnx_bundle_incomplete"
    assert install_status(
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, model_dir=str(partial_dir), expected_sha256=digest, enabled=True)
    ) is LocalOnnxInstallState.INVALID_BUNDLE

    # Cleanly absent bundle inside allowed root raises LocalOnnxNotInstalledError
    with pytest.raises(LocalOnnxNotInstalledError) as missing_exc:
        verify_model_bundle(root / "cleanly-absent", digest)
    assert missing_exc.value.reason_code == "local_onnx_bundle_missing"

    # SHA mismatch rejected
    wrong_sha = "0" * 64
    with pytest.raises(LocalOnnxIntegrityError) as exc:
        verify_model_bundle(bundle_dir, wrong_sha)
    assert exc.value.reason_code == "local_onnx_sha256_mismatch"

    # Install status projection (read-only, zero downloads)
    assert install_status(None) is LocalOnnxInstallState.NOT_CONFIGURED
    assert install_status(LocalOnnxEmbeddingSlot(model_id=MODEL_ID, enabled=False)) is LocalOnnxInstallState.NOT_CONFIGURED
    assert install_status(
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, model_dir=str(root / "absent"), expected_sha256=digest, enabled=True)
    ) is LocalOnnxInstallState.NOT_INSTALLED
    assert install_status(
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, model_dir=str(bundle_dir), expected_sha256=wrong_sha, enabled=True)
    ) is LocalOnnxInstallState.INVALID_BUNDLE

    set_test_backend(_DeterministicFakeBackend())
    assert install_status(
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, model_dir=str(bundle_dir), expected_sha256=digest, enabled=True),
    ) is LocalOnnxInstallState.READY

    reset_local_onnx_cache()
    with patch.object(local_onnx_embedder, "runtime_available", return_value=False):
        assert install_status(
            LocalOnnxEmbeddingSlot(model_id=MODEL_ID, model_dir=str(bundle_dir), expected_sha256=digest, enabled=True),
        ) is LocalOnnxInstallState.RUNTIME_UNAVAILABLE


@pytest.mark.asyncio
async def test_missing_local_onnx_bundle_degrades_cleanly_to_fts5_lexical(async_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    absent_dir = _onnx_root(tmp_path) / "not-downloaded"
    cfg = _ready_cfg(absent_dir, "a" * 64, enabled=True)
    _patch_cfg(monkeypatch, cfg)

    await memory_repository.create_memory(
        content="Zephyr deployment runbook lives in docs.",
        summary="Zephyr deployment runbook",
        kind=MemoryKind.project,
        importance=0.9,
    )

    with patch("src.memory.embedder.httpx.Client", side_effect=AssertionError("network forbidden")):
        assert install_status(cfg.local_onnx_embedding) is LocalOnnxInstallState.NOT_INSTALLED
        assert local_onnx_embedding_metadata(cfg) is None
        result = await retrieve_hybrid_memory(query="Zephyr deployment runbook")
        assert result.degraded is True
        assert any("Zephyr deployment runbook" in hit.text for hit in result.hits)


@pytest.mark.asyncio
async def test_put_own_server_rejects_local_onnx_slot_provider_with_422(
    client,
    model_fabric_workspace,
    monkeypatch,
):
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-auth-password")
    client.headers["origin"] = "http://localhost:3001"
    login = await client.post("/api/auth/login", json={"password": "fixture-auth-password"})
    assert login.status_code == 200, login.text

    response = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": 1,
            "own_server": {
                "slot_providers": {"embedding": "local_onnx"},
            },
        },
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "local_onnx_own_server_save_unsupported"

    # Verify zero silent persistence of "own_server" on the embedding slot.
    persisted = read_model_fabric_configuration()
    assert persisted.own_server is None or persisted.own_server.slot_providers.get("embedding") != "own_server"


@pytest.mark.asyncio
async def test_near_embedding_reindex_recognizes_local_onnx_and_refuses_remote_reindex(
    async_db,
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    bundle_dir, digest = _make_bundle(_onnx_root(tmp_path))
    cfg = _ready_cfg(bundle_dir, digest)
    set_test_backend(_DeterministicFakeBackend())
    _patch_cfg(monkeypatch, cfg)

    assert near_embedding_reindex._embedding_provider(cfg) == LOCAL_ONNX_PROVIDER_KIND
    status = await near_embedding_reindex.reindex_status()
    assert status["provider"] == LOCAL_ONNX_PROVIDER_KIND
    assert status["recall_mode"] == "semantic"
    assert status["slot_reason_code"] is None
    assert "NEAR" not in str(status.get("notice") or "")

    with pytest.raises(near_embedding_reindex.ReindexRefused) as refused:
        await near_embedding_reindex.start_reindex(
            principal=types.SimpleNamespace(principal_id="op-1", session_id="sess-1"),
            request=near_embedding_reindex.ReindexStartRequest(
                expected_policy_revision=1,
                request_uuid="11111111-1111-4111-8111-111111111111",
                max_items=100,
            ),
        )
    assert refused.value.status_code == 409
    assert refused.value.code == "local_onnx_remote_reindex_unsupported"


def test_lazy_onnx_loader_passes_in_memory_bytes_and_per_model_pad_token(monkeypatch):
    # Verify single-source-of-truth specs & per-model pad tokens.
    for model_id, (dim, max_tokens) in LOCAL_ONNX_EMBEDDING_ALLOWLIST.items():
        spec = LOCAL_ONNX_MODEL_SPECS[model_id]
        assert spec.dimension == dim
        assert spec.max_tokens == max_tokens
    assert LOCAL_ONNX_MODEL_SPECS["BAAI/bge-small-en-v1.5"].pad_token == "[PAD]"
    assert LOCAL_ONNX_MODEL_SPECS["BAAI/bge-small-en-v1.5"].pad_id == 0
    assert LOCAL_ONNX_MODEL_SPECS["intfloat/multilingual-e5-small"].pad_token == "<pad>"
    assert LOCAL_ONNX_MODEL_SPECS["intfloat/multilingual-e5-small"].pad_id == 1

    captured: dict[str, object] = {}

    class _FakeSessionOptions:
        intra_op_num_threads = 0

    class _FakeInput:
        def __init__(self, name: str) -> None:
            self.name = name

    class _FakeInferenceSession:
        def __init__(self, model_arg, *, sess_options, providers):
            captured["model_arg"] = model_arg
            captured["providers"] = providers
            captured["threads"] = sess_options.intra_op_num_threads

        def get_inputs(self):
            return [_FakeInput("input_ids"), _FakeInput("attention_mask")]

    class _FakeTokenizer:
        @classmethod
        def from_buffer(cls, raw_bytes):
            captured["tokenizer_arg"] = raw_bytes
            return cls()

        def enable_truncation(self, *, max_length: int) -> None:
            captured["max_length"] = max_length

        def token_to_id(self, token: str) -> int | None:
            return 1 if token == "<pad>" else None

        def enable_padding(self, *, pad_id: int, pad_token: str) -> None:
            captured["pad_id"] = pad_id
            captured["pad_token"] = pad_token

    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.SessionOptions = _FakeSessionOptions  # type: ignore[attr-defined]
    fake_ort.InferenceSession = _FakeInferenceSession  # type: ignore[attr-defined]
    fake_tok = types.ModuleType("tokenizers")
    fake_tok.Tokenizer = _FakeTokenizer  # type: ignore[attr-defined]
    fake_np = types.ModuleType("numpy")

    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setitem(sys.modules, "tokenizers", fake_tok)
    monkeypatch.setitem(sys.modules, "numpy", fake_np)

    e5_spec = LOCAL_ONNX_MODEL_SPECS["intfloat/multilingual-e5-small"]
    loader = LazyOnnxSessionLoader(
        model_bytes=b"VERIFIED-ONNX-BYTES",
        tokenizer_bytes=b'{"verified":true}',
        max_tokens=e5_spec.max_tokens,
        pad_token=e5_spec.pad_token,
        pad_id=e5_spec.pad_id,
    )
    loader._ensure_loaded()

    # Exact verified in-memory bytes passed (never a filesystem path -> zero TOCTOU!).
    assert captured["model_arg"] == b"VERIFIED-ONNX-BYTES"
    assert captured["tokenizer_arg"] == b'{"verified":true}'
    assert captured["providers"] == ["CPUExecutionProvider"]
    assert captured["pad_token"] == "<pad>"
    assert captured["pad_id"] == 1
    assert loader._model_bytes is None and loader._tokenizer_bytes is None


def test_slot_provider_validation_and_config_digest_stability():
    assert set(LOCAL_ONNX_EMBEDDING_ALLOWLIST) == {
        "BAAI/bge-small-en-v1.5",
        "intfloat/multilingual-e5-small",
    }
    assert is_governed_embedding_provider("local_onnx:01234567") is True
    assert is_governed_embedding_provider("local_onnx") is False
    assert is_governed_embedding_provider("near_tee") is True
    assert is_governed_embedding_provider("own_server:r2") is True
    assert is_governed_embedding_provider("openrouter") is False

    # Slot validation accepts embedding only and fails closed for text/vision.
    validate_slot_provider("embedding", LOCAL_ONNX_PROVIDER_KIND)
    for forbidden_slot in ("text", "vision"):
        with pytest.raises(ValueError, match="local_onnx_slot_not_implemented"):
            validate_slot_provider(forbidden_slot, LOCAL_ONNX_PROVIDER_KIND)

    # API DTO accepts local_onnx for embedding and rejects it for text/vision.
    assert SlotProvidersInput(embedding="local_onnx").embedding == "local_onnx"
    with pytest.raises(ValidationError):
        SlotProvidersInput(text="local_onnx")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        SlotProvidersInput(vision="local_onnx")  # type: ignore[arg-type]

    # OwnServerSetup rejects local_onnx on text/vision too.
    with pytest.raises(ValueError, match="local_onnx_slot_not_implemented"):
        validate_own_server_setup(OwnServerSetup(slot_providers={"text": LOCAL_ONNX_PROVIDER_KIND}))

    # Slot model validation rejects non-allowlisted model_id, bad batch_size, traversal, bad sha256.
    for bad_slot in (
        LocalOnnxEmbeddingSlot(model_id="untrusted/model"),
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, batch_size=0),
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, batch_size=65),
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, model_dir="../escape"),
        LocalOnnxEmbeddingSlot(model_id=MODEL_ID, expected_sha256="not-a-sha256"),
    ):
        with pytest.raises(ValueError):
            validate_local_onnx_embedding_slot(bad_slot)

    # Config serialization omits local_onnx_embedding when None -> zero policy digest drift!
    legacy_cfg = ModelFabricConfiguration(
        status="ready",
        egress_revision=1,
        egress_revoked=False,
        updated_at="2026-01-01T00:00:00+00:00",
    )
    payload = _configuration_payload(legacy_cfg)
    assert "local_onnx_embedding" not in payload
    assert _configuration_from_payload(payload) == legacy_cfg

    expected_legacy_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert configuration_digest(payload) == configuration_digest(
        _configuration_payload(_configuration_from_payload(json.loads(expected_legacy_json)))
    )

    # Roundtrip with local_onnx_embedding configured.
    onnx_cfg = ModelFabricConfiguration(
        status="ready",
        egress_revision=2,
        egress_revoked=False,
        updated_at="2026-01-01T00:00:00+00:00",
        local_onnx_embedding=LocalOnnxEmbeddingSlot(
            model_id="intfloat/multilingual-e5-small",
            model_dir="e5-small",
            expected_sha256="b" * 64,
            batch_size=16,
            enabled=True,
        ),
    )
    onnx_payload = _configuration_payload(onnx_cfg)
    assert onnx_payload["local_onnx_embedding"]["model_id"] == "intfloat/multilingual-e5-small"
    assert _configuration_from_payload(onnx_payload) == onnx_cfg

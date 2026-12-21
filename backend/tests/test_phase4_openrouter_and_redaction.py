"""Phase 4 regression tests (#1484, #1569): OpenRouter fallback cleanliness and redaction residuals."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.audit.formatting import redact_for_audit, sanitize_inline_secrets
from src.memory import embedder, vector_store
from src.security.secure_host import redact_secret_values_from_payload
from src.tools.browser_tool import redact_browser_error
from src.tools.sensitive_arguments import guard_result


def test_embedder_reports_openrouter_retired_only_when_retained_setup_exists(db):
    del db
    fake_retained = SimpleNamespace(openrouter_setup=SimpleNamespace(schema_version="v2"))
    with (
        patch.object(embedder, "local_onnx_embedding_selected", return_value=False),
        patch.object(embedder, "own_server_embedding_selected", return_value=False),
        patch.object(embedder, "near_tee_embedding_configured", return_value=False),
        patch.object(embedder, "read_model_fabric_configuration", return_value=fake_retained),
    ):
        with pytest.raises(embedder.EmbeddingConfigurationError, match="openrouter_retired"):
            embedder.embed("private text")


def test_vector_store_degrades_to_empty_without_embedding_slot(db):
    del db
    fake_empty = SimpleNamespace(status="missing", egress_revoked=False, openrouter_setup=None)
    with (
        patch.object(vector_store, "read_model_fabric_configuration", return_value=fake_empty),
        patch.object(vector_store, "_local_onnx_mode", return_value=False),
        patch.object(vector_store, "_near_tee_mode", return_value=False),
        patch.object(vector_store, "embedding_metadata", return_value=None),
        patch.object(vector_store, "embed", side_effect=AssertionError("must not call embed")),
    ):
        rows, ok = vector_store.search_with_status("hello")
    assert (rows, ok) == ([], False)

    fake_degraded = SimpleNamespace(
        status="degraded",
        error_code="configuration_unreadable",
        egress_revoked=False,
        openrouter_setup=None,
    )
    with (
        patch.object(vector_store, "read_model_fabric_configuration", return_value=fake_degraded),
        patch.object(vector_store, "_local_onnx_mode", return_value=False),
        patch.object(vector_store, "_near_tee_mode", return_value=False),
        patch.object(vector_store, "embedding_metadata", return_value=None),
    ):
        with patch.object(embedder, "read_model_fabric_configuration", return_value=fake_degraded):
            rows_d, degraded = vector_store.search_with_status("hello")
    assert rows_d == []
    assert degraded is True


def test_embedder_prioritizes_egress_revoked_and_degraded_status(db):
    del db
    revoked = SimpleNamespace(status="ready", egress_revoked=True, error_code=None, openrouter_setup=None)
    with (
        patch.object(embedder, "local_onnx_embedding_selected", return_value=False),
        patch.object(embedder, "own_server_embedding_selected", return_value=False),
        patch.object(embedder, "near_tee_embedding_configured", return_value=False),
        patch.object(embedder, "read_model_fabric_configuration", return_value=revoked),
    ):
        with pytest.raises(embedder.EmbeddingConfigurationError, match="provider_policy_revoked"):
            embedder.embed("private text")


def test_inline_secret_and_audit_redaction():
    raw = (
        "Failed fetching HTTPS://user:secretpass@example.com/api?token=abc123 "
        "postgres://admin:pgpass@db.internal:5432/app "
        "Bearer superlongbearer123 Basic dXNlcjpwYXNz sk-1234567890abcdef"
    )
    cleaned = sanitize_inline_secrets(raw)
    assert "secretpass" not in cleaned
    assert "pgpass" not in cleaned
    assert "abc123" not in cleaned
    assert "superlongbearer123" not in cleaned
    assert "dXNlcjpwYXNz" not in cleaned
    assert "sk-1234567890abcdef" not in cleaned

    # Ordinary prose stays intact.
    assert sanitize_inline_secrets("Bearer authentication required") == "Bearer authentication required"

    assert "secretpass" not in redact_for_audit(raw)
    assert "secretpass" not in redact_browser_error("Warning: https://user:secretpass@example.com/p?tok=1")


def test_short_secret_redaction_in_nested_payloads():
    res = guard_result(
        "tool",
        ["abcdef123", "1234", "a"],
        {"msg": "leaked abcdef123 and pin 1234", "items": ["1234", {"ok": True}], "1234": "k"},
    )
    assert "abcdef123" not in str(res)
    assert "1234" not in str(res)
    assert "ok" in str(res)

    # Single-pass replacement avoids self-expanding sentinel corruption.
    single, leaked_s = redact_secret_values_from_payload("secret and redact", ["secret", "redact"], min_length=4)
    assert leaked_s is True
    assert single == "[redacted secret] and [redacted secret]"

    _, leaked = redact_secret_values_from_payload({"pin": "9876"}, ["9876"], min_length=4)
    assert leaked is True
    _, leaked_default = redact_secret_values_from_payload({"pin": "9876"}, ["9876"])
    assert leaked_default is False

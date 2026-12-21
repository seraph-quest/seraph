"""Tests for the memory embedder's fail-closed entry and runtime receipts.

OpenRouter is retired (ADR-035, #1484): the embedder serves only a configured
own-server or NEAR TEE embedding slot. The live slots' request, vector and
reindex behaviour is covered by ``test_near_tee_embedding_slot.py`` and
``test_own_server_vision_embedding.py``.
"""

from unittest.mock import patch

import pytest

from config.settings import settings
from src.memory import embedder

_AUDIT_EVENTS: list[dict[str, object]] = []


@pytest.fixture(autouse=True)
def _reset_embedder_state():
    embedder._reset_embedder_state()
    _AUDIT_EVENTS.clear()
    yield
    embedder._reset_embedder_state()
    _AUDIT_EVENTS.clear()


@pytest.fixture(autouse=True)
def _capture_embedding_audit_events():
    def record(*, integration_type, name, outcome, details=None, lock_wait_ms=None):
        _AUDIT_EVENTS.append(
            {
                "event_type": f"integration_{outcome}",
                "tool_name": f"{integration_type}:{name}",
                "details": details or {},
            }
        )

    with patch.object(embedder, "log_integration_event_sync", side_effect=record):
        yield


def _embedding_events():
    return list(_AUDIT_EVENTS)


def _no_live_slot_contact():
    """Fail the test if any live embedding slot would be contacted."""
    return (
        patch.object(embedder, "embed_batch_near_tee", side_effect=AssertionError("NEAR TEE contacted")),
        patch.object(embedder, "embed_batch_own_server", side_effect=AssertionError("own server contacted")),
    )


def test_missing_live_embedding_slot_is_typed_and_logged():
    """Without an own-server or NEAR TEE embedding slot (and with no retained
    OpenRouter setup) the embedder fails closed with ``no_active_provider``:
    typed, logged, no contact, and no private text in the error or audit."""
    near_patch, own_patch = _no_live_slot_contact()
    with (
        patch.object(settings, "embedding_model", "all-MiniLM-L6-v2"),
        patch("src.memory.embedder.httpx.Client") as mock_client,
        near_patch,
        own_patch,
    ):
        assert embedder.own_server_embedding_selected() is False
        assert embedder.near_tee_embedding_configured() is False
        with pytest.raises(
            embedder.EmbeddingConfigurationError,
            match="embedding_unavailable:no_active_provider",
        ) as error:
            embedder.embed("private source text")

    mock_client.assert_not_called()
    assert error.value.reason_code == "no_active_provider"
    assert error.value.stage == "configuration"
    assert "private source text" not in str(error.value)
    assert embedder.embedding_metadata() is None
    events = _embedding_events()
    failed = [event for event in events if event["event_type"] == "integration_failed"]
    assert failed
    assert failed[0]["details"]["reason_code"] == "no_active_provider"
    assert failed[0]["details"]["stage"] == "configuration"
    assert "private source text" not in str(failed[0]["details"])
    assert not [event for event in events if event["event_type"] == "integration_loaded"]


def test_missing_live_embedding_slot_fails_batches_closed():
    near_patch, own_patch = _no_live_slot_contact()
    with patch("src.memory.embedder.httpx.Client") as mock_client, near_patch, own_patch:
        with pytest.raises(embedder.EmbeddingConfigurationError, match="no_active_provider"):
            embedder.embed_batch(["first private", "second private"])
    mock_client.assert_not_called()
    failed = [event for event in _embedding_events() if event["event_type"] == "integration_failed"]
    assert failed and failed[0]["details"]["batch_size"] == 2
    assert "private" not in str(failed[0]["details"])


def test_embedding_bounds_fail_before_network():
    near_patch, own_patch = _no_live_slot_contact()
    with patch("src.memory.embedder.httpx.Client") as mock_client, near_patch, own_patch:
        with pytest.raises(embedder.EmbeddingUnavailableError, match="input_length_exceeded"):
            embedder.embed("x" * (embedder.MAX_TEXT_CHARS + 1))
    mock_client.assert_not_called()

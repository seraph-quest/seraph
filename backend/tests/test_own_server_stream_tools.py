"""Tests for incremental own-server tool streaming & WS live delta emission (#1623)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch
import pytest

from src.model_fabric.contracts import ModelCapability, OWN_SERVER_PROVIDER_KIND
from src.model_fabric.own_server import OwnServerDenied, prepare_own_server_call
from src.model_fabric.own_server_stream_tools import (
    FinalAnswerArgStreamExtractor,
    OwnServerToolStreamReader,
    get_own_server_stream_delta_callback,
)


def test_final_answer_extractor_decodes_escapes_and_surrogates_across_chunks():
    deltas: list[str] = []
    extractor = FinalAnswerArgStreamExtractor(deltas.append)

    # First, an intermediate tool call at index 0 MUST emit zero deltas
    extractor.feed_tool_call_delta({"index": 0, "function": {"name": "coach_search_records", "arguments": '{"query": "hab'}})
    extractor.feed_tool_call_delta({"index": 0, "function": {"arguments": 'it"}'} })
    assert deltas == []

    # Next, final_answer at index 1 with non-answer key first, escaped quotes, newlines, and split UTF-16 surrogate pair
    raw_json = '{"thought": {"step": 1, "note": "ignore \\"this\\""}, "answer": "Hello \\"Seraph\\"\\nLine 2 \\uD83D\\uDE00!"}'
    chunk_sizes = [3, 4, 2, 5, 1, 7, 3, 2, 6, 4, 5, 3, 2, 5, 4, 3, 2, 4, 3, 2, 20]
    pos = 0
    first = True
    i = 0
    while pos < len(raw_json):
        size = chunk_sizes[i] if i < len(chunk_sizes) else len(raw_json)
        frag = raw_json[pos : pos + size]
        pos += size
        i += 1
        fn = {"arguments": frag}
        if first:
            fn["name"] = "final_answer"
            first = False
        extractor.feed_tool_call_delta({"index": 1, "function": fn})

    assert "".join(deltas) == 'Hello "Seraph"\nLine 2 \U0001f600!'


def test_final_answer_extractor_buffers_arguments_until_name_arrives():
    deltas: list[str] = []
    extractor = FinalAnswerArgStreamExtractor(deltas.append)

    # Chunk arrives with arguments before function.name is populated
    extractor.feed_tool_call_delta({"index": 0, "function": {"arguments": '{"answer": "Buffered '}})
    assert deltas == []
    extractor.feed_tool_call_delta({"index": 0, "function": {"name": "final_answer", "arguments": 'reply"}'}})
    assert "".join(deltas) == "Buffered reply"


def test_own_server_tool_stream_reader_builds_valid_tool_payload_and_fails_closed_without_model():
    deltas: list[str] = []
    reader = OwnServerToolStreamReader("qwen4-35b-a3b", expect_tools=True, on_delta=deltas.append)

    events = [
        {"id": "cmpl-1", "model": "qwen4-35b-a3b", "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "secret thought"}}]},
        {"id": "cmpl-1", "model": "qwen4-35b-a3b", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "final_answer", "arguments": '{"answer": "Hi '}}]}}]},
        {"id": "cmpl-1", "model": "qwen4-35b-a3b", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'Pawel!"}'}}]}, "finish_reason": "tool_calls"}]},
    ]
    for ev in events:
        assert reader.feed_event(ev) is None

    assert "".join(deltas) == "Hi Pawel!"
    payload = reader.build_payload()
    assert payload["model"] == "qwen4-35b-a3b"
    msg = payload["choices"][0]["message"]
    assert msg["tool_calls"][0]["function"]["name"] == "final_answer"
    assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"answer": "Hi Pawel!"}

    # Missing model fails closed when validated by own_server_agent_message
    reader_no_model = OwnServerToolStreamReader("qwen4-35b-a3b", expect_tools=True)
    reader_no_model.feed_event({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "final_answer", "arguments": '{"answer":"x"}'}}]}, "finish_reason": "tool_calls"}]})
    assert reader_no_model.build_payload()["model"] is None


async def test_prepare_own_server_call_still_denies_tool_streaming_by_default():
    ctx = SimpleNamespace(
        allowed_provider_kinds=(OWN_SERVER_PROVIDER_KIND,),
        fallback_allowed=False,
        requirements=SimpleNamespace(
            task_class="interactive_chat",
            capabilities=(
                ModelCapability.TEXT.value,
                ModelCapability.STREAMING.value,
                ModelCapability.TOOL_USE.value,
            ),
        ),
    )
    with pytest.raises(OwnServerDenied) as exc_info:
        await prepare_own_server_call(
            context=ctx,
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.7,
            max_tokens=256,
            stream=True,
            tools=[{"type": "function", "function": {"name": "final_answer", "parameters": {"type": "object", "properties": {}}}}],
        )
    assert exc_info.value.code == "own_server_streaming_tools_unsupported"


def test_ws_agent_turn_emits_redacted_delta_frames_before_final():
    from smolagents import FinalAnswerStep
    from tests.test_websocket import _close_sync_client_with_db, _make_sync_client_with_db

    class _StreamingFakeRunner:
        def run(self, message: str, stream: bool = True):
            cb = get_own_server_stream_delta_callback()
            assert cb is not None
            cb("Hello ")
            cb("world!")
            yield FinalAnswerStep("Hello world!")

    client, patches, stack = _make_sync_client_with_db()
    try:
        with (
            patch("src.api.ws._build_agent", return_value=(_StreamingFakeRunner(), False, set())),
            patch("src.api.ws.should_use_direct_local_chat", return_value=False),
            client.websocket_connect("/ws/chat") as ws,
        ):
            _ = ws.receive_text()
            ws.send_text(json.dumps({"type": "message", "message": "Stream this reply"}))
            frames = []
            for _ in range(10):
                frame = json.loads(ws.receive_text())
                frames.append(frame)
                if frame["type"] in {"final", "error"}:
                    break

        deltas = [f for f in frames if f["type"] == "delta"]
        finals = [f for f in frames if f["type"] == "final"]
        assert [d["content"] for d in deltas] == ["Hello ", "world!"]
        assert len(finals) == 1
        assert finals[0]["content"] == "Hello world!"
    finally:
        _close_sync_client_with_db(patches, stack)


def test_stream_reader_rejects_missing_finish_reason_bool_indices_pre_model_deltas_and_bad_surrogates():
    from src.model_fabric.own_server import own_server_agent_message

    deltas: list[str] = []
    extractor = FinalAnswerArgStreamExtractor(deltas.append)
    # Unpaired high surrogate followed by non-surrogate + lone low surrogate -> U+FFFD replacement (valid UTF-8)
    extractor.feed_tool_call_delta({"index": 0, "function": {"name": "final_answer", "arguments": '{"answer": "\\uD800abc\\uDC00"}'}})
    rendered = "".join(deltas)
    assert rendered == "\ufffdabc\ufffd"
    rendered.encode("utf-8")

    # Pre-model delta refused fail-closed
    no_model_reader = OwnServerToolStreamReader("qwen4-35b-a3b", expect_tools=True)
    assert no_model_reader.feed_event(
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "final_answer", "arguments": "{}"}}]}}]}
    ) == "own_server_model_missing"

    # Bool choice index rejected
    bool_idx_reader = OwnServerToolStreamReader("qwen4-35b-a3b", expect_tools=True)
    assert bool_idx_reader.feed_event({"model": "qwen4-35b-a3b", "choices": [{"index": False, "delta": {}}]}) == "own_server_stream_invalid"

    # Missing finish_reason is NOT fabricated -> rejected by own_server_agent_message
    missing_finish_reader = OwnServerToolStreamReader("qwen4-35b-a3b", expect_tools=True)
    assert missing_finish_reader.feed_event(
        {"model": "qwen4-35b-a3b", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "c1", "type": "function", "function": {"name": "final_answer", "arguments": '{"answer":"ok"}'}}]}}]}
    ) is None
    payload = missing_finish_reader.build_payload()
    assert payload["choices"][0]["finish_reason"] is None
    _, failure, _ = own_server_agent_message(payload, "qwen4-35b-a3b", tool_names=("final_answer",), tool_choice="required")
    assert failure == "own_server_answer_invalid"


def test_ws_agent_delta_uses_streaming_snapshot_redaction_for_split_secrets():
    from smolagents import FinalAnswerStep
    from tests.test_websocket import _close_sync_client_with_db, _make_sync_client_with_db

    class _SplitSecretRunner:
        def run(self, message: str, stream: bool = True):
            cb = get_own_server_stream_delta_callback()
            assert cb is not None
            cb("Token: sk-")
            cb("split-")
            cb("secret-99!")
            yield FinalAnswerStep("Token: sk-split-secret-99!")

    client, patches, stack = _make_sync_client_with_db()
    try:
        with (
            patch("src.vault.redaction.vault_repository.list_secret_values", return_value=[("api", "sk-split-secret-99!")]),
            patch("src.api.ws._build_agent", return_value=(_SplitSecretRunner(), False, set())),
            patch("src.api.ws.should_use_direct_local_chat", return_value=False),
            client.websocket_connect("/ws/chat") as ws,
        ):
            _ = ws.receive_text()
            ws.send_text(json.dumps({"type": "message", "message": "Leak check"}))
            frames = []
            for _ in range(10):
                frame = json.loads(ws.receive_text())
                frames.append(frame)
                if frame["type"] in {"final", "error"}:
                    break

        combined_deltas = "".join(f["content"] for f in frames if f["type"] == "delta")
        final_frame = next(f for f in frames if f["type"] == "final")
        assert "sk-split-secret-99!" not in combined_deltas
        assert "sk-split-secret-99!" not in final_frame["content"]
        assert "[redacted secret]" in final_frame["content"]
    finally:
        _close_sync_client_with_db(patches, stack)


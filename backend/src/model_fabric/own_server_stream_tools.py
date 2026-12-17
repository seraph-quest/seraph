"""Incremental OpenAI SSE reader & final_answer plaintext extractor for own_server tool turns (#1623)."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar, Token
from threading import Event

from .own_server_endpoint import bounded_model_id

_current_stream_delta_callback: ContextVar[Callable[[str], None] | None] = ContextVar(
    "own_server_stream_delta_callback",
    default=None,
)
_current_stream_cancel_event: ContextVar[Event | None] = ContextVar(
    "own_server_stream_cancel_event",
    default=None,
)


def set_own_server_stream_delta_callback(callback: Callable[[str], None] | None) -> Token:
    """Bind a callback that receives live plaintext deltas during interactive own-server turns."""
    return _current_stream_delta_callback.set(callback)


def reset_own_server_stream_delta_callback(token: Token) -> None:
    _current_stream_delta_callback.reset(token)


def get_own_server_stream_delta_callback() -> Callable[[str], None] | None:
    return _current_stream_delta_callback.get()


def set_own_server_stream_cancel_event(cancel_event: Event | None) -> Token:
    """Bind a thread-safe cancellation event to abort an active own-server SSE stream on barge-in."""
    return _current_stream_cancel_event.set(cancel_event)


def reset_own_server_stream_cancel_event(token: Token) -> None:
    _current_stream_cancel_event.reset(token)


def get_own_server_stream_cancel_event() -> Event | None:
    return _current_stream_cancel_event.get()


_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


class _JsonStringDecoder:
    """Stateful JSON string literal decoder supporting chunk boundaries and UTF-16 surrogates."""

    def __init__(self) -> None:
        self._escaped = False
        self._unicode_buf: str | None = None
        self._high_surrogate: int | None = None
        self.done = False

    def feed_char(self, ch: str) -> str | None:
        """Consume one char after the opening quote; returns decoded text ('' on partial escape) or None when closed."""
        if self.done:
            return None
        if self._unicode_buf is not None:
            self._unicode_buf += ch
            if len(self._unicode_buf) < 4:
                return ""
            hex_digits = self._unicode_buf
            self._unicode_buf = None
            try:
                codepoint = int(hex_digits, 16)
            except ValueError:
                return self._flush_pending_surrogate() + f"\\u{hex_digits}"
            if 0xD800 <= codepoint <= 0xDBFF:
                prefix = self._flush_pending_surrogate()
                self._high_surrogate = codepoint
                return prefix
            if 0xDC00 <= codepoint <= 0xDFFF:
                if self._high_surrogate is not None:
                    combined = 0x10000 + ((self._high_surrogate - 0xD800) << 10) + (codepoint - 0xDC00)
                    self._high_surrogate = None
                    return chr(combined)
                return "\ufffd"
            return self._flush_pending_surrogate() + chr(codepoint)

        if self._escaped:
            self._escaped = False
            if ch == "u":
                self._unicode_buf = ""
                return ""
            prefix = self._flush_pending_surrogate()
            if ch in _SIMPLE_ESCAPES:
                return prefix + _SIMPLE_ESCAPES[ch]
            return prefix + ch

        if ch == "\\":
            self._escaped = True
            return ""
        if ch == '"':
            tail = self._flush_pending_surrogate()
            self.done = True
            return tail if tail else None
        return self._flush_pending_surrogate() + ch

    def _flush_pending_surrogate(self) -> str:
        if self._high_surrogate is None:
            return ""
        self._high_surrogate = None
        return "\ufffd"


class _FinalAnswerJsonParser:
    """Incrementally extracts the string value of top-level `"answer"` from JSON object chunks."""

    def __init__(self, on_delta: Callable[[str], None]) -> None:
        self._on_delta = on_delta
        self._state = "EXPECT_OBJ"
        self._key_decoder: _JsonStringDecoder | None = None
        self._key_chars: list[str] = []
        self._last_key = ""
        self._answer_decoder: _JsonStringDecoder | None = None
        self._skip_depth = 0
        self._skip_in_str = False
        self._skip_escaped = False
        self.finished = False

    def feed(self, chunk: str) -> None:
        if self.finished or not chunk:
            return
        emit_buf: list[str] = []
        for ch in chunk:
            if self.finished:
                break
            self._step(ch, emit_buf)
        if emit_buf:
            self._on_delta("".join(emit_buf))

    def _step(self, ch: str, emit_buf: list[str]) -> None:
        if self._state == "EXPECT_OBJ":
            if ch == "{":
                self._state = "EXPECT_KEY_OR_END"
            return

        if self._state == "EXPECT_KEY_OR_END":
            if ch.isspace() or ch == ",":
                return
            if ch == '"':
                self._key_decoder = _JsonStringDecoder()
                self._key_chars = []
                self._state = "IN_KEY"
            elif ch == "}":
                self.finished = True
            return

        if self._state == "IN_KEY":
            assert self._key_decoder is not None
            decoded = self._key_decoder.feed_char(ch)
            if self._key_decoder.done:
                if decoded:
                    self._key_chars.append(decoded)
                self._last_key = "".join(self._key_chars)
                self._key_decoder = None
                self._state = "EXPECT_COLON"
            elif decoded:
                self._key_chars.append(decoded)
            return

        if self._state == "EXPECT_COLON":
            if ch == ":":
                self._state = "EXPECT_VALUE"
            return

        if self._state == "EXPECT_VALUE":
            if ch.isspace():
                return
            if self._last_key == "answer" and ch == '"':
                self._answer_decoder = _JsonStringDecoder()
                self._state = "IN_ANSWER"
                return
            # Skip non-answer JSON values (objects, arrays, numbers, booleans, strings).
            if ch == '"':
                self._skip_depth = 0
                self._skip_in_str = True
                self._skip_escaped = False
                self._state = "SKIP_VALUE"
            elif ch in "{[":
                self._skip_depth = 1
                self._skip_in_str = False
                self._skip_escaped = False
                self._state = "SKIP_VALUE"
            else:
                self._skip_depth = 0
                self._skip_in_str = False
                self._skip_escaped = False
                self._state = "SKIP_PRIMITIVE"
            return

        if self._state == "IN_ANSWER":
            assert self._answer_decoder is not None
            decoded = self._answer_decoder.feed_char(ch)
            if decoded:
                emit_buf.append(decoded)
            if self._answer_decoder.done:
                self._answer_decoder = None
                self.finished = True
            return

        if self._state == "SKIP_VALUE":
            if self._skip_in_str:
                if self._skip_escaped:
                    self._skip_escaped = False
                elif ch == "\\":
                    self._skip_escaped = True
                elif ch == '"':
                    self._skip_in_str = False
                    if self._skip_depth == 0:
                        self._state = "EXPECT_KEY_OR_END"
                return
            if ch == '"':
                self._skip_in_str = True
                self._skip_escaped = False
            elif ch in "{[":
                self._skip_depth += 1
            elif ch in "}]":
                self._skip_depth -= 1
                if self._skip_depth <= 0:
                    self._state = "EXPECT_KEY_OR_END"
            return

        if self._state == "SKIP_PRIMITIVE":
            if ch == ",":
                self._state = "EXPECT_KEY_OR_END"
            elif ch == "}":
                self.finished = True
            return


class FinalAnswerArgStreamExtractor:
    """Streams live plaintext `"answer"` tokens only for SSE `final_answer` tool calls."""

    def __init__(self, on_delta: Callable[[str], None] | None) -> None:
        self._on_delta = on_delta
        self._index_names: dict[int, str] = {}
        self._pending_args: dict[int, list[str]] = {}
        self._parsers: dict[int, _FinalAnswerJsonParser] = {}

    def feed_tool_call_delta(self, item: dict[str, object]) -> None:
        if self._on_delta is None:
            return
        raw_index = item.get("index", 0)
        idx = raw_index if type(raw_index) is int and raw_index >= 0 else 0
        fn = item.get("function")
        if not isinstance(fn, dict):
            return
        name = fn.get("name")
        if isinstance(name, str) and name:
            self._index_names[idx] = name
            if name == "final_answer":
                parser = self._parsers.setdefault(idx, _FinalAnswerJsonParser(self._on_delta))
                buffered = self._pending_args.pop(idx, [])
                for frag in buffered:
                    parser.feed(frag)
            else:
                self._pending_args.pop(idx, None)
        args = fn.get("arguments")
        if isinstance(args, str) and args:
            resolved_name = self._index_names.get(idx)
            if resolved_name is None:
                self._pending_args.setdefault(idx, []).append(args)
            elif resolved_name == "final_answer":
                parser = self._parsers.setdefault(idx, _FinalAnswerJsonParser(self._on_delta))
                parser.feed(args)


class OwnServerToolStreamReader:
    """Consumes OpenAI SSE events for tool-capable or direct own_server turns, emitting live deltas."""

    def __init__(
        self,
        model: str,
        *,
        expect_tools: bool,
        on_delta: Callable[[str], None] | None = None,
    ) -> None:
        self.model = model
        self.expect_tools = expect_tools
        self.on_delta = on_delta
        self.response_model: str | None = None
        self.finish_reason: str | None = None
        self.body_id: str | None = None
        self.content_parts: list[str] = []
        self.tool_calls_by_index: dict[int, dict[str, object]] = {}
        self.refusal_seen = False
        self._extractor = FinalAnswerArgStreamExtractor(on_delta if expect_tools else None)

    def feed_event(self, event: object) -> str | None:
        """Process one SSE event dict; returns error code on protocol failure or None."""
        if not isinstance(event, dict):
            return "own_server_stream_invalid"
        if "error" in event:
            return "own_server_stream_error"
        event_id = event.get("id")
        if event_id is not None:
            if not isinstance(event_id, str) or (self.body_id is not None and event_id != self.body_id):
                return "own_server_stream_invalid"
            self.body_id = event_id
        if "model" in event:
            if not isinstance(event["model"], str) or not event["model"]:
                return "own_server_model_missing"
            bounded = bounded_model_id(event["model"])
            if bounded is None:
                return "own_server_model_missing"
            self.response_model = self.response_model or bounded
        choices = event.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 1:
            return "own_server_stream_invalid"
        if not choices:
            return None
        choice = choices[0]
        choice_index = choice.get("index", 0) if isinstance(choice, dict) else None
        if not isinstance(choice, dict) or type(choice_index) is not int or choice_index != 0:
            return "own_server_stream_invalid"
        finish = choice.get("finish_reason")
        if finish is not None:
            self.finish_reason = str(finish)
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict) or delta.get("role", "assistant") not in ("assistant", None):
            return "own_server_stream_invalid"
        if delta.get("refusal") is not None:
            self.refusal_seen = True
            return "own_server_answer_refused"
        if delta.get("function_call") is not None:
            return "own_server_tool_call_invalid"

        content = delta.get("content")
        if content is not None and content != "":
            if not isinstance(content, str):
                return "own_server_stream_invalid"
            if self.response_model is None:
                return "own_server_model_missing"
            self.content_parts.append(content)
            if not self.expect_tools and self.on_delta is not None:
                self.on_delta(content)

        raw_tcs = delta.get("tool_calls")
        if raw_tcs is not None:
            if not self.expect_tools or not isinstance(raw_tcs, list):
                return "own_server_tool_call_invalid"
            if self.response_model is None:
                return "own_server_model_missing"
            for tc_delta in raw_tcs:
                if not isinstance(tc_delta, dict):
                    return "own_server_tool_call_invalid"
                raw_index = tc_delta.get("index", 0)
                if type(raw_index) is not int or raw_index < 0 or raw_index >= 16:
                    return "own_server_tool_call_invalid"
                entry = self.tool_calls_by_index.setdefault(
                    raw_index,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": []}},
                )
                if isinstance(tc_delta.get("id"), str) and tc_delta["id"]:
                    entry["id"] = tc_delta["id"]
                if isinstance(tc_delta.get("type"), str) and tc_delta["type"]:
                    entry["type"] = tc_delta["type"]
                fn_delta = tc_delta.get("function")
                if fn_delta is not None:
                    if not isinstance(fn_delta, dict):
                        return "own_server_tool_call_invalid"
                    fn_entry = entry["function"]
                    assert isinstance(fn_entry, dict)
                    if isinstance(fn_delta.get("name"), str) and fn_delta["name"]:
                        fn_entry["name"] = fn_delta["name"]
                    if isinstance(fn_delta.get("arguments"), str) and fn_delta["arguments"]:
                        arg_list = fn_entry["arguments"]
                        assert isinstance(arg_list, list)
                        arg_list.append(fn_delta["arguments"])
                self._extractor.feed_tool_call_delta(tc_delta)
        return None

    def build_payload(self) -> dict[str, object]:
        """Build an OpenAI non-streamed response payload matching own_server_agent_message / own_server_answer."""
        content = "".join(self.content_parts)
        message: dict[str, object] = {
            "role": "assistant",
            "content": content if content else None,
        }
        if self.tool_calls_by_index:
            calls = []
            for idx in sorted(self.tool_calls_by_index):
                raw = self.tool_calls_by_index[idx]
                fn = raw["function"]
                assert isinstance(fn, dict)
                args_list = fn["arguments"]
                assert isinstance(args_list, list)
                calls.append(
                    {
                        "id": raw["id"],
                        "type": raw["type"],
                        "function": {
                            "name": fn["name"],
                            "arguments": "".join(args_list) or "{}",
                        },
                    }
                )
            message["tool_calls"] = calls
        return {
            "model": self.response_model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": self.finish_reason,
                }
            ],
        }

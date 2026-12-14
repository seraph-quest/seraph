"""Closed owned-pipe lifecycle controls and finite canonical service calls."""
from __future__ import annotations

import asyncio
import json
import math
import re
import struct
from typing import Any

MAX_FRAME = 1_048_576
MAX_SAFE_INTEGER = 9_007_199_254_740_991
MAX_PENDING = 32
CONTROL_TIMEOUT = 5.0
ORDINARY_TIMEOUT = 30.0
# ``bootstrap.hello`` is not a quick control message: the tree loads and starts every plugin before it answers,
# so how long it takes follows the machine (0.14 s idle, past 5 s at four busy processes per core, #1555). Under
# the control bound a busy machine blocked a working start. This bound only ends a start whose tree never
# answers; it is not a budget for the work. ``BOOT_TIMEOUT_MS`` in ``runtime/cordis/src/protocol.ts`` is the same.
BOOT_TIMEOUT = 60.0
BOOT_METHOD = "bootstrap.hello"
# Host-to-child provider reports (#1024): Python hosts the providers and only
# reports their readiness; the child never sends a provider request.
PROVIDER_METHODS = frozenset({"provider.readiness", "provider.quiesce"})
# Host-to-child facade activation of a Cordis-owned domain (#1024): the
# facade's answer at epoch E is the decision, the Python provider the
# mechanism. Only the non-pinned facade domains are activatable.
FACADE_METHODS = frozenset({"provider.activate", "provider.deactivate"})
FACADE_DOMAINS = frozenset(f"seraph.{name}.v1" for name in ("goals", "memory", "artifacts"))
CONTROL_METHODS = frozenset({"bootstrap.hello", "runtime.ready", "runtime.status", "runtime.quiesce", "runtime.shutdown",
                             "invocation.cancel", *PROVIDER_METHODS, *FACADE_METHODS})
METHODS = CONTROL_METHODS
PROVIDER_DOMAINS = frozenset(f"seraph.{name}.v1" for name in (
    "state", "authority", "audit", "tasks", "goals", "memory", "artifacts"))
PROVIDER_REPORT_FIELDS = frozenset({"domain", "state", "epoch", "composition_digest", "reason_code"})
FIELDS = frozenset({"protocol", "boot_nonce", "request_id", "seq", "kind", "method", "invocation_ref", "composition_epoch", "composition_digest", "package_digest", "deadline_at", "payload"})
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")


class ProtocolError(ValueError):
    """A boot must be fenced; malformed input must never dispatch."""


def validate_provider_report(value: Any, method: str) -> dict[str, Any]:
    """The closed provider frame: no handle, key or credential can cross IPC."""
    report = closed(value, PROVIDER_REPORT_FIELDS)
    states = {"quiescing"} if method == "provider.quiesce" else {"active", "degraded", "failed"}
    if (type(report["domain"]) is not str or report["domain"] not in PROVIDER_DOMAINS
            or type(report["state"]) is not str or report["state"] not in states
            or type(report["composition_digest"]) is not str or not HEX64.fullmatch(report["composition_digest"])
            or (report["reason_code"] is not None and (type(report["reason_code"]) is not str
                                                       or not TOKEN.fullmatch(report["reason_code"])))):
        raise ProtocolError("invalid provider report")
    integer(report["epoch"], 1)
    return report


def validate_facade_request(value: Any, method: str) -> dict[str, Any]:
    """Closed facade activation request: no handle, key or credential; never a pinned domain."""
    if method == "provider.activate":
        request = closed(value, {"domain", "owner_kind", "epoch", "composition_digest"})
        if (type(request["domain"]) is not str or request["domain"] not in FACADE_DOMAINS
                or request["owner_kind"] != "cordis" or type(request["composition_digest"]) is not str
                or not HEX64.fullmatch(request["composition_digest"])):
            raise ProtocolError("invalid facade activation")
    else:
        request = closed(value, {"domain", "epoch", "reason_code"})
        if (type(request["domain"]) is not str or request["domain"] not in FACADE_DOMAINS
                or type(request["reason_code"]) is not str or not TOKEN.fullmatch(request["reason_code"])):
            raise ProtocolError("invalid facade deactivation")
    integer(request["epoch"], 1)
    return request


def validate_facade_response(value: Any, method: str) -> dict[str, Any]:
    if method == "provider.deactivate":
        result = closed(value, {"domain", "state", "epoch"})
        if type(result["domain"]) is not str or result["domain"] not in FACADE_DOMAINS or result["state"] != "deactivated":
            raise ProtocolError("invalid facade acknowledgement")
        integer(result["epoch"], 1)
        return result
    result = closed(value, {"domain", "state", "epoch", "plugin_digest", "reason_code"})
    activated = result["state"] == "activated"
    digest, reason = result["plugin_digest"], result["reason_code"]
    if (type(result["domain"]) is not str or result["domain"] not in FACADE_DOMAINS
            or (not activated and result["state"] != "unavailable")
            or (digest is not None and (type(digest) is not str or not HEX64.fullmatch(digest)))
            or (activated and (reason is not None or digest is None))
            or (not activated and (type(reason) is not str or not TOKEN.fullmatch(reason)))):
        raise ProtocolError("invalid facade acknowledgement")
    integer(result["epoch"], 1)
    return result


def rpc_deadline(method: str, *, now: int, original_deadline: int | None = None) -> int:
    """Finite timing arithmetic; the host separately validates private authority.

    Service calls never renew their original invocation cutoff."""
    from .contracts import SERVICE_METHODS
    integer(now, 1)
    if original_deadline is not None:
        integer(original_deadline, 1)
        if original_deadline <= now:
            raise ProtocolError("deadline expired")
    if method in CONTROL_METHODS:
        bound = now + int((BOOT_TIMEOUT if method == BOOT_METHOD else CONTROL_TIMEOUT) * 1000)
        return min(bound, original_deadline or bound)
    if method not in SERVICE_METHODS or original_deadline is None:
        raise ProtocolError("original service deadline required")
    return min(now + int(ORDINARY_TIMEOUT * 1000), original_deadline)


def integer(value: Any, minimum: int = 0, maximum: int = MAX_SAFE_INTEGER) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ProtocolError("invalid integer")
    return value


def closed(value: Any, fields: set[str] | frozenset[str]) -> dict[str, Any]:
    if type(value) is not dict or value.keys() != fields:
        raise ProtocolError("unknown or missing fields")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate JSON key")
        result[key] = value
    return result


def _tree(value: Any, depth: int = 1, count: list[int] | None = None) -> None:
    count = count if count is not None else [0]
    count[0] += 1
    if depth > 16 or count[0] > 4096:
        raise ProtocolError("JSON complexity exceeded")
    if type(value) is float and not math.isfinite(value):
        raise ProtocolError("nonfinite JSON number")
    if isinstance(value, dict):
        for key, item in value.items():
            _tree(key, depth + 1, count)
            _tree(item, depth + 1, count)
    elif isinstance(value, list):
        for item in value:
            _tree(item, depth + 1, count)


def decode_json(data: bytes) -> Any:
    if not 1 <= len(data) <= MAX_FRAME:
        raise ProtocolError("frame size exceeded")
    try:
        value = json.loads(data.decode("utf-8", errors="strict"), object_pairs_hook=_pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ProtocolError("nonfinite JSON number")))
        _tree(value)
        return value
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ProtocolError("invalid UTF-8 JSON") from exc


def _plugins(value: Any) -> None:
    if type(value) is not list or len(value) > 64:
        raise ProtocolError("invalid plugins")
    seen: set[str] = set()
    for plugin in value:
        closed(plugin, {"id", "state", "reason", "digest"})
        if type(plugin["digest"]) is not str or not HEX64.fullmatch(plugin["digest"]):
            raise ProtocolError("invalid plugin digest")
        identifier = plugin["id"]
        if type(identifier) is not str or not 1 <= len(identifier) <= 128 or identifier in seen:
            raise ProtocolError("invalid plugin identity")
        seen.add(identifier)
        if type(plugin["state"]) is not str or plugin["state"] not in {"ready", "blocked", "stopped"}:
            raise ProtocolError("invalid plugin state")
        if plugin["reason"] is not None and (type(plugin["reason"]) is not str or len(plugin["reason"]) > 256):
            raise ProtocolError("invalid plugin reason")


def validate_frame(value: Any) -> dict[str, Any]:
    frame = closed(value, FIELDS)
    integer(frame["protocol"], 1, 1)
    integer(frame["seq"], 1)
    integer(frame["deadline_at"], 1)
    for field in ("boot_nonce", "composition_digest", "package_digest"):
        if type(frame[field]) is not str or not HEX64.fullmatch(frame[field]):
            raise ProtocolError("invalid boot identity")
    if type(frame["request_id"]) is not str or not TOKEN.fullmatch(frame["request_id"]):
        raise ProtocolError("invalid request identity")
    method, kind = frame["method"], frame["kind"]
    from .contracts import SERVICE_METHODS, validate_request, validate_result
    if type(method) is not str or method not in CONTROL_METHODS | SERVICE_METHODS or type(kind) is not str or kind not in {"request", "response"}:
        raise ProtocolError("unknown method or kind")
    if method in SERVICE_METHODS:
        integer(frame["composition_epoch"], 1)
        if type(frame["invocation_ref"]) is not str or not TOKEN.fullmatch(frame["invocation_ref"]):
            raise ProtocolError("service requires canonical invocation")
        (validate_request if kind == "request" else validate_result)(method, frame["payload"])
        return frame
    if frame["composition_epoch"] is not None:
        raise ProtocolError("lifecycle controls have no ownership epoch")
    if method == "invocation.cancel":
        if type(frame["invocation_ref"]) is not str or not TOKEN.fullmatch(frame["invocation_ref"]):
            raise ProtocolError("invalid invocation reference")
    elif frame["invocation_ref"] is not None:
        raise ProtocolError("lifecycle controls have no invocation")
    payload = frame["payload"]
    if kind == "request":
        if method == "runtime.ready":
            raise ProtocolError("ready is a response only")
        if method in PROVIDER_METHODS:
            validate_provider_report(payload, method)
        elif method in FACADE_METHODS:
            validate_facade_request(payload, method)
        else:
            closed(payload, set())
    elif method in PROVIDER_METHODS:
        closed(payload, {"domain", "state"})
        expected = "quiescing" if method == "provider.quiesce" else "recorded"
        if type(payload["domain"]) is not str or payload["domain"] not in PROVIDER_DOMAINS or payload["state"] != expected:
            raise ProtocolError("invalid provider acknowledgement")
    elif method in FACADE_METHODS:
        validate_facade_response(payload, method)
    elif method == "runtime.ready":
        closed(payload, {"state", "plugins"})
        # "blocked": a plugin did not start; the session admits nothing and ends in order (#1211).
        if type(payload["state"]) is not str or payload["state"] not in {"ready", "blocked"}:
            raise ProtocolError("invalid readiness")
        _plugins(payload["plugins"])
    elif method == "runtime.status":
        closed(payload, {"state", "plugins", "resources_remaining"})
        if type(payload["state"]) is not str or payload["state"] not in {"ready", "quiescing"}:
            raise ProtocolError("invalid runtime state")
        _plugins(payload["plugins"])
        integer(payload["resources_remaining"], 0, 4096)
    elif method == "runtime.quiesce":
        closed(payload, {"state"})
        if payload["state"] != "quiescing":
            raise ProtocolError("invalid quiescence")
    elif method == "runtime.shutdown":
        closed(payload, {"state", "resources_remaining", "cordis_disposal"})
        if payload["state"] != "stopped" or type(payload["cordis_disposal"]) is not str or payload["cordis_disposal"] not in {"confirmed", "unconfirmed"}:
            raise ProtocolError("invalid shutdown")
        integer(payload["resources_remaining"], 0, 4096)
    elif method == "invocation.cancel":
        closed(payload, {"cancelled"})
        if type(payload["cancelled"]) is not bool:
            raise ProtocolError("invalid cancellation")
    else:
        raise ProtocolError("hello is a request only")
    return frame


def encode_frame(value: dict[str, Any]) -> bytes:
    validate_frame(value)
    _tree(value)
    data = json.dumps(value, separators=(",", ":"), allow_nan=False, ensure_ascii=False).encode("utf-8")
    if not 1 <= len(data) <= MAX_FRAME:
        raise ProtocolError("frame size exceeded")
    return struct.pack(">I", len(data)) + data


async def read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    try:
        header = await reader.readexactly(4)
        length = struct.unpack(">I", header)[0]
        if not 1 <= length <= MAX_FRAME:
            raise ProtocolError("frame size exceeded")
        return validate_frame(decode_json(await reader.readexactly(length)))
    except asyncio.IncompleteReadError as exc:
        raise ProtocolError("owned pipe lost or incomplete frame") from exc

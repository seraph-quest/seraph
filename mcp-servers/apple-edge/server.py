"""Pure-stdlib JSON-RPC 2.0 stdio MCP server for macOS Reminders, Calendar, and Notes.

Opt-in edge integration (``location: edge``, ``enabled: false`` by default).
Write tools fail closed unless ``confirmed: true`` (strict boolean) is passed.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from typing import Any, TextIO

from adapter import (
    AppleEdgeAdapter,
    AppleEdgeError,
    CreateEventInput,
    CreateReminderInput,
    SubprocessAppleScriptAdapter,
    serialize_items,
    validate_limit,
    validate_optional_iso,
    validate_safe_text,
)

SERVER_NAME = "seraph-apple-edge"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "apple_reminders_list",
        "description": "Read-only list of Apple Reminders items.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "list_name": {"type": "string"},
                "include_completed": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "apple_calendar_events_list",
        "description": "Read-only list of Apple Calendar events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "calendar_name": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "apple_notes_search",
        "description": "Read-only title search across Apple Notes.",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 200},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "apple_reminders_create",
        "description": "Approval-gated creation of a single Apple Reminder. Requires confirmed=true.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "confirmed"],
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "list_name": {"type": "string", "maxLength": 120},
                "notes": {"type": "string", "maxLength": 500},
                "due_iso": {"type": "string", "maxLength": 64},
                "confirmed": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "apple_calendar_event_create",
        "description": "Approval-gated creation of a single Apple Calendar event. Requires confirmed=true.",
        "inputSchema": {
            "type": "object",
            "required": ["title", "calendar_name", "start_iso", "end_iso", "confirmed"],
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "calendar_name": {"type": "string", "minLength": 1, "maxLength": 120},
                "start_iso": {"type": "string", "maxLength": 64},
                "end_iso": {"type": "string", "maxLength": 64},
                "location": {"type": "string", "maxLength": 200},
                "notes": {"type": "string", "maxLength": 500},
                "confirmed": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
]


def _require_confirmed(args: dict[str, Any], tool_name: str) -> None:
    if args.get("confirmed") is not True:
        raise AppleEdgeError(f"{tool_name} requires explicit operator confirmation (confirmed=true).")


def _reject_extra_keys(args: dict[str, Any], allowed: set[str]) -> None:
    extras = sorted(set(args.keys()) - allowed)
    if extras:
        raise AppleEdgeError(f"Unexpected arguments: {', '.join(extras)}")


def call_tool(adapter: AppleEdgeAdapter, name: str, raw_args: Any) -> dict[str, Any]:
    if not isinstance(raw_args, dict):
        return _tool_error("Tool arguments must be a JSON object.")
    try:
        if name == "apple_reminders_list":
            _reject_extra_keys(raw_args, {"list_name", "include_completed", "limit"})
            include_done = raw_args.get("include_completed", False)
            if not isinstance(include_done, bool):
                raise AppleEdgeError("include_completed must be a boolean.")
            items = adapter.list_reminders(
                list_name=raw_args.get("list_name"),
                include_completed=include_done,
                limit=validate_limit(raw_args.get("limit"), default=20),
            )
            return _tool_ok(serialize_items(items))

        if name == "apple_calendar_events_list":
            _reject_extra_keys(raw_args, {"calendar_name", "limit"})
            items = adapter.list_calendar_events(
                calendar_name=raw_args.get("calendar_name"),
                limit=validate_limit(raw_args.get("limit"), default=20),
            )
            return _tool_ok(serialize_items(items))

        if name == "apple_notes_search":
            _reject_extra_keys(raw_args, {"query", "limit"})
            query = validate_safe_text(raw_args.get("query"), field_name="query", max_length=200, required=True)
            items = adapter.search_notes(
                query=query,
                limit=validate_limit(raw_args.get("limit"), default=10),
            )
            return _tool_ok(serialize_items(items))

        if name == "apple_reminders_create":
            _reject_extra_keys(raw_args, {"title", "list_name", "notes", "due_iso", "confirmed"})
            _require_confirmed(raw_args, name)
            payload = CreateReminderInput(
                title=validate_safe_text(raw_args.get("title"), field_name="title", max_length=200, required=True),
                list_name=validate_safe_text(raw_args.get("list_name"), field_name="list_name", max_length=120, required=False) or None,
                notes=validate_safe_text(raw_args.get("notes"), field_name="notes", max_length=500, required=False) or None,
                due_iso=validate_optional_iso(raw_args.get("due_iso"), field_name="due_iso"),
            )
            created = adapter.create_reminder(payload)
            return _tool_ok(serialize_items([created]))

        if name == "apple_calendar_event_create":
            _reject_extra_keys(
                raw_args,
                {"title", "calendar_name", "start_iso", "end_iso", "location", "notes", "confirmed"},
            )
            _require_confirmed(raw_args, name)
            start_iso = validate_optional_iso(raw_args.get("start_iso"), field_name="start_iso")
            end_iso = validate_optional_iso(raw_args.get("end_iso"), field_name="end_iso")
            if not start_iso or not end_iso:
                raise AppleEdgeError("start_iso and end_iso are required.")
            start_dt = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
            end_dt = datetime.fromisoformat(end_iso.replace("Z", "+00:00"))
            if (start_dt.tzinfo is None) != (end_dt.tzinfo is None):
                raise AppleEdgeError("start_iso and end_iso must both include or omit timezone offsets.")
            if end_dt <= start_dt:
                raise AppleEdgeError("end_iso must be after start_iso.")
            payload_ev = CreateEventInput(
                title=validate_safe_text(raw_args.get("title"), field_name="title", max_length=200, required=True),
                calendar_name=validate_safe_text(raw_args.get("calendar_name"), field_name="calendar_name", max_length=120, required=True),
                start_iso=start_iso,
                end_iso=end_iso,
                location=validate_safe_text(raw_args.get("location"), field_name="location", max_length=200, required=False) or None,
                notes=validate_safe_text(raw_args.get("notes"), field_name="notes", max_length=500, required=False) or None,
            )
            created_ev = adapter.create_calendar_event(payload_ev)
            return _tool_ok(serialize_items([created_ev]))

        return _tool_error(f"Unknown tool: {name}")
    except AppleEdgeError as exc:
        return _tool_error(str(exc))


def _tool_ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def handle_jsonrpc_message(adapter: AppleEdgeAdapter, message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    is_notification = "id" not in message
    msg_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if is_notification or method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOL_DEFINITIONS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments", {})
        return {"jsonrpc": "2.0", "id": msg_id, "result": call_tool(adapter, name, args)}

    if msg_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(
    adapter: AppleEdgeAdapter,
    *,
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
) -> None:
    for line in stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()
            continue
        if not isinstance(message, dict):
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()
            continue
        reply = handle_jsonrpc_message(adapter, message)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve_stdio(SubprocessAppleScriptAdapter())

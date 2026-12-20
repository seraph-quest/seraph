"""Pure-stdlib JSON-RPC 2.0 stdio MCP server for local Markdown/Obsidian notes.

Opt-in edge integration (``location: edge``, ``enabled: false`` by default).
Pinned strictly to ``SERAPH_NOTES_ROOT``. ``notes_append_note`` fails closed
unless ``confirmed: true`` (strict boolean) is passed.
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from vault import LocalNotesError, LocalNotesVault, serialize

SERVER_NAME = "seraph-local-notes"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2024-11-05"
MAX_LINE_BYTES = 1024 * 1024

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "notes_list",
        "description": "List Markdown/text notes inside the configured vault root with tags and wikilinks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prefix": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "notes_read",
        "description": "Read one Markdown/text note inside the configured vault root (256 KiB cap).",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "minLength": 1},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "notes_search",
        "description": "Search notes by path, text, #tags, or [[wikilinks]].",
        "inputSchema": {
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "notes_append_note",
        "description": "Approval-gated append to an existing note. Requires confirmed=true.",
        "inputSchema": {
            "type": "object",
            "required": ["path", "content", "confirmed"],
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "content": {"type": "string", "minLength": 1},
                "confirmed": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
    },
]


def _reject_extra_keys(args: dict[str, Any], allowed: set[str]) -> None:
    extras = sorted(set(args.keys()) - allowed)
    if extras:
        raise LocalNotesError(f"Unexpected arguments: {', '.join(extras)}")


def _tool_ok(payload: Any) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(serialize(payload), ensure_ascii=False)}], "isError": False}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def call_tool(vault: LocalNotesVault, name: str, raw_args: Any) -> dict[str, Any]:
    if not isinstance(raw_args, dict):
        return _tool_error("Tool arguments must be a JSON object.")
    try:
        if name == "notes_list":
            _reject_extra_keys(raw_args, {"prefix", "limit"})
            return _tool_ok(vault.list_notes(prefix=raw_args.get("prefix"), limit=raw_args.get("limit", 20)))
        if name == "notes_read":
            _reject_extra_keys(raw_args, {"path"})
            return _tool_ok(vault.read_note(raw_args.get("path")))  # type: ignore[arg-type]
        if name == "notes_search":
            _reject_extra_keys(raw_args, {"query", "limit"})
            return _tool_ok(vault.search_notes(query=raw_args.get("query"), limit=raw_args.get("limit", 10)))  # type: ignore[arg-type]
        if name == "notes_append_note":
            _reject_extra_keys(raw_args, {"path", "content", "confirmed"})
            if raw_args.get("confirmed") is not True:
                raise LocalNotesError("notes_append_note requires explicit operator confirmation (confirmed=true).")
            return _tool_ok(vault.append_note(raw_args.get("path"), raw_args.get("content")))  # type: ignore[arg-type]
        return _tool_error(f"Unknown tool: {name}")
    except LocalNotesError as exc:
        return _tool_error(str(exc))


def _rpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def handle_jsonrpc_message(vault: LocalNotesVault, message: dict[str, Any]) -> dict[str, Any] | None:
    if message.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid Request: jsonrpc must be '2.0'")

    is_notification = "id" not in message
    msg_id = message.get("id")
    if not is_notification:
        if msg_id is not None and (isinstance(msg_id, bool) or not isinstance(msg_id, (str, int))):
            return _rpc_error(None, -32600, "Invalid Request: id must be string, integer, or null")

    method = message.get("method")
    reply_id = None if is_notification else msg_id
    if not isinstance(method, str) or not method.strip():
        return _rpc_error(reply_id, -32600, "Invalid Request: method must be a non-empty string")

    if "params" in message and message["params"] is not None and not isinstance(message["params"], dict):
        return _rpc_error(reply_id, -32600, "Invalid Request: params must be an object")
    params: dict[str, Any] = message.get("params") or {}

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
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": call_tool(vault, str(params.get("name") or ""), params.get("arguments", {})),
        }
    return _rpc_error(msg_id, -32601, f"Method not found: {method}")


def serve_stdio(
    vault: LocalNotesVault,
    *,
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
) -> None:
    while True:
        line = stdin.readline(MAX_LINE_BYTES + 1)
        if not line:
            break
        if len(line) > MAX_LINE_BYTES and not line.endswith("\n"):
            while True:
                chunk = stdin.readline(MAX_LINE_BYTES + 1)
                if not chunk or chunk.endswith("\n"):
                    break
            stdout.write(json.dumps(_rpc_error(None, -32600, "Request too large")) + "\n")
            stdout.flush()
            continue
        stripped = line.strip()
        if not stripped:
            continue
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError:
            stdout.write(json.dumps(_rpc_error(None, -32700, "Parse error")) + "\n")
            stdout.flush()
            continue
        if not isinstance(message, dict):
            stdout.write(json.dumps(_rpc_error(None, -32600, "Invalid Request")) + "\n")
            stdout.flush()
            continue
        reply = handle_jsonrpc_message(vault, message)
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    try:
        serve_stdio(LocalNotesVault())
    except LocalNotesError as exc:
        sys.stderr.write(f"{SERVER_NAME}: {exc}\n")
        sys.exit(2)

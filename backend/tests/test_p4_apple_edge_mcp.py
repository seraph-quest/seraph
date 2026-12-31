"""Deterministic, TCC-free tests for the optional Apple Edge stdio MCP server."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

_APPLE_EDGE_DIR = Path(__file__).resolve().parents[2] / "mcp-servers" / "apple-edge"


def _load_apple_edge_modules() -> tuple[ModuleType, ModuleType]:
    adapter_spec = importlib.util.spec_from_file_location("_p4_apple_edge_adapter", _APPLE_EDGE_DIR / "adapter.py")
    assert adapter_spec is not None and adapter_spec.loader is not None
    adapter_mod = importlib.util.module_from_spec(adapter_spec)
    sys.modules["_p4_apple_edge_adapter"] = adapter_mod
    adapter_spec.loader.exec_module(adapter_mod)

    server_spec = importlib.util.spec_from_file_location("_p4_apple_edge_server", _APPLE_EDGE_DIR / "server.py")
    assert server_spec is not None and server_spec.loader is not None
    server_mod = importlib.util.module_from_spec(server_spec)
    prior_adapter = sys.modules.get("adapter")
    sys.modules["adapter"] = adapter_mod
    sys.modules["_p4_apple_edge_server"] = server_mod
    try:
        server_spec.loader.exec_module(server_mod)
    finally:
        if prior_adapter is None:
            sys.modules.pop("adapter", None)
        else:
            sys.modules["adapter"] = prior_adapter
    return adapter_mod, server_mod


apple_adapter, apple_server = _load_apple_edge_modules()


def _make_fake_adapter() -> apple_adapter.FakeAppleEdgeAdapter:
    return apple_adapter.FakeAppleEdgeAdapter(
        reminders=[
            apple_adapter.ReminderItem(
                id="r-1",
                title="Buy coffee",
                list_name="Personal",
                completed=False,
            ),
            apple_adapter.ReminderItem(
                id="r-2",
                title="Archived task",
                list_name="Personal",
                completed=True,
            ),
        ],
        events=[
            apple_adapter.CalendarEventItem(
                id="e-1",
                title="Design review",
                calendar_name="Work",
                start_iso="2026-12-20T10:00:00Z",
                end_iso="2026-12-20T11:00:00Z",
            )
        ],
        notes=[
            apple_adapter.NoteSummary(
                id="n-1",
                title="Seraph architecture memo",
                folder="Notes",
            )
        ],
    )


def test_stdio_jsonrpc_roundtrip_initialize_list_and_read_tools():
    fake = _make_fake_adapter()
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "apple_reminders_list", "arguments": {"limit": 10}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "apple_calendar_events_list", "arguments": {"calendar_name": "Work"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "apple_notes_search", "arguments": {"query": "seraph"}},
        },
    ]
    stdin = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
    stdout = io.StringIO()
    apple_server.serve_stdio(fake, stdin=stdin, stdout=stdout)

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert [line["id"] for line in lines] == [1, 2, 3, 4, 5]
    assert lines[0]["result"]["serverInfo"]["name"] == "seraph-apple-edge"
    tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
    assert tool_names == {
        "apple_reminders_list",
        "apple_calendar_events_list",
        "apple_notes_search",
        "apple_reminders_create",
        "apple_calendar_event_create",
    }

    reminders = json.loads(lines[2]["result"]["content"][0]["text"])
    assert len(reminders) == 1
    assert reminders[0]["id"] == "r-1"

    events = json.loads(lines[3]["result"]["content"][0]["text"])
    assert events[0]["title"] == "Design review"

    notes = json.loads(lines[4]["result"]["content"][0]["text"])
    assert notes[0]["title"] == "Seraph architecture memo"


def test_write_tools_fail_closed_without_confirmed_true_and_reject_bad_inputs():
    fake = _make_fake_adapter()

    # Missing confirmed
    res = apple_server.call_tool(fake, "apple_reminders_create", {"title": "Test"})
    assert res["isError"] is True
    assert "confirmed=true" in res["content"][0]["text"]
    assert len(fake.reminders) == 2

    # String "true" is NOT strict boolean True
    res = apple_server.call_tool(fake, "apple_reminders_create", {"title": "Test", "confirmed": "true"})
    assert res["isError"] is True

    # Control characters rejected
    res = apple_server.call_tool(fake, "apple_reminders_create", {"title": "Bad\nTitle", "confirmed": True})
    assert res["isError"] is True

    # Valid confirmed reminder write succeeds
    res = apple_server.call_tool(
        fake,
        "apple_reminders_create",
        {"title": "Ship P4", "list_name": "Work", "confirmed": True},
    )
    assert res["isError"] is False
    created = json.loads(res["content"][0]["text"])
    assert created[0]["title"] == "Ship P4"
    assert len(fake.reminders) == 3

    # Calendar event without confirmation fails closed
    ev_fail = apple_server.call_tool(
        fake,
        "apple_calendar_event_create",
        {
            "title": "Sync",
            "calendar_name": "Work",
            "start_iso": "2026-12-21T09:00:00Z",
            "end_iso": "2026-12-21T09:30:00Z",
            "confirmed": False,
        },
    )
    assert ev_fail["isError"] is True


def test_subprocess_adapter_parameterizes_osascript_argv_and_fails_closed_off_macos():
    sub = apple_adapter.SubprocessAppleScriptAdapter()

    # Non-macOS fails closed without calling subprocess.run
    with patch.object(apple_adapter.sys, "platform", "linux"):
        with patch.object(apple_adapter.subprocess, "run") as mock_run:
            with pytest.raises(apple_adapter.AppleEdgeError, match="macOS"):
                sub.list_reminders()
            mock_run.assert_not_called()

    # macOS passes untrusted input strictly after '--' as argv, never interpolated
    class _FakeProc:
        returncode = 0
        stdout = ""
        stderr = ""

    evil_query = 'foo" & do shell script "id" & "'
    with patch.object(apple_adapter.sys, "platform", "darwin"):
        with patch.object(apple_adapter.subprocess, "run", return_value=_FakeProc()) as mock_run:
            assert sub.search_notes(query=evil_query, limit=5) == []
            cmd = mock_run.call_args.args[0]
            assert cmd[0] == "osascript"
            assert cmd[1] == "-e"
            assert evil_query not in cmd[2]
            assert cmd[3] == "--"
            assert cmd[4] == evil_query
            assert cmd[5] == "5"


def test_subprocess_create_reminder_and_event_use_numeric_date_argv():
    sub = apple_adapter.SubprocessAppleScriptAdapter()

    class _FakeProc:
        def __init__(self, stdout: str) -> None:
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    with patch.object(apple_adapter.sys, "platform", "darwin"):
        with patch.object(
            apple_adapter.subprocess,
            "run",
            return_value=_FakeProc("rem-1\x1fPay rent\x1fPersonal\x1ffalse\x1f2026-12-21"),
        ) as mock_run:
            item = sub.create_reminder(
                apple_adapter.CreateReminderInput(
                    title="Pay rent",
                    list_name="Personal",
                    due_iso="2026-12-21T09:30:00Z",
                )
            )
            assert item.due_iso == "2026-12-21T09:30:00Z"
            cmd = mock_run.call_args.args[0]
            assert cmd[3] == "--"
            assert cmd[7] == "1"
            assert len(cmd[8:14]) == 6
            assert all(part.isdigit() for part in cmd[8:14])

        # When Reminders omits saved due date, return None instead of lying
        with patch.object(
            apple_adapter.subprocess,
            "run",
            return_value=_FakeProc("rem-2\x1fNo due\x1fPersonal\x1ffalse\x1f"),
        ):
            item_no_due = sub.create_reminder(
                apple_adapter.CreateReminderInput(
                    title="No due",
                    list_name="Personal",
                    due_iso="2026-12-21T09:30:00Z",
                )
            )
            assert item_no_due.due_iso is None

        # Calendar event passes numeric start/end parts, never raw ISO strings
        with patch.object(
            apple_adapter.subprocess,
            "run",
            return_value=_FakeProc("evt-1\x1fSync\x1fWork\x1fs\x1fe\x1fHQ"),
        ) as mock_run:
            ev = sub.create_calendar_event(
                apple_adapter.CreateEventInput(
                    title="Sync",
                    calendar_name="Work",
                    start_iso="2026-12-21T09:00:00Z",
                    end_iso="2026-12-21T09:30:00Z",
                    location="HQ",
                )
            )
            assert ev.id == "evt-1"
            assert ev.start_iso == "2026-12-21T09:00:00Z"
            cmd = mock_run.call_args.args[0]
            assert "date startStr" not in cmd[2]
            assert len(cmd[6:18]) == 12
            assert all(part.isdigit() for part in cmd[6:18])


def test_event_date_ordering_and_jsonrpc_strictness():
    fake = _make_fake_adapter()
    # end_iso <= start_iso rejected
    bad_ev = apple_server.call_tool(
        fake,
        "apple_calendar_event_create",
        {
            "title": "Bad",
            "calendar_name": "Work",
            "start_iso": "2026-12-21T10:00:00Z",
            "end_iso": "2026-12-21T09:00:00Z",
            "confirmed": True,
        },
    )
    assert bad_ev["isError"] is True
    assert "after start_iso" in bad_ev["content"][0]["text"]

    # Mixed naive/aware rejected
    mixed_ev = apple_server.call_tool(
        fake,
        "apple_calendar_event_create",
        {
            "title": "Mixed",
            "calendar_name": "Work",
            "start_iso": "2026-12-21T10:00:00",
            "end_iso": "2026-12-21T11:00:00Z",
            "confirmed": True,
        },
    )
    assert mixed_ev["isError"] is True

    # Non-object JSON returns -32600; notification without id returns no reply
    stdin = io.StringIO("[]\n" + json.dumps({"jsonrpc": "2.0", "method": "ping"}) + "\n")
    stdout = io.StringIO()
    apple_server.serve_stdio(fake, stdin=stdin, stdout=stdout)
    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(lines) == 1
    assert lines[0]["error"]["code"] == -32600

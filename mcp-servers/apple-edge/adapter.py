"""Typed Apple Reminders, Calendar, and Notes adapters for macOS edge MCP.

All untrusted arguments are passed via ``osascript`` ``on run argv`` positional
arguments rather than interpolated into AppleScript source text, preventing
AppleScript injection. Non-macOS hosts fail closed without invoking ``osascript``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Protocol

_OSASCRIPT_TIMEOUT_SECONDS = 10
_MAX_OUTPUT_BYTES = 256 * 1024
_MAX_TEXT_LEN = 500
_MAX_LIST_LIMIT = 50

_RECORD_SEP = "\x1e"
_FIELD_SEP = "\x1f"


class AppleEdgeError(RuntimeError):
    """Fail-closed domain error for Apple edge operations."""


@dataclass(frozen=True)
class ReminderItem:
    id: str
    title: str
    list_name: str
    completed: bool
    due_iso: str | None = None


@dataclass(frozen=True)
class CalendarEventItem:
    id: str
    title: str
    calendar_name: str
    start_iso: str
    end_iso: str
    location: str | None = None


@dataclass(frozen=True)
class NoteSummary:
    id: str
    title: str
    folder: str
    modified_iso: str | None = None


@dataclass(frozen=True)
class CreateReminderInput:
    title: str
    list_name: str | None = None
    notes: str | None = None
    due_iso: str | None = None


@dataclass(frozen=True)
class CreateEventInput:
    title: str
    calendar_name: str
    start_iso: str
    end_iso: str
    location: str | None = None
    notes: str | None = None


class AppleEdgeAdapter(Protocol):
    def list_reminders(self, *, list_name: str | None = None, include_completed: bool = False, limit: int = 20) -> list[ReminderItem]: ...

    def list_calendar_events(self, *, calendar_name: str | None = None, limit: int = 20) -> list[CalendarEventItem]: ...

    def search_notes(self, *, query: str, limit: int = 10) -> list[NoteSummary]: ...

    def create_reminder(self, payload: CreateReminderInput) -> ReminderItem: ...

    def create_calendar_event(self, payload: CreateEventInput) -> CalendarEventItem: ...


def validate_safe_text(value: Any, *, field_name: str, max_length: int = _MAX_TEXT_LEN, required: bool = True) -> str:
    if value is None:
        if required:
            raise AppleEdgeError(f"{field_name} is required.")
        return ""
    if not isinstance(value, str):
        raise AppleEdgeError(f"{field_name} must be a string.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise AppleEdgeError(f"{field_name} must not contain control characters.")
    trimmed = value.strip()
    if required and not trimmed:
        raise AppleEdgeError(f"{field_name} must not be empty.")
    if len(trimmed) > max_length:
        raise AppleEdgeError(f"{field_name} exceeds {max_length} characters.")
    return trimmed


def validate_optional_iso(value: Any, *, field_name: str) -> str | None:
    if value is None:
        return None
    text = validate_safe_text(value, field_name=field_name, max_length=64, required=True)
    normalized = text.replace("Z", "+00:00")
    try:
        datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise AppleEdgeError(f"{field_name} must be a valid ISO-8601 timestamp.") from exc
    return text


def iso_to_local_components(iso_str: str) -> tuple[int, int, int, int, int, int]:
    """Parse an ISO-8601 timestamp and return local (y, m, d, hh, mm, ss) integers."""
    parsed = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return (parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, parsed.second)


def validate_limit(value: Any, *, default: int = 20) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise AppleEdgeError("limit must be an integer.")
    if value < 1 or value > _MAX_LIST_LIMIT:
        raise AppleEdgeError(f"limit must be between 1 and {_MAX_LIST_LIMIT}.")
    return value


_LIST_REMINDERS_SCRIPT = """
on run argv
  set filterList to item 1 of argv
  set includeDone to (item 2 of argv) is "true"
  set maxItems to (item 3 of argv) as integer
  set recSep to ASCII character 30
  set fldSep to ASCII character 31
  set outLines to {}
  set collected to 0
  tell application "Reminders"
    repeat with l in lists
      set lname to name of l
      if filterList is "" or lname is filterList then
        repeat with r in reminders of l
          set isDone to completed of r
          if includeDone or (not isDone) then
            set dueStr to ""
            try
              set d to due date of r
              if d is not missing value then set dueStr to (d as string)
            end try
            set end of outLines to ((id of r) as string) & fldSep & (name of r) & fldSep & lname & fldSep & (isDone as string) & fldSep & dueStr
            set collected to collected + 1
            if collected >= maxItems then exit repeat
          end if
        end repeat
      end if
      if collected >= maxItems then exit repeat
    end repeat
  end tell
  set AppleScript's text item delimiters to recSep
  return outLines as string
end run
"""

_LIST_EVENTS_SCRIPT = """
on run argv
  set filterCal to item 1 of argv
  set maxItems to (item 2 of argv) as integer
  set recSep to ASCII character 30
  set fldSep to ASCII character 31
  set outLines to {}
  set collected to 0
  tell application "Calendar"
    repeat with c in calendars
      set cname to name of c
      if filterCal is "" or cname is filterCal then
        repeat with ev in events of c
          set locStr to ""
          try
            set locVal to location of ev
            if locVal is not missing value then set locStr to locVal as string
          end try
          set end of outLines to (uid of ev) & fldSep & (summary of ev) & fldSep & cname & fldSep & ((start date of ev) as string) & fldSep & ((end date of ev) as string) & fldSep & locStr
          set collected to collected + 1
          if collected >= maxItems then exit repeat
        end repeat
      end if
      if collected >= maxItems then exit repeat
    end repeat
  end tell
  set AppleScript's text item delimiters to recSep
  return outLines as string
end run
"""

_SEARCH_NOTES_SCRIPT = """
on run argv
  set needle to item 1 of argv
  set maxItems to (item 2 of argv) as integer
  set recSep to ASCII character 30
  set fldSep to ASCII character 31
  set outLines to {}
  set collected to 0
  tell application "Notes"
    set matched to every note whose name contains needle
    repeat with n in matched
      set fname to ""
      try
        set fname to name of container of n
      end try
      set modStr to ""
      try
        set modStr to (modification date of n) as string
      end try
      set end of outLines to (id of n) & fldSep & (name of n) & fldSep & fname & fldSep & modStr
      set collected to collected + 1
      if collected >= maxItems then exit repeat
    end repeat
  end tell
  set AppleScript's text item delimiters to recSep
  return outLines as string
end run
"""

_CREATE_REMINDER_SCRIPT = """
on makeDateFromParts(y, m, d, hh, mm, ss)
  set dt to current date
  set day of dt to 1
  set year of dt to (y as integer)
  set month of dt to (m as integer)
  set day of dt to (d as integer)
  set time of dt to ((hh as integer) * 3600 + (mm as integer) * 60 + (ss as integer))
  return dt
end makeDateFromParts

on run argv
  set remTitle to item 1 of argv
  set listName to item 2 of argv
  set remNotes to item 3 of argv
  set hasDue to (item 4 of argv) is "1"
  set fldSep to ASCII character 31
  set dueVal to missing value
  if hasDue then
    set dueVal to my makeDateFromParts(item 5 of argv, item 6 of argv, item 7 of argv, item 8 of argv, item 9 of argv, item 10 of argv)
  end if
  tell application "Reminders"
    if listName is not "" then
      set targetList to list listName
      if hasDue then
        set newRem to make new reminder at end of reminders of targetList with properties {name:remTitle, body:remNotes, due date:dueVal}
      else
        set newRem to make new reminder at end of reminders of targetList with properties {name:remTitle, body:remNotes}
      end if
      set outList to listName
    else
      if hasDue then
        set newRem to make new reminder with properties {name:remTitle, body:remNotes, due date:dueVal}
      else
        set newRem to make new reminder with properties {name:remTitle, body:remNotes}
      end if
      set outList to name of default list
    end if
    set dueOut to ""
    try
      set savedDue to due date of newRem
      if savedDue is not missing value then set dueOut to (savedDue as string)
    end try
    return ((id of newRem) as string) & fldSep & (name of newRem) & fldSep & outList & fldSep & "false" & fldSep & dueOut
  end tell
end run
"""

_CREATE_EVENT_SCRIPT = """
on makeDateFromParts(y, m, d, hh, mm, ss)
  set dt to current date
  set day of dt to 1
  set year of dt to (y as integer)
  set month of dt to (m as integer)
  set day of dt to (d as integer)
  set time of dt to ((hh as integer) * 3600 + (mm as integer) * 60 + (ss as integer))
  return dt
end makeDateFromParts

on run argv
  set evTitle to item 1 of argv
  set calName to item 2 of argv
  set sDate to my makeDateFromParts(item 3 of argv, item 4 of argv, item 5 of argv, item 6 of argv, item 7 of argv, item 8 of argv)
  set eDate to my makeDateFromParts(item 9 of argv, item 10 of argv, item 11 of argv, item 12 of argv, item 13 of argv, item 14 of argv)
  set evLoc to item 15 of argv
  set evNotes to item 16 of argv
  set fldSep to ASCII character 31
  tell application "Calendar"
    set targetCal to calendar calName
    set newEv to make new event at end of events of targetCal with properties {summary:evTitle, start date:sDate, end date:eDate, location:evLoc, description:evNotes}
    return (uid of newEv) & fldSep & (summary of newEv) & fldSep & calName & fldSep & (sDate as string) & fldSep & (eDate as string) & fldSep & evLoc
  end tell
end run
"""


class SubprocessAppleScriptAdapter:
    """macOS-only adapter executing static parameterized AppleScripts via osascript."""

    def _run_script(self, script: str, args: list[str]) -> str:
        if sys.platform != "darwin":
            raise AppleEdgeError("Apple edge MCP requires macOS (darwin).")
        cmd = ["osascript", "-e", script, "--", *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=_OSASCRIPT_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AppleEdgeError("osascript timed out.") from exc
        except OSError as exc:
            raise AppleEdgeError(f"Failed to run osascript: {exc}") from exc
        if proc.returncode != 0:
            err = (proc.stderr or "osascript exited with error").strip()[:300]
            raise AppleEdgeError(err)
        raw = proc.stdout or ""
        if len(raw.encode("utf-8")) > _MAX_OUTPUT_BYTES:
            raise AppleEdgeError("osascript output exceeded maximum allowed size.")
        return raw.strip()

    def list_reminders(
        self,
        *,
        list_name: str | None = None,
        include_completed: bool = False,
        limit: int = 20,
    ) -> list[ReminderItem]:
        safe_list = validate_safe_text(list_name, field_name="list_name", required=False)
        safe_limit = validate_limit(limit, default=20)
        raw = self._run_script(
            _LIST_REMINDERS_SCRIPT,
            [safe_list, "true" if include_completed else "false", str(safe_limit)],
        )
        if not raw:
            return []
        items: list[ReminderItem] = []
        for record in raw.split(_RECORD_SEP):
            parts = record.split(_FIELD_SEP)
            if len(parts) < 4:
                continue
            items.append(
                ReminderItem(
                    id=parts[0],
                    title=parts[1],
                    list_name=parts[2],
                    completed=parts[3].lower() == "true",
                    due_iso=parts[4] if len(parts) > 4 and parts[4] else None,
                )
            )
        return items

    def list_calendar_events(
        self,
        *,
        calendar_name: str | None = None,
        limit: int = 20,
    ) -> list[CalendarEventItem]:
        safe_cal = validate_safe_text(calendar_name, field_name="calendar_name", required=False)
        safe_limit = validate_limit(limit, default=20)
        raw = self._run_script(_LIST_EVENTS_SCRIPT, [safe_cal, str(safe_limit)])
        if not raw:
            return []
        items: list[CalendarEventItem] = []
        for record in raw.split(_RECORD_SEP):
            parts = record.split(_FIELD_SEP)
            if len(parts) < 5:
                continue
            items.append(
                CalendarEventItem(
                    id=parts[0],
                    title=parts[1],
                    calendar_name=parts[2],
                    start_iso=parts[3],
                    end_iso=parts[4],
                    location=parts[5] if len(parts) > 5 and parts[5] else None,
                )
            )
        return items

    def search_notes(self, *, query: str, limit: int = 10) -> list[NoteSummary]:
        safe_query = validate_safe_text(query, field_name="query", max_length=200, required=True)
        safe_limit = validate_limit(limit, default=10)
        raw = self._run_script(_SEARCH_NOTES_SCRIPT, [safe_query, str(safe_limit)])
        if not raw:
            return []
        items: list[NoteSummary] = []
        for record in raw.split(_RECORD_SEP):
            parts = record.split(_FIELD_SEP)
            if len(parts) < 3:
                continue
            items.append(
                NoteSummary(
                    id=parts[0],
                    title=parts[1],
                    folder=parts[2],
                    modified_iso=parts[3] if len(parts) > 3 and parts[3] else None,
                )
            )
        return items

    def create_reminder(self, payload: CreateReminderInput) -> ReminderItem:
        if payload.due_iso:
            due_parts = [str(part) for part in iso_to_local_components(payload.due_iso)]
            args = [payload.title, payload.list_name or "", payload.notes or "", "1", *due_parts]
        else:
            args = [payload.title, payload.list_name or "", payload.notes or "", "0"]
        raw = self._run_script(_CREATE_REMINDER_SCRIPT, args)
        parts = raw.split(_FIELD_SEP)
        if len(parts) < 3:
            raise AppleEdgeError("Unexpected response from Reminders create script.")
        saved_due = payload.due_iso if (payload.due_iso and len(parts) > 4 and parts[4]) else None
        return ReminderItem(
            id=parts[0],
            title=parts[1],
            list_name=parts[2],
            completed=False,
            due_iso=saved_due,
        )

    def create_calendar_event(self, payload: CreateEventInput) -> CalendarEventItem:
        start_parts = [str(part) for part in iso_to_local_components(payload.start_iso)]
        end_parts = [str(part) for part in iso_to_local_components(payload.end_iso)]
        raw = self._run_script(
            _CREATE_EVENT_SCRIPT,
            [
                payload.title,
                payload.calendar_name,
                *start_parts,
                *end_parts,
                payload.location or "",
                payload.notes or "",
            ],
        )
        parts = raw.split(_FIELD_SEP)
        if len(parts) < 5:
            raise AppleEdgeError("Unexpected response from Calendar create script.")
        return CalendarEventItem(
            id=parts[0],
            title=parts[1],
            calendar_name=parts[2],
            start_iso=payload.start_iso,
            end_iso=payload.end_iso,
            location=parts[5] if len(parts) > 5 and parts[5] else None,
        )


class FakeAppleEdgeAdapter:
    """In-memory fake adapter for deterministic, TCC-free CI testing."""

    def __init__(
        self,
        *,
        reminders: list[ReminderItem] | None = None,
        events: list[CalendarEventItem] | None = None,
        notes: list[NoteSummary] | None = None,
    ) -> None:
        self.reminders: list[ReminderItem] = list(reminders or [])
        self.events: list[CalendarEventItem] = list(events or [])
        self.notes: list[NoteSummary] = list(notes or [])

    def list_reminders(
        self,
        *,
        list_name: str | None = None,
        include_completed: bool = False,
        limit: int = 20,
    ) -> list[ReminderItem]:
        safe_list = validate_safe_text(list_name, field_name="list_name", required=False)
        safe_limit = validate_limit(limit, default=20)
        matched = [
            item
            for item in self.reminders
            if (not safe_list or item.list_name == safe_list)
            and (include_completed or not item.completed)
        ]
        return matched[:safe_limit]

    def list_calendar_events(
        self,
        *,
        calendar_name: str | None = None,
        limit: int = 20,
    ) -> list[CalendarEventItem]:
        safe_cal = validate_safe_text(calendar_name, field_name="calendar_name", required=False)
        safe_limit = validate_limit(limit, default=20)
        matched = [item for item in self.events if not safe_cal or item.calendar_name == safe_cal]
        return matched[:safe_limit]

    def search_notes(self, *, query: str, limit: int = 10) -> list[NoteSummary]:
        safe_query = validate_safe_text(query, field_name="query", max_length=200, required=True).lower()
        safe_limit = validate_limit(limit, default=10)
        matched = [item for item in self.notes if safe_query in item.title.lower()]
        return matched[:safe_limit]

    def create_reminder(self, payload: CreateReminderInput) -> ReminderItem:
        item = ReminderItem(
            id=f"fake-rem-{len(self.reminders) + 1}",
            title=payload.title,
            list_name=payload.list_name or "Reminders",
            completed=False,
            due_iso=payload.due_iso,
        )
        self.reminders.append(item)
        return item

    def create_calendar_event(self, payload: CreateEventInput) -> CalendarEventItem:
        item = CalendarEventItem(
            id=f"fake-evt-{len(self.events) + 1}",
            title=payload.title,
            calendar_name=payload.calendar_name,
            start_iso=payload.start_iso,
            end_iso=payload.end_iso,
            location=payload.location,
        )
        self.events.append(item)
        return item


def serialize_items(items: list[Any]) -> str:
    return json.dumps([asdict(item) for item in items], ensure_ascii=False)

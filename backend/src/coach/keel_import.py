"""Lossless logical Keel rows for the operator-authorized journal import.

The caller supplies rows from a single read-only snapshot. This module has no
file, database, runtime or authority access.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from contextlib import closing
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


KeelRecordKind = Literal["pain", "issue", "principle", "decision", "goal", "self_image", "win"]
KeelIdentity = Annotated[str, Field(min_length=1)]
KeelSqlRow = Mapping[str, object]


class _KeelRow(BaseModel):
    # Source values can contain private text. Validation errors describe the
    # position and type of a failure without including the value in their text.
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class KeelThread(_KeelRow):
    id: KeelIdentity
    title: str
    messages: str
    created_at: int
    updated_at: int
    mode: str | None = None
    about_record: str | None = None
    deleted_at: int | None = None


class KeelRecord(_KeelRow):
    id: KeelIdentity
    type: KeelRecordKind
    title: str
    status: str
    # Keep the original JSON text, including keys Seraph does not interpret.
    data: str
    confirmed: Literal[0, 1]
    thread_id: str | None
    due_at: int | None
    created_at: int
    updated_at: int
    deleted_at: int | None = None


class KeelPrincipleOutcome(_KeelRow):
    id: KeelIdentity
    principle_id: KeelIdentity
    worked: Literal[0, 1]
    note: str | None
    thread_id: str | None
    created_at: int


class KeelPractice(_KeelRow):
    id: KeelIdentity
    record_id: KeelIdentity
    kind: Literal["rehearsal", "evidence"]
    note: str | None
    thread_id: str | None
    created_at: int


class KeelActivity(_KeelRow):
    id: KeelIdentity
    exercise: str
    day: str
    at: int
    record_id: str | None
    thread_id: str | None


class KeelSetting(_KeelRow):
    key: KeelIdentity
    value: str


class KeelSnapshot(_KeelRow):
    threads: tuple[KeelThread, ...]
    records: tuple[KeelRecord, ...]
    principle_outcomes: tuple[KeelPrincipleOutcome, ...]
    practice: tuple[KeelPractice, ...] = ()
    activity: tuple[KeelActivity, ...] = ()
    kv: tuple[KeelSetting, ...]

    @model_validator(mode="after")
    def unique_source_keys(self) -> KeelSnapshot:
        for table in (self.threads, self.records, self.principle_outcomes, self.practice, self.activity):
            if len({row.id for row in table}) != len(table):
                raise ValueError("Keel source table has duplicate ids")
        if len({row.key for row in self.kv}) != len(self.kv):
            raise ValueError("Keel source settings have duplicate keys")
        return self

    def import_counts(self) -> dict[str, int]:
        counts = {
            "threads": len(self.threads),
            "principle_outcomes": len(self.principle_outcomes),
            "practice": len(self.practice),
            "activity": len(self.activity),
            "settings": len(self.kv),
        }
        for kind in ("pain", "issue", "principle", "decision", "goal", "self_image", "win"):
            counts[kind] = 0
        for record in self.records:
            counts[record.type] += 1
        return counts

    def fingerprint(self) -> str:
        """Hash logical source content, independent of SQLite row order or FTS."""
        ordered = self.model_copy(
            update={
                "threads": tuple(sorted(self.threads, key=lambda row: row.id)),
                "records": tuple(sorted(self.records, key=lambda row: row.id)),
                "principle_outcomes": tuple(sorted(self.principle_outcomes, key=lambda row: row.id)),
                "practice": tuple(sorted(self.practice, key=lambda row: row.id)),
                "activity": tuple(sorted(self.activity, key=lambda row: row.id)),
                "kv": tuple(sorted(self.kv, key=lambda row: row.key)),
            }
        )
        return hashlib.sha256(ordered.model_dump_json().encode("utf-8")).hexdigest()


def decode_keel_snapshot(tables: Mapping[str, Iterable[KeelSqlRow]]) -> KeelSnapshot:
    """Validate the known logical tables; the caller excludes derived FTS tables."""
    return KeelSnapshot.model_validate(
        {name: tuple(dict(row) for row in rows) for name, rows in tables.items()},
    )


MAX_KEEL_FILE_BYTES = 32 * 1024 * 1024
_LOGICAL_TABLES = ("threads", "records", "principle_outcomes", "practice", "activity", "kv")
_DERIVED_FTS_TABLES = frozenset({
    "records_fts", "records_fts_config", "records_fts_content",
    "records_fts_data", "records_fts_docsize", "records_fts_idx",
})


class KeelImportInputError(ValueError):
    """Typed recovery reason without any source values."""


def decode_keel_file(payload: bytes, *, cancelled: Callable[[], bool] | None = None) -> KeelSnapshot:
    """Read a standalone SQLite export without opening any source path."""
    if len(payload) > MAX_KEEL_FILE_BYTES:
        raise KeelImportInputError("coach_keel_file_too_large")
    if len(payload) < 100 or not payload.startswith(b"SQLite format 3\x00"):
        raise KeelImportInputError("coach_keel_file_not_sqlite")
    # WAL tables cannot be reconstructed from their main file alone. Refuse a
    # raw WAL database even when it happens to contain readable old pages.
    if payload[18:20] != b"\x01\x01":
        raise KeelImportInputError("coach_keel_standalone_export_required")

    try:
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("PRAGMA trusted_schema = OFF")
            connection.execute("PRAGMA query_only = ON")
            connection.deserialize(payload)
            connection.row_factory = sqlite3.Row
            if cancelled is not None:
                connection.set_progress_handler(lambda: int(cancelled()), 2048)
            table_types = {
                row["name"]: row["type"]
                for row in connection.execute("PRAGMA main.table_list")
                if row["name"] != "sqlite_schema"
            }
            if (
                table_types.keys() - set(_LOGICAL_TABLES) - _DERIVED_FTS_TABLES
                or any(table_types.get(name) not in (None, "table") for name in _LOGICAL_TABLES)
            ):
                raise KeelImportInputError("coach_keel_unsupported_source_schema")
            return decode_keel_snapshot({
                name: connection.execute(f"SELECT * FROM {name}")
                for name in _LOGICAL_TABLES if name in table_types
            })
    except (sqlite3.Error, ValidationError):
        # Never surface SQLite schema strings or validation input values.
        raise KeelImportInputError("coach_keel_unreadable_source") from None

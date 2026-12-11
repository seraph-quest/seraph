"""Fixture schema and values use Keel b3fbfe8's logical journal columns."""

import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from src.coach.keel_import import decode_keel_snapshot


@pytest.fixture
def keel_tables(tmp_path):
    with closing(sqlite3.connect(tmp_path / "keel-fixture.db")) as source:
        source.row_factory = sqlite3.Row
        source.executescript(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, messages TEXT NOT NULL,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                mode TEXT, about_record TEXT, deleted_at INTEGER
            );
            CREATE TABLE records (
                id TEXT PRIMARY KEY, type TEXT NOT NULL, title TEXT NOT NULL,
                status TEXT NOT NULL, data TEXT NOT NULL, confirmed INTEGER NOT NULL,
                thread_id TEXT, due_at INTEGER, created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL, deleted_at INTEGER
            );
            CREATE TABLE principle_outcomes (
                id TEXT PRIMARY KEY, principle_id TEXT NOT NULL, worked INTEGER NOT NULL,
                note TEXT, thread_id TEXT, created_at INTEGER NOT NULL
            );
            CREATE TABLE practice (
                id TEXT PRIMARY KEY, record_id TEXT NOT NULL, kind TEXT NOT NULL,
                note TEXT, thread_id TEXT, created_at INTEGER NOT NULL
            );
            CREATE TABLE activity (
                id TEXT PRIMARY KEY, exercise TEXT NOT NULL, day TEXT NOT NULL,
                at INTEGER NOT NULL, record_id TEXT, thread_id TEXT
            );
            CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO threads VALUES (
                'th_1', 'My thread', '[{"role": "user", "parts": [{"type": "future", "v": 1}]}]',
                20, 25, 'reflect', 'pn_1', 42
            );
            INSERT INTO principle_outcomes VALUES ('oc_1', 'pr_1', 0, 'note', 'th_1', 35);
            INSERT INTO practice VALUES ('pc_1', 'si_1', 'evidence', NULL, 'th_1', 36);
            INSERT INTO activity VALUES ('ac_1', 'acted_as', '2026-12-10', 36, 'si_1', 'th_1');
            INSERT INTO kv VALUES ('stt:vocabulary', '[{"term":"Keel","heardAs":[]}]');
            INSERT INTO kv VALUES ('snooze:review', '60');
            INSERT INTO kv VALUES ('checkin:morning:2026-12-10', '21');
            INSERT INTO kv VALUES ('weekly_review_at', '24');
            INSERT INTO kv VALUES ('rest_days', '[0,6]');
            INSERT INTO kv VALUES ('rhythm:morning', '5');
            """
        )
        source.executemany(
            "INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (record_id, kind, kind, status, '{ "future_field": [1, null] }', confirmed,
                 "th_1", 50, 20, 30, deleted_at)
                for record_id, kind, status, confirmed, deleted_at in (
                    ("pn_1", "pain", "reflected", 1, None),
                    ("is_1", "issue", "open", 1, None),
                    ("pr_1", "principle", "active", 1, None),
                    ("dc_1", "decision", "reviewed", 0, None),
                    ("gl_1", "goal", "done", 1, 44),
                    ("si_1", "self_image", "living", 1, None),
                    ("wn_1", "win", "logged", 1, None),
                )
            ],
        )
        return {
            table: [dict(row) for row in source.execute(f"SELECT * FROM {table}")]
            for table in ("threads", "records", "principle_outcomes", "practice", "activity", "kv")
        }


def test_all_keel_table_fields_round_trip_without_normalizing_source(keel_tables):
    snapshot = decode_keel_snapshot(keel_tables)

    assert snapshot.model_dump(mode="json") == keel_tables
    assert snapshot.import_counts() == {
        "threads": 1,
        "principle_outcomes": 1,
        "practice": 1,
        "activity": 1,
        "settings": 6,
        "pain": 1,
        "issue": 1,
        "principle": 1,
        "decision": 1,
        "goal": 1,
        "self_image": 1,
        "win": 1,
    }
    reordered = {table: list(reversed(rows)) for table, rows in keel_tables.items()}
    assert decode_keel_snapshot(reordered).fingerprint() == snapshot.fingerprint()
    reordered["records"][0]["updated_at"] += 1
    assert decode_keel_snapshot(reordered).fingerprint() != snapshot.fingerprint()


def test_additive_legacy_source_columns_default_without_inventing_data(keel_tables):
    for column in ("mode", "about_record", "deleted_at"):
        del keel_tables["threads"][0][column]
    for row in keel_tables["records"]:
        del row["deleted_at"]
    del keel_tables["practice"], keel_tables["activity"]

    snapshot = decode_keel_snapshot(keel_tables)

    assert snapshot.threads[0].mode is None
    assert snapshot.threads[0].about_record is None
    assert snapshot.threads[0].deleted_at is None
    assert all(record.deleted_at is None for record in snapshot.records)
    assert snapshot.practice == snapshot.activity == ()


def test_refuses_unknown_source_fields_without_exposing_private_values(keel_tables):
    keel_tables["threads"][0]["future_field"] = "private content"

    with pytest.raises(ValidationError, match="future_field") as exc:
        decode_keel_snapshot(keel_tables)

    assert "private content" not in str(exc.value)


def test_refuses_duplicate_source_identity(keel_tables):
    keel_tables["records"].append(keel_tables["records"][0])

    with pytest.raises(ValidationError, match="duplicate ids"):
        decode_keel_snapshot(keel_tables)

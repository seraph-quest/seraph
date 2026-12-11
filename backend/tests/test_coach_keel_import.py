"""Fixture schema and values use Keel b3fbfe8's logical journal columns."""

import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from src.coach.keel_import import decode_keel_snapshot
from tests.support.clock import fake_clock  # noqa: F401 - fixture


@pytest.fixture
def keel_file(tmp_path):
    path = tmp_path / "keel-fixture.db"
    with closing(sqlite3.connect(path)) as source:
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
        source.commit()
    return path


@pytest.fixture
def keel_tables(keel_file):
    with closing(sqlite3.connect(keel_file)) as source:
        source.row_factory = sqlite3.Row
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


@pytest.fixture
async def coach_owners(db, monkeypatch):
    import hashlib
    from datetime import UTC, datetime

    from src.auth.service import authenticate_token
    from src.db.coach_models import ensure_coach_search
    from src.db.engine import get_session
    from src.db.models import OperatorIdentity, OperatorSession, RuntimeCompositionState
    from src.runtime_plugins.capability_seams import SeamActivation
    from src.runtime_plugins.coach_seam import coach_seam
    from src.runtime_plugins.ownership import DOMAIN_PROVIDERS, legacy_composition_digest
    from src.runtime_plugins.trust import COACH_DOMAIN

    activation = SeamActivation(COACH_DOMAIN, "cordis", 2, "c" * 64, DOMAIN_PROVIDERS[COACH_DOMAIN], "boot")
    monkeypatch.setattr(coach_seam, "evaluate", lambda: None)
    monkeypatch.setattr(coach_seam, "activation", activation)
    monkeypatch.setattr(coach_seam, "_journal_attached", True)
    tokens = []
    async with get_session() as session:
        await ensure_coach_search(await session.connection())
        session.add(RuntimeCompositionState(
            runtime_domain=COACH_DOMAIN,
            owner_kind=activation.owner_kind,
            epoch=activation.epoch,
            composition_digest=activation.composition_digest,
            state="ready",
            provider=activation.provider,
        ))
        session.add(RuntimeCompositionState(
            runtime_domain="seraph.goals.v1",
            owner_kind="legacy",
            epoch=1,
            composition_digest=legacy_composition_digest("seraph.goals.v1"),
            state="ready",
            provider=DOMAIN_PROVIDERS["seraph.goals.v1"],
        ))
        for index in range(2):
            identity = OperatorIdentity()
            session.add(identity)
            token = f"coach-test-token-{index}"
            root = OperatorSession(
                operator_identity_id=identity.id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            )
            session.add(root)
            tokens.append(token)
    return tuple([await authenticate_token(token, touch=False) for token in tokens])


async def test_import_replay_and_read_respect_private_owner_and_link_one_goal(keel_tables, coach_owners):
    from sqlalchemy import select

    from src.runtime_plugins.coach_seam import coach_seam
    from src.db.coach_models import CoachJournalItem
    from src.db.engine import get_session
    from src.db.models import Goal

    operator, other = coach_owners
    snapshot = decode_keel_snapshot(keel_tables)
    assert (await coach_seam.journal().import_keel_snapshot(operator, snapshot)).disposition == "imported"
    replay = await coach_seam.journal().import_keel_snapshot(operator, snapshot)
    assert replay.disposition == "already_imported"
    assert replay.counts == snapshot.import_counts()

    assert await coach_seam.journal().read_record(operator, "dc_1") == snapshot.records[3]
    assert await coach_seam.journal().read_record(other, "dc_1") is None
    assert await coach_seam.journal().read_record(operator, "gl_1") is None
    async with get_session() as session:
        goals = list((await session.execute(select(Goal))).scalars())
        assert len(goals) == 1
        assert goals[0].owner_principal_id == operator.principal.principal_id
        assert goals[0].status == "abandoned"
        link = await session.get(CoachJournalItem, (operator.operator_identity_id, "goal_import_links", "gl_1"))
        assert link.goal_id == goals[0].id and link.deleted_at == 44
        rows = list((await session.execute(select(CoachJournalItem))).scalars())
        assert len(rows) == sum(snapshot.import_counts().values())


async def test_goal_provider_failure_leaves_no_partial_import(keel_tables, coach_owners):
    from sqlalchemy import select

    from src.runtime_plugins.coach_seam import coach_seam
    from src.db.coach_models import CoachJournalItem, CoachKeelImport
    from src.db.engine import get_session
    from src.db.models import Goal, RuntimeCompositionState
    from src.goals.repository import GoalOwnershipConflict

    operator, _ = coach_owners
    async with get_session() as session:
        row = await session.get(RuntimeCompositionState, "seraph.goals.v1")
        row.state = "draining"

    with pytest.raises(GoalOwnershipConflict, match="coach_goal_provider_unavailable"):
        await coach_seam.journal().import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    async with get_session() as session:
        assert await session.scalar(select(Goal)) is None
        assert await session.scalar(select(CoachJournalItem)) is None
        assert await session.scalar(select(CoachKeelImport)) is None


async def test_import_does_not_read_the_store_when_coach_is_off():
    from src.runtime_plugins.capability_seams import CapabilityUnavailable
    from src.runtime_plugins.coach_seam import coach_seam

    with pytest.raises(CapabilityUnavailable, match="coach_bundle_not_selected"):
        coach_seam.journal()


def test_standalone_backup_reads_losslessly_without_writing_source(keel_file, keel_tables):
    from src.coach.keel_import import decode_keel_file

    payload = keel_file.read_bytes()
    assert decode_keel_file(payload).model_dump(mode="json") == keel_tables
    assert keel_file.read_bytes() == payload


def test_wal_main_file_is_refused_to_avoid_losing_uncheckpointed_rows(keel_file):
    from src.coach.keel_import import KeelImportInputError, decode_keel_file

    with closing(sqlite3.connect(keel_file)) as source:
        assert source.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        source.execute("INSERT INTO kv VALUES ('uncheckpointed', 'value')")
        source.commit()
        with pytest.raises(KeelImportInputError, match="coach_keel_standalone_export_required"):
            decode_keel_file(keel_file.read_bytes())


def test_unsupported_source_shape_is_rejected_without_querying_views(keel_file):
    from src.coach.keel_import import KeelImportInputError, decode_keel_file

    with closing(sqlite3.connect(keel_file)) as source:
        source.execute("DROP TABLE kv")
        source.execute("CREATE VIEW kv AS SELECT 'anything' AS key, 'unsafe' AS value")
        source.commit()

    with pytest.raises(KeelImportInputError, match="coach_keel_unsupported_source_schema"):
        decode_keel_file(keel_file.read_bytes())


async def test_private_full_text_search(keel_tables, coach_owners):
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))

    assert [row.id for row in await journal.search_records(operator, "decision")] == ["dc_1"]
    assert await journal.search_records(other, "decision") == []
    assert await journal.search_records(operator, "goal") == []


async def test_stale_retained_provider_cannot_reuse_later_epoch(keel_tables, coach_owners, monkeypatch):
    from dataclasses import replace

    from src.coach.journal import CoachImportConflict
    from src.runtime_plugins.coach_seam import coach_seam

    operator, _ = coach_owners
    stale = coach_seam.journal()
    monkeypatch.setattr(coach_seam, "activation", replace(stale.activation, epoch=stale.activation.epoch + 1))

    with pytest.raises(CoachImportConflict, match="coach_owner_changed"):
        await stale.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    assert coach_seam.journal() is not stale


async def test_http_import_search_and_revocation(keel_file, coach_owners, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from config.settings import settings
    from src.auth.service import revoke_session
    from tests.support.application import serving_app

    operator, _ = coach_owners
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    async with AsyncClient(
        transport=ASGITransport(app=serving_app()),
        base_url="http://test",
        headers={"origin": "http://localhost:3001"},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as client:
        imported = await client.post(
            "/api/coach/journal/import-keel",
            content=keel_file.read_bytes(),
            headers={"content-type": "application/octet-stream"},
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["disposition"] == "imported"
        found = await client.post("/api/coach/journal/search", json={"query": "decision"})
        assert found.status_code == 200, found.text
        assert found.headers["cache-control"] == "no-store"
        assert [row["id"] for row in found.json()] == ["dc_1"]
        await revoke_session(operator.session_id)
        refused = await client.get("/api/coach/journal/records/dc_1")
        assert refused.status_code == 401
        assert "future_field" not in refused.text


async def test_invalid_goal_timestamp_keeps_import_atomic(keel_tables, coach_owners):
    from sqlalchemy import select

    from src.db.coach_models import CoachJournalItem
    from src.db.engine import get_session
    from src.db.models import Goal
    from src.goals.repository import GoalOwnershipConflict
    from src.runtime_plugins.coach_seam import coach_seam

    operator, _ = coach_owners
    next(row for row in keel_tables["records"] if row["type"] == "goal")["updated_at"] = 2 ** 63 - 1
    with pytest.raises(GoalOwnershipConflict, match="coach_keel_goal_timestamp_invalid"):
        await coach_seam.journal().import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    async with get_session() as session:
        assert await session.scalar(select(Goal)) is None
        assert await session.scalar(select(CoachJournalItem)) is None


async def test_read_already_admitted_to_http_refuses_after_concurrent_logout_commit(keel_tables, coach_owners, db):
    import asyncio
    from datetime import UTC, datetime

    from sqlalchemy import event, text

    from src.auth.service import AuthFailure
    from src.db.engine import get_session
    from src.db.models import OperatorSession
    from src.runtime_plugins.coach_seam import coach_seam
    from tests.support.sync import Signal

    operator, _ = coach_owners
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    read_writer_attempt = Signal("Coach read reached the canonical writer")

    def notice_writer_attempt(_conn, _cursor, statement, _params, _context, _executemany):
        if statement == "BEGIN IMMEDIATE":
            read_writer_attempt.set()

    async def read_after_logout():
        with pytest.raises(AuthFailure, match="session_revoked"):
            await journal.read_record(operator, "dc_1")

    async with asyncio.TaskGroup() as tasks:
        async with get_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            root = await session.get(OperatorSession, operator.session_id)
            root.revoked_at = datetime(2026, 12, 11, tzinfo=UTC)
            await session.flush()
            target = db.engine.sync_engine
            event.listen(target, "before_cursor_execute", notice_writer_attempt)
            try:
                tasks.create_task(read_after_logout())
                await read_writer_attempt.wait()
            finally:
                event.remove(target, "before_cursor_execute", notice_writer_attempt)


async def test_trash_undo_reindexes_and_cleanup_cascades(keel_tables, coach_owners, fake_clock):
    from src.coach.journal import CoachImportConflict
    from src.db.coach_models import CoachJournalItem
    from src.db.engine import get_session
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    put_in_trash = await journal.move_to_trash(operator, "records", "pr_1")
    assert put_in_trash.deleted_at == int(fake_clock.time() * 1000)
    assert await journal.search_records(operator, "principle") == []
    assert await journal.list_trash(other) == []
    assert await journal.restore_trash(operator, "records", "pr_1", revision=put_in_trash.revision + 1) is None
    restored = await journal.restore_trash(operator, "records", "pr_1", revision=put_in_trash.revision)
    assert restored.id == "pr_1" and restored.deleted_at is None
    assert [row.id for row in await journal.search_records(operator, "principle")] == ["pr_1"]
    with pytest.raises(CoachImportConflict, match="coach_record_is_not_draft"):
        await journal.move_to_trash(operator, "records", "pr_1", discard_draft=True)

    again = await journal.move_to_trash(operator, "records", "pr_1")
    assert again.deleted_at == put_in_trash.deleted_at
    assert not await journal.delete_trashed(operator, "records", "pr_1", revision=put_in_trash.revision)
    assert await journal.delete_trashed(operator, "records", "pr_1", revision=again.revision)
    async with get_session() as session:
        assert await session.get(CoachJournalItem, (operator.operator_identity_id, "principle_outcomes", "oc_1")) is None
        assert await session.get(CoachJournalItem, (operator.operator_identity_id, "practice", "pc_1")) is not None


async def test_calibration_requires_ten_kept_reviews_and_ignores_trash(keel_tables, coach_owners):
    from src.runtime_plugins.coach_seam import coach_seam

    operator, _ = coach_owners
    source = next(row for row in keel_tables["records"] if row["type"] == "decision")
    source["data"] = '{"prediction_came_true": true, "confidence_pct": 75}'
    keel_tables["records"].extend(
        dict(source, id=f"dc_fixture_{index}", confirmed=1)
        for index in range(9)
    )
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    calibration = await journal.calibration(operator)
    assert (calibration.total, calibration.reviewed, calibration.brier) == (9, 9, None)

    assert (await journal.keep_draft(operator, "dc_1")).confirmed == 1
    calibration = await journal.calibration(operator)
    assert (calibration.total, calibration.reviewed, calibration.brier) == (10, 10, 0.0625)

    await journal.move_to_trash(operator, "records", "dc_1")
    calibration = await journal.calibration(operator)
    assert (calibration.total, calibration.reviewed, calibration.brier) == (9, 9, None)


async def test_trash_retention_uses_clock_and_never_setting(keel_tables, coach_owners, fake_clock):
    from src.coach.journal import DAY_MS
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    # The source contains an old deleted thread. Clear its deleted-at in this
    # fixture so this assertion covers exactly the two deliberate trash events.
    keel_tables["threads"][0]["deleted_at"] = None
    journal = coach_seam.journal()
    snapshot = decode_keel_snapshot(keel_tables)
    await journal.import_keel_snapshot(operator, snapshot)
    await journal.import_keel_snapshot(other, snapshot)
    assert await journal.trash_retention(operator) == 30
    assert await journal.set_trash_retention(other, None) is None
    await journal.move_to_trash(operator, "records", "si_1")
    await journal.move_to_trash(other, "records", "si_1")
    fake_clock.advance(29 * DAY_MS / 1000)
    assert await journal.purge_expired_trash() == 0
    fake_clock.advance(DAY_MS / 1000)
    assert await journal.purge_expired_trash() == 1
    assert await journal.list_trash(operator) == []
    assert [item.document.id for item in await journal.list_trash(other)] == ["si_1"]

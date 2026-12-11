"""Fixture schema and values use Keel b3fbfe8's logical journal columns."""

import json
import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from src.coach.keel_import import decode_keel_snapshot
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support import managed_entry_1210 as managed_support
from tests.support.processes import spawned  # noqa: F401 - fixture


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
        restored = {name: [] for name in keel_tables}
        for row in rows:
            table = "records" if row.collection == "goal_import_links" else row.collection
            restored[table].append(json.loads(row.document_json))
        for table, records in restored.items():
            key = "key" if table == "kv" else "id"
            assert sorted(records, key=lambda row: row[key]) == sorted(keel_tables[table], key=lambda row: row[key])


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
        assert (await client.get("/api/coach/journal/threads/th_1")).status_code == 404
        trash = (await client.get("/api/coach/journal/trash")).json()
        thread_row = next(item for item in trash["items"] if item["collection"] == "threads")
        recovered = await client.post("/api/coach/journal/trash/threads/th_1/restore", json={"revision": thread_row["revision"]})
        assert recovered.status_code == 200 and recovered.json()["deleted_at"] is None
        thread_list = (await client.get("/api/coach/journal/threads")).json()
        assert [row["id"] for row in thread_list] == ["th_1"] and "messages" not in thread_list[0]
        thread = await client.get("/api/coach/journal/threads/th_1")
        assert thread.status_code == 200 and thread.json()["messages"] == recovered.json()["messages"]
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
    assert (await journal.list_trash(other)).items == []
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

    assert (await journal.keep_draft(operator, "dc_1", expected_revision=1)).confirmed == 1
    calibration = await journal.calibration(operator)
    assert (calibration.total, calibration.reviewed, calibration.brier) == (10, 10, 0.0625)

    await journal.move_to_trash(operator, "records", "dc_1")
    calibration = await journal.calibration(operator)
    assert (calibration.total, calibration.reviewed, calibration.brier) == (9, 9, None)


async def test_trash_retention_uses_clock_and_never_setting(keel_tables, coach_owners, fake_clock):
    from dataclasses import replace

    from src.coach.journal import DAY_MS
    from src.db.engine import get_session
    from src.db.models import RuntimeCompositionState
    from src.runtime_plugins.coach_seam import coach_seam
    from src.runtime_plugins.lifecycle import Activation, LifecycleBlocked, LifecycleFenced, _TICK
    from src.runtime_plugins.ownership import DOMAIN_PROVIDERS, SCHEDULER_DOMAIN, legacy_composition_digest

    operator, other = coach_owners
    # The source contains an old deleted thread. Clear its deleted-at in this
    # fixture so this assertion covers exactly the two deliberate trash events.
    keel_tables["threads"][0]["deleted_at"] = None
    for row in keel_tables["records"]:
        row["deleted_at"] = None
    journal = coach_seam.journal()
    snapshot = decode_keel_snapshot(keel_tables)
    await journal.import_keel_snapshot(operator, snapshot)
    await journal.import_keel_snapshot(other, snapshot)
    assert await journal.trash_retention(operator) == 30
    assert await journal.set_trash_retention(other, None) is None
    await journal.move_to_trash(operator, "records", "si_1")
    await journal.move_to_trash(other, "records", "si_1")
    activation = Activation(
        SCHEDULER_DOMAIN, "legacy", 1, legacy_composition_digest(SCHEDULER_DOMAIN), None, "test",
    )
    async with get_session() as session:
        session.add(RuntimeCompositionState(
            runtime_domain=SCHEDULER_DOMAIN, owner_kind=activation.owner_kind, epoch=activation.epoch,
            composition_digest=activation.composition_digest, state="ready", provider=DOMAIN_PROVIDERS[SCHEDULER_DOMAIN],
        ))

    with pytest.raises(LifecycleBlocked, match="coach_retention_scheduler_tick_required"):
        await journal.purge_expired_trash()
    wrong = _TICK.set(replace(activation, domain="seraph.dispatch.v1"))
    try:
        with pytest.raises(LifecycleBlocked, match="coach_retention_scheduler_tick_required"):
            await journal.purge_expired_trash()
    finally:
        _TICK.reset(wrong)
    stale = _TICK.set(replace(activation, epoch=2))
    try:
        with pytest.raises(LifecycleFenced, match="composition_dependency_changed"):
            await journal.purge_expired_trash()
    finally:
        _TICK.reset(stale)
    current = _TICK.set(activation)
    try:
        fake_clock.advance(29 * DAY_MS / 1000)
        assert await journal.purge_expired_trash() == 0
        fake_clock.advance(DAY_MS / 1000)
        assert await journal.purge_expired_trash() == 1
    finally:
        _TICK.reset(current)
    assert (await journal.list_trash(operator)).items == []
    assert [item.document.id for item in (await journal.list_trash(other)).items] == ["si_1"]


@pytest.mark.skipif(not managed_support.AVAILABLE, reason="the reviewed Cordis package is not built here")
def test_imported_journal_survives_managed_off_on_without_access_while_off(tmp_path, keel_file, spawned):
    import json
    import signal

    import httpx

    from src.runtime_plugins.profiles import OPERATOR_PATCH_FILE, PATCH_SCHEMA

    base = tmp_path.resolve() / "managed"
    workspace = base / "workspace"
    workspace.mkdir(mode=0o700, parents=True)
    patch = workspace / OPERATOR_PATCH_FILE

    def write_patch(enabled):
        patch.write_text(json.dumps({
            "schema": PATCH_SCHEMA,
            "rows": [{"id": "seraph.coach.v1#enabled", "value": enabled}],
        }))
        patch.chmod(0o600)

    expected = None
    checkin_path = "/api/coach/journal/checkins/preferences"
    checkin_times = {"morning": "07:45:00", "evening": "20:15:00"}
    for boot, enabled in enumerate((True, False, True)):
        write_patch(enabled)
        server = managed_support.start(spawned, base, name=f"journal-{boot}")
        server.wait_ready()
        origin = f"http://127.0.0.1:{server.port}"
        with httpx.Client(base_url=origin, headers={"origin": origin}, trust_env=False, timeout=60) as client:
            if boot == 0:
                receipt = client.post(
                    "/api/coach/journal/import-keel",
                    content=keel_file.read_bytes(),
                    headers={"content-type": "application/octet-stream"},
                )
                assert receipt.status_code == 200, receipt.text
                assert receipt.json()["disposition"] == "imported"
                saved = client.put(checkin_path, json=checkin_times)
                assert saved.status_code == 200 and saved.json() == checkin_times
                # A Coach thread/message and its document JSON never become
                # normal chat history/search or canonical recall records.
                for path in (
                    "/api/sessions", "/api/sessions/search?q=future_field", "/api/memory/records",
                    "/api/memory/task-proposals", "/api/reports/end-of-day",
                ):
                    general = client.get(path)
                    assert general.status_code == 200, general.text
                    assert "My thread" not in general.text and "future_field" not in general.text
            record = client.get("/api/coach/journal/records/dc_1")
            preferences = client.get(checkin_path)
            if enabled:
                assert preferences.status_code == 200 and preferences.json() == checkin_times
                assert record.status_code == 200, record.text
                if boot == 0:
                    expected = record.json()
                assert record.json() == expected
            else:
                assert preferences.status_code == 503
                assert preferences.json()["detail"]["code"] == "coach_bundle_not_selected"
                assert record.status_code == 503
                assert record.json()["detail"]["code"] == "coach_bundle_not_selected"
                assert "future_field" not in record.text
        server.process.send_signal(signal.SIGTERM)
        assert server.wait_exit() == 0, server.text()[-4000:]


async def test_imported_deleted_goal_restores_canonical_goal_and_preserves_audit(keel_tables, coach_owners):
    from sqlalchemy import select

    from src.coach.journal import CoachImportConflict
    from src.db.engine import get_session
    from src.db.models import AuditEvent, Goal
    from src.runtime_plugins.coach_seam import coach_seam

    operator, _ = coach_owners
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    snapshot = await journal.list_trash(operator)
    goal_link = next(item for item in snapshot.items if item.collection == "goal_import_links")
    assert goal_link.deleted_at == 44
    assert (await journal.restore_trash(operator, goal_link.collection, goal_link.document.id, revision=goal_link.revision)).status == "done"
    async with get_session() as session:
        goal = await session.scalar(select(Goal))
        assert goal.status == "completed" and not goal.proactive_enabled
    with pytest.raises(CoachImportConflict, match="coach_trash_set_changed"):
        await journal.empty_trash(operator, expected_digest=snapshot.confirmation_digest)

    new_snapshot = await journal.list_trash(operator)
    assert await journal.empty_trash(operator, expected_digest=new_snapshot.confirmation_digest) == 1
    async with get_session() as session:
        audit = await session.scalar(select(AuditEvent).where(AuditEvent.event_type == "coach_trash_deleted"))
        assert audit.actor == operator.principal.principal_id
        assert audit.details_json == '{"count": 1}'
        assert (await session.scalar(select(Goal))).status == "completed"


async def test_coach_retention_job_exists_only_during_attachment_and_uses_scheduler_gate(monkeypatch):
    import asyncio

    from src.runtime_plugins.coach_seam import CoachSeam
    from src.runtime_plugins.lifecycle import runtime_lifecycle
    from src.runtime_plugins.trust import COACH_DOMAIN
    from src.scheduler import engine

    class Scheduler:
        def __init__(self):
            self.jobs = {}

        def add_job(self, run, *, id, **_kwargs):
            self.jobs[id] = run

        def get_job(self, job_id):
            return self.jobs.get(job_id)

        def remove_job(self, job_id):
            del self.jobs[job_id]

    scheduler = Scheduler()
    monkeypatch.setattr(engine, "_scheduler", scheduler)
    monkeypatch.setattr(engine, "_scheduler_loop", asyncio.get_running_loop())
    seam = CoachSeam(COACH_DOMAIN, capability="Coach")

    assert (await seam.attach(None, bundles=(), audit=False))["reason"] == "coach_bundle_not_selected"
    assert scheduler.jobs == {}

    seen = []

    async def blocked(job_id, _run):
        seen.append(job_id)

    monkeypatch.setattr(runtime_lifecycle, "run_gated", blocked)
    await seam._activate_journal()
    try:
        assert set(scheduler.jobs) == {"coach_trash_retention", "coach_checkins"}
        await scheduler.jobs["coach_trash_retention"]()
        await scheduler.jobs["coach_checkins"]()
        assert seen == ["coach_trash_retention", "coach_checkins"]
    finally:
        await seam._deactivate_journal()
    assert scheduler.jobs == {}


async def test_canonical_backup_and_restore_preserve_coach_journal(keel_tables, coach_owners, db, tmp_path):
    from pathlib import Path

    from src.runtime_plugins.coach_seam import coach_seam
    from src.workspace import backup_workspace, canonical_workspace_registry, restore_workspace
    from src.workspace.production import ProductionWorkspace, maintenance_fence, reconcile_production_restore
    from tests.test_workspace_production import _workspace

    operator, _ = coach_owners
    journal = coach_seam.journal()
    snapshot = decode_keel_snapshot(keel_tables)
    await journal.import_keel_snapshot(operator, snapshot)

    root = _workspace(tmp_path)
    workspace_db = root / "seraph.db"
    with closing(sqlite3.connect(db.path.as_uri() + "?mode=ro", uri=True)) as source, closing(sqlite3.connect(workspace_db)) as target:
        source.backup(target)
        target.execute("PRAGMA journal_mode = DELETE")
    workspace = ProductionWorkspace(host_root=root)
    registry = canonical_workspace_registry(root)
    with maintenance_fence(workspace):
        archive = Path(backup_workspace(root, registry=registry)["archive_path"])

    with closing(sqlite3.connect(workspace_db)) as fixture:
        fixture.execute("DELETE FROM coach_journal_items")
        fixture.commit()

    with maintenance_fence(workspace):
        assert restore_workspace(
            root, archive, registry=registry, confirm=True,
            reconcile_restore=reconcile_production_restore,
        )["status"] == "restored"

    with closing(sqlite3.connect(workspace_db.as_uri() + "?mode=ro", uri=True)) as restored:
        count = restored.execute("SELECT COUNT(*) FROM coach_journal_items").fetchone()[0]
        record = restored.execute(
            "SELECT document_json FROM coach_journal_items WHERE collection = ? AND item_key = ?",
            ("records", "dc_1"),
        ).fetchone()[0]
        assert count == sum(snapshot.import_counts().values())
        assert record == snapshot.records[3].model_dump_json()


async def test_manual_kept_records_practice_and_private_activity(coach_owners, fake_clock):
    from datetime import UTC, timedelta

    from src.coach.journal import CoachImportConflict
    from src.coach.journal_contracts import PracticeInput, PrincipleOutcomeInput, RecordInput, RecordUpdate
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    journal = coach_seam.journal()
    created = await journal.create_record(operator, RecordInput(type="principle", title="A rule", status="active"))
    record_id = created.record.id
    assert created.record.confirmed == 0
    assert await journal.record_view(other, record_id) is None
    with pytest.raises(CoachImportConflict, match="coach_record_not_eligible"):
        await journal.add_principle_outcome(operator, record_id, PrincipleOutcomeInput(worked=True))
    with pytest.raises(CoachImportConflict, match="coach_record_revision_changed"):
        await journal.keep_draft(operator, record_id, expected_revision=created.revision + 1)
    kept = await journal.keep_draft(operator, record_id, expected_revision=created.revision)
    assert kept.confirmed == 1
    assert await journal.keep_draft(operator, record_id, expected_revision=created.revision) == kept
    with pytest.raises(CoachImportConflict, match="coach_record_revision_changed"):
        await journal.update_record(operator, record_id, RecordUpdate(
            type="principle", title="Change", status="active", expected_revision=created.revision,
        ))
    current = await journal.record_view(operator, record_id)
    updated = await journal.update_record(operator, record_id, RecordUpdate(
        type="principle", title="Change", status="active", expected_revision=current.revision,
    ))
    assert updated.record.title == "Change"
    assert (await journal.add_practice(operator, record_id, PracticeInput(kind="rehearsal"))).record_id == record_id
    assert (await journal.add_principle_outcome(operator, record_id, PrincipleOutcomeInput(worked=True))).worked == 1
    today = fake_clock.now(UTC).date()
    activities = await journal.activity_between(operator, today - timedelta(days=1), today + timedelta(days=1))
    assert [activity.exercise for activity in activities] == ["rehearse"]
    assert await journal.activity_between(other, today - timedelta(days=1), today + timedelta(days=1)) == []
    await journal.move_to_trash(operator, "records", record_id)
    assert await journal.activity_between(operator, today - timedelta(days=1), today + timedelta(days=1)) == []


async def test_rhythm_overrides_keep_the_original_imported_keys(keel_tables, coach_owners, fake_clock):
    from src.coach.journal_contracts import RhythmRule, RhythmSettings
    from src.db.coach_models import CoachJournalItem
    from src.db.engine import get_session
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    imported = await journal.rhythm(operator)
    assert (imported.rest_days, imported.rules["morning"].per) == ((0, 6), "day")
    assert (await journal.rhythm(other)).rest_days == ()
    override = RhythmSettings(rules={"morning": RhythmRule(per="week", times=7)}, rest_days=(5, 6))
    saved = await journal.set_rhythm(operator, override)
    assert saved == await journal.rhythm(operator)
    assert saved.rest_days == (5, 6) and saved.rules["morning"] == RhythmRule(per="day")
    assert saved.started is not None and saved.since["morning"] == saved.started
    fake_clock.advance(86_400)
    updated = await journal.set_rhythm(operator, RhythmSettings(rules={
        "morning": RhythmRule(per="day"), "weekly": RhythmRule(per="off"),
    }, rest_days=(5, 6)))
    assert updated.started == saved.started and updated.since["morning"] == saved.since["morning"]
    assert updated.since["weekly"] > saved.since["weekly"]
    async with get_session() as session:
        raw = await session.get(CoachJournalItem, (operator.operator_identity_id, "kv", "rest_days"))
        assert raw.document_json == '{"key":"rest_days","value":"[0,6]"}'


async def test_imported_goal_restore_uses_existing_fresh_work_without_rebinding_history(keel_tables, coach_owners):
    import hashlib
    from datetime import UTC, datetime

    from sqlalchemy import select

    from src.auth import ownership
    from src.auth.service import authenticate_token, revoke_session
    from src.db.engine import get_session
    from src.db.models import AuditEvent, Goal, OperatorRecoveryJournal, OperatorSession
    from src.goals.repository import GoalOwnershipConflict
    from src.runtime_plugins.coach_seam import coach_seam

    original, other = coach_owners
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(original, decode_keel_snapshot(keel_tables))
    token = "new-root-with-same-operator-proof"
    async with get_session() as session:
        new = OperatorSession(
            operator_identity_id=original.operator_identity_id,
            token_hash=hashlib.sha256(token.encode()).hexdigest(),
            idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        )
        session.add(new)
        original_goal_id = (await session.scalar(select(Goal))).id
    current = await authenticate_token(token, touch=False)
    trashed = next(item for item in (await journal.list_trash(current)).items if item.collection == "goal_import_links")
    assert await journal.restore_trash(other, trashed.collection, trashed.document.id, revision=trashed.revision) is None
    await revoke_session(original.session_id)

    with pytest.raises(GoalOwnershipConflict, match="coach_goal_fresh_work_required"):
        await journal.restore_trash(current, trashed.collection, trashed.document.id, revision=trashed.revision)

    selections = [ownership.RecoverySelection(kind="goal", record_id=original_goal_id)]
    preview = await ownership.preview(current, ownership.RecoveryRequest(selections=selections))
    confirmed = await ownership.confirm(current, ownership.RecoveryConfirmRequest(
        selections=selections, idempotency_key="coach-goal-exact-fresh-intent",
        preview_digest=preview["preview_digest"], acknowledge_read_only=True,
    ))
    recovery_id = confirmed["journal_id"]
    with pytest.raises(GoalOwnershipConflict, match="coach_goal_fresh_work_not_current"):
        await journal.restore_trash(
            current, trashed.collection, trashed.document.id, revision=trashed.revision, recovery_id=recovery_id,
        )
    fresh = await ownership.fresh_work(current, recovery_id)
    current_goal_id = fresh["fresh_work"]["goals"][0]["id"]

    third_token = "third-root-with-same-operator-proof"
    async with get_session() as session:
        session.add(OperatorSession(
            operator_identity_id=original.operator_identity_id,
            token_hash=hashlib.sha256(third_token.encode()).hexdigest(),
            idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        ))
        recovery = await session.get(OperatorRecoveryJournal, recovery_id)
        original_selections = recovery.selections_json
    later = await authenticate_token(third_token, touch=False)
    with pytest.raises(GoalOwnershipConflict, match="coach_goal_fresh_work_not_current"):
        await journal.restore_trash(
            later, trashed.collection, trashed.document.id, revision=trashed.revision, recovery_id=recovery_id,
        )

    async with get_session() as session:
        recovery = await session.get(OperatorRecoveryJournal, recovery_id)
        wrong_pair = json.loads(original_selections)
        wrong_pair[0]["source_principal_id"] = current.principal.principal_id
        recovery.selections_json = json.dumps(wrong_pair)
    with pytest.raises(GoalOwnershipConflict, match="coach_goal_fresh_work_not_current"):
        await journal.restore_trash(
            current, trashed.collection, trashed.document.id, revision=trashed.revision, recovery_id=recovery_id,
        )
    async with get_session() as session:
        recovery = await session.get(OperatorRecoveryJournal, recovery_id)
        recovery.selections_json = original_selections

    restored = await journal.restore_trash(
        current, trashed.collection, trashed.document.id, revision=trashed.revision, recovery_id=recovery_id,
    )
    assert restored.status == "done"
    async with get_session() as session:
        original_goal = await session.get(Goal, original_goal_id)
        current_goal = await session.get(Goal, current_goal_id)
        assert original_goal.owner_session_id == original.session_id and original_goal.status == "abandoned"
        assert original_goal.revision == 1
        assert current_goal.owner_session_id == current.session_id and current_goal.status == "completed"
        assert current_goal.revision == 2 and not current_goal.proactive_enabled
        assert current_goal.owner_principal_id == current.principal.principal_id
        audit = await session.scalar(select(AuditEvent).where(AuditEvent.event_type == "coach_import_goal_link_recovered"))
        assert audit.actor == current.principal.principal_id
        assert json.loads(audit.details_json) == {"source_goal_id": original_goal_id, "goal_id": current_goal_id}


async def test_import_never_supplies_sessions_to_consolidation_or_strategist_context(keel_tables, coach_owners, monkeypatch):
    from src.guardian.state import build_guardian_state
    from src.observer.sources.goal_source import STRATEGIST_SERVICE_ID
    from src.runtime_plugins.coach_seam import coach_seam
    from src.scheduler.jobs import memory_consolidation

    operator, _ = coach_owners
    await coach_seam.journal().import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    visits = []

    async def record_visit(session_id):
        visits.append(session_id)
        return False

    monkeypatch.setattr(memory_consolidation, "consolidate_session", record_visit)
    await memory_consolidation.run_memory_consolidation()
    assert visits == []
    state = await build_guardian_state(service_id=STRATEGIST_SERVICE_ID)
    projected = repr(state)
    assert "My thread" not in projected and "future_field" not in projected


async def test_coach_turn_validation_confirmation_and_replay_stay_in_private_journal(coach_owners, real_process_sandbox_gate):
    from src.coach.conversation_contracts import CoachTurnInput
    from src.coach.conversation_modes import CoachMode
    from src.coach.journal import CoachImportConflict
    from src.coach.journal_contracts import RecordInput
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    journal = coach_seam.journal()
    request = CoachTurnInput(
        thread_id="private-thread", message_id="turn-message", expected_revision=0,
        text="If meetings overrun, then protect one hour.",
    )
    record = RecordInput(type="principle", status="active", title="Protect time", data={"if_trigger": "meetings overrun"})
    assert (await journal.prepare_turn(operator, request)).mode is CoachMode.PRINCIPLE
    result = await journal.settle_turn(operator, request, "What should you protect? What else?", record)
    assert result.reply == "What should you protect?"
    assert result.proposal is not None
    proposal = result.proposal
    assert (await journal.prepare_turn(operator, request)).replay == result
    assert await journal.settle_turn(operator, request, "What should be ignored?") == result
    assert await journal.read_thread(other, request.thread_id) is None
    assert await journal.list_records(operator) == []
    with pytest.raises(CoachImportConflict, match="coach_proposal_confirmation_changed"):
        await journal.confirm_proposal(operator, proposal.proposal_id, "0" * 64)
    with pytest.raises(CoachImportConflict, match="coach_proposal_not_current"):
        await journal.confirm_proposal(other, proposal.proposal_id, proposal.confirmation_digest)
    saved = await journal.confirm_proposal(operator, proposal.proposal_id, proposal.confirmation_digest)
    assert saved.record.confirmed == 0
    assert saved.record.thread_id == request.thread_id
    assert await journal.confirm_proposal(operator, proposal.proposal_id, proposal.confirmation_digest) == saved
    assert (await journal.list_records(operator, drafts_only=True))[0].record.id == saved.record.id
    thread = await journal.read_thread(operator, request.thread_id)
    assert thread is not None
    assert [turn["role"] for turn in json.loads(thread.messages)] == ["user", "assistant"]


async def test_coach_proposal_rejects_replaced_source_and_message_id_reuse(coach_owners, real_process_sandbox_gate):
    from src.coach.conversation_contracts import CoachTurnInput
    from src.coach.journal import CoachImportConflict
    from src.coach.journal_contracts import RecordInput
    from src.runtime_plugins.coach_seam import coach_seam

    operator, _ = coach_owners
    journal = coach_seam.journal()
    request = CoachTurnInput(thread_id="thread", message_id="first", expected_revision=0, text="I missed the train.")
    record = RecordInput(type="pain", status="unreflected", title="I missed the train.")
    result = await journal.settle_turn(operator, request, "What happened?", record)
    assert result.proposal is not None
    with pytest.raises(CoachImportConflict, match="coach_turn_message_id_conflict"):
        await journal.prepare_turn(operator, request.model_copy(update={"text": "A different source."}))
    next_turn = CoachTurnInput(thread_id="thread", message_id="second", expected_revision=1, text="What should I change?")
    context = await journal.prepare_turn(operator, next_turn)
    assert [message.text for message in context.history] == [request.text, "What happened?"]
    await journal.settle_turn(operator, next_turn, "What should change first?")
    with pytest.raises(CoachImportConflict, match="coach_proposal_source_changed"):
        await journal.confirm_proposal(operator, result.proposal.proposal_id, result.proposal.confirmation_digest)
    assert await journal.list_records(operator) == []


async def test_coach_proposal_http_boundary_requires_authenticated_exact_confirmation(
    coach_owners, real_process_sandbox_gate, monkeypatch,
):
    from httpx import ASGITransport, AsyncClient

    from config.settings import settings
    from src.auth.service import revoke_session
    from src.coach.conversation_contracts import CoachTurnInput
    from src.coach.journal_contracts import RecordInput
    from src.runtime_plugins.coach_seam import coach_seam
    from tests.support.application import serving_app

    operator, _ = coach_owners
    journal = coach_seam.journal()
    result = await journal.settle_turn(
        operator,
        CoachTurnInput(
            thread_id="private-thread", message_id="request", expected_revision=0, text="I missed the train.",
        ),
        "What happened?",
        RecordInput(type="pain", status="unreflected", title="I missed the train."),
    )
    assert result.proposal is not None
    proposal = result.proposal
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    async with AsyncClient(
        transport=ASGITransport(app=serving_app()),
        base_url="http://test",
        headers={"origin": "http://localhost:3001"},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as client:
        confirm_path = f"/api/coach/conversation/proposals/{proposal.proposal_id}/confirm"
        thread = await client.get("/api/coach/journal/threads/private-thread")
        assert thread.status_code == 200 and thread.headers["x-coach-thread-revision"] == "1"
        assert thread.headers["cache-control"] == "no-store"
        refused = await client.post(confirm_path, json={"confirmation_digest": "0" * 64})
        assert refused.status_code == 409 and refused.json()["detail"]["code"] == "coach_proposal_confirmation_changed"
        response = await client.post(confirm_path, json={"confirmation_digest": proposal.confirmation_digest})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["record"]["thread_id"] == "private-thread"
        await revoke_session(operator.session_id)
        assert (await client.post(confirm_path, json={"confirmation_digest": proposal.confirmation_digest})).status_code == 401


async def test_coach_record_opening_owner_and_exact_revision(
    coach_owners, real_process_sandbox_gate,
):
    from src.coach.conversation_contracts import CoachTurnInput
    from src.coach.conversation_modes import CoachMode
    from src.coach.journal import CoachImportConflict
    from src.coach.journal_contracts import RecordInput
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    journal = coach_seam.journal()
    record = await journal.create_record(
        operator, RecordInput(type="pain", title="Missed the train", status="unreflected"),
    )
    command = CoachTurnInput(
        thread_id="thread-linked", message_id="first-message", expected_revision=0,
        text="Let's reflect.", about_record_id=record.record.id, about_record_revision=record.revision,
    )
    with pytest.raises(CoachImportConflict, match="coach_about_record_changed"):
        await journal.prepare_turn(other, command)
    context = await journal.prepare_turn(operator, command)
    assert context.mode is CoachMode.REFLECT and context.about_record_title == "Missed the train"
    result = await journal.settle_turn(operator, command, "What happened just before you missed it?")
    assert result.mode is CoachMode.REFLECT
    thread = await journal.read_thread(operator, command.thread_id)
    assert thread is not None and thread.about_record == record.record.id


async def test_checkin_preferences_and_answers_reuse_the_private_journal_writer(keel_tables, coach_owners, monkeypatch):
    import asyncio
    from datetime import UTC, date, datetime, time

    from config.settings import settings
    from src.coach.checkins import CheckinKind
    from src.coach.journal_contracts import CheckinPreferences
    from src.runtime_plugins.coach_seam import coach_seam
    from tests.support.clock import use_fake_clock

    monkeypatch.setattr(settings, "user_timezone", "UTC")
    operator, other = coach_owners
    journal = coach_seam.journal()
    await journal.import_keel_snapshot(operator, decode_keel_snapshot(keel_tables))
    preferences = CheckinPreferences(morning=time(8, 15), evening=time(19))
    assert await journal.set_checkin_preferences(operator, preferences) == preferences
    assert await coach_seam.journal().checkin_preferences(operator) == preferences
    assert await journal.checkin_preferences(other) == CheckinPreferences()

    start = datetime(2026, 12, 10, 23, 55, tzinfo=UTC).timestamp()
    with use_fake_clock(start=start) as clock:
        morning = await journal.checkin_answer(operator, CheckinKind.morning, record=True)
        assert morning.answered and morning.day == date(2026, 12, 10)
        assert [item.exercise for item in await journal.activity_between(operator, morning.day, morning.day)] == ["acted_as"]

        clock.advance(10 * 60)
        first, second = await asyncio.gather(
            journal.checkin_answer(operator, CheckinKind.evening, record=True),
            journal.checkin_answer(operator, CheckinKind.evening, record=True),
        )
        assert first == second and first.answered and first.day == date(2026, 12, 10)
        activities = await coach_seam.journal().activity_between(operator, first.day, first.day)
        assert [activity.exercise for activity in activities] == ["evening", "acted_as"]
        assert not (await journal.checkin_answer(other, CheckinKind.evening)).answered

        clock.advance(4 * 3600)
        evening = await coach_seam.journal().checkin_answer(operator, CheckinKind.evening)
        assert not evening.answered and evening.day == date(2026, 12, 11)


async def test_checkin_http_preferences_and_answer_are_private(coach_owners, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from config.settings import settings
    from src.auth.service import revoke_session
    from tests.support.application import serving_app

    operator, _ = coach_owners
    assert operator is not None
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    async with AsyncClient(
        transport=ASGITransport(app=serving_app()), base_url="http://test",
        headers={"origin": "http://localhost:3001"},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as client:
        prefs = "/api/coach/journal/checkins/preferences"
        default = await client.get(prefs)
        assert default.status_code == 200 and default.json() == {"morning": None, "evening": None}
        assert default.headers["cache-control"] == "no-store"
        assert (await client.put(prefs, json={"morning": "08:15+01:00"})).status_code == 422
        updated = await client.put(prefs, json={"morning": "08:15"})
        assert updated.status_code == 200 and updated.json() == {"morning": "08:15:00", "evening": None}

        kind = "/api/coach/journal/checkins/morning/answer"
        before = await client.get(kind)
        assert before.status_code == 200 and not before.json()["answered"]
        after = await client.post(kind)
        assert after.status_code == 200 and after.json()["answered"]
        assert after.headers["cache-control"] == "no-store"
        await revoke_session(operator.session_id)
        assert (await client.get(kind)).status_code == 401


async def test_coach_held_work_survives_generic_cleanup_and_native_cockpit_race(coach_owners, monkeypatch):
    from datetime import UTC, datetime, time

    from sqlalchemy import select
    from config.settings import settings
    from src.coach.checkin_delivery import HELD_TYPE, CockpitHandoff, paired_correlation
    from src.coach.checkins import CheckinKind
    from src.coach.journal_contracts import CheckinPreferences
    from src.db.engine import get_session
    from src.db.models import QueuedInsight, RuntimeCompositionState
    from src.observer.insight_queue import insight_queue
    from src.observer.manager import context_manager
    from src.observer.native_notification_queue import native_notification_queue
    from src.runtime_plugins.coach_seam import coach_seam
    from src.runtime_plugins.lifecycle import Activation, LifecycleBlocked, _TICK
    from src.runtime_plugins.ownership import DOMAIN_PROVIDERS, SCHEDULER_DOMAIN, legacy_composition_digest
    from tests.support.clock import use_fake_clock

    monkeypatch.setattr(settings, "user_timezone", "UTC")
    ready = False
    monkeypatch.setattr(context_manager, "held_presence_available", lambda: ready)
    operator, other = coach_owners
    journal = coach_seam.journal()
    await journal.set_checkin_preferences(operator, CheckinPreferences(morning=time(8), evening=time(18)))
    activation = Activation(
        SCHEDULER_DOMAIN, "legacy", 1, legacy_composition_digest(SCHEDULER_DOMAIN), None, "test",
    )
    async with get_session() as db:
        db.add(RuntimeCompositionState(
            runtime_domain=SCHEDULER_DOMAIN, owner_kind=activation.owner_kind, epoch=activation.epoch,
            composition_digest=activation.composition_digest, state="ready", provider=DOMAIN_PROVIDERS[SCHEDULER_DOMAIN],
        ))

    async def stage():
        token = _TICK.set(activation)
        try:
            await coach_seam.journal().stage_held_checkins()
        finally:
            _TICK.reset(token)

    start = datetime(2026, 12, 10, 8, tzinfo=UTC).timestamp()
    with use_fake_clock(start=start) as clock:
        with pytest.raises(LifecycleBlocked, match="coach_checkins_scheduler_tick_required"):
            await journal.stage_held_checkins()
        await stage()
        assert await journal.reserve_held_checkin(operator) is None
        clock.advance(24 * 3600 + 1)
        assert await insight_queue.peek_all() == []
        assert await insight_queue.drain() == []
        async with get_session() as db:
            held = await db.scalar(select(QueuedInsight).where(QueuedInsight.intervention_type == HELD_TYPE))
            assert held is not None and held.content == "2026-12-10"

        # Tomorrow replaces yesterday and another identity cannot take it.
        await stage()
        ready = True
        assert await journal.reserve_held_checkin(other) is None
        principal = operator.principal.principal_id
        scope = {"owner_principal_id": principal, "operator_session_id": operator.session_id}
        pair = {"coach_device_id": "desktop-1", "coach_pairing_id": "pair-1"}
        # Another authenticated device or a prior pairing leaves this exact device held.
        context_manager.record_coach_paired_input(principal, "other", "pair-1", active_window="Mail", present=True)
        context_manager.record_coach_paired_input(principal, "desktop-1", "retired", active_window="Mail", present=True)
        await journal.offer_native_checkin(operator, device_id="desktop-1", pairing_id="pair-1")
        assert await native_notification_queue.claim_next(worker_id="desktop", **pair, **scope) is None
        context_manager.record_coach_paired_input(principal, "desktop-1", "pair-1", active_window="Mail", present=True)
        await journal.offer_native_checkin(operator, device_id="desktop-1", pairing_id="pair-1")
        assert await native_notification_queue.claim_next(worker_id="desktop", **scope) is None
        assert await native_notification_queue.claim_next(worker_id="desktop", coach_device_id="other", coach_pairing_id="pair-1", **scope) is None
        claim = await native_notification_queue.claim_next(worker_id="desktop", **pair, **scope)
        assert claim is not None and claim.body == "Your Coach check-in is ready in Seraph."
        assert claim.correlation_id == paired_correlation(datetime(2026, 12, 11).date(), "pair-1")
        receipt = {"worker_id": "desktop", "fencing_token": claim.fencing_token, **scope}
        assert not await native_notification_queue.mark_display_attempted(claim.id, coach_device_id="other", coach_pairing_id="pair-1", **receipt)
        assert not await native_notification_queue.mark_display_attempted(
            claim.id, coach_device_id="desktop-1", coach_pairing_id="retired", **receipt,
        )
        ready = False
        assert not await native_notification_queue.mark_display_attempted(claim.id, **pair, **receipt)
        ready = True
        marker = await coach_seam.journal().reserve_held_checkin(operator)
        assert marker is not None and marker.kind == CheckinKind.morning
        assert not await native_notification_queue.mark_display_attempted(claim.id, **pair, **receipt)
        await journal.finish_cockpit_checkin(operator, marker, CockpitHandoff.not_started)
        recovered = await journal.reserve_held_checkin(operator)
        assert recovered is not None and recovered.day == marker.day and recovered.receipt != marker.receipt
        # A stale compensation cannot restore a newer ambiguous handoff.
        await journal.finish_cockpit_checkin(operator, marker, CockpitHandoff.not_started)
        await journal.finish_cockpit_checkin(operator, recovered, CockpitHandoff.ambiguous)
        assert await journal.reserve_held_checkin(operator) is None

        # A separate evening answer before display suppresses all release paths.
        clock.advance(10 * 3600)
        await stage()
        await journal.checkin_answer(operator, CheckinKind.evening, record=True)
        assert await journal.reserve_held_checkin(operator) is None
        await journal.offer_native_checkin(operator, device_id="desktop-1", pairing_id="pair-1")
        assert await native_notification_queue.claim_next(worker_id="desktop", **pair, **scope) is None

        # On the next day, a valid native OS handoff consumes the same slot.
        clock.advance(14 * 3600)
        await stage()
        context_manager.record_coach_paired_input(principal, "desktop-1", "pair-1", active_window="Mail", present=True)
        await journal.offer_native_checkin(operator, device_id="desktop-1", pairing_id="pair-1")
        actual = await native_notification_queue.claim_next(worker_id="desktop", **pair, **scope)
        assert actual is not None and actual.correlation_id == paired_correlation(datetime(2026, 12, 12).date(), "pair-1")
        # Losing a transport claim before OS handoff must not expire the held day.
        expired = actual
        clock.advance(native_notification_queue.lease_seconds + 1)
        assert await native_notification_queue.claim_next(worker_id="desktop", **pair, **scope) is None
        await journal.offer_native_checkin(operator, device_id="desktop-1", pairing_id="pair-1")
        actual = await native_notification_queue.claim_next(worker_id="desktop", **pair, **scope)
        assert actual is not None and actual.id != expired.id and actual.correlation_id == expired.correlation_id
        receipt = {"worker_id": "desktop", "fencing_token": actual.fencing_token, **scope}
        assert await native_notification_queue.mark_display_attempted(actual.id, **pair, **receipt)
        assert not await native_notification_queue.ack(actual.id, coach_device_id="other", coach_pairing_id="pair-1", **receipt)
        assert await native_notification_queue.ack(actual.id, **pair, **receipt)
        assert await coach_seam.journal().reserve_held_checkin(operator) is None
        await journal.offer_native_checkin(operator, device_id="desktop-1", pairing_id="pair-1")
        assert await native_notification_queue.claim_next(worker_id="desktop", **pair, **scope) is None


async def test_morning_focus_stays_in_private_journal_and_prefers_unrehearsed_principles(coach_owners):
    from src.coach.journal_contracts import PracticeInput, RecordInput
    from src.runtime_plugins.coach_seam import coach_seam

    operator, other = coach_owners
    journal = coach_seam.journal()
    draft = await journal.create_record(operator, RecordInput(type="principle", status="active", title="Draft"))
    first = await journal.create_record(operator, RecordInput(type="principle", status="active", title="First"))
    second = await journal.create_record(operator, RecordInput(type="principle", status="active", title="Second"))
    await journal.keep_draft(operator, first.record.id, expected_revision=first.revision)
    await journal.keep_draft(operator, second.record.id, expected_revision=second.revision)
    await journal.add_practice(operator, second.record.id, PracticeInput(kind="rehearsal"))
    selected = await journal.morning_focus(operator)
    assert selected is not None and selected.record_id == first.record.id and selected.title == "First"
    assert selected.record_id != draft.record.id
    assert await journal.morning_focus(other) is None


async def test_coach_paired_handoff_blocks_pairing_publication_until_the_effect_finishes(tmp_path, monkeypatch):
    from fastapi import HTTPException, Request

    from src.api import observer
    from src.extensions import state

    monkeypatch.setattr(state, "state_path", lambda: str(tmp_path / "extension-state.json"))
    pairing = {"owner_principal_id": "operator", "device_id": "desktop-1", "pairing_id": "pair-1"}

    async def verify(_request):
        return pairing, None

    monkeypatch.setattr(observer, "_authenticate_paired_daemon", verify)
    request = Request({"type": "http"})
    async with observer._coach_paired_handoff(request, "operator") as proof:
        assert proof == pairing
        with pytest.raises(state.ExtensionStateBusy):
            with state.held_extension_state_lock(shared=False):
                pytest.fail("pairing publication interleaved with a native handoff")
    with state.held_extension_state_lock(shared=False):
        with pytest.raises(HTTPException) as unavailable:
            async with observer._coach_paired_handoff(request, "operator"):
                pytest.fail("effect started without current pairing proof")
    assert unavailable.value.status_code == 503
    assert unavailable.value.detail["code"] == "coach_pairing_state_unavailable"

"""Forgetting a memory removes its text from the lance vector store (#1119).

These tests use the real repository, the real control owners and a real
LanceDB store under a per-test workspace.  The embedder is scripted: no model,
provider or network seam is contacted.  Each test proves the secret text is in
the lance files before the forget, and absent from every lance file after it.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import text

from config.settings import settings
from src.db.engine import get_session
from src.memory import control as memory_control
from src.memory import vector_store
from src.memory.embedder import EmbeddingMetadata
from src.memory.repository import (
    DERIVED_VECTOR_PURGE_COVERED,
    DERIVED_VECTOR_PURGE_KEY,
    DERIVED_VECTOR_PURGE_NOT_COVERED,
    DERIVED_VECTOR_PURGE_PENDING,
    memory_repository,
)

# Wide enough that distinct fixture texts never fall inside add_memory's
# near-duplicate radius.
_METADATA = EmbeddingMetadata("seraph.memory.embedding.v1", "scripted", "fixture/scripted", 16)
_OWNER = "owner-vector-purge-session"


def _scripted_vector(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [float(byte) / 255.0 for byte in digest[:16]]


@pytest.fixture
def lance_workspace(tmp_path, monkeypatch, db):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(vector_store, "embed", _scripted_vector)
    monkeypatch.setattr(vector_store, "embedding_metadata", lambda: _METADATA)
    monkeypatch.setattr(vector_store, "_near_tee_mode", lambda: False)
    vector_store._reset_vector_store_state()
    yield workspace / "lance", db.path
    vector_store._reset_vector_store_state()


def _lance_files_containing(lance_dir: Path, secret: str) -> list[str]:
    needle = secret.encode("utf-8")
    hits = []
    for root, _dirs, files in os.walk(lance_dir):
        for name in files:
            path = Path(root) / name
            if needle in path.read_bytes():
                hits.append(str(path.relative_to(lance_dir)))
    return hits


async def _remembered(secret: str, lance_dir: Path) -> str:
    embedding_id = vector_store.add_memory(secret, category="fact", source_session_id=_OWNER)
    assert embedding_id
    created = await memory_repository.create_memory(
        content=secret,
        source_session_id=_OWNER,
        source_type="operator",
        source_snippet="vector purge fixture",
        embedding_id=embedding_id,
    )
    assert _lance_files_containing(lance_dir, secret), "fixture must put the text in lance"
    return created.memory_id


async def _marker(memory_id: str) -> str | None:
    memory = await memory_repository.get_memory(memory_id, include_deleted=True)
    assert memory is not None
    return json.loads(memory.metadata_json or "{}").get(DERIVED_VECTOR_PURGE_KEY)


async def _delete_export(memory_id: str) -> dict:
    result = await memory_control.apply_memory_live_control_action(
        action="propagate_delete_export",
        acknowledged=True,
        owner_session_id=_OWNER,
        memory_id=memory_id,
        reason="operator forget",
        privacy_boundary="sensitive",
    )
    return result["receipt"]


@pytest.mark.asyncio
async def test_forget_removes_text_from_every_lance_file(lance_workspace):
    lance_dir, _database_path = lance_workspace
    secret = "SECRET-forget-7f3a: the operator's private diagnosis"
    keep = "KEEP-unrelated-91c2: the operator prefers tea"
    memory_id = await _remembered(secret, lance_dir)
    kept_id = await _remembered(keep, lance_dir)

    receipt = await _delete_export(memory_id)

    assert receipt[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, secret) == []
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_COVERED
    # Only the forgotten row goes: an unrelated memory keeps its vector.
    assert _lance_files_containing(lance_dir, keep)
    assert [row["text"] for row in vector_store.search(keep, top_k=5)] == [keep]
    assert (await memory_repository.get_memory(kept_id)) is not None


@pytest.mark.asyncio
async def test_archive_then_forget_removes_text_from_lance(lance_workspace):
    lance_dir, _database_path = lance_workspace
    secret = "SECRET-archive-2b8e: a private address"
    memory_id = await _remembered(secret, lance_dir)

    archived = await memory_control.forget_memory(memory_id=memory_id, mode="archive")
    # An archive keeps the canonical text restorable, so the vector stays and
    # the receipt says so.
    assert archived["receipt"][DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_NOT_COVERED
    assert _lance_files_containing(lance_dir, secret)

    receipt = await _delete_export(memory_id)

    assert receipt[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, secret) == []


@pytest.mark.asyncio
async def test_redacting_forget_removes_text_from_lance(lance_workspace):
    lance_dir, _database_path = lance_workspace
    secret = "SECRET-redact-5d1c: a private account detail"
    memory_id = await _remembered(secret, lance_dir)

    forgotten = await memory_control.forget_memory(memory_id=memory_id, mode="redact")

    assert forgotten["receipt"][DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, secret) == []
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_COVERED


@pytest.mark.asyncio
async def test_restore_then_reapply_removes_restored_text_from_lance(lance_workspace):
    lance_dir, database_path = lance_workspace
    secret = "SECRET-restore-c47d: a private medication"
    memory_id = await _remembered(secret, lance_dir)
    embedding_id = (await memory_repository.get_memory(memory_id)).embedding_id
    assert (await _delete_export(memory_id))[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, secret) == []

    # A restore of an older database brings the row back active with its
    # text while the durable tombstone ledger survives (reapply pending), and
    # the derived row is present again.
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "UPDATE memories SET content = ?, summary = ?, status = 'active', confidence = 0.9, "
            "importance = 0.9, reinforcement = 1.0, metadata_json = '{}' WHERE id = ?",
            (secret, secret, memory_id),
        )
        connection.commit()
    finally:
        connection.close()
    vector_store.write_namespace_rows(
        _METADATA,
        [{"id": embedding_id, "text": secret, "category": "fact", "vector": _scripted_vector(secret)}],
    )
    assert _lance_files_containing(lance_dir, secret)

    receipt = await memory_repository.reconcile_memory_tombstones()

    assert receipt["reapplied_count"] == 1
    assert receipt[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, secret) == []
    assert await memory_repository.get_memory(memory_id) is None
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_COVERED


@pytest.mark.asyncio
async def test_failed_purge_reports_not_covered_and_stays_pending(lance_workspace, caplog):
    lance_dir, _database_path = lance_workspace
    secret = "SECRET-failure-0e9b: a private phone number"
    memory_id = await _remembered(secret, lance_dir)

    caplog.set_level("WARNING", logger="src.memory.repository")
    with patch.object(vector_store, "purge_memory_vectors", side_effect=OSError("lance store unavailable")):
        receipt = await _delete_export(memory_id)
        # The same purge failing again is not logged again.
        again = await memory_repository.purge_pending_derived_vectors()

    assert receipt[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_NOT_COVERED
    assert again[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_NOT_COVERED
    assert [record.getMessage() for record in caplog.records].count(
        "derived vector purge failed; markers stay pending"
    ) == 1
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_PENDING
    assert _lance_files_containing(lance_dir, secret)

    # Ordinary recall reconciles with nothing to reapply: no store work.
    with patch.object(vector_store, "purge_memory_vectors", wraps=vector_store.purge_memory_vectors) as store:
        quiet = await memory_repository.reconcile_memory_tombstones()
    store.assert_not_called()
    assert quiet["reapplied_count"] == 0 and DERIVED_VECTOR_PURGE_KEY not in quiet
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_PENDING

    # The next real event with work due finishes it: another owner's stale
    # restore is reapplied, and that reconcile finishes every pending purge.
    other_owner = "another-owner-session"
    other = await memory_repository.create_memory(
        content="another owner's forgotten note", source_session_id=other_owner, source_type="operator",
    )
    await memory_repository.mark_memory_tombstoned(other.memory_id, actor="operator:test", reason="forget")
    async with get_session() as session:
        await session.execute(
            text("UPDATE memories SET status = 'active', content = 'stale', summary = 'stale', "
                 "metadata_json = '{}' WHERE id = :id"),
            {"id": other.memory_id},
        )

    receipt = await memory_repository.reconcile_memory_tombstones(owner_session_id=other_owner)

    assert receipt["reapplied_count"] == 1
    # The receipt reports only that owner's purge.
    assert receipt[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, secret) == []
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_COVERED


@pytest.mark.asyncio
async def test_successive_forgets_in_a_large_table_leave_no_text(lance_workspace):
    """Review B1: Lance only compacts a fragment past ~10% deletions; each
    forget must still remove its text at once, however large the table."""
    lance_dir, _database_path = lance_workspace
    for index in range(24):
        vector_store.add_memory(f"FILLER-{index:03d}-unrelated", source_session_id=_OWNER)
    first = "SECRET-large-a1: the first private fact"
    second = "SECRET-large-b2: the second private fact"
    first_id = await _remembered(first, lance_dir)
    second_id = await _remembered(second, lance_dir)

    assert (await _delete_export(first_id))[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, first) == []
    assert _lance_files_containing(lance_dir, second)

    assert (await _delete_export(second_id))[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_COVERED
    assert _lance_files_containing(lance_dir, second) == []
    assert _lance_files_containing(lance_dir, "FILLER-023-unrelated")
    table = vector_store._get_or_create_table(metadata=_METADATA)
    assert table.count_rows() == 24


class _RecordingLock:
    """The real reentrant lock, recording which thread holds it, in order."""

    def __init__(self, inner):
        self.inner = inner
        self.events: list[tuple[str, str]] = []

    def __enter__(self):
        self.inner.acquire()
        self.events.append(("acquire", threading.current_thread().name))
        return self

    def __exit__(self, *exc_info):
        self.events.append(("release", threading.current_thread().name))
        self.inner.release()
        return False


def test_purge_cannot_run_inside_an_in_progress_add(lance_workspace, monkeypatch):
    """Review B2: the purge's unverified-file cleanup never overlaps an add."""
    lance_dir, _database_path = lance_workspace
    keep = "KEEP-concurrent-77: written while a purge waits"
    victim_id = vector_store.add_memory("SECRET-concurrent-33: to purge", source_session_id=_OWNER)
    recording = _RecordingLock(vector_store._write_lock)
    monkeypatch.setattr(vector_store, "_write_lock", recording)

    add_inside = threading.Event()
    release_add = threading.Event()
    table_type = type(vector_store._get_or_create_table(metadata=_METADATA))
    real_add = table_type.add

    def gated_add(self, *args, **kwargs):
        if threading.current_thread().name == "adder":
            add_inside.set()
            release_add.wait()
        return real_add(self, *args, **kwargs)

    monkeypatch.setattr(table_type, "add", gated_add)
    adder = threading.Thread(name="adder", target=vector_store.add_memory, args=(keep,))
    purger = threading.Thread(name="purger", target=vector_store.purge_memory_vectors, args=([victim_id],))
    adder.start()
    add_inside.wait()
    purger.start()
    release_add.set()
    adder.join()
    purger.join()

    holders = [name for event, name in recording.events if event == "acquire"]
    first_purger = holders.index("purger")
    assert "adder" in holders[:first_purger]
    assert "adder" not in holders[first_purger:]
    # Every acquisition is released before another thread acquires.
    owner = None
    depth = 0
    for event, name in recording.events:
        if event == "acquire":
            assert owner in (None, name)
            owner, depth = name, depth + 1
        else:
            depth -= 1
            owner = None if depth == 0 else owner
    # The namespace is intact: the added row survives the cleanup.
    table = vector_store._get_or_create_table(metadata=_METADATA)
    assert [row["text"] for row in table.to_arrow().to_pylist()] == [keep]
    assert _lance_files_containing(lance_dir, "SECRET-concurrent-33") == []


@pytest.mark.asyncio
async def test_a_row_marked_pending_again_during_a_purge_is_not_closed(lance_workspace):
    """Review S2: a purge never marks covered a row re-marked after its read."""
    lance_dir, database_path = lance_workspace
    secret = "SECRET-remark-44: restored while a purge ran"
    memory_id = await _remembered(secret, lance_dir)
    embedding_id = (await memory_repository.get_memory(memory_id)).embedding_id
    await memory_repository.mark_memory_tombstoned(memory_id, actor="operator:test", reason="forget")
    real_purge = vector_store.purge_memory_vectors

    def purge_then_restore(ids):
        removed = real_purge(ids)
        # A restore lands between the store purge and the covered write: the
        # vector is back and the row is marked pending with a new token.
        vector_store.write_namespace_rows(
            _METADATA,
            [{"id": embedding_id, "text": secret, "category": "fact", "vector": _scripted_vector(secret)}],
        )
        connection = sqlite3.connect(database_path)
        try:
            (raw,) = connection.execute("SELECT metadata_json FROM memories WHERE id = ?", (memory_id,)).fetchone()
            metadata = json.loads(raw)
            metadata["derived_vector_purge"] = "pending"
            metadata["derived_vector_purge_token"] = "restored-meanwhile"
            connection.execute("UPDATE memories SET metadata_json = ? WHERE id = ?",
                               (json.dumps(metadata, sort_keys=True), memory_id))
            connection.commit()
        finally:
            connection.close()
        return removed

    with patch.object(vector_store, "purge_memory_vectors", side_effect=purge_then_restore):
        receipt = await memory_repository.purge_pending_derived_vectors()

    assert receipt[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_NOT_COVERED
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_PENDING
    assert _lance_files_containing(lance_dir, secret)

    assert (await memory_repository.purge_pending_derived_vectors()) == {
        DERIVED_VECTOR_PURGE_KEY: DERIVED_VECTOR_PURGE_COVERED
    }
    assert _lance_files_containing(lance_dir, secret) == []
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_COVERED


@pytest.mark.asyncio
async def test_pending_marker_is_found_whatever_the_json_spacing(lance_workspace):
    """Review S3: the pending query reads the JSON value, not its spelling;
    a malformed metadata row neither matches nor breaks the query."""
    lance_dir, database_path = lance_workspace
    secret = "SECRET-spacing-58: written by another JSON encoder"
    memory_id = await _remembered(secret, lance_dir)
    other_id = await _remembered("KEEP-malformed-12: unrelated", lance_dir)
    async with get_session() as session:
        await session.execute(
            text("UPDATE memories SET status = 'archived', metadata_json = :meta WHERE id = :id"),
            {"meta": '{\n  "derived_vector_purge" :"pending",\n  "derived_vector_purge_token":"t1"}', "id": memory_id},
        )
        await session.execute(
            text("UPDATE memories SET metadata_json = :meta WHERE id = :id"),
            {"meta": '{"derived_vector_purge": "pending", broken', "id": other_id},
        )

    assert (await memory_repository.purge_pending_derived_vectors()) == {
        DERIVED_VECTOR_PURGE_KEY: DERIVED_VECTOR_PURGE_COVERED
    }
    assert _lance_files_containing(lance_dir, secret) == []
    assert _lance_files_containing(lance_dir, "KEEP-malformed-12")
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_COVERED


class _ForbiddenLock:
    """A write lock that fails the test if a reader takes it."""

    def __init__(self):
        self.entered = 0

    def __enter__(self):
        self.entered += 1
        raise AssertionError("recall took the vector write lock")

    def __exit__(self, *exc_info):
        return False


def test_recall_opens_an_existing_table_without_the_write_lock(lance_workspace, monkeypatch):
    """#1421 item 1: recall never queues behind a purge rewrite or an add."""
    secret = "RECALL-without-lock-41: an existing row"
    assert vector_store.add_memory(secret, category="fact", source_session_id=_OWNER)
    forbidden = _ForbiddenLock()
    monkeypatch.setattr(vector_store, "_write_lock", forbidden)
    table = vector_store._get_or_create_table(metadata=_METADATA)
    assert [row["text"] for row in table.to_arrow().to_pylist()] == [secret]
    rows, degraded = vector_store._search_with_status(secret, top_k=1)
    assert degraded is False
    assert [row["text"] for row in rows] == [secret]
    assert forbidden.entered == 0


def test_creating_a_missing_table_still_takes_the_write_lock(lance_workspace, monkeypatch):
    recording = _RecordingLock(vector_store._write_lock)
    monkeypatch.setattr(vector_store, "_write_lock", recording)
    table = vector_store._get_or_create_table(metadata=_METADATA)
    assert table.count_rows() == 0
    assert [event for event, _name in recording.events] == ["acquire", "release"]


@pytest.mark.asyncio
async def test_a_slow_vector_write_still_records_its_embedding_id():
    """#1421 item 3: an add that waits behind a purge is never abandoned.

    The writer runs in a thread gated by the test. While it is blocked, the
    event loop's clock jumps an hour ahead, so any timer around the write
    would fire. The write then finishes, and its row id is recorded, so the
    row stays purgeable by memory id.
    """
    import asyncio

    from src.memory.pipeline.merge import _write_embedding
    from src.memory.types import ConsolidatedMemoryItem, MemoryCategory, MemoryKind

    started, release = threading.Event(), threading.Event()

    def gated_writer(**_kwargs):
        started.set()
        release.wait()
        return "row-written-after-a-long-wait"

    item = ConsolidatedMemoryItem(text="slow write", kind=MemoryKind.fact, category=MemoryCategory.fact)
    writing = asyncio.create_task(_write_embedding(item=item, session_id=_OWNER, vector_writer=gated_writer))
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, started.wait)
    real_time = loop.time
    turn_after_timers = loop.create_future()
    # Due once the clock jumps; any earlier timer (a write timeout) fires in
    # the same loop turn, before this one, and its cancellation is queued
    # before this test resumes.
    loop.call_at(real_time() + 1800, turn_after_timers.set_result, None)
    loop.time = lambda: real_time() + 3600  # type: ignore[method-assign]
    try:
        await turn_after_timers
        assert not writing.done()
    finally:
        loop.time = real_time  # type: ignore[method-assign]
        release.set()
    result = await writing
    assert result.embedding_id == "row-written-after-a-long-wait"
    assert result.stored is True and result.failed is False

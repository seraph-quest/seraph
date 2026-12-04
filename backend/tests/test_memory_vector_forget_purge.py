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
from pathlib import Path
from unittest.mock import patch

import pytest

from config.settings import settings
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

_METADATA = EmbeddingMetadata("seraph.memory.embedding.v1", "scripted", "fixture/scripted", 4)
_OWNER = "owner-vector-purge-session"


def _scripted_vector(text: str) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [float(byte) / 255.0 for byte in digest[:4]]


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
async def test_failed_purge_reports_not_covered_and_stays_pending(lance_workspace):
    lance_dir, _database_path = lance_workspace
    secret = "SECRET-failure-0e9b: a private phone number"
    memory_id = await _remembered(secret, lance_dir)

    with patch.object(vector_store, "purge_memory_vectors", side_effect=OSError("lance store unavailable")):
        receipt = await _delete_export(memory_id)

    assert receipt[DERIVED_VECTOR_PURGE_KEY] == DERIVED_VECTOR_PURGE_NOT_COVERED
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_PENDING
    assert _lance_files_containing(lance_dir, secret)

    # The durable marker lets the next purge finish the job.
    follow_up = await memory_repository.purge_pending_derived_vectors(owner_session_id=_OWNER)

    assert follow_up == {DERIVED_VECTOR_PURGE_KEY: DERIVED_VECTOR_PURGE_COVERED}
    assert _lance_files_containing(lance_dir, secret) == []
    assert await _marker(memory_id) == DERIVED_VECTOR_PURGE_COVERED

"""The full ledger check runs off the writer lock, driven by writes (#1095).

No writer pays for it, an old or missing pass never sends a writer down the
full path, and an edit to a row nothing reads is still found within a stated
number of writes.
"""

import asyncio
import logging
import sqlite3
from pathlib import Path

import pytest

from config.settings import settings
from src.utils.background import join_tracked_threads
from src.workflows import inference_ledger
from src.workflows.inference_accounting import InferenceAccountingError, _continuity_lock
from tests.support.sync import Gate, Signal, within
from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_inference_ledger_bounded_paths import _counted, _lost_contacts, _settled_fillers
from tests.test_inference_ledger_v2 import (_admission, _assert_sealed_from_content, _history_gaps, _ledger, _revisions,
    _scoped, _seed_rows, _sql)

pytestmark = pytest.mark.openrouter_legacy
WRITES = 5


@pytest.fixture
def offlock(monkeypatch):
    """A small write threshold, and the full passes that actually read a snapshot."""
    passes = []
    real = inference_ledger.read_snapshot

    def read(database):
        snapshot = real(database)
        passes.append(snapshot[0]["revision"])
        return snapshot
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)  # the oracle loads the whole ledger
    monkeypatch.setattr(inference_ledger, "FULL_VERIFICATION_WRITES", WRITES)
    monkeypatch.setattr(inference_ledger, "read_snapshot", read)
    return passes


async def _passes_done():
    await asyncio.to_thread(join_tracked_threads)


async def _write(repository, root, operation_id="op-b"):
    """One ledger write: exactly one new account revision."""
    async def change_one_row(db, ledger):
        from src.workflows.inference_accounting import _LEDGER_CONTEXT_KEY
        workspace, account = db.info[_LEDGER_CONTEXT_KEY]
        row = await repository._ledger_row(db, ledger, operation_id)
        row.revision += 1
        db.add(row)
        await repository._persist_accounting_witness(db, workspace, account, [row])
    await _scoped(repository, root, change_one_row)


def _edit_untouched_row(root):
    _sql(root, "UPDATE inference_cost_reservations SET actual_cost_microusd = 0 WHERE operation_id = 'op-a'")


async def _verified(repository, root):
    """A ledger whose full pass is fresh: returns the verified revision."""
    await _passes_done()
    assert (await repository.verify_inference_ledger_in_background())["status"] == "verified"
    return _revisions(root)[0]


def _recorded():
    (revision,) = inference_ledger._checked_revision.values()
    return revision


@pytest.mark.asyncio
async def test_a_process_without_a_full_pass_does_not_make_its_first_writer_read_the_ledger(
        accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, broker = await _ledger(root)
    _seed_rows(root, _settled_fillers(0, 200))
    await _passes_done()
    offlock.clear()
    inference_ledger.reset_process_state()
    with _counted(repository, monkeypatch) as counted:
        await _write(repository, root)
        assert counted.full == [] and set(counted.loaded) == {"op-b"}
        await _passes_done()
        # The committed write started one pass, which also loaded no ORM row
        # and did not take the writer lock.
        assert counted.full == [] and set(counted.loaded) == {"op-b"}
    assert offlock == [_revisions(root)[0]] and _recorded() == offlock[0]
    assert not _history_gaps(root)


@pytest.mark.asyncio
async def test_an_untouched_edit_is_found_after_the_stated_number_of_writes(accounting_db, offlock):
    """The detection window: ``FULL_VERIFICATION_WRITES`` writes after the last
    verified snapshot, plus those committed while the pass runs (none here)."""
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    base = await _verified(repository, root)
    offlock.clear()
    _edit_untouched_row(root)
    for count in range(1, WRITES):
        await _write(repository, root)
        await _passes_done()
        assert offlock == [] and not _history_gaps(root), count
    await _write(repository, root)
    assert _revisions(root)[0] == base + WRITES
    await _passes_done()
    assert offlock == [base + WRITES]
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_digest_mismatch"]
    _assert_sealed_from_content(root)
    # The reseal itself counts as the new verified state.
    assert _recorded() == _revisions(root)[0]


@pytest.mark.asyncio
async def test_a_write_that_rolls_back_starts_no_pass(accounting_db, offlock):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    inference_ledger.reset_process_state()
    offlock.clear()

    async def persist_then_fail(db, ledger):
        from src.workflows.inference_accounting import _LEDGER_CONTEXT_KEY
        workspace, account = db.info[_LEDGER_CONTEXT_KEY]
        with pytest.MonkeyPatch.context() as patched:  # leave the witness where the database stays
            patched.setattr("src.workflows.inference_accounting.write_lifecycle_receipt", lambda *a, **k: None)
            patched.setattr("src.workflows.inference_accounting.write_accounting_checkpoint", lambda *a, **k: None)
            await repository._persist_accounting_witness(db, workspace, account)
        raise RuntimeError("refused after the persist")
    with pytest.raises(RuntimeError, match="refused"):
        await _scoped(repository, root, persist_then_fail)
    await _passes_done()
    assert offlock == []


@pytest.mark.asyncio
async def test_one_request_is_three_ledger_writes(accounting_db, offlock):
    """Reserve, contact and settle: what the documented window in requests rests on."""
    root, _engine, _factory = accounting_db
    _repository, broker = await _ledger(root)
    before = _revisions(root)[0]
    assert await _admission(broker) == "admitted"
    assert _revisions(root)[0] - before == 3


@pytest.mark.asyncio
async def test_a_writer_never_fetches_the_ledger_row_by_row(accounting_db, offlock, monkeypatch):
    """Each fetched row retakes the interpreter lock, which a running pass
    contends for: a writer fetching every digest waited for the pass to end."""
    import aiosqlite
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    _seed_rows(root, _settled_fillers(0, 200))
    await _verified(repository, root)
    sizes, real = [], aiosqlite.Cursor.fetchall

    async def fetchall(self):
        rows = list(await real(self))
        sizes.append(len(rows))
        return rows
    with monkeypatch.context() as patched:
        patched.setattr(aiosqlite.Cursor, "fetchall", fetchall)
        await _write(repository, root)
    assert sizes and max(sizes) <= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("column, value, usable", [
    ("operation_id", "odd \"id\",\n\u00e9", True), ("operation_id", b"\x17a", False),
    ("ledger_row_digest", None, False), ("ledger_row_digest", b"\x01", False), ("ledger_row_digest", "A" * 64, False),
    ("ledger_row_digest", "a" * 63, False)])
async def test_the_digest_scan_refuses_what_is_not_a_text_id_with_a_hex_digest(accounting_db, offlock, column, value, usable):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    _sql(root, f"UPDATE inference_cost_reservations SET {column} = ? WHERE operation_id = 'op-a'", value)
    async with repository._session() as db:
        index, accepted = await inference_ledger.scan_row_digests(db)
    assert accepted is usable and (index is not None) is usable
    if usable:
        stored = _sql(root, "SELECT operation_id, ledger_row_digest FROM inference_cost_reservations")
        assert len(index) == len(stored) and all(index[operation_id] == digest for operation_id, digest in stored)


@pytest.mark.asyncio
async def test_the_digest_scan_of_an_empty_ledger_is_usable(accounting_db, offlock):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root, operations=())
    async with repository._session() as db:
        index, usable = await inference_ledger.scan_row_digests(db)
    assert usable and len(index) == 0


@pytest.mark.asyncio
async def test_a_pass_gives_way_to_writers_while_it_computes(accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    _seed_rows(root, _settled_fillers(0, 200))
    offlock.clear()
    turns = []
    monkeypatch.setattr(inference_ledger, "_give_way", lambda: turns.append(True))
    await _verified(repository, root)
    assert len(offlock) == 1
    rows = _sql(root, "SELECT count(*) FROM inference_cost_reservations")[0][0]
    # Each of the three loops over every row: evidence, digests, totals.
    assert len(turns) >= 3 * (rows // inference_ledger._ROWS_PER_TURN)


class _PausedPass:
    """Park each full pass on its worker thread right after it read its snapshot."""

    def __init__(self, monkeypatch):
        self.gate, self.snapshots = Gate("full pass after its snapshot"), []
        real = inference_ledger.read_snapshot

        def paused(database):
            snapshot = real(database)
            self.snapshots.append(snapshot[0]["revision"])
            self.gate.arrive_blocking()
            return snapshot
        monkeypatch.setattr(inference_ledger, "read_snapshot", paused)


@pytest.mark.asyncio
async def test_writers_commit_while_a_write_triggered_pass_runs_and_start_no_second_one(
        accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    base = await _verified(repository, root)
    paused = _PausedPass(monkeypatch)
    for _ in range(WRITES):
        await _write(repository, root)
    await paused.gate.wait_reached()
    try:
        # The pass is parked: these writers commit all the same, and although
        # they are due again by count, a running pass is never doubled.
        with _counted(repository, monkeypatch) as counted:
            for _ in range(WRITES + 1):
                await _write(repository, root)
        assert counted.full == []
        assert _revisions(root) == (base + 2 * WRITES + 1,) * 2
        # An edit the parked snapshot cannot show.
        _edit_untouched_row(root)
    finally:
        paused.gate.release()
    await _passes_done()
    assert len(paused.snapshots) == 1 and not _history_gaps(root)
    # The pass vouches for what it read, not for the writes made meanwhile ...
    assert _recorded() == paused.snapshots[0] < _revisions(root)[0]
    # ... so the next write is already due, and that pass finds the edit.
    await _write(repository, root)
    await _passes_done()
    assert len(paused.snapshots) == 2
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_digest_mismatch"]


@pytest.mark.asyncio
async def test_a_writer_commits_while_the_startup_pass_runs(accounting_db, offlock, monkeypatch):
    root, _engine, factory = accounting_db
    repository, broker = await _ledger(root)
    await _lost_contacts(root, broker, factory, ["lost-one"])
    await _passes_done()
    inference_ledger.reset_process_state()
    before = _revisions(root)[0]
    paused = _PausedPass(monkeypatch)
    with _counted(repository, monkeypatch) as counted:
        startup = asyncio.create_task(repository.recover_inference_accounting())
        try:
            await paused.gate.wait_reached(task=startup)
            await _write(repository, root)
            assert not startup.done()
            assert _revisions(root) == (before + 1, before + 1)
        finally:
            paused.gate.release()
        recovered = await within(startup, what="startup recovery to finish")
        await _passes_done()
    # The concurrent write is neither mistaken for an edit nor lost, and
    # recovery still works from the state after it.
    assert [item["operation_id"] for item in recovered] == ["lost-one"]
    assert counted.full == [] and not _history_gaps(root)
    assert paused.snapshots[0] == before
    _assert_sealed_from_content(root)


@pytest.mark.asyncio
async def test_a_failed_fast_check_still_checks_in_full_before_deciding(accounting_db, offlock, monkeypatch):
    """Fresh pass or not, a writer whose own check fails reads every row first."""
    root, _engine, _factory = accounting_db
    repository, broker = await _ledger(root)
    await _verified(repository, root)
    _seed_rows(root, _settled_fillers(0, 40))
    _sql(root, "UPDATE inference_cost_reservations SET ledger_row_digest = ? WHERE operation_id = 'op-a'", "0" * 64)
    with _counted(repository, monkeypatch) as counted:
        await _write(repository, root)
    total = _sql(root, "SELECT count(*) FROM inference_cost_reservations")[0][0]
    assert len(set(counted.loaded)) == total
    assert len(_history_gaps(root)) == 1
    _assert_sealed_from_content(root)


@pytest.mark.asyncio
async def test_an_unreadable_snapshot_is_checked_under_the_lock_instead_of_skipped(accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    inference_ledger.reset_process_state()
    _edit_untouched_row(root)

    def unreadable(_database):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(inference_ledger, "read_snapshot", unreadable)
    assert await repository.verify_inference_ledger_in_background() == {
        "status": "resealed", "reason": "ledger_snapshot_unavailable"}
    assert len(_history_gaps(root)) == 1
    assert _recorded() == _revisions(root)[0]


@pytest.mark.asyncio
async def test_a_found_edit_that_could_not_be_resealed_is_retried_by_the_next_write(accounting_db, offlock):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _verified(repository, root)
    _edit_untouched_row(root)
    with _continuity_lock(Path(settings.workspace_dir).resolve()):  # e.g. a workspace tool
        assert (await repository.verify_inference_ledger_in_background())["status"] == "deferred"
    assert not _history_gaps(root)
    await _write(repository, root)  # far below the write threshold
    await _passes_done()
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_digest_mismatch"]


@pytest.mark.asyncio
async def test_a_write_triggered_pass_does_not_inherit_the_writers_commit_guard(accounting_db, offlock, monkeypatch):
    from src.db.engine import commit_guard
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    inference_ledger.reset_process_state()
    _edit_untouched_row(root)
    allowed = [True]
    paused = _PausedPass(monkeypatch)

    def guard(_session):
        if not allowed[0]:
            raise RuntimeError("the writer's dispatch epoch ended")
    try:
        with commit_guard(guard):
            await _write(repository, root)
        await paused.gate.wait_reached()
        allowed[0] = False  # before the parked pass can reseal
    finally:
        paused.gate.release()
    await _passes_done()
    assert len(_history_gaps(root)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["lookup_key", "evidence", "unloadable"])
async def test_a_failed_pass_is_settled_instead_of_repeated_under_the_lock_by_every_write(
        accounting_db, offlock, monkeypatch, damage):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    inference_ledger.reset_process_state()
    column, value = {"lookup_key": ("group_lookup_key", "g:" + "a" * 64), "evidence": ("evidence_json", "{"),
        "unloadable": ("updated_at", "garbage")}[damage]
    _sql(root, f"UPDATE inference_cost_reservations SET {column} = ? WHERE operation_id = 'op-a'", value)
    with _counted(repository, monkeypatch) as counted:
        for _ in range(WRITES):
            await _write(repository, root)
            await _passes_done()
        assert counted.full == [True]
        if damage == "lookup_key":
            # Derived from sealed evidence again, and recorded as any reseal.
            assert len(_history_gaps(root)) == 1
            _assert_sealed_from_content(root)
            return
        # Evidence guards call counts, so it is never resealed, and a row that
        # does not load cannot be: the check comes back after the usual number
        # of writes, and using the row refuses.
        assert not _history_gaps(root)
        await _write(repository, root)
        await _passes_done()
        assert counted.full == [True, True]
    with pytest.raises(InferenceAccountingError, match="general_task_group_evidence_invalid"
            if damage == "evidence" else "accounting_continuity_unavailable"):
        await _write(repository, root, "op-a")


@pytest.mark.asyncio
async def test_a_reseal_that_could_not_be_written_is_retried_by_the_next_write(accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _verified(repository, root)
    _edit_untouched_row(root)

    def full_disk(*_args, **_kwargs):
        raise OSError("No space left on device")
    with monkeypatch.context() as patched:
        patched.setattr("src.workflows.inference_accounting.write_accounting_checkpoint", full_disk)
        with pytest.raises(InferenceAccountingError, match="accounting_continuity_unavailable"):
            await repository.verify_inference_ledger_in_background()
    assert not _history_gaps(root)
    await _write(repository, root)
    await _passes_done()
    assert len(_history_gaps(root)) == 1


@pytest.mark.asyncio
async def test_a_pass_that_cannot_start_never_fails_the_committed_write(accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    inference_ledger.reset_process_state()
    offlock.clear()
    before = _revisions(root)[0]

    def refused(*_args, **_kwargs):
        raise RuntimeError("can't start new thread")
    with monkeypatch.context() as patched:
        patched.setattr("src.utils.background.start_tracked_thread", refused)
        await _write(repository, root)
    assert _revisions(root) == (before + 1, before + 1) and offlock == []
    await _write(repository, root)
    await _passes_done()
    assert offlock == [before + 2]


@pytest.mark.asyncio
async def test_a_scheduled_pass_is_not_doubled_by_a_write(accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await _passes_done()
    inference_ledger.reset_process_state()
    paused = _PausedPass(monkeypatch)
    scheduled = asyncio.create_task(repository.verify_inference_ledger_in_background())
    try:
        await paused.gate.wait_reached(task=scheduled)
        await _write(repository, root)
        assert await repository.verify_inference_ledger_in_background() == {"status": "already_running"}
    finally:
        paused.gate.release()
    assert (await within(scheduled, what="the scheduled pass"))["status"] == "verified"
    await _passes_done()
    assert len(paused.snapshots) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["locked", "maintenance"])
async def test_a_reader_that_cannot_prove_again_gets_a_typed_refusal(accounting_db, offlock, monkeypatch, reason):
    """Research callers turn only accounting errors into their own refusal."""
    from sqlalchemy.exc import OperationalError
    from src.db.engine import StateProviderUnavailable
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    _sql(root, "UPDATE inference_cost_reservations SET ledger_row_digest = ? WHERE operation_id = 'op-a'", "0" * 64)

    async def begin(_db, **_kwargs):
        raise (OperationalError("BEGIN IMMEDIATE", {}, sqlite3.OperationalError("database is locked"))
            if reason == "locked" else StateProviderUnavailable())
    monkeypatch.setattr(repository, "_accounting_begin", begin)
    async with repository._session() as db:
        with pytest.raises(InferenceAccountingError,
                match="accounting_continuity_busy" if reason == "locked" else "accounting_continuity_unavailable"):
            await repository._verified_reader_rows(db, operation_ids=["op-a"])


@pytest.mark.asyncio
async def test_a_reader_that_meets_a_committing_writer_proves_again_without_the_whole_ledger(
        accounting_db, offlock, monkeypatch):
    """A writer persists the witness before it commits. A research reader in
    that gap waits for the commit instead of loading every row."""
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    _seed_rows(root, [{"operation_id": "remote:child-a", "job_id": "child-a"}, *_settled_fillers(0, 100)])
    await _verified(repository, root)
    gate, escalated = Gate("writer before its commit"), Signal("reader proves again")
    real_begin = repository._accounting_begin

    async def writer(db, ledger):
        from src.workflows.inference_accounting import _LEDGER_CONTEXT_KEY
        workspace, account = db.info[_LEDGER_CONTEXT_KEY]
        row = await repository._ledger_row(db, ledger, "op-b")
        row.revision += 1
        db.add(row)
        await repository._persist_accounting_witness(db, workspace, account, [row])
        await gate.arrive()

    async def read():
        async with repository._session() as db:
            return [(row.operation_id, row.job_id)
                for row in await repository._verified_reader_rows(db, operation_ids=["remote:child-a"])]

    committing = asyncio.create_task(_scoped(repository, root, writer))
    await gate.wait_reached(task=committing)

    async def begin(db, **kwargs):
        escalated.set()
        await real_begin(db, **kwargs)
    with _counted(repository, monkeypatch) as counted:
        monkeypatch.setattr(repository, "_accounting_begin", begin)
        reading = asyncio.create_task(read())
        await escalated.wait(task=reading)
        gate.release()
        await within(committing, what="the writer to commit")
        assert await within(reading, what="the reader") == [("remote:child-a", "child-a")]
    assert counted.full == [] and set(counted.loaded) <= {"op-b", "remote:child-a"}
    assert not _history_gaps(root)


@pytest.mark.asyncio
async def test_startup_names_an_open_record_whose_job_is_gone(accounting_db, caplog):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    _seed_rows(root, [
        {"operation_id": "orphan-near", "job_id": "gone-near", "owner_id": "service:near", "state": "contact_started",
         "runtime_path": "near_text_native", "actual_cost_microusd": None},
        {"operation_id": "orphan-other", "job_id": "gone-other", "state": "reserved", "actual_cost_microusd": None},
        {"operation_id": "orphan-unpriced", "job_id": "gone-unpriced", "state": "unknown", "actual_cost_microusd": None}])
    with caplog.at_level(logging.WARNING, logger="src.workflows.inference_accounting"):
        assert await repository.recover_inference_accounting() == []
    messages = [record.getMessage() for record in caplog.records if "no longer exists" in record.getMessage()]
    assert len(messages) == 2  # an unpriced request is finished and holds nothing
    assert "orphan-near" in messages[0] and "gone-near" in messages[0]
    assert "blocks new NEAR text requests of owner service:near" in messages[0]
    assert "orphan-other" in messages[1] and "blocks" not in messages[1]


def test_a_pass_outlives_the_short_lived_loop_of_a_synchronous_writer():
    """A synchronous caller's write runs under ``asyncio.run``: the pass it
    starts must not be cancelled with that loop."""
    from types import SimpleNamespace
    workspace, account = SimpleNamespace(host_root="/nowhere"), SimpleNamespace(deployment_id="d", revision=7)
    writer_loop_closed, finished = Signal("writer loop closed"), []

    async def run_pass():
        await writer_loop_closed.wait()
        finished.append(True)
        inference_ledger.record_full_verification(workspace, account)

    async def committed_write():
        inference_ledger.start_due_full_pass(workspace, account, run_pass)
    asyncio.run(committed_write())
    writer_loop_closed.set()
    join_tracked_threads()
    assert finished == [True] and not inference_ledger.full_verification_due(workspace, account)

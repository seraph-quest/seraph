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
from src.utils.background import drain_tracked_tasks
from src.workflows import inference_ledger
from src.workflows.inference_accounting import _continuity_lock
from tests.support.sync import Gate, Signal, within
from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_inference_ledger_bounded_paths import _counted, _lost_contacts, _settled_fillers
from tests.test_inference_ledger_v2 import (_assert_sealed_from_content, _history_gaps, _ledger, _revisions,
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
    await drain_tracked_tasks()
    assert (await repository.verify_inference_ledger_in_background())["status"] == "verified"
    return _revisions(root)[0]


def _recorded():
    (revision,) = inference_ledger._verified_revision.values()
    return revision


@pytest.mark.asyncio
async def test_a_process_without_a_full_pass_does_not_make_its_first_writer_read_the_ledger(
        accounting_db, offlock, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, broker = await _ledger(root)
    _seed_rows(root, _settled_fillers(0, 200))
    await drain_tracked_tasks()
    offlock.clear()
    inference_ledger.reset_process_state()
    with _counted(repository, monkeypatch) as counted:
        await _write(repository, root)
        assert counted.full == [] and set(counted.loaded) == {"op-b"}
        await drain_tracked_tasks()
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
        await drain_tracked_tasks()
        assert offlock == [] and not _history_gaps(root), count
    await _write(repository, root)
    assert _revisions(root)[0] == base + WRITES
    await drain_tracked_tasks()
    assert offlock == [base + WRITES]
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_digest_mismatch"]
    _assert_sealed_from_content(root)
    # The reseal itself counts as the new verified state.
    assert _recorded() == _revisions(root)[0]


@pytest.mark.asyncio
async def test_a_write_that_rolls_back_starts_no_pass(accounting_db, offlock):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await drain_tracked_tasks()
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
    await drain_tracked_tasks()
    assert offlock == []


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
    await drain_tracked_tasks()
    assert len(paused.snapshots) == 1 and not _history_gaps(root)
    # The pass vouches for what it read, not for the writes made meanwhile ...
    assert _recorded() == paused.snapshots[0] < _revisions(root)[0]
    # ... so the next write is already due, and that pass finds the edit.
    await _write(repository, root)
    await drain_tracked_tasks()
    assert len(paused.snapshots) == 2
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_digest_mismatch"]


@pytest.mark.asyncio
async def test_a_writer_commits_while_the_startup_pass_runs(accounting_db, offlock, monkeypatch):
    root, _engine, factory = accounting_db
    repository, broker = await _ledger(root)
    await _lost_contacts(root, broker, factory, ["lost-one"])
    await drain_tracked_tasks()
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
        await drain_tracked_tasks()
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
    await drain_tracked_tasks()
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
    await drain_tracked_tasks()
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_digest_mismatch"]


@pytest.mark.asyncio
async def test_a_write_triggered_pass_does_not_inherit_the_writers_commit_guard(accounting_db, offlock):
    from src.db.engine import commit_guard
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root)
    await drain_tracked_tasks()
    inference_ledger.reset_process_state()
    _edit_untouched_row(root)
    allowed = [True]

    def guard(_session):
        if not allowed[0]:
            raise RuntimeError("the writer's dispatch epoch ended")
    with commit_guard(guard):
        await _write(repository, root)
    allowed[0] = False
    await drain_tracked_tasks()
    assert len(_history_gaps(root)) == 1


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

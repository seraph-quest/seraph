"""Measure how long inference-accounting paths hold SQLite's writer lock (#1095).

    cd backend && .venv/bin/python scripts/bench_inference_ledger_holds.py --rows 10000

A manual tool for reproducing the numbers in #1095. Never a CI gate: pytest
does not collect this file by itself, nothing imports it, and it asserts no
duration. Run it on a quiet machine, before and after a change, with the same
``--rows``.

A hold lasts from the return of ``BEGIN IMMEDIATE`` (or the first write) until
COMMIT or ROLLBACK returned. The paths are the real ones: the broker pipeline
and the authenticated research vertical of the test suite, with an intercepted
transport, on a temporary WAL database. No provider is contacted. Coverage
tracing, on by default for the suite, is off: it slows the Python code. Each
sample is appended to ``--out`` as one JSON line:

``own_hold``      the path opened the transaction
``caller_hold``   the path ran inside its caller's transaction (the whole hold)
``in_lock_call``  the path's share of such a hold
``call``          wall time of the call, waiting included
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

BACKEND = Path(__file__).resolve().parents[1]


def summarize(path) -> None:
    samples = defaultdict(list)
    for line in Path(path).read_text().splitlines():
        item = json.loads(line)
        samples[item["path"], item["kind"]].append(item["ms"])
    for (name, kind), values in sorted(samples.items()):
        print(f"{name:46} {kind:13} n={len(values):4} p50={statistics.median(values):8.1f} max={max(values):8.1f} ms")


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure inference-accounting writer-lock holds")
    parser.add_argument("--rows", type=int, default=10_000, help="settled request records in the ledger")
    parser.add_argument("--owners", type=int, default=20, help="distinct owners of those records")
    parser.add_argument("--reps", type=int, default=10)
    parser.add_argument("--out", help="append samples to this file (default: a temporary file, removed afterwards)")
    parser.add_argument("-k", dest="select", help="pytest -k expression: direct, vertical or a scenario")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ledger-bench-") as scratch:
        out = Path(options.out or Path(scratch) / "samples.jsonl").resolve()
        out.touch()
        workspace = Path(scratch) / "workspace"
        workspace.mkdir()
        os.environ.update(BENCH_ROWS=str(options.rows), BENCH_OWNERS=str(options.owners), BENCH_REPS=str(options.reps),
            BENCH_OUT=str(out), WORKSPACE_DIR=str(workspace))
        os.chdir(BACKEND)
        sys.path.insert(0, str(BACKEND))
        import pytest
        code = pytest.main(["-q", "--no-cov", "-c", "pyproject.toml", "--rootdir", ".", "-p", "no:cacheprovider", "-p", "tests.conftest",
            "--basetemp", str(Path(scratch) / "pytest"), str(Path(__file__).resolve()),
            *(["-k", options.select] if options.select else [])])
        summarize(out)
    return int(code)


if __name__ == "__main__":
    sys.exit(main())


# Everything below runs inside the pytest session ``main`` starts.
import pytest  # noqa: E402
from sqlalchemy import event, select, text  # noqa: E402

from src.db.models import WorkflowRunState  # noqa: E402
from src.utils.background import join_tracked_threads  # noqa: E402
from src.model_fabric.accounting import bind_accounting_profile  # noqa: E402
from src.workflows import inference_ledger  # noqa: E402
from src.workflows.job_runtime import DurableJobRepository  # noqa: E402
from tests.test_inference_accounting import accounting_db, request  # noqa: E402,F401
from tests.test_inference_ledger_v2 import _ledger, _scoped, _seed_rows, _sql  # noqa: E402
from tests.test_research_native_vertical import real_auth  # noqa: E402,F401

ROWS = int(os.environ.get("BENCH_ROWS", "0"))
OWNERS = int(os.environ.get("BENCH_OWNERS", "20"))
REPS = int(os.environ.get("BENCH_REPS", "1"))


@pytest.fixture
def monkeypatch(isolated_process_state):
    """Undone before the suite's leaked-state check, as it is inside ``tests/``."""
    with pytest.MonkeyPatch.context() as patched:
        yield patched


def emit(path, kind, started) -> None:
    with open(os.environ["BENCH_OUT"], "a") as stream:
        stream.write(json.dumps({"path": path, "kind": kind, "ms": (time.perf_counter() - started) * 1000}) + "\n")


def filler_rows(**overrides):
    return [{"operation_id": f"fill-{index:06d}", "job_id": f"fill-{index:06d}",
        "owner_id": f"service:fill-{index % OWNERS:06d}", "priority": -1, "sequence": 1_000_000 + index, **overrides}
        for index in range(ROWS)]


class Holds:
    """Writer-lock holds of one engine, attributed to the labels active during them."""

    def __init__(self, engine):
        self.active, self.open, self.on = [], {}, False
        writes = ("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE", "REPLACE")

        def after(conn, _cursor, statement, _parameters, _context, _many):
            key = id(conn.connection.dbapi_connection)
            if key not in self.open and statement.lstrip().upper().startswith(writes):
                self.open[key] = (time.perf_counter(), set(self.active), list(self.active))
        event.listen(engine.sync_engine, "after_cursor_execute", after)
        for name in ("do_commit", "do_rollback"):
            self._watch_end(engine.sync_engine.dialect, name)

    def _watch_end(self, dialect, name):
        real = getattr(dialect, name)

        def done(connection):
            try:
                return real(connection)
            finally:
                hold = self.open.pop(id(getattr(connection, "dbapi_connection", connection)), None)
                if hold is not None and self.on:
                    for path in hold[1]:
                        emit(path, "own_hold" if path in hold[2] else "caller_hold", hold[0])
        setattr(dialect, name, done)

    def wrap(self, monkeypatch, name, *owners):
        real = getattr(owners[0], name)

        async def watched(*args, **kwargs):
            self.active.append(name)
            for hold in self.open.values():
                hold[1].add(name)
            started, inside = time.perf_counter(), bool(self.open)
            try:
                return await real(*args, **kwargs)
            finally:
                if self.on:
                    emit(name, "in_lock_call" if inside else "call", started)
                self.active.remove(name)
        for owner in owners:
            monkeypatch.setattr(owner, name, watched)

    @contextmanager
    def measured(self, label):
        self.active.append(label)
        self.on, started = True, time.perf_counter()
        try:
            yield
        finally:
            emit(label, "call", started)
            self.on = False
            self.active.remove(label)


def claim_check_with_intent(monkeypatch, root):
    """Give each funded child's claim check the intent a crash before contact
    leaves; without one it returns before it reads the ledger."""
    from src.work_board import research_control
    from src.workflows.job_runtime import _serialize
    from src.workflows.research_native import checkpoint
    real = research_control.precontact_intent_reusable

    async def with_intent(jobs, db, run, effects):
        operation = "remote:" + run.run_identity
        if _sql(root, "SELECT 1 FROM inference_cost_reservations WHERE operation_id = ? AND state = 'reserved'", operation):
            ready = checkpoint(_serialize(run), "research:prompt-ready")
            started = time.perf_counter()
            assert await real(jobs, db, run, [{"effect_id": "remote_inference:" + operation,
                "effect_type": "remote_inference_admission", "status": "intent", "details": {
                    "job_id": run.run_identity, "owner_id": run.owner_principal_id,
                    "parent_job_id": run.parent_job_id, "deadline_at": ready["contact_deadline_at"]}}])
            emit("claim_check_with_intent", "in_lock_call", started)
        return await real(jobs, db, run, effects)
    monkeypatch.setattr(research_control, "precontact_intent_reusable", with_intent)


async def use_wal(engine):
    async with engine.connect() as connection:
        assert (await connection.execute(text("PRAGMA journal_mode=WAL"))).scalar() == "wal"


@pytest.mark.asyncio
@pytest.mark.parametrize("rep", range(REPS))
@pytest.mark.parametrize("scenario", ["completed", "restart_funded_queued", "cancel_funded_queued", "cancel_policy_denial"])
async def test_vertical(accounting_db, real_auth, monkeypatch, scenario, rep):  # noqa: F811
    from src.work_board import research_control, research_readback
    from src.workflows import research_accounting, research_coordinator
    from tests.test_research_native_vertical import (
        test_authenticated_parent_two_children_real_public_source_and_dossier as vertical)
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)
    root, engine, _factory = accounting_db
    await use_wal(engine)
    holds = Holds(engine)
    real, seeded = DurableJobRepository.settle_inference_cost, []

    async def settle(self, *args, **kwargs):
        result = await real(self, *args, **kwargs)
        if not seeded:  # the ledger has a template row now
            seeded.append(True)
            _seed_rows(root, filler_rows())
            holds.on = True
        return result
    monkeypatch.setattr(DurableJobRepository, "settle_inference_cost", settle)
    holds.wrap(monkeypatch, "fund_fixed_group", research_accounting, research_coordinator)
    claim_check_with_intent(monkeypatch, root)
    holds.wrap(monkeypatch, "finish_cancel", research_control)
    for name in ("original_group_binds", "_materialized_dossier"):
        holds.wrap(monkeypatch, name, research_readback)
    holds.wrap(monkeypatch, "record_provider_denial_quiescence", DurableJobRepository)
    await vertical(accounting_db, real_auth, monkeypatch, scenario=scenario)


async def lose(root, broker, factory, operation_id):
    """A contacted call whose worker crashed: one stale open record."""
    async def fail():
        raise RuntimeError("dropped")
    # ADR-035 (#1484): the contacted record is on the NEAR TEE text slot; the
    # retired OpenRouter vehicle is gone.
    bind_accounting_profile(operation_id, "near_tee.text")
    with pytest.raises(RuntimeError, match="dropped"):
        await broker.execute(request(operation_id, owner=f"service:{operation_id}"), fail, uncertain_on_error=False)
    job_id = _sql(root, "SELECT job_id FROM inference_cost_reservations WHERE operation_id = ?", operation_id)[0][0]
    async with factory.accounting_sessions() as db:
        run = await db.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))
        run.status, run.lease_owner = "running", "crashed"
        run.lease_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        db.add(run)
    return job_id


async def write_one(repository, root):
    """The smallest ledger write: one record changed, one revision."""
    async def change(db, ledger):
        from src.workflows.inference_accounting import _LEDGER_CONTEXT_KEY
        workspace, account = db.info[_LEDGER_CONTEXT_KEY]
        row = await repository._ledger_row(db, ledger, "op-a")
        row.revision += 1
        db.add(row)
        await repository._persist_accounting_witness(db, workspace, account, [row])
    await _scoped(repository, root, change)


@pytest.mark.asyncio
@pytest.mark.parametrize("unpriced", [0, 1000])
async def test_direct(accounting_db, monkeypatch, unpriced):  # noqa: F811
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)
    root, engine, factory = accounting_db
    await use_wal(engine)
    repository, broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    fillers = filler_rows()
    for row in fillers[:unpriced]:
        row.update(state="unknown", actual_cost_microusd=None, recovery_reason="provider_cost_readback_required")
    _seed_rows(root, fillers)
    holds = Holds(engine)
    tag = f"@{unpriced}_unpriced" if unpriced else ""
    for index in range(REPS):
        job_id = await lose(root, broker, factory, f"lost-job-{index:03d}")
        with holds.measured("recovery_per_job" + tag):
            assert len(await repository.recover_inference_accounting(job_id=job_id)) == 1
        await lose(root, broker, factory, f"lost-start-{index:03d}")
        await asyncio.to_thread(join_tracked_threads)
        inference_ledger.reset_process_state()
        with holds.measured("recovery_startup" + tag):
            assert len(await repository.recover_inference_accounting()) == 1
        await asyncio.to_thread(join_tracked_threads)
        with holds.measured("settings_save" + tag):
            await repository.ensure_inference_ledger()
        with holds.measured("one_write" + tag):
            await write_one(repository, root)
        # A process without a full pass. Its first write starts one; the next
        # writes run beside it, sharing the interpreter with its worker thread.
        inference_ledger.reset_process_state()
        with holds.measured("first_write_of_process" + tag):
            await write_one(repository, root)
        while getattr(inference_ledger, "_running_pass", None):
            with holds.measured("write_during_full_pass" + tag):
                await write_one(repository, root)
        await asyncio.to_thread(join_tracked_threads)
        with holds.measured("full_pass_off_lock" + tag):
            await repository.verify_inference_ledger_in_background()
        _sql(root, "UPDATE inference_cost_reservations SET ledger_row_digest = ? WHERE operation_id = 'fill-000000'", "0" * 64)
        with holds.measured("write_after_failed_fast_check" + tag):
            await write_one(repository, root)
        await asyncio.to_thread(join_tracked_threads)

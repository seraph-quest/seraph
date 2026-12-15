"""#1095: the rare accounting writers and readers verify a bounded ledger slice.

Boundedness is proven by counting the request records each path loads (an ORM
``load`` event per row) at two ledger sizes, never by timing.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from config.settings import settings
from tests.test_inference_accounting import accounting_db, request  # noqa: F401
from tests.test_inference_ledger_v2 import _assert_sealed_from_content, _history_gaps, _ledger, _seed_rows, _sql
from tests.test_research_native_vertical import real_auth  # noqa: F401
from src.db.models import InferenceCostReservation, WorkflowRunState
from src.model_fabric.accounting import bind_accounting_profile
from src.workflows import inference_ledger
from src.workflows.inference_accounting import InferenceAccountingError, _continuity_lock
from src.workflows.job_runtime import DurableJobRepository



async def _research_vertical(*args, **kwargs):
    # Imported here: a module-level name would collect the vertical a second time.
    from tests.test_research_native_vertical import (
        test_authenticated_parent_two_children_real_public_source_and_dossier as vertical)
    await vertical(*args, **kwargs)


@contextmanager
def _counted(repository, monkeypatch):
    """Count request records loaded, and fail on a whole-ledger load."""
    loaded = []
    full = []
    real = repository._accounting_rows

    async def guarded(db):
        full.append(True)
        return await real(db)

    def on_load(target, _context):
        loaded.append(target.operation_id)

    monkeypatch.setattr(repository, "_accounting_rows", guarded)
    event.listen(InferenceCostReservation, "load", on_load)
    try:
        yield SimpleNamespace(loaded=loaded, full=full)
    finally:
        event.remove(InferenceCostReservation, "load", on_load)


def _settled_fillers(start, count):
    return [{"operation_id": f"fill-{index:05d}", "job_id": f"fill-{index:05d}", "owner_id": f"service:fill-{index:05d}"}
        for index in range(start, start + count)]


async def _lost_contacts(root, broker, factory, operations):
    """Contacted calls whose worker crashed: stale open rows for recovery.

    #1484: the broker's ledger mechanics are provider-neutral; the contacted
    rows are produced on the live NEAR TEE text slot instead of the retired
    OpenRouter route, so recovery still has real stale-open rows to load.
    """
    async def failing_after_contact():
        raise RuntimeError("provider connection dropped after the request was sent")
    for operation_id in operations:
        bind_accounting_profile(operation_id, "near_tee.text")
        with pytest.raises(RuntimeError, match="dropped"):
            await broker.execute(request(operation_id, owner=f"service:{operation_id}"), failing_after_contact,
                uncertain_on_error=False)
    lapsed = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    async with factory.accounting_sessions() as db:
        for operation_id in operations:
            job_id = _sql(root, "SELECT job_id FROM inference_cost_reservations WHERE operation_id = ?", operation_id)[0][0]
            run = await db.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))
            run.status, run.lease_owner, run.lease_expires_at = "running", "crashed-worker", lapsed
            db.add(run)


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
async def test_recovery_loads_only_stale_open_rows_whatever_the_ledger_size(accounting_db, monkeypatch, scoped):
    root, _engine, factory = accounting_db
    repository, broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)  # the oracle loads the whole ledger
    loads = []
    for size, operation_id in ((40, "lost-small"), (400, "lost-large")):
        _seed_rows(root, _settled_fillers(len(loads) * 40, size))
        await _lost_contacts(root, broker, factory, [operation_id])
        job_id = _sql(root, "SELECT job_id FROM inference_cost_reservations WHERE operation_id = ?", operation_id)[0][0]
        if not scoped:
            inference_ledger.reset_process_state()  # a fresh process: no full pass yet
        with _counted(repository, monkeypatch) as counted:
            recovered = await repository.recover_inference_accounting(job_id=job_id if scoped else None)
        assert [item["operation_id"] for item in recovered] == [operation_id]
        # Startup ran its full pass on a worker thread first (stdlib
        # sqlite3: no ORM rows, no writer lock); per-job recovery found it
        # already done. Either sweep then loaded only stale open rows.
        assert counted.full == []
        loads.append(sorted(set(counted.loaded)))
    assert _sql(root, "SELECT count(*) FROM inference_cost_reservations")[0][0] > 440
    # The first lost call stays open (``unknown``), but its job is closed, so
    # the second sweep does not load it: unpriced requests never add up.
    assert loads == [["lost-small"], ["lost-large"]]
    assert not _history_gaps(root)


@pytest.mark.asyncio
async def test_startup_recovery_is_not_aborted_by_a_record_whose_job_is_gone(accounting_db):
    root, _engine, factory = accounting_db
    repository, broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    _seed_rows(root, [{"operation_id": "orphan", "job_id": "no-such-job", "state": "contact_started", "actual_cost_microusd": None}])
    await _lost_contacts(root, broker, factory, ["lost-one"])
    recovered = await repository.recover_inference_accounting()
    assert [item["operation_id"] for item in recovered] == ["lost-one"]
    assert _sql(root, "SELECT state FROM inference_cost_reservations WHERE operation_id = 'orphan'") == [("contact_started",)]


@pytest.mark.asyncio
async def test_settings_save_on_a_verified_ledger_loads_no_request_record(accounting_db, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)
    _seed_rows(root, _settled_fillers(0, 200))
    with _counted(repository, monkeypatch) as counted:
        witness = await repository.ensure_inference_ledger()
    assert counted.full == [] and counted.loaded == []
    assert witness["revision"] == _sql(root, "SELECT revision FROM inference_accounting_owners")[0][0]


@pytest.mark.asyncio
async def test_open_set_read_finds_a_row_hidden_by_a_state_edit_and_reseals(accounting_db, monkeypatch):
    """``state`` is a content column: an open row it hides is counted, not skipped."""
    root, _engine, factory = accounting_db
    repository, broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)  # the oracle assumes no tampering
    await _lost_contacts(root, broker, factory, ["lost-hidden", "lost-kept"])
    _sql(root, "UPDATE inference_cost_reservations SET state = 'released' WHERE operation_id = 'lost-hidden'")
    monkeypatch.setattr(repository, "verify_inference_ledger_in_background", _no_background)
    recovered = await repository.recover_inference_accounting()
    # The sealed per-state count disagreed with the query, so the ledger was
    # resealed from content (#1284) and read again: the decision is the one the
    # full-ledger iteration gives, and the gap is recorded.
    assert [item["operation_id"] for item in recovered] == ["lost-kept"]
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_open_count_mismatch"]


@pytest.mark.asyncio
async def test_open_set_read_reseals_a_swap_of_open_states(accounting_db, monkeypatch):
    """Per-state counts survive swapping two open rows' states; row digests do not."""
    root, _engine, factory = accounting_db
    repository, broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)
    await _lost_contacts(root, broker, factory, ["lost-first"])
    bind_accounting_profile("op-second", "near_tee.text")
    await broker._prepare_accounting(request("op-second", owner="service:op-second"))
    await repository.ensure_inference_ledger()
    _sql(root, "UPDATE inference_cost_reservations SET state = CASE operation_id WHEN 'lost-first' THEN 'reserved' "
        "ELSE 'contact_started' END WHERE operation_id IN ('lost-first', 'op-second')")
    monkeypatch.setattr(repository, "verify_inference_ledger_in_background", _no_background)
    await repository.recover_inference_accounting()
    assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_row_digest_mismatch"]


async def _no_background():
    return {"status": "skipped_in_test"}


async def _reader(repository, *, caller_holds_lock=False, **ids):
    async with repository._session() as db:
        if caller_holds_lock:
            await repository._accounting_begin(db)
        marker = object()
        db.info[inference_ledger._SESSION_KEY] = marker
        rows = await repository._verified_reader_rows(db, **ids)
        # A read never leaves its verification state in the caller's session.
        assert db.info[inference_ledger._SESSION_KEY] is marker
        return [(row.operation_id, row.job_id) for row in rows]


@pytest.mark.asyncio
async def test_research_reader_loads_only_its_rows_whatever_the_ledger_size(accounting_db, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)
    _seed_rows(root, [{"operation_id": "remote:child-a", "job_id": "child-a"}])
    loads = []
    for start, size in ((0, 40), (40, 400)):
        _seed_rows(root, _settled_fillers(start, size))
        with _counted(repository, monkeypatch) as counted:
            assert await _reader(repository, job_ids=["child-a"], operation_ids=["remote:child-a"]) == \
                [("remote:child-a", "child-a")]
        assert counted.full == []
        loads.append(sorted(set(counted.loaded)))
    assert loads == [["remote:child-a"], ["remote:child-a"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_holds_lock", [False, True])
@pytest.mark.parametrize("tamper", ["ledger_row_digest", "job_id"])
async def test_research_reader_falls_back_to_the_full_proof_on_a_tampered_row(
        accounting_db, monkeypatch, tamper, caller_holds_lock):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)
    _seed_rows(root, [{"operation_id": "remote:child-a", "job_id": "child-a"}])
    value = "0" * 64 if tamper == "ledger_row_digest" else "job-elsewhere"
    _sql(root, f"UPDATE inference_cost_reservations SET {tamper} = ? WHERE operation_id = 'remote:child-a'", value)
    with _counted(repository, monkeypatch) as counted:
        found = await _reader(repository, caller_holds_lock=caller_holds_lock,
            job_ids=["child-a"], operation_ids=["remote:child-a"])
    # The fast proof failed, so the reader gave exactly the full-ledger answer:
    # in the caller's transaction if that holds the writer lock, otherwise in
    # its own, which also reseals and records the gap as a writer does (#1095).
    assert set(counted.loaded) == {"op-a", "remote:child-a"}
    assert counted.full == ([True] if caller_holds_lock else [])
    assert len(_history_gaps(root)) == (0 if caller_holds_lock else 1)
    assert found == [("remote:child-a", "child-a" if tamper == "ledger_row_digest" else "job-elsewhere")]


@pytest.mark.asyncio
async def test_research_reader_is_not_made_busy_by_a_concurrent_accounting_writer(accounting_db, monkeypatch):
    root, _engine, _factory = accounting_db
    repository, _broker = await _ledger(root, operations=(("op-a", "0.000020"),))
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)
    _seed_rows(root, [{"operation_id": "remote:child-a", "job_id": "child-a"}])
    with _continuity_lock(Path(settings.workspace_dir).resolve()):  # a writer holds the exclusive flock
        assert await _reader(repository, operation_ids=["remote:child-a"]) == [("remote:child-a", "child-a")]


@pytest.mark.asyncio
async def test_research_reader_without_an_accounting_owner_fails_closed(accounting_db):
    from tests.test_inference_accounting import setup_configuration
    root, _engine, _factory = accounting_db
    setup_configuration()  # deployment binding, but no accounting owner yet
    repository = DurableJobRepository()
    assert _sql(root, "SELECT count(*) FROM inference_accounting_owners") == [(0,)]
    with pytest.raises(InferenceAccountingError, match="accounting_continuity_unavailable"):
        await _reader(repository, operation_ids=["remote:child-a"])


# --- #1098 review P3: programme lineage reads sealed row evidence -----------

class _Binding:
    def __init__(self, programme_id="programme-1"):
        self.programme_id, self.owner_identity_id, self.goal_id, self.goal_revision = programme_id, "identity-1", "goal-1", 1

    def __eq__(self, other):
        return isinstance(other, _Binding) and vars(self) == vars(other)

    def model_dump(self, mode="json"):
        return dict(vars(self))

    @classmethod
    def model_validate(cls, value):
        if not isinstance(value, dict) or set(value) != {"programme_id", "owner_identity_id", "goal_id", "goal_revision"}:
            raise ValueError("binding invalid")
        binding = cls(value["programme_id"])
        binding.owner_identity_id, binding.goal_id, binding.goal_revision = (
            value["owner_identity_id"], value["goal_id"], value["goal_revision"])
        return binding


def _programme(job_id, programme_id="programme-1"):
    from src.work_board.research_parent import DISCOVERY_KIND, DISCOVERY_SERVICE
    run = SimpleNamespace(run_identity=job_id, job_kind=DISCOVERY_KIND,
        declared_authority_json=json.dumps({"programme_id": programme_id}))
    row = SimpleNamespace(operation_id=f"remote:{job_id}:0", job_id=job_id, owner_id=DISCOVERY_SERVICE,
        goal_id="goal-1", goal_revision=1, evidence_json=json.dumps([{"kind": "reservation"},
            {"kind": "goal_programme_binding", "binding": _Binding(programme_id).model_dump(), "native_job_id": job_id}]))
    return run, row


class _Runs:
    def __init__(self, runs):
        self.runs = runs

    async def execute(self, _query):
        return SimpleNamespace(scalars=lambda: list(self.runs))


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", [None, "job_kind", "programme_id"])
async def test_programme_lineage_keeps_a_prior_row_whatever_its_run_row_says(monkeypatch, tamper):
    """An edit to the prior (unsealed) run row must not drop its request from the lineage check."""
    from src.work_board import research_parent
    from src.workflows import research_accounting, research_guard

    async def no_authority_check(*_args, **_kwargs):
        return None
    monkeypatch.setattr(research_guard, "assert_discovery_authority", no_authority_check)
    monkeypatch.setattr(research_parent, "discovery_authority",
        lambda raw: SimpleNamespace(programme_binding=_Binding(json.loads(raw)["programme_id"])))
    prior_run, prior_row = _programme("goal-discovery:" + "1" * 32)
    current, _row = _programme("goal-discovery:" + "2" * 32)
    if tamper == "job_kind":
        prior_run.job_kind = "goal_discovery_planning_v1"
    elif tamper == "programme_id":
        prior_run.declared_authority_json = json.dumps({"programme_id": "programme-elsewhere"})
    db = _Runs([prior_run, current])
    if tamper is None:
        result = await research_accounting.discovery_generation_budget(None, db, current, [prior_row])
        assert result["native_job_id"] == current.run_identity
        return
    with pytest.raises(InferenceAccountingError, match="programme_cost_original_lineage_changed"):
        await research_accounting.discovery_generation_budget(None, db, current, [prior_row])


# --- the converted research and denial paths, end to end --------------------

_UNRELATED = 200


@contextmanager
def _ledger_rows_returned(engine, active):
    """Rows each SQL statement returns from the ledger table while a path is active.

    Counted by SQLite itself for every statement SQLAlchemy sends, whatever
    code sent it. The index-only digest scan is the one whole-table read a
    bounded path may do (#1086); it uses the driver directly.
    """
    returned = []
    counting = []

    def after_execute(conn, _cursor, statement, parameters, _context, executemany):
        if (counting or not active or executemany or "inference_cost_reservations" not in statement
                or not statement.lstrip().upper().startswith(("SELECT", "WITH"))):
            return
        counting.append(True)
        try:
            count = conn.exec_driver_sql(f"SELECT count(*) FROM ({statement})", parameters).scalar()
        finally:
            counting.clear()
        returned.append((count, tuple(active), statement))

    event.listen(engine.sync_engine, "after_cursor_execute", after_execute)
    try:
        yield returned
    finally:
        event.remove(engine.sync_engine, "after_cursor_execute", after_execute)


@pytest.mark.asyncio
async def test_the_sql_row_count_sees_a_direct_whole_table_query(accounting_db):
    """The guard below is not blind to a query no repository method makes."""
    root, engine, factory = accounting_db
    await _ledger(root, operations=(("op-a", "0.000020"),))
    _seed_rows(root, _settled_fillers(0, _UNRELATED))
    with _ledger_rows_returned(engine, ["direct"]) as returned:
        async with factory.accounting_sessions() as db:
            await db.execute(select(InferenceCostReservation.operation_id))
            await db.execute(select(InferenceCostReservation).where(InferenceCostReservation.operation_id == "op-a"))
    assert [count for count, _active, _statement in returned] == [_UNRELATED + 1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario, expected", [
    ("completed", {"fund_fixed_group", "_materialized_dossier", "_original_group_costs"}),
    ("restart_funded_queued", {"fund_fixed_group", "precontact_intent_reusable", "_original_group_costs"}),
    ("cancel_funded_queued", {"fund_fixed_group", "finish_cancel", "_original_group_costs"}),
    ("cancel_policy_denial", {"record_provider_denial_quiescence", "finish_cancel"}),
])
async def test_research_and_denial_paths_never_read_the_whole_ledger(
        accounting_db, real_auth, monkeypatch, scenario, expected):
    from src.work_board import research_control, research_readback
    from src.workflows import research_accounting, research_coordinator
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)  # the oracle loads the whole ledger
    root, engine, _factory = accounting_db
    # The denial scenario finds its settled request in the 128-record status
    # read, which lists open requests first, so its fillers are settled.
    _seed_after_first_settlement(root, monkeypatch, unpriced=scenario != "cancel_policy_denial")
    active, ran = [], set()

    def watch_path(name, *owners):
        real = getattr(owners[0], name)

        async def watched(*args, **kwargs):
            ran.add(name)
            active.append(name)
            try:
                return await real(*args, **kwargs)
            finally:
                active.remove(name)
        for owner in owners:
            monkeypatch.setattr(owner, name, watched)

    watch_path("fund_fixed_group", research_accounting, research_coordinator)
    watch_path("finish_cancel", research_control)
    reusable = _claim_check_with_intent(monkeypatch, root)
    watch_path("precontact_intent_reusable", research_control)
    watch_path("_original_group_costs", research_readback)
    watch_path("_materialized_dossier", research_readback)
    watch_path("record_provider_denial_quiescence", DurableJobRepository)
    with _ledger_rows_returned(engine, active) as returned:
        await _research_vertical(accounting_db, real_auth, monkeypatch, scenario=scenario)
    assert expected <= ran
    if scenario == "restart_funded_queued":
        assert reusable and all(reusable)  # the claim check read its records and accepted them
    assert _sql(root, "SELECT count(*) FROM inference_cost_reservations")[0][0] > _UNRELATED
    assert returned and [item for item in returned if item[0] >= _UNRELATED] == []


def _claim_check_with_intent(monkeypatch, root):
    """Give each funded child's claim check the intent a crash before contact leaves.

    Without one the check returns before it reads the ledger.
    """
    from src.work_board import research_control
    from src.workflows.job_runtime import _serialize
    from src.workflows.research_native import checkpoint
    real = research_control.precontact_intent_reusable
    results = []

    async def with_intent(jobs, db, run, effects):
        operation = "remote:" + run.run_identity
        if _sql(root, "SELECT 1 FROM inference_cost_reservations WHERE operation_id = ? AND state = 'reserved'", operation):
            ready = checkpoint(_serialize(run), "research:prompt-ready")
            results.append(await real(jobs, db, run, [{"effect_id": "remote_inference:" + operation,
                "effect_type": "remote_inference_admission", "status": "intent", "details": {
                    "job_id": run.run_identity, "owner_id": run.owner_principal_id,
                    "parent_job_id": run.parent_job_id, "deadline_at": ready["contact_deadline_at"]}}]))
        return await real(jobs, db, run, effects)
    monkeypatch.setattr(research_control, "precontact_intent_reusable", with_intent)
    return results


def _seed_after_first_settlement(root, monkeypatch, *, unpriced):
    """Grow the vertical's own ledger once its first request has settled."""
    real = DurableJobRepository.settle_inference_cost
    seeded = []

    async def settle_then_seed(self, *args, **kwargs):
        result = await real(self, *args, **kwargs)
        if not seeded:
            seeded.append(True)
            # Last in the operator order, so the vertical's status reads still list its own requests.
            # Unpriced fillers are open, so reading every open request is caught too.
            extra = {"state": "unknown", "actual_cost_microusd": None,
                "recovery_reason": "provider_cost_readback_required"} if unpriced else {}
            _seed_rows(root, [{**row, "priority": -1, "sequence": 1_000_000 + index, **extra}
                for index, row in enumerate(_settled_fillers(0, _UNRELATED))])
        return result
    monkeypatch.setattr(DurableJobRepository, "settle_inference_cost", settle_then_seed)


@pytest.mark.asyncio
async def test_research_cancel_that_changes_no_request_still_seals_its_reseal(accounting_db, real_auth, monkeypatch):
    """Both funded requests are hidden by a state edit: cancel releases none and saves only the reseal."""
    from src.work_board import research_control
    monkeypatch.setattr(inference_ledger, "SHADOW_FULL_LEDGER", False)  # the oracle assumes no tampering
    root, _engine, _factory = accounting_db
    real = research_control.finish_cancel
    after = []

    async def hide_then_cancel(*args, **kwargs):
        if not after:
            hidden = _sql(root, "UPDATE inference_cost_reservations SET state = 'released' "
                "WHERE operation_id LIKE 'remote:research:%' AND state = 'reserved' RETURNING operation_id")
            assert len(hidden) == 2 and not _history_gaps(root)
        before = _sql(root, "SELECT revision FROM inference_accounting_owners")[0][0]
        result = await real(*args, **kwargs)
        after.append(_sql(root, "SELECT revision FROM inference_accounting_owners")[0][0] - before)
        if len(after) == 1:
            assert [gap["reason"] for gap in _history_gaps(root)] == ["ledger_open_count_mismatch"]
            rows = _assert_sealed_from_content(root)
            research = [row for row in rows if row["operation_id"].startswith("remote:research:")]
            # Nothing was released by the cancel itself: only the reseal was saved.
            assert len(research) == 2 and all(row["state"] == "released" and row["recovery_reason"] is None for row in research)
        return result
    monkeypatch.setattr(research_control, "finish_cancel", hide_then_cancel)
    await _research_vertical(accounting_db, real_auth, monkeypatch, scenario="cancel_funded_queued")
    assert after == [1, 0]  # one persist for the cancel, none for its replay

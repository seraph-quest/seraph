"""#1064 S1: ``memory.forget`` through Cordis.

One operator-admitted job, one crossing carrying only the job reference, and
the effect (the canonical tombstone) performed by the session-pure owner inside
the dispatcher's own writer, sealed with its checkpoint receipt and audit row in
the same transaction. Real SQLite, the real job repository and, where built,
the real reviewed Cordis child. Every socket is denied (``service_db``).
Races are gated with ``asyncio.Event``; nothing sleeps.
"""
from __future__ import annotations

import ast
import asyncio
from contextlib import suppress
import dataclasses
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, update

from src.db.engine import get_session
from src.db.models import (AuditEvent, Memory, MemorySnapshot, MemoryStatus, MemoryTombstone, OperatorSession,
                           RuntimeCompositionState, WorkflowRunState)
from src.memory.repository import _CANONICAL_MEMORY_DELETE_CONTENT
from src.runtime_plugins import memory_mutations
from src.runtime_plugins.contracts import validate_result
from src.runtime_plugins.dispatch import (BLOCKED_METHODS, MEMORY_MUTATION_METHODS, SUPPORTED_METHODS, TASK_JOB_KIND,
                                          CalledServiceInvocation, NativeServiceBlocked, NativeServiceDispatcher,
                                          OriginalServiceInvocation)
from src.runtime_plugins.memory_mutations import (MEMORY_JOB_KIND, RESULT_CHECKPOINT, MemoryMutationBlocked,
                                                  execute_memory_mutation, memory_candidate)
from src.runtime_plugins.ownership import bind_invocation
from src.runtime_plugins.service_jobs import (admit_service_job, claim_service_job, execute_native_read,
                                              open_invocation)
from src.runtime_plugins.worker import ProviderWorker, attach
from src.security.trust_contract import PrincipalType
from src.workflows.job_runtime import DurableJobRepository, _digest as job_digest
from tests.support.brokers import use_inference_broker
from tests.support.sync import within
from tests.test_cordis_services_core import (_MEMORY_READ, _PRIVATE_TEXT, _operator, _payload,  # noqa: F401
                                             _persisted_copies, _private_memory, live_host, needs_host, service_db)

FORGET = "memory.forget"


def _request(memory_id, **extra):
    return {"memory_id": memory_id, "acknowledge_irreversible": True, **extra}


class _NoInference:
    """A broker that fails on any contact: the mutation path never infers."""

    def __init__(self):
        object.__setattr__(self, "contacted", [])

    def __getattr__(self, name):
        self.contacted.append(name)
        raise AssertionError(f"inference broker contacted: {name}")


async def _tombstones(memory_id):
    async with get_session() as db:
        return (await db.execute(select(MemoryTombstone).where(MemoryTombstone.memory_id == memory_id))).scalars().all()


async def _memory(memory_id):
    async with get_session() as db:
        return await db.get(Memory, memory_id, populate_existing=True)


async def _memory_run(key):
    async with get_session() as db:
        return (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.idempotency_key == key, WorkflowRunState.job_kind == MEMORY_JOB_KIND))).scalar_one_or_none()


async def _forgotten_events(memory_id):
    async with get_session() as db:
        rows = (await db.execute(select(AuditEvent).where(AuditEvent.event_type == "memory_forgotten"))).scalars().all()
    return [row for row in rows if json.loads(row.details_json)["memory_id"] == memory_id]


async def _revocation_revision():
    from src.runtime_plugins.agent_turns import memory_revocation_revision
    async with get_session() as db:
        return await memory_revocation_revision(db)


async def _assert_untouched(memory_id):
    assert await _tombstones(memory_id) == []
    memory = await _memory(memory_id)
    assert memory.summary == _PRIVATE_TEXT and memory.status != MemoryStatus.archived
    assert await _forgotten_events(memory_id) == []


# ------------------------------------------------------------------ partition (no child)

def test_forget_and_apply_reviewed_are_served_and_propose_stays_blocked():
    # S3 (#1064) moved memory.applyReviewed from blocked to served; propose waits for S4.
    for method in (FORGET, "memory.applyReviewed"):
        assert method in SUPPORTED_METHODS and method not in BLOCKED_METHODS
    assert memory_mutations.MEMORY_MUTATIONS == MEMORY_MUTATION_METHODS == frozenset({FORGET, "memory.applyReviewed"})
    assert BLOCKED_METHODS["memory.propose"] == "native_memory_mutation_deferred"


def test_forget_requires_an_explicit_irreversible_acknowledgement_and_a_closed_request():
    for request in ({"memory_id": "m"}, {"memory_id": "m", "acknowledge_irreversible": False},
                    {"memory_id": "m", "acknowledge_irreversible": "yes"}):
        with pytest.raises(NativeServiceBlocked) as denied:
            memory_candidate(FORGET, request)
        assert denied.value.reason_code == "native_memory_forget_acknowledgement_required"
    for request in ({"acknowledge_irreversible": True}, _request("m", mode="archive"), ["m"]):
        with pytest.raises(NativeServiceBlocked) as denied:
            memory_candidate(FORGET, request)
        assert denied.value.reason_code == "native_memory_request_invalid"
    with pytest.raises(NativeServiceBlocked) as denied:
        memory_candidate(FORGET, _request("not a ref"))
    assert denied.value.reason_code == "native_memory_candidate_invalid"
    # The candidate is ids only: the acknowledgement is checked, never stored.
    assert memory_candidate(FORGET, _request("m")) == {"schema_version": 1, "method": FORGET, "memory_id": "m",
                                                       "mode": "tombstone"}


# ------------------------------------------------------------------ admission (no child)

def _variant(operator, case):
    principal = operator.principal
    if case == "service_principal":
        return dataclasses.replace(operator, principal=dataclasses.replace(principal,
                                                                           principal_type=PrincipalType.SERVICE))
    if case == "missing_grant":
        return dataclasses.replace(operator, principal=dataclasses.replace(principal, grants=()))
    if case == "revoked":
        return dataclasses.replace(operator, principal=dataclasses.replace(principal, revoked=True))
    if case == "unauthenticated":
        return dataclasses.replace(operator, principal=dataclasses.replace(principal, authenticated=False))
    if case == "session_mismatch":
        return dataclasses.replace(operator, principal=dataclasses.replace(principal, session_id="other-root"))
    assert case == "not_an_operator"
    return SimpleNamespace(session_id=operator.session_id, principal=principal)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["service_principal", "missing_grant", "revoked", "unauthenticated",
                                  "session_mismatch", "not_an_operator"])
async def test_operator_gate_runs_inside_admission(service_db, case):
    operator = await _operator()
    memory_id = await _private_memory(operator)
    forged = _variant(operator, case)
    candidate = memory_candidate(FORGET, _request(memory_id))
    # Calling admission directly, bypassing the executor, meets the same gate.
    with pytest.raises(NativeServiceBlocked) as direct:
        await admit_service_job(operator=forged, origin_method=FORGET, native_branch="base", candidate=candidate,
                                idempotency_key="gate-" + case, reviewed_composition=None,
                                jobs=DurableJobRepository())
    assert direct.value.reason_code == "native_memory_operator_required"
    with pytest.raises(NativeServiceBlocked) as executed:
        await execute_memory_mutation(operator=forged, method=FORGET, request=_request(memory_id),
                                      idempotency_key="gate-" + case)
    assert executed.value.reason_code == "native_memory_operator_required"
    assert await _memory_run("gate-" + case) is None
    await _assert_untouched(memory_id)


@pytest.mark.asyncio
async def test_source_role_and_caller_supplied_admission_hooks_are_refused(service_db):
    operator = await _operator()
    memory_id = await _private_memory(operator)
    with pytest.raises(NativeServiceBlocked) as role:
        await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                      idempotency_key="role", source_role="agent")
    assert role.value.reason_code == "memory_source_role_forbidden"

    async def permissive(_db, _run):
        return None
    candidate = memory_candidate(FORGET, _request(memory_id))
    for extra in ({"admission_authority_check": permissive}, {"goal_id": "goal-x", "goal_revision": 1},
                  {"extra_authority": {"adapter_scope": "x"}}, {"deadline_at": datetime.now(timezone.utc)}):
        with pytest.raises(NativeServiceBlocked) as denied:
            await admit_service_job(operator=operator, origin_method=FORGET, native_branch="base",
                                    candidate=candidate, idempotency_key="hook", reviewed_composition=None,
                                    jobs=DurableJobRepository(), **extra)
        assert denied.value.reason_code == "native_memory_admission_invalid"
    assert await _memory_run("hook") is None
    await _assert_untouched(memory_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,reason", [("unknown", "native_memory_unknown"),
                                         ("foreign", "memory_owner_session_forbidden"),
                                         ("unbound", "memory_owner_session_unbound")])
async def test_admission_rechecks_the_current_memory_row(service_db, case, reason):
    operator = await _operator()
    memory_id = "target-" + case
    if case != "unknown":
        async with get_session() as db:
            db.add(Memory(id=memory_id, content="raw " + _PRIVATE_TEXT, summary=_PRIVATE_TEXT,
                          source_session_id="other-root" if case == "foreign" else None))
    with pytest.raises(NativeServiceBlocked) as denied:
        await admit_service_job(operator=operator, origin_method=FORGET, native_branch="base",
                                candidate=memory_candidate(FORGET, _request(memory_id)),
                                idempotency_key="row-" + case, reviewed_composition=None,
                                jobs=DurableJobRepository())
    assert denied.value.reason_code == reason
    assert await _memory_run("row-" + case) is None
    assert await _tombstones(memory_id) == []


@pytest.mark.asyncio
async def test_missing_acknowledgement_admits_nothing(service_db):
    operator = await _operator()
    memory_id = await _private_memory(operator)
    with pytest.raises(NativeServiceBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=FORGET, request={"memory_id": memory_id},
                                      idempotency_key="no-ack")
    assert denied.value.reason_code == "native_memory_forget_acknowledgement_required"
    assert await _memory_run("no-ack") is None
    await _assert_untouched(memory_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", sorted(MEMORY_MUTATION_METHODS))
async def test_a_memory_callback_without_a_memory_job_is_typed_never_silent(service_db, method):
    """Keeps the intent of the core suite's typed-blocked loop now that forget
    (S1) and applyReviewed (S3) left it."""
    dispatcher = NativeServiceDispatcher()
    async with get_session() as db:
        binding = await bind_invocation(db, method=method, native_branch="base")
    witness = {"invocation_ref": "job-x", "package_digest": "a" * 64, "host_composition_digest": "b" * 64,
               "original_deadline_at": 2_000_000_000_000}
    scope = OriginalServiceInvocation(witness, binding, "c" * 64)
    called = CalledServiceInvocation(scope, method, binding.epoch_for(method), 1_900_000_000_000, "r-1", "c" * 64)
    frame = {"method": method, "payload": _payload(method), "invocation_ref": "job-x",
             "composition_epoch": binding.epoch_for(method), "boot_nonce": "c" * 64,
             "package_digest": "a" * 64, "composition_digest": "b" * 64, "deadline_at": 1_900_000_000_000}
    result = await dispatcher.dispatch(frame, called_scope=called)
    assert result["status"] == "blocked" and result["memory_status"] == "no_learning"
    validate_result(method, result)
    forged = await dispatcher.dispatch({**frame, "invocation_ref": "job-y"}, called_scope=called)
    assert forged["reason_code"] == "native_original_frame_changed"


# ------------------------------------------------------------------ invariant (d): import guard

_COMPUTED_ORIGINS = frozenset({("runtime_plugins/service_jobs.py", "method"),
                               ("runtime_plugins/governed_services.py", "method"),
                               ("runtime_plugins/agent_turns.py", "origin_method")})

def test_only_the_memory_mutation_owner_originates_a_memory_mutation():
    """No production module calls the executor, and nothing else admits a memory
    origin or a ``base`` branch job (later slices may add ``src/api/memory.py``)."""
    src = Path(__file__).resolve().parents[1] / "src"
    owner = src / "runtime_plugins" / "memory_mutations.py"
    origins = {"memory.propose", "memory.applyReviewed", "memory.forget"}
    offenders = []
    for path in sorted(src.rglob("*.py")):
        if path == owner:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(alias.name == "execute_memory_mutation"
                                                        for alias in node.names):
                offenders.append(f"{path}: imports execute_memory_mutation")
            elif isinstance(node, ast.Name) and node.id == "execute_memory_mutation":
                offenders.append(f"{path}: names execute_memory_mutation")
            elif isinstance(node, ast.Attribute) and node.attr == "execute_memory_mutation":
                offenders.append(f"{path}: names execute_memory_mutation")
            elif isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if name != "admit_service_job":
                    continue
                keywords = {item.arg: item.value for item in node.keywords}
                origin, branch = keywords.get("origin_method"), keywords.get("native_branch")
                if isinstance(origin, ast.Constant) and origin.value in origins:
                    offenders.append(f"{path}:{node.lineno}: admits a memory mutation origin")
                elif not isinstance(origin, ast.Constant):
                    # A computed origin is allowed only where its values are
                    # closed elsewhere: read candidates (READ_METHODS), governed
                    # candidates (GOVERNED_ORIGINS) and turn steps (whose
                    # _sequence refuses every memory mutation, tested below).
                    named = origin.id if isinstance(origin, ast.Name) else ast.dump(origin)
                    if (path.relative_to(src).as_posix(), named) not in _COMPUTED_ORIGINS:
                        offenders.append(f"{path}:{node.lineno}: admits a computed origin {named}")
                if branch is None or (isinstance(branch, ast.Constant) and branch.value == "base"):
                    offenders.append(f"{path}:{node.lineno}: admits a base-branch job")
    assert offenders == []


# ------------------------------------------------------------------ the journey (real child)

@needs_host
@pytest.mark.asyncio
async def test_forget_journey_seals_receipt_audit_and_tombstone_in_one_crossing(live_host, monkeypatch):
    from src.memory import snapshots
    host, jobs, calls = live_host
    broker = use_inference_broker(monkeypatch, _NoInference())
    operator = await _operator()
    memory_id = await _private_memory(operator)
    async with get_session() as db:
        db.add(MemorySnapshot(content="guardian context: " + _PRIVATE_TEXT, source_hash="h" * 64))
    monkeypatch.setitem(snapshots._SESSION_BOUNDED_SNAPSHOT_CACHE, operator.session_id, ("cached", "rev"))
    revision_before = await _revocation_revision()
    start = len(calls)

    value = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                          idempotency_key="forget-1", host=host, jobs=jobs)

    job = value["job"]
    [tombstone] = await _tombstones(memory_id)
    # One crossing, carrying only the job reference.
    assert [call["method"] for call in calls[start:]] == [FORGET]
    assert calls[start]["payload"] == {"request_ref": job["job_id"]}
    assert value["result"] == {"status": "succeeded", "memory_status": "forgotten",
                               "value": {"record_ref": memory_id, "receipt_ref": tombstone.id}}
    assert value["memory_status"] == "forgotten" and value["effect_committed"] is True
    assert value["derived_vector_purge"] == "covered" and value["replayed"] is False
    assert value["outcome"]["created"] is True and value["outcome"]["tombstone_id"] == tombstone.id
    # Sealed result, checkpoint receipt and terminal result.
    assert job["status"] == "succeeded"
    async with get_session() as db:
        run = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == job["job_id"]))).scalar_one()
    assert run.job_kind == MEMORY_JOB_KIND and run.max_attempts == 1
    context = json.loads(run.checkpoint_context_json)
    sealed = context["result"]
    assert set(sealed) == {"result_digest", "projection", "outcome"}
    assert sealed["projection"] == value["result"]["value"]
    assert sealed["result_digest"] == memory_mutations._digest(value["result"])
    assert job["result"]["digest"] == job_digest({
        "method": FORGET, "memory_status": "forgotten", "sealed_result_digest": sealed["result_digest"],
        "effect_committed": True, "inference": "none"})
    receipts = [item for item in job["checkpoints"] if item["checkpoint_id"] == RESULT_CHECKPOINT]
    assert len(receipts) == 1 and receipts[0]["payload"] == {
        "method": FORGET, "result_digest": sealed["result_digest"], "effect_committed": True, "inference": "none"}
    # The one effect receipt is the in-writer readback, resolved: never an
    # unknown external effect for recovery.
    [readback] = json.loads(run.effect_receipts_json)
    assert readback["receipt_kind"] == "readback" and readback["status"] == "succeeded"
    assert readback["reconciled"] is True and readback["details"] == {"verified": True, "inference": "none"}
    assert readback["target_path"] == "memory-tombstone:" + tombstone.id
    assert readback["target_digest"] == sealed["result_digest"]
    # The tombstone and redaction, by the canonical owner.
    memory = await _memory(memory_id)
    assert memory.status == MemoryStatus.archived
    assert memory.content == memory.summary == _CANONICAL_MEMORY_DELETE_CONTENT
    metadata = json.loads(memory.metadata_json)
    assert metadata["canonical_tombstone_id"] == tombstone.id
    assert metadata["operator_control"]["operator_label"] == "delete_permanently"
    assert tombstone.actor == operator.principal.principal_id
    # The audit row, written in the same transaction, ids only.
    [audit] = await _forgotten_events(memory_id)
    assert audit.id == value["outcome"]["audit_event_id"] and audit.session_id == operator.session_id
    assert json.loads(audit.details_json) == {
        "memory_id": memory_id, "tombstone_id": tombstone.id, "created": True, "mode": "tombstone",
        "operator_label": "delete_permanently", "job_ref": job["job_id"], "inference": "none"}
    # All snapshot rows cleared (existing tombstone behaviour) and the cache invalidated.
    async with get_session() as db:
        snapshot_rows = (await db.execute(select(MemorySnapshot))).scalars().all()
    assert snapshot_rows and all(row.content == "" and row.source_hash is None for row in snapshot_rows)
    assert operator.session_id not in snapshots._SESSION_BOUNDED_SNAPSHOT_CACHE
    # Running turns see the revocation marker move.
    assert await _revocation_revision() != revision_before
    # Invariants (b) and (c): no plaintext anywhere outside the memory owner, no inference.
    assert _persisted_copies(_PRIVATE_TEXT) == [] and _persisted_copies("raw " + _PRIVATE_TEXT) == []
    assert "kiosk" not in run.checkpoint_context_json + run.checkpoint_receipts_json + json.dumps(job)
    assert broker.contacted == []

    # An exact retry reuses the job and never re-executes.
    retry = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                          idempotency_key="forget-1", host=host, jobs=jobs)
    assert retry["replayed"] is True and retry["job"]["job_id"] == job["job_id"]
    assert retry["effect_committed"] is True and len(calls) == start + 1
    # A fresh request is a domain no-op: the first tombstone keeps its provenance.
    again = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                          idempotency_key="forget-2", host=host, jobs=jobs)
    assert again["outcome"]["created"] is False and again["outcome"]["tombstone_id"] == tombstone.id
    assert [item.id for item in await _tombstones(memory_id)] == [tombstone.id]
    assert sorted(json.loads(item.details_json)["created"] for item in await _forgotten_events(memory_id)) == \
        [False, True]


@needs_host
@pytest.mark.asyncio
async def test_a_callback_opens_exactly_one_session(live_host, monkeypatch):
    """Invariant (a): the owner never opens a second session under the writer
    (the #1276 self-lock). Counted as connection checkouts on the test engine,
    which every session of every task makes, while the callback runs."""
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    async with get_session() as db:
        sync_engine = db.get_bind()
    window = {"task": None, "checkouts": 0, "callbacks": 0}

    def checkout(*_args):
        # Only the callback's own task: unrelated tracked background work on
        # the same engine never counts.
        if window["task"] is not None and asyncio.current_task() is window["task"]:
            window["checkouts"] += 1
    real = memory_mutations.dispatch_memory_mutation

    async def observed(*args, **kwargs):
        window["task"], window["callbacks"] = asyncio.current_task(), window["callbacks"] + 1
        try:
            return await real(*args, **kwargs)
        finally:
            window["task"] = None
    monkeypatch.setattr(memory_mutations, "dispatch_memory_mutation", observed)
    event.listen(sync_engine, "checkout", checkout)
    try:
        value = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                              idempotency_key="one-session", host=host, jobs=jobs)
    finally:
        event.remove(sync_engine, "checkout", checkout)
    assert value["job"]["status"] == "succeeded"
    assert window == {"task": None, "checkouts": 1, "callbacks": 1}


# ------------------------------------------------------------------ authority before the callback

@needs_host
@pytest.mark.asyncio
@pytest.mark.parametrize("case,reason", [
    ("revoked_root", "native_original_root_inactive"),
    ("changed_grants", "native_original_policy_changed"),
    ("stale_lease", "native_original_attempt_changed"),
    ("moved_fence", "native_original_attempt_changed"),
    ("memory_epoch", "composition_dependency_changed"),
])
async def test_authority_changed_before_the_callback_blocks_typed_with_no_tombstone(live_host, case, reason):
    host, jobs, calls = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    real = host.request_service

    async def change_then_cross(method, payload, *, original_scope):
        job_id = original_scope.witness["invocation_ref"]
        now = datetime.now(timezone.utc)
        async with get_session() as db:
            if case == "revoked_root":
                await db.execute(update(OperatorSession).where(OperatorSession.id == operator.session_id)
                                 .values(revoked_at=now))
            elif case == "changed_grants":
                await db.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == job_id)
                                 .values(declared_authority_json=json.dumps({"principal": "x"})))
            elif case == "stale_lease":
                await db.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == job_id)
                                 .values(lease_expires_at=now - timedelta(seconds=1)))
            elif case == "moved_fence":
                await db.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == job_id)
                                 .values(lease_owner="cordis-host:intruder",
                                         fencing_token=WorkflowRunState.fencing_token + 1))
            else:
                await db.execute(update(RuntimeCompositionState).where(
                    RuntimeCompositionState.runtime_domain == "seraph.memory.v1").values(epoch=2))
        return await real(method, payload, original_scope=original_scope)
    host.request_service = change_then_cross
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                      idempotency_key="authority-" + case, host=host, jobs=jobs)
    assert denied.value.reason_code == reason and denied.value.effect_committed is False
    assert calls[-1]["method"] == FORGET
    await _assert_untouched(memory_id)
    run = await _memory_run("authority-" + case)
    assert json.loads(run.checkpoint_context_json)["result"] is None
    if case in {"revoked_root", "changed_grants"}:
        # The original owner still holds the lease, so the block is recorded.
        assert run.status == "blocked" and run.failure_reason == reason


@needs_host
@pytest.mark.asyncio
@pytest.mark.parametrize("case,reason", [("degraded", "native_provider_memory_unavailable"),
                                         ("facade", "native_provider_memory_facade_inactive")])
async def test_an_unavailable_memory_provider_blocks_forget_typed(live_host, monkeypatch, case, reason):
    host, jobs, calls = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    worker = attach(ProviderWorker())
    for name in worker.status:
        worker.status[name].state = "active"
    if case == "degraded":
        worker.status["memory"].state, worker.status["memory"].reason_code = "degraded", "memory_tables_missing"
    else:
        real_facade = worker.facade_unavailable
        monkeypatch.setattr(worker, "facade_unavailable", lambda domain, bound, nonce: (
            reason if domain == "seraph.memory.v1" else real_facade(domain, bound, nonce)))
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                      idempotency_key="provider-" + case, host=host, jobs=jobs)
    assert denied.value.reason_code == reason and denied.value.effect_committed is False
    assert [call["method"] for call in calls][-1:] == [FORGET]
    await _assert_untouched(memory_id)


# ------------------------------------------------------------------ callback binding

@needs_host
@pytest.mark.asyncio
async def test_a_wrong_reference_and_a_second_callback_are_denied(live_host):
    host, jobs, calls = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    real = host.request_service
    observed = {}

    async def probe(method, payload, *, original_scope):
        unbound = await real(method, {"request_ref": "plugin-chosen"}, original_scope=original_scope)
        observed["unbound"] = unbound
        observed["tombstones_after_unbound"] = len(await _tombstones(memory_id))
        result = await real(method, payload, original_scope=original_scope)
        observed["replay"] = await real(method, payload, original_scope=original_scope)
        return result
    host.request_service = probe
    value = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                          idempotency_key="binding", host=host, jobs=jobs)
    assert observed["unbound"] == {"status": "blocked", "reason_code": "native_memory_reference_not_bound",
                                   "memory_status": "no_learning"}
    assert observed["tombstones_after_unbound"] == 0
    assert observed["replay"] == {"status": "blocked", "reason_code": "native_memory_replay_denied",
                                  "memory_status": "no_learning"}
    assert value["job"]["status"] == "succeeded"
    assert len(await _tombstones(memory_id)) == 1 and len(await _forgotten_events(memory_id)) == 1
    assert [call["method"] for call in calls][-3:] == [FORGET, FORGET, FORGET]


@needs_host
@pytest.mark.asyncio
async def test_a_memory_callback_under_a_non_memory_job_is_not_bound(live_host):
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    candidate = memory_candidate(FORGET, _request(memory_id))
    job, replayed = await admit_service_job(operator=operator, origin_method=FORGET, native_branch="base",
                                            candidate=candidate, idempotency_key="kind-swap",
                                            reviewed_composition=host.reviewed, jobs=jobs)
    owner, fence = await claim_service_job(job, host=host, jobs=jobs)
    scope = await open_invocation(job_id=job["job_id"], owner=owner, fence=fence, host=host,
                                  admission_replayed=replayed, candidate=candidate, jobs=jobs)
    async with get_session() as db:
        await db.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == job["job_id"])
                         .values(job_kind=TASK_JOB_KIND))
    result = await host.request_service(FORGET, {"request_ref": job["job_id"]}, original_scope=scope)
    assert result == {"status": "blocked", "reason_code": "native_memory_candidate_not_bound",
                      "memory_status": "no_learning"}
    await _assert_untouched(memory_id)


# ------------------------------------------------------------------ after commit

@needs_host
@pytest.mark.asyncio
async def test_a_fabricated_child_echo_after_commit_blocks_with_effect_committed(live_host):
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    real = host.request_service

    async def fabricate(method, payload, *, original_scope):
        await real(method, payload, original_scope=original_scope)
        return {"status": "succeeded", "memory_status": "forgotten",
                "value": {"record_ref": memory_id, "receipt_ref": "fabricated-receipt"}}
    host.request_service = fabricate
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                      idempotency_key="fabricated", host=host, jobs=jobs)
    assert denied.value.reason_code == "native_child_result_mismatch"
    assert denied.value.effect_committed is True
    run = await _memory_run("fabricated")
    assert run.status == "blocked" and run.failure_reason == "native_child_result_mismatch"
    # The committed tombstone stays: forget is irreversible by design.
    assert len(await _tombstones(memory_id)) == 1
    assert (await _memory(memory_id)).content == _CANONICAL_MEMORY_DELETE_CONTENT
    host.request_service = real
    retry = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                          idempotency_key="fabricated", host=host, jobs=jobs)
    assert retry["replayed"] is True and retry["effect_committed"] is True


@needs_host
@pytest.mark.asyncio
async def test_a_root_revoked_after_commit_still_completes_the_committed_effect(live_host):
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    real = host.request_service

    async def revoke_after(method, payload, *, original_scope):
        result = await real(method, payload, original_scope=original_scope)
        async with get_session() as db:
            await db.execute(update(OperatorSession).where(OperatorSession.id == operator.session_id)
                             .values(revoked_at=datetime.now(timezone.utc)))
        return result
    host.request_service = revoke_after
    value = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                          idempotency_key="revoked-after", host=host, jobs=jobs)
    assert value["job"]["status"] == "succeeded" and value["effect_committed"] is True


@needs_host
@pytest.mark.asyncio
async def test_a_readback_mismatch_blocks_completion_and_reports_the_committed_effect(live_host):
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    real = host.request_service

    async def restore_after(method, payload, *, original_scope):
        result = await real(method, payload, original_scope=original_scope)
        # A stale restore lands before completion: the row is active again.
        async with get_session() as db:
            await db.execute(update(Memory).where(Memory.id == memory_id)
                             .values(status=MemoryStatus.active, content="restored", summary="restored"))
        return result
    host.request_service = restore_after
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                      idempotency_key="readback", host=host, jobs=jobs)
    assert denied.value.reason_code == "native_memory_readback_mismatch"
    assert denied.value.effect_committed is True
    assert (await _memory_run("readback")).status == "blocked"
    assert len(await _tombstones(memory_id)) == 1


@needs_host
@pytest.mark.asyncio
async def test_a_failed_vector_purge_is_reported_pending(live_host, monkeypatch):
    from src.memory import vector_store
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)

    def unavailable(_ids):
        raise OSError("lance store unavailable")
    monkeypatch.setattr(vector_store, "purge_memory_vectors", unavailable)
    value = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                          idempotency_key="purge-pending", host=host, jobs=jobs)
    assert value["derived_vector_purge"] == "pending" and value["job"]["status"] == "succeeded"
    assert json.loads((await _memory(memory_id)).metadata_json)["derived_vector_purge"] == "pending"


# ------------------------------------------------------------------ race with a held read

@needs_host
@pytest.mark.asyncio
async def test_a_forget_during_a_held_memory_retrieve_withdraws_the_read(live_host):
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    served, forgotten = asyncio.Event(), asyncio.Event()
    real = host.request_service

    async def hold_after_read(method, payload, *, original_scope):
        result = await real(method, payload, original_scope=original_scope)
        if method == "memory.retrieve":
            served.set()
            await forgotten.wait()
        return result
    host.request_service = hold_after_read
    reader = asyncio.ensure_future(execute_native_read(operator=operator, candidate=_MEMORY_READ,
                                                       idempotency_key="held-read", host=host, jobs=jobs))
    try:
        await within(served.wait(), what="the read served and held")
        value = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                              idempotency_key="forget-held", host=host, jobs=jobs)
        assert value["job"]["status"] == "succeeded"
        forgotten.set()
        with pytest.raises(NativeServiceBlocked) as denied:
            await within(reader, what="the held read completing")
        assert denied.value.reason_code == "native_memory_record_withdrawn"
    finally:
        forgotten.set()
        if not reader.done():
            reader.cancel()
        with suppress(asyncio.CancelledError, NativeServiceBlocked):
            await reader
    async with get_session() as db:
        read_run = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.idempotency_key == "held-read"))).scalar_one()
    assert read_run.status == "blocked" and read_run.failure_reason == "native_memory_record_withdrawn"
    assert _persisted_copies(_PRIVATE_TEXT) == []


# ------------------------------------------------------------------ review follow-ups

@pytest.mark.asyncio
async def test_a_turn_can_never_originate_a_memory_mutation():
    """A chat or coach turn carries the operator's own identity, so the operator
    gate cannot tell it apart: the turn sequencer refuses memory origins itself."""
    from src.runtime_plugins.agent_turns import CordisTurn, TurnBlocked
    for method in sorted(MEMORY_MUTATION_METHODS):
        with pytest.raises(TurnBlocked) as refused:
            await CordisTurn._sequence(SimpleNamespace(), origin_method=method, native_branch="base",
                                       candidate={}, key="turn-memory", expected=[],
                                       deadline_at=datetime.now(timezone.utc), effect_type="cordis_turn_step")
        assert refused.value.reason_code == "native_memory_mutation_turn_forbidden"


def test_the_memory_routes_and_the_cordis_admission_share_one_operator_gate():
    from src.api import memory as memory_api
    from src.auth.service import is_memory_operator
    assert memory_api.is_memory_operator is is_memory_operator
    source = Path(memory_mutations.__file__).read_text(encoding="utf-8")
    assert "is_memory_operator(operator)" in source and "CAPABILITY_EXECUTE" not in source


@needs_host
@pytest.mark.asyncio
async def test_a_refused_terminal_transition_after_commit_reports_effect_committed(live_host, monkeypatch):
    from src.workflows.job_runtime import DurableJobLeaseError
    host, jobs, _ = live_host
    operator = await _operator()
    memory_id = await _private_memory(operator)
    real = jobs.transition_job

    async def refuse_success(job_id, to_status, **kwargs):
        if to_status == "succeeded":
            raise DurableJobLeaseError("durable job lease expired")
        return await real(job_id, to_status, **kwargs)
    monkeypatch.setattr(jobs, "transition_job", refuse_success)
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=FORGET, request=_request(memory_id),
                                      idempotency_key="terminal-refused", host=host, jobs=jobs)
    assert denied.value.reason_code == "native_memory_completion_refused"
    assert denied.value.effect_committed is True
    run = await _memory_run("terminal-refused")
    assert run.status == "blocked" and run.failure_reason == "native_memory_completion_refused"
    # The tombstone stays and its derived-vector purge still ran.
    assert len(await _tombstones(memory_id)) == 1
    memory = await _memory(memory_id)
    assert memory.content == _CANONICAL_MEMORY_DELETE_CONTENT
    assert json.loads(memory.metadata_json)["derived_vector_purge"] == "covered"


@needs_host
@pytest.mark.asyncio
async def test_effect_committed_reads_the_tombstone_when_the_context_is_unreadable(live_host):
    from src.runtime_plugins.memory_mutations import effect_committed
    host, jobs, _ = live_host
    operator = await _operator()
    forgotten_id = await _private_memory(operator, "forgotten-memory")
    kept_id = await _private_memory(operator, "kept-memory")
    value = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(forgotten_id),
                                          idempotency_key="unreadable-1", host=host, jobs=jobs)
    async with get_session() as db:
        await db.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == value["job"]["job_id"])
                         .values(checkpoint_context_json="{not json"))
    assert await effect_committed(jobs, value["job"]["job_id"], memory_id=forgotten_id) is True
    # No tombstone: an unreadable context never invents a committed effect.
    assert await effect_committed(jobs, value["job"]["job_id"], memory_id=kept_id) is False
    retry = await execute_memory_mutation(operator=operator, method=FORGET, request=_request(forgotten_id),
                                          idempotency_key="unreadable-1", host=host, jobs=jobs)
    assert retry["replayed"] is True and retry["effect_committed"] is True

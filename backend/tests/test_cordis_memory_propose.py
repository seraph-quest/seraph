"""#1064 S4 & S5: ``memory.propose`` through Cordis, M6 tombstone control receipts,
and end-to-end propose -> apply -> forget / recovery / restore re-tombstone journeys.

Real SQLite, real M5 verified work-board sources, the real job repository and,
where built, the real reviewed Cordis child. Every socket is denied
(``service_db``). Zero inference calls, zero sleeps.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import dataclasses
from datetime import datetime, timezone
import json
import sqlite3

import pytest
import pytest_asyncio
from sqlalchemy import event, select, update

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.db.engine import get_session
from src.db.models import (
    AuditEvent,
    Goal,
    Memory,
    MemoryProposal,
    MemoryProposalStatus,
    MemoryStatus,
    MemoryTombstone,
    OperatorSession,
    Session,
    WorkBoardAttempt,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.goals.contracts import GoalSuccessCriterion
from src.memory import m5
from src.memory.control import apply_memory_live_control_action, forget_memory
from src.memory.repository import _CANONICAL_MEMORY_DELETE_CONTENT, memory_repository
from src.memory.superiority import MemoryControlForgetMode, _recent_control_receipts
from src.runtime_plugins import memory_mutations
from src.runtime_plugins.dispatch import NativeServiceBlocked, NativeServiceDispatcher
from src.runtime_plugins.memory_mutations import (
    MEMORY_JOB_KIND,
    RESULT_CHECKPOINT,
    MemoryMutationBlocked,
    effect_committed,
    execute_memory_mutation,
    memory_candidate,
)
from src.runtime_plugins.native_host import NativeCompositionHost
from src.runtime_plugins.service_jobs import admit_service_job
from src.security.trust_contract import PrincipalType
from src.workflows.job_runtime import DurableJobRepository, _digest as job_digest
from tests.support.brokers import use_inference_broker
from tests.test_cordis_memory_mutations import _NoInference
from tests.test_cordis_services_core import _operator, service_db  # noqa: F401

PROPOSE = "memory.propose"
APPLY = "memory.applyReviewed"
FORGET = "memory.forget"
SOURCE_CAPABILITY = "workflow.goal-snapshot-to-file"


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest_asyncio.fixture
async def native_host(service_db):
    """In-process ``NativeCompositionHost`` driving the real dispatcher with zero Node subprocess."""
    jobs = DurableJobRepository()
    dispatcher = NativeServiceDispatcher(jobs=jobs)
    calls: list[dict[str, object]] = []
    original = dispatcher.dispatch

    async def observe(frame, **kwargs):
        calls.append(json.loads(json.dumps(frame)))
        return await original(frame, **kwargs)

    dispatcher.dispatch = observe
    host = NativeCompositionHost(service_dispatch=dispatcher)
    await host.start()
    try:
        yield host, jobs, calls
    finally:
        await host.stop()


@contextmanager
def _runtime_operator(operator):
    tokens = set_runtime_context(
        operator.session_id,
        "off",
        trust_principal=operator.principal,
    )
    try:
        yield
    finally:
        reset_runtime_context(tokens)


async def _verified_task(
    operator,
    prefix: str = "s4",
    *,
    capability_id: str = SOURCE_CAPABILITY,
    verified_readback: bool = True,
    run_status: str = "succeeded",
) -> dict[str, object]:
    """Create a real owner-bound WorkBoard task/attempt/run for M5 proposals."""
    principal_id, session_id = operator.principal.principal_id, operator.session_id
    task_id = f"{prefix}-task"
    attempt_id = f"{prefix}-attempt"
    goal_id = f"{prefix}-goal"
    run_id = f"{prefix}-run"
    receipts = (
        [
            {
                "receipt_kind": "readback",
                "status": "succeeded",
                "verified": True,
                "workflow_run_id": run_id,
                "readback_id": f"readback:{prefix}",
                "artifact_id": f"artifact:{prefix}",
                "content_sha256": "a" * 64,
                "verified_at": _now().isoformat(),
            }
        ]
        if verified_readback
        else []
    )
    async with get_session() as db:
        goal = Goal(
            id=goal_id,
            title="S4 verified goal",
            revision=1,
            status="active",
            owner_principal_id=principal_id,
            owner_session_id=session_id,
            success_criterion_json=GoalSuccessCriterion(
                description="A verified artifact exists",
                verifier_kind="artifact_readback",
                evidence_refs=[f"operator:{prefix}"],
            ).model_dump_json(),
        )
        task = WorkBoardTask(
            task_id=task_id,
            owner_principal_id=principal_id,
            owner_session_id=session_id,
            origin_session_id=session_id,
            goal_id=goal_id,
            goal_revision=1,
            title="S4 task",
            body="Bounded",
            capability_id=capability_id,
            typed_input_ref=f"input:{prefix}",
            typed_input_digest=m5.m5_digest(
                {
                    "version": m5.M5_DIGEST_VERSION,
                    "inputs": {"file_path": f"reports/{prefix}.md"},
                }
            ),
            executor_id=f"seraph-work-board:{capability_id}",
            idempotency_key=f"{prefix}-key",
            task_revision=1,
            status=WorkBoardStatus.done,
            completed_at=_now(),
        )
        db.add(goal)
        db.add(task)
        if await db.get(Session, session_id) is None:
            db.add(Session(id=session_id, owner_principal_id=principal_id))
        await db.flush()
        db.add(
            WorkBoardAttempt(
                attempt_id=attempt_id,
                task_id=task_id,
                workflow_run_id=run_id,
                task_revision_at_claim=1,
                lease_owner="seraph-work-board",
                fencing_token=4,
                started_at=_now(),
                ended_at=_now(),
                outcome="succeeded" if run_status == "succeeded" else run_status,
                receipt_refs_json=json.dumps(receipts, separators=(",", ":")),
            )
        )
        db.add(
            WorkflowRunState(
                run_identity=run_id,
                root_run_identity=run_id,
                workflow_name="goal-snapshot-to-file",
                tool_name="goal-snapshot-to-file",
                session_id=session_id,
                operator_session_id=session_id,
                owner_kind="user",
                owner_principal_id=principal_id,
                goal_id=goal_id,
                goal_revision=1,
                status=run_status,
                job_kind=capability_id,
                capability_version="1",
                idempotency_scope="work-board-attempt",
                idempotency_key=f"{task_id}:{attempt_id}",
                arguments_json=json.dumps({"redacted": True, "shape": "dict", "keys": ["file_path"]}),
                input_digest="b" * 64,
                run_fingerprint="c" * 64,
                started_at=_now(),
                finished_at=_now(),
            )
        )
    return {
        "goal_id": goal_id,
        "task_id": task_id,
        "expected_task_revision": 1,
        "attempt_id": attempt_id,
    }


def _propose_request(source: dict[str, object], **extra) -> dict[str, object]:
    return {
        "task_id": source["task_id"],
        "expected_task_revision": source["expected_task_revision"],
        "attempt_id": source["attempt_id"],
        **extra,
    }


async def _memory_run(key: str):
    async with get_session() as db:
        return (
            await db.execute(
                select(WorkflowRunState).where(
                    WorkflowRunState.idempotency_key == key,
                    WorkflowRunState.job_kind == MEMORY_JOB_KIND,
                )
            )
        ).scalar_one_or_none()


async def _proposals_for(task_id: str) -> list[MemoryProposal]:
    async with get_session() as db:
        return list(
            (
                await db.execute(
                    select(MemoryProposal).where(MemoryProposal.source_task_id == task_id)
                )
            ).scalars().all()
        )


def _job_text(run, job=None) -> str:
    return json.dumps(
        {column.name: getattr(run, column.name) for column in WorkflowRunState.__table__.columns},
        default=str,
    ) + json.dumps(job or {}, default=str)


# ------------------------------------------------------------------ S4 request & admission (no child)


@pytest.mark.asyncio
async def test_propose_request_is_closed_and_text_free(service_db):
    operator = await _operator()
    source = await _verified_task(operator)
    candidate = memory_candidate(PROPOSE, _propose_request(source))
    assert candidate == {
        "schema_version": 1,
        "method": PROPOSE,
        "task_id": source["task_id"],
        "expected_task_revision": 1,
        "attempt_id": source["attempt_id"],
    }
    invalid_requests = [
        ({"task_id": source["task_id"], "expected_task_revision": 1}, "native_memory_request_invalid"),
        (_propose_request(source, candidate_text="forbidden"), "native_memory_request_invalid"),
        (_propose_request(source, candidate_kind="fact"), "native_memory_request_invalid"),
        (_propose_request(source, decision_effect="none"), "native_memory_request_invalid"),
        (_propose_request(source, preferred_capability_id="cap-1"), "native_memory_request_invalid"),
        (_propose_request(source, expected_task_revision=True), "native_memory_candidate_invalid"),
        (_propose_request(source, expected_task_revision=-1), "native_memory_candidate_invalid"),
        (_propose_request(source, task_id="not a ref"), "native_memory_candidate_invalid"),
        (_propose_request(source, attempt_id="bad/ref"), "native_memory_candidate_invalid"),
    ]
    for bad, expected_reason in invalid_requests:
        with pytest.raises(NativeServiceBlocked) as denied:
            memory_candidate(PROPOSE, bad)
        assert denied.value.reason_code == expected_reason, bad

    # Non-operator principal is refused at admission.
    forged = dataclasses.replace(
        operator,
        principal=dataclasses.replace(operator.principal, principal_type=PrincipalType.SERVICE),
    )
    with pytest.raises(NativeServiceBlocked) as gate:
        await admit_service_job(
            operator=forged,
            origin_method=PROPOSE,
            native_branch="base",
            candidate=candidate,
            idempotency_key="propose-gate",
            reviewed_composition=None,
            jobs=DurableJobRepository(),
        )
    assert gate.value.reason_code == "native_memory_operator_required"
    assert await _memory_run("propose-gate") is None
    assert await _proposals_for(str(source["task_id"])) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,reason",
    [
        ("unknown", "native_memory_owner_forbidden"),
        ("foreign", "native_memory_owner_forbidden"),
        ("stale_task", "native_memory_stale_task_revision"),
        ("opportunity", "native_memory_opportunity_preference_requires_specialized_review"),
    ],
)
async def test_propose_admission_rechecks_the_source_task(service_db, case, reason):
    operator = await _operator()
    admitting = operator
    if case == "opportunity":
        source = await _verified_task(
            operator,
            prefix=f"adm-{case}",
            capability_id="memory.opportunity-preference.v1",
        )
    else:
        source = await _verified_task(operator, prefix=f"adm-{case}")
    request = _propose_request(source)
    if case == "unknown":
        request["task_id"] = "missing-task"
    elif case == "foreign":
        admitting = await _operator()
    elif case == "stale_task":
        request["expected_task_revision"] = 2

    with pytest.raises(NativeServiceBlocked) as denied:
        await admit_service_job(
            operator=admitting,
            origin_method=PROPOSE,
            native_branch="base",
            candidate=memory_candidate(PROPOSE, request),
            idempotency_key=f"adm-{case}",
            reviewed_composition=None,
            jobs=DurableJobRepository(),
        )
    assert denied.value.reason_code == reason
    assert await _memory_run(f"adm-{case}") is None
    assert await _proposals_for(str(source["task_id"])) == []


# ------------------------------------------------------------------ S4 journeys (native host)


@pytest.mark.asyncio
async def test_propose_journey_seals_ids_only_and_enforces_replay(native_host, monkeypatch):
    host, jobs, calls = native_host
    broker = use_inference_broker(monkeypatch, _NoInference())
    operator = await _operator()
    source = await _verified_task(operator, prefix="s4-j")
    start = len(calls)

    value = await execute_memory_mutation(
        operator=operator,
        method=PROPOSE,
        request=_propose_request(source),
        idempotency_key="propose-1",
        host=host,
        jobs=jobs,
    )

    job = value["job"]
    [proposal] = await _proposals_for(str(source["task_id"]))
    assert [call["method"] for call in calls[start:]] == [PROPOSE]
    assert calls[start]["payload"] == {"request_ref": job["job_id"]}
    assert value["result"] == {
        "status": "succeeded",
        "memory_status": "proposal_only",
        "value": {
            "proposal_ref": proposal.proposal_id,
            "revision": proposal.revision,
            "state": "proposed",
        },
    }
    assert value["memory_status"] == "proposal_only"
    assert value["effect_committed"] is True
    assert value["replayed"] is False
    assert "derived_vector_purge" not in value

    assert proposal.status is MemoryProposalStatus.proposed
    assert proposal.owner_principal_id == operator.principal.principal_id
    assert proposal.owner_session_id == operator.session_id
    assert proposal.provider_contact_started is False

    async with get_session() as db:
        run = (
            await db.execute(
                select(WorkflowRunState).where(WorkflowRunState.run_identity == job["job_id"])
            )
        ).scalar_one()
    assert run.job_kind == MEMORY_JOB_KIND and run.max_attempts == 1
    sealed = json.loads(run.checkpoint_context_json)["result"]
    assert sealed["projection"] == value["result"]["value"]
    assert sealed["result_digest"] == memory_mutations._digest(value["result"])
    assert sealed["outcome"] == value["outcome"]
    assert job["result"]["digest"] == job_digest(
        {
            "method": PROPOSE,
            "memory_status": "proposal_only",
            "sealed_result_digest": sealed["result_digest"],
            "effect_committed": True,
            "inference": "none",
        }
    )
    receipts = [item for item in job["checkpoints"] if item["checkpoint_id"] == RESULT_CHECKPOINT]
    assert len(receipts) == 1
    assert receipts[0]["payload"] == {
        "method": PROPOSE,
        "result_digest": sealed["result_digest"],
        "effect_committed": True,
        "inference": "none",
    }
    [readback] = json.loads(run.effect_receipts_json)
    assert readback["receipt_kind"] == "readback" and readback["reconciled"] is True
    assert readback["target_path"] == "memory-proposal:" + proposal.proposal_id

    # Neither preview text nor its unkeyed digest rests in the job row or public result.
    job_text = _job_text(run, job)
    assert proposal.preview_text is not None and proposal.preview_text not in job_text
    assert proposal.preview_text_digest is not None and proposal.preview_text_digest not in job_text
    assert broker.contacted == []

    # Exact retry reuses original job without crossing again.
    retry = await execute_memory_mutation(
        operator=operator,
        method=PROPOSE,
        request=_propose_request(source),
        idempotency_key="propose-1",
        host=host,
        jobs=jobs,
    )
    assert retry["replayed"] is True and retry["effect_committed"] is True
    assert len(calls) == start + 1

    # Once accepted, a new propose job refuses to project an accepted row as proposed/blocked.
    await execute_memory_mutation(
        operator=operator,
        method=APPLY,
        request={
            "proposal_id": proposal.proposal_id,
            "action": "accept",
            "expected_revision": proposal.revision,
            "expected_task_revision": proposal.source_task_revision,
            "expected_goal_revision": proposal.goal_revision,
            "expected_preview_text_digest": proposal.preview_text_digest,
        },
        idempotency_key="propose-then-accept",
        host=host,
        jobs=jobs,
    )
    with pytest.raises(MemoryMutationBlocked) as rejected:
        await execute_memory_mutation(
            operator=operator,
            method=PROPOSE,
            request=_propose_request(source),
            idempotency_key="propose-after-accept",
            host=host,
            jobs=jobs,
        )
    assert rejected.value.reason_code == "native_memory_mutation_rejected"
    assert rejected.value.effect_committed is False


@pytest.mark.asyncio
async def test_propose_core_runs_under_writer_lock_on_one_session(native_host, service_db, monkeypatch):
    """Enforces S1/S3 contract: single checkout and SQLite writer lock held inside the core."""
    host, jobs, _ = native_host
    operator = await _operator()
    source = await _verified_task(operator, prefix="s4-lock")
    async with get_session() as db:
        sync_engine = db.get_bind()
    window = {"task": None, "checkouts": 0, "callbacks": 0, "writer_held": None}

    def checkout(*_args):
        if window["task"] is not None and asyncio.current_task() is window["task"]:
            window["checkouts"] += 1

    real_dispatch = memory_mutations.dispatch_memory_mutation
    real_core = m5.create_memory_proposal_in_session

    async def observed(*args, **kwargs):
        window["task"], window["callbacks"] = asyncio.current_task(), window["callbacks"] + 1
        try:
            return await real_dispatch(*args, **kwargs)
        finally:
            window["task"] = None

    async def probed_core(db, **kwargs):
        probe = sqlite3.connect(service_db, timeout=0)
        try:
            probe.execute("BEGIN IMMEDIATE")
            window["writer_held"] = False
            probe.rollback()
        except sqlite3.OperationalError as exc:
            window["writer_held"] = "locked" in str(exc)
        finally:
            probe.close()
        return await real_core(db, **kwargs)

    monkeypatch.setattr(memory_mutations, "dispatch_memory_mutation", observed)
    monkeypatch.setattr(m5, "create_memory_proposal_in_session", probed_core)
    event.listen(sync_engine, "checkout", checkout)
    try:
        value = await execute_memory_mutation(
            operator=operator,
            method=PROPOSE,
            request=_propose_request(source),
            idempotency_key="propose-one-session",
            host=host,
            jobs=jobs,
        )
    finally:
        event.remove(sync_engine, "checkout", checkout)
    assert value["job"]["status"] == "succeeded"
    assert window == {"task": None, "checkouts": 1, "callbacks": 1, "writer_held": True}


@pytest.mark.asyncio
async def test_propose_drift_recovery_and_unreadable_context(native_host, monkeypatch):
    from src.extensions.capability_execution import CapabilityJournalError
    from src.memory import repository as memory_repository_module

    host, jobs, _ = native_host
    operator = await _operator()

    # 1. Task revision changes after admission -> refused, nothing created.
    drift_src = await _verified_task(operator, prefix="s4-drift")
    real_request = host.request_service

    async def drift_then_cross(method, payload, *, original_scope):
        async with get_session() as db:
            await db.execute(
                update(WorkBoardTask)
                .where(WorkBoardTask.task_id == drift_src["task_id"])
                .values(task_revision=WorkBoardTask.task_revision + 1)
            )
        return await real_request(method, payload, original_scope=original_scope)

    host.request_service = drift_then_cross
    with pytest.raises(MemoryMutationBlocked) as drifted:
        await execute_memory_mutation(
            operator=operator,
            method=PROPOSE,
            request=_propose_request(drift_src),
            idempotency_key="propose-drift",
            host=host,
            jobs=jobs,
        )
    host.request_service = real_request
    assert drifted.value.reason_code == "native_memory_stale_task_revision"
    assert drifted.value.effect_committed is False
    assert await _proposals_for(str(drift_src["task_id"])) == []

    # 2. Unverified source -> commits no_learning proposal, sealed blocked with effect_committed=True.
    unverified_src = await _verified_task(
        operator,
        prefix="s4-unverified",
        verified_readback=False,
    )
    with pytest.raises(MemoryMutationBlocked) as no_learn:
        await execute_memory_mutation(
            operator=operator,
            method=PROPOSE,
            request=_propose_request(unverified_src),
            idempotency_key="propose-unverified",
            host=host,
            jobs=jobs,
        )
    assert no_learn.value.reason_code == "native_memory_readback_not_verified"
    assert no_learn.value.effect_committed is True
    [unverified_prop] = await _proposals_for(str(unverified_src["task_id"]))
    assert unverified_prop.status is MemoryProposalStatus.no_learning
    unverified_run = await _memory_run("propose-unverified")
    assert unverified_run.status == "blocked"
    assert json.loads(unverified_run.effect_receipts_json or "[]") == []

    # 3. Stale goal revision -> commits blocked proposal, returns succeeded with state="blocked".
    stale_goal_src = await _verified_task(operator, prefix="s4-goal")
    async with get_session() as db:
        await db.execute(
            update(Goal).where(Goal.id == stale_goal_src["goal_id"]).values(revision=2)
        )
    stale_goal_value = await execute_memory_mutation(
        operator=operator,
        method=PROPOSE,
        request=_propose_request(stale_goal_src),
        idempotency_key="propose-stale-goal",
        host=host,
        jobs=jobs,
    )
    assert stale_goal_value["result"]["status"] == "succeeded"
    assert stale_goal_value["result"]["value"]["state"] == "blocked"
    assert stale_goal_value["outcome"]["reason_code"] == "stale_goal_revision"
    assert stale_goal_value["effect_committed"] is True

    # 4. Journal MAC outage -> commits blocked recovery proposal visible in list_memory_proposals.
    outage_src = await _verified_task(operator, prefix="s4-outage")

    def missing_key():
        raise CapabilityJournalError("execution journal MAC key unavailable")

    monkeypatch.setattr(memory_repository_module, "_effect_mac_key", missing_key)
    outage_value = await execute_memory_mutation(
        operator=operator,
        method=PROPOSE,
        request=_propose_request(outage_src),
        idempotency_key="propose-outage",
        host=host,
        jobs=jobs,
    )
    assert outage_value["result"]["value"]["state"] == "blocked"
    assert outage_value["outcome"]["reason_code"] == "accepted_binding_unavailable"
    assert outage_value["outcome"]["error_code"] == "accepted_binding_unavailable"
    listed = await m5.list_memory_proposals(
        owner_principal_id=operator.principal.principal_id,
        owner_session_id=operator.session_id,
        task_id=str(outage_src["task_id"]),
    )
    assert len(listed) == 1
    assert listed[0]["status"] == "blocked"
    assert listed[0]["recovery_action"] == "verify_source_and_reaccept"

    # 5. Unreadable context falls back to checking MemoryProposal by (task_id, attempt_id).
    job_id = stale_goal_value["job"]["job_id"]
    async with get_session() as db:
        await db.execute(
            update(WorkflowRunState)
            .where(WorkflowRunState.run_identity == job_id)
            .values(checkpoint_context_json="{not json")
        )
    assert (
        await effect_committed(
            jobs,
            job_id,
            task_id=str(stale_goal_src["task_id"]),
            attempt_id=str(stale_goal_src["attempt_id"]),
        )
        is True
    )
    assert (
        await effect_committed(
            jobs,
            job_id,
            task_id="never-created-task",
            attempt_id="never-created-attempt",
        )
        is False
    )


@pytest.mark.asyncio
async def test_propose_root_revoked_after_commit_and_readback_mismatch(native_host):
    host, jobs, _ = native_host
    operator = await _operator()
    ok_src = await _verified_task(operator, prefix="s4-rev")
    real_request = host.request_service

    async def revoke_after(method, payload, *, original_scope):
        result = await real_request(method, payload, original_scope=original_scope)
        async with get_session() as db:
            await db.execute(
                update(OperatorSession)
                .where(OperatorSession.id == operator.session_id)
                .values(revoked_at=_now())
            )
        return result

    host.request_service = revoke_after
    value = await execute_memory_mutation(
        operator=operator,
        method=PROPOSE,
        request=_propose_request(ok_src),
        idempotency_key="propose-revoked-after",
        host=host,
        jobs=jobs,
    )
    assert value["job"]["status"] == "succeeded" and value["effect_committed"] is True

    # Readback mismatch on a second operator blocks completion while reporting effect_committed=True.
    operator2 = await _operator()
    mm_src = await _verified_task(operator2, prefix="s4-mm")

    async def mutate_after(method, payload, *, original_scope):
        result = await real_request(method, payload, original_scope=original_scope)
        async with get_session() as db:
            await db.execute(
                update(MemoryProposal)
                .where(MemoryProposal.source_task_id == mm_src["task_id"])
                .values(status=MemoryProposalStatus.expired)
            )
        return result

    host.request_service = mutate_after
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(
            operator=operator2,
            method=PROPOSE,
            request=_propose_request(mm_src),
            idempotency_key="propose-mismatch",
            host=host,
            jobs=jobs,
        )
    assert denied.value.reason_code == "native_memory_readback_mismatch"
    assert denied.value.effect_committed is True
    assert (await _memory_run("propose-mismatch")).status == "blocked"


# ------------------------------------------------------------------ S5 control receipts & E2E


@pytest.mark.asyncio
async def test_control_receipts_distinguish_tombstone_from_archive_and_include_native_delete(
    native_host,
):
    host, jobs, _ = native_host
    operator = await _operator()
    ids = {}
    for name in ("archive", "redact", "cordis", "native_del"):
        created = await memory_repository.create_memory(
            content=f"Memory for {name} receipt check",
            source_session_id=operator.session_id,
            source_type="message",
            source_message_id=f"msg-{name}",
            source_snippet=f"snippet-{name}",
        )
        ids[name] = created.memory_id

    await forget_memory(memory_id=ids["archive"], mode="archive")
    await forget_memory(memory_id=ids["redact"], mode="redact")
    await execute_memory_mutation(
        operator=operator,
        method=FORGET,
        request={"memory_id": ids["cordis"], "acknowledge_irreversible": True},
        idempotency_key="s5-cordis-forget",
        host=host,
        jobs=jobs,
    )
    await apply_memory_live_control_action(
        action="propagate_delete_export",
        memory_id=ids["native_del"],
        actor=operator.principal.principal_id,
        reason="operator requested permanent delete",
        owner_session_id=operator.session_id,
        acknowledged=True,
    )

    receipts = await _recent_control_receipts(limit=20, owner_session_id=operator.session_id)
    by_memory = {item["memory_id"]: item for item in receipts if item.get("memory_id") in ids.values()}
    assert set(by_memory) == set(ids.values())

    # Cross-session isolation: another session must never see owner's receipts.
    other_session_receipts = await _recent_control_receipts(limit=20, owner_session_id="sess-other-operator")
    assert all(item.get("memory_id") not in ids.values() for item in other_session_receipts)

    # Conflicting explicit mode and operator_label fails closed to unknown mode/irreversible.
    from src.memory.superiority import _classify_control_receipt
    assert _classify_control_receipt(
        "memory_forgotten",
        {"mode": "archive", "operator_label": "delete_permanently"},
    ) == ("forget", None, None, "delete_permanently")

    archived = by_memory[ids["archive"]]
    assert archived["action"] == "forget"
    assert archived["mode"] == MemoryControlForgetMode.ARCHIVE.value
    assert archived["irreversible"] is False
    assert archived["operator_label"] is None

    redacted = by_memory[ids["redact"]]
    assert redacted["action"] == "forget"
    assert redacted["mode"] == MemoryControlForgetMode.REDACT.value
    assert redacted["irreversible"] is True
    assert redacted["operator_label"] is None

    cordis = by_memory[ids["cordis"]]
    assert cordis["action"] == "delete_permanently"
    assert cordis["mode"] == MemoryControlForgetMode.TOMBSTONE.value
    assert cordis["irreversible"] is True
    assert cordis["operator_label"] == "delete_permanently"
    assert cordis["event_type"] == "memory_forgotten"

    native_del = by_memory[ids["native_del"]]
    assert native_del["action"] == "delete_permanently"
    assert native_del["mode"] == MemoryControlForgetMode.TOMBSTONE.value
    assert native_del["irreversible"] is True
    assert native_del["operator_label"] == "delete_permanently"
    assert native_del["event_type"] == "memory_live_control_propagate_delete_export"


@pytest.mark.asyncio
async def test_end_to_end_propose_apply_forget_and_restore_retombstone(native_host, monkeypatch):
    host, jobs, calls = native_host
    broker = use_inference_broker(monkeypatch, _NoInference())
    operator = await _operator()
    source = await _verified_task(operator, prefix="s5-e2e")
    start = len(calls)

    # 1. Propose
    proposed = await execute_memory_mutation(
        operator=operator,
        method=PROPOSE,
        request=_propose_request(source),
        idempotency_key="s5-propose",
        host=host,
        jobs=jobs,
    )
    proposal_id = proposed["result"]["value"]["proposal_ref"]
    async with get_session() as db:
        prop_row = await db.get(MemoryProposal, proposal_id, populate_existing=True)
    assert prop_row is not None and prop_row.status is MemoryProposalStatus.proposed

    # 2. Apply (accept)
    applied = await execute_memory_mutation(
        operator=operator,
        method=APPLY,
        request={
            "proposal_id": proposal_id,
            "action": "accept",
            "expected_revision": prop_row.revision,
            "expected_task_revision": prop_row.source_task_revision,
            "expected_goal_revision": prop_row.goal_revision,
            "expected_preview_text_digest": prop_row.preview_text_digest,
            "decision_effect": "require_operator_confirmation",
        },
        idempotency_key="s5-apply",
        host=host,
        jobs=jobs,
    )
    memory_id = applied["result"]["value"]["record_ref"]
    async with get_session() as db:
        accepted_memory = await db.get(Memory, memory_id, populate_existing=True)
    assert accepted_memory is not None and accepted_memory.status is MemoryStatus.active

    # Export canonical state before forget to simulate restoring an older backup.
    with _runtime_operator(operator):
        backup = await memory_repository.export_canonical_memory_state(
            actor=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            authenticated_session_id=operator.session_id,
        )
    assert memory_id in backup["memory_ids"]

    # 3. Forget (irreversible tombstone)
    forgotten = await execute_memory_mutation(
        operator=operator,
        method=FORGET,
        request={"memory_id": memory_id, "acknowledge_irreversible": True},
        idempotency_key="s5-forget",
        host=host,
        jobs=jobs,
    )
    tombstone_id = forgotten["result"]["value"]["receipt_ref"]
    assert forgotten["derived_vector_purge"] == "covered"
    assert [call["method"] for call in calls[start:]] == [PROPOSE, APPLY, FORGET]
    assert broker.contacted == []

    # 4. Restore from pre-forget export must keep the tombstone authoritative (re-tombstone guard).
    with _runtime_operator(operator):
        restored = await memory_repository.restore_canonical_memory_state(
            backup,
            actor=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            authenticated_session_id=operator.session_id,
        )
    assert memory_id in restored["tombstone_suppressed_memory_ids"]
    assert await memory_repository.get_memory(memory_id) is None
    async with get_session() as db:
        tombstone = await db.get(MemoryTombstone, tombstone_id, populate_existing=True)
        memory_after = await db.get(Memory, memory_id, populate_existing=True)
        audit_events = (
            await db.execute(select(AuditEvent).where(AuditEvent.event_type == "memory_forgotten"))
        ).scalars().all()
    assert tombstone is not None
    assert memory_after is not None
    assert memory_after.status is MemoryStatus.archived
    assert memory_after.content == _CANONICAL_MEMORY_DELETE_CONTENT
    assert memory_after.summary == _CANONICAL_MEMORY_DELETE_CONTENT
    assert any(json.loads(ev.details_json)["memory_id"] == memory_id for ev in audit_events)

    receipts = await _recent_control_receipts(limit=10)
    match = next(item for item in receipts if item["memory_id"] == memory_id)
    assert match["action"] == "delete_permanently"
    assert match["mode"] == MemoryControlForgetMode.TOMBSTONE.value
    assert match["irreversible"] is True
    assert match["operator_label"] == "delete_permanently"

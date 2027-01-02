"""#1064 S3: ``memory.applyReviewed`` (accept and reject) through Cordis.

One operator-admitted job, one crossing carrying only the job reference, and
the reviewed effect performed by the session-pure M5 core
(``apply_memory_proposal_action_in_session``) inside the dispatcher's own
writer, sealed with its checkpoint receipt in the same transaction. The core
writes its own audit row. Real SQLite, real M5 proposals built from verified
work-board rows, the real job repository and, where built, the real reviewed
Cordis child. Every socket is denied (``service_db``). Races are gated with
``asyncio.Event``; nothing sleeps.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
import sqlite3

import pytest
from sqlalchemy import event, select, update

from src.db.engine import get_session
from src.db.models import (AuditEvent, Goal, Memory, MemoryKind, MemoryProposal, MemoryProposalDecisionEffect,
                           MemoryProposalStatus, MemoryStatus, OperatorSession, Session, WorkBoardAttempt,
                           WorkBoardStatus, WorkBoardTask, WorkflowRunState)
from src.goals.contracts import GoalSuccessCriterion
from src.memory import m5
from src.runtime_plugins import memory_mutations
from src.runtime_plugins.dispatch import NativeServiceBlocked
from src.runtime_plugins.memory_mutations import (MEMORY_JOB_KIND, RESULT_CHECKPOINT, MemoryMutationBlocked,
                                                  execute_memory_mutation, memory_candidate)
from src.runtime_plugins.service_jobs import admit_service_job
from src.workflows.job_runtime import DurableJobRepository, _digest as job_digest
from tests.support.brokers import use_inference_broker
from tests.support.native_runtime import _NoInference, native_live_host, operator_session, service_db  # noqa: F401
from tests.support.sync import within

APPLY = "memory.applyReviewed"
SOURCE_CAPABILITY = "workflow.goal-snapshot-to-file"
REVIEW_TEXT = "The verified kiosk source supports the reviewed route 1064."
PRIVATE_MARK = "kiosk source supports"


async def _operator():
    return await operator_session()


def _now():
    return datetime.now(timezone.utc)


async def _proposal(operator, prefix="s3"):
    """A real source-verified M5 proposal for the operator's Root."""
    principal_id, session_id = operator.principal.principal_id, operator.session_id
    async with get_session() as db:
        goal = Goal(id=f"{prefix}-goal", title="S3 verified goal", revision=1, status="active",
                    owner_principal_id=principal_id, owner_session_id=session_id,
                    success_criterion_json=GoalSuccessCriterion(
                        description="A verified artifact exists", verifier_kind="artifact_readback",
                        evidence_refs=["operator:s3"]).model_dump_json())
        task = WorkBoardTask(
            task_id=f"{prefix}-task", owner_principal_id=principal_id, owner_session_id=session_id,
            origin_session_id=session_id, goal_id=goal.id, goal_revision=1, title="S3 task", body="Bounded",
            capability_id=SOURCE_CAPABILITY, typed_input_ref=f"input:{prefix}",
            typed_input_digest=m5.m5_digest({"version": m5.M5_DIGEST_VERSION,
                                             "inputs": {"file_path": f"reports/{prefix}.md"}}),
            executor_id=f"seraph-work-board:{SOURCE_CAPABILITY}", idempotency_key=f"{prefix}-key",
            task_revision=1, status=WorkBoardStatus.done, completed_at=_now())
        db.add(goal)
        db.add(task)
        if await db.get(Session, session_id) is None:
            db.add(Session(id=session_id, owner_principal_id=principal_id))
        await db.flush()
        run_id = f"{prefix}-run"
        db.add(WorkBoardAttempt(
            attempt_id=f"{prefix}-attempt", task_id=task.task_id, workflow_run_id=run_id,
            task_revision_at_claim=1, lease_owner="seraph-work-board", fencing_token=4, started_at=_now(),
            ended_at=_now(), outcome="succeeded",
            receipt_refs_json=json.dumps([{
                "receipt_kind": "readback", "status": "succeeded", "verified": True, "workflow_run_id": run_id,
                "readback_id": f"readback:{prefix}", "artifact_id": f"artifact:{prefix}",
                "content_sha256": "a" * 64, "verified_at": _now().isoformat()}], separators=(",", ":"))))
        db.add(WorkflowRunState(
            run_identity=run_id, root_run_identity=run_id, workflow_name="goal-snapshot-to-file",
            tool_name="goal-snapshot-to-file", session_id=session_id, operator_session_id=session_id,
            owner_kind="user", owner_principal_id=principal_id, goal_id=goal.id, goal_revision=1,
            status="succeeded", job_kind=SOURCE_CAPABILITY, capability_version="1",
            idempotency_scope="work-board-attempt", idempotency_key=f"{task.task_id}:{prefix}-attempt",
            arguments_json=json.dumps({"redacted": True, "shape": "dict", "keys": ["file_path"]}),
            input_digest="b" * 64, run_fingerprint="c" * 64, started_at=_now(), finished_at=_now()))
    return await m5.create_memory_proposal(
        owner_principal_id=principal_id, owner_session_id=session_id, task_id=f"{prefix}-task",
        expected_task_revision=1, attempt_id=f"{prefix}-attempt", candidate_text=REVIEW_TEXT,
        decision_effect=MemoryProposalDecisionEffect.require_operator_confirmation)


def _review(proposal, action="accept", **extra):
    request = {"proposal_id": proposal["proposal_id"], "action": action, "expected_revision": proposal["revision"],
               "expected_task_revision": proposal["source_task_revision"],
               "expected_goal_revision": proposal["goal_revision"],
               "expected_preview_text_digest": proposal["proposed_text_digest"]}
    if action == "accept":
        request["decision_effect"] = "require_operator_confirmation"
    request.update(extra)
    return {key: value for key, value in request.items() if value is not None}


async def _proposal_row(proposal_id):
    async with get_session() as db:
        return await db.get(MemoryProposal, proposal_id, populate_existing=True)


async def _memory_run(key):
    async with get_session() as db:
        return (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.idempotency_key == key, WorkflowRunState.job_kind == MEMORY_JOB_KIND))).scalar_one_or_none()


async def _review_events(proposal_id):
    async with get_session() as db:
        rows = (await db.execute(select(AuditEvent).where(AuditEvent.tool_name == "memory_control"))).scalars().all()
    return [row for row in rows if json.loads(row.details_json or "{}").get("proposal_id") == proposal_id]


async def _assert_unreviewed(proposal):
    row = await _proposal_row(proposal["proposal_id"])
    assert row.status is MemoryProposalStatus.proposed and row.revision == proposal["revision"]
    assert row.accepted_memory_id is None
    assert await _review_events(proposal["proposal_id"]) == []


def _job_text(run, job=None) -> str:
    """Every column of the job row, plus the public job projection."""
    return json.dumps({column.name: getattr(run, column.name) for column in WorkflowRunState.__table__.columns},
                      default=str) + json.dumps(job or {}, default=str)


# ------------------------------------------------------------------ request and candidate (no child)

@pytest.mark.asyncio
async def test_the_review_request_is_closed_and_keeps_only_a_keyed_preview(service_db):
    operator = await _operator()
    proposal = await _proposal(operator)
    digest = proposal["proposed_text_digest"]
    session = operator.session_id
    candidate = memory_candidate(APPLY, _review(proposal), owner_session_id=session)
    assert set(candidate) == {"schema_version", "method", "proposal_id", "action", "expected_revision",
                              "expected_task_revision", "expected_goal_revision", "decision_effect",
                              "corrects_memory_id", "preferred_capability_id", "preview_mac"}
    # The unkeyed preview digest never enters the candidate; its MAC is bound to the Root.
    assert digest not in json.dumps(candidate)
    assert candidate["preview_mac"] == memory_mutations.preview_mac(
        memory_mutations.mutation_key(), proposal_id=proposal["proposal_id"], revision=proposal["revision"],
        preview_text_digest=digest, owner_session_id=session)
    assert memory_candidate(APPLY, _review(proposal), owner_session_id="other-root")["preview_mac"] != \
        candidate["preview_mac"]
    cases = [
        (_review(proposal, expected_preview_text_digest=None), "native_memory_preview_digest_required"),
        (_review(proposal, expected_preview_text_digest=""), "native_memory_preview_digest_required"),
        (_review(proposal, action="edit_accept"), "native_memory_review_action_unsupported"),
        (_review(proposal, action="rollback"), "native_memory_review_action_unsupported"),
        (_review(proposal, action="recover"), "native_memory_review_action_unsupported"),
        (_review(proposal, action="delete"), "native_memory_request_invalid"),
        (_review(proposal, edited_text="changed"), "native_memory_request_invalid"),
        (_review(proposal, reason="free text"), "native_memory_request_invalid"),
        (_review(proposal, expected_preview_text_digest="not-a-digest"), "native_memory_request_invalid"),
        (_review(proposal, expected_revision=True), "native_memory_candidate_invalid"),
        (_review(proposal, decision_effect="auto_apply"), "native_memory_candidate_invalid"),
        (_review(proposal, "reject", corrects_memory_id="m"), "native_memory_correction_target_requires_accept"),
        (_review(proposal, "reject", decision_effect="none"), "native_memory_request_invalid"),
    ]
    for request, reason in cases:
        with pytest.raises(NativeServiceBlocked) as denied:
            memory_candidate(APPLY, request, owner_session_id=session)
        assert denied.value.reason_code == reason, request
    with pytest.raises(NativeServiceBlocked) as rootless:
        memory_candidate(APPLY, _review(proposal))
    assert rootless.value.reason_code == "native_memory_request_invalid"
    # The cockpit-only actions are refused before any job exists.
    with pytest.raises(NativeServiceBlocked) as unsupported:
        await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal, action="edit_accept"),
                                      idempotency_key="edit-accept")
    assert unsupported.value.reason_code == "native_memory_review_action_unsupported"
    assert await _memory_run("edit-accept") is None
    await _assert_unreviewed(proposal)


@pytest.mark.asyncio
async def test_an_unavailable_mutation_key_refuses_before_admission(service_db, monkeypatch):
    from src.vault import crypto
    operator = await _operator()
    proposal = await _proposal(operator)

    def unavailable():
        raise RuntimeError("vault key unavailable")
    monkeypatch.setattr(crypto, "vault_key_material", unavailable)
    with pytest.raises(NativeServiceBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                      idempotency_key="no-key")
    assert denied.value.reason_code == "native_memory_mutation_key_unavailable"
    assert await _memory_run("no-key") is None
    await _assert_unreviewed(proposal)


@pytest.mark.asyncio
@pytest.mark.parametrize("case,reason", [
    ("stale_revision", "native_memory_stale_proposal_revision"),
    ("stale_task", "native_memory_stale_task_revision"),
    ("stale_goal", "native_memory_stale_goal_revision"),
    ("changed_preview", "native_memory_stale_preview_digest"),
    ("foreign_root", "native_memory_proposal_owner_mismatch"),
    ("not_proposed", "native_memory_proposal_not_accepting"),
    ("unseen_correction", "native_memory_correction_target_unseen"),
    ("specialised", "native_memory_procedure_preference_requires_specialized_review"),
])
async def test_admission_rechecks_the_reviewed_proposal(service_db, case, reason):
    operator = await _operator()
    proposal = await _proposal(operator)
    request, admitting = _review(proposal), operator
    if case == "stale_revision":
        request["expected_revision"] += 1
    elif case == "stale_task":
        request["expected_task_revision"] += 1
    elif case == "stale_goal":
        request["expected_goal_revision"] += 1
    elif case == "changed_preview":
        request["expected_preview_text_digest"] = "f" * 64
    elif case == "foreign_root":
        admitting = await _operator()
    else:
        values = {"not_proposed": {"status": MemoryProposalStatus.blocked},
                  "unseen_correction": {"corrects_memory_id": "carried-target"},
                  "specialised": {"schema_version": "procedure_recommendation.v1"}}[case]
        async with get_session() as db:
            await db.execute(update(MemoryProposal).where(
                MemoryProposal.proposal_id == proposal["proposal_id"]).values(**values))
    candidate = memory_candidate(APPLY, request, owner_session_id=admitting.session_id)
    with pytest.raises(NativeServiceBlocked) as denied:
        await admit_service_job(operator=admitting, origin_method=APPLY, native_branch="base", candidate=candidate,
                                idempotency_key="row-" + case, reviewed_composition=None,
                                jobs=DurableJobRepository())
    assert denied.value.reason_code == reason
    assert await _memory_run("row-" + case) is None
    row = await _proposal_row(proposal["proposal_id"])
    assert row.accepted_memory_id is None and await _review_events(proposal["proposal_id"]) == []


# ------------------------------------------------------------------ journeys (real child)

@pytest.mark.asyncio
async def test_accept_journey_seals_receipt_and_the_cores_audit_in_one_crossing(native_live_host, monkeypatch):
    host, jobs, calls = native_live_host
    broker = use_inference_broker(monkeypatch, _NoInference())
    operator = await _operator()
    proposal = await _proposal(operator)
    start = len(calls)

    value = await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                          idempotency_key="accept-1", host=host, jobs=jobs)

    job = value["job"]
    row = await _proposal_row(proposal["proposal_id"])
    [audit] = await _review_events(proposal["proposal_id"])
    # One crossing, carrying only the job reference.
    assert [call["method"] for call in calls[start:]] == [APPLY]
    assert calls[start]["payload"] == {"review_ref": job["job_id"]}
    assert value["result"] == {"status": "succeeded", "memory_status": "reviewed_update",
                               "value": {"record_ref": row.accepted_memory_id, "receipt_ref": audit.id}}
    assert value["effect_committed"] is True and value["replayed"] is False
    assert "derived_vector_purge" not in value
    # The canonical accept, by the M5 core, with its own audit row.
    assert row.status is MemoryProposalStatus.accepted and row.revision == proposal["revision"] + 1
    assert row.accepted_by_principal_id == operator.principal.principal_id
    assert row.decision_effect is MemoryProposalDecisionEffect.require_operator_confirmation
    async with get_session() as db:
        memory = await db.get(Memory, row.accepted_memory_id)
    assert memory is not None and memory.source_session_id == operator.session_id
    assert memory.status is MemoryStatus.active and memory.content == REVIEW_TEXT
    assert audit.event_type == "memory_learning_accepted" and audit.session_id == operator.session_id
    assert json.loads(audit.details_json)["accepted_memory_id"] == row.accepted_memory_id
    # Sealed result, checkpoint receipt, resolved readback receipt and terminal result.
    assert job["status"] == "succeeded"
    async with get_session() as db:
        run = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == job["job_id"]))).scalar_one()
    assert run.job_kind == MEMORY_JOB_KIND and run.max_attempts == 1
    sealed = json.loads(run.checkpoint_context_json)["result"]
    assert sealed["projection"] == value["result"]["value"]
    assert sealed["result_digest"] == memory_mutations._digest(value["result"])
    assert sealed["outcome"] == value["outcome"]
    assert value["outcome"]["status"] == "accepted" and value["outcome"]["blocked"] is None
    assert value["outcome"]["audit_event_id"] == audit.id
    assert job["result"]["digest"] == job_digest({
        "method": APPLY, "memory_status": "reviewed_update", "sealed_result_digest": sealed["result_digest"],
        "effect_committed": True, "inference": "none"})
    receipts = [item for item in job["checkpoints"] if item["checkpoint_id"] == RESULT_CHECKPOINT]
    assert len(receipts) == 1 and receipts[0]["payload"] == {
        "method": APPLY, "result_digest": sealed["result_digest"], "effect_committed": True, "inference": "none"}
    [readback] = json.loads(run.effect_receipts_json)
    assert readback["receipt_kind"] == "readback" and readback["reconciled"] is True
    assert readback["target_path"] == "memory-proposal:" + proposal["proposal_id"]
    # No reviewed text and no unkeyed preview or binding digest rests in the job.
    job_text = _job_text(run, job)
    assert PRIVATE_MARK not in job_text
    assert proposal["proposed_text_digest"] not in job_text and row.acceptance_binding_digest not in job_text
    assert broker.contacted == []

    # An exact retry reuses the job and never re-executes.
    retry = await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                          idempotency_key="accept-1", host=host, jobs=jobs)
    assert retry["replayed"] is True and retry["effect_committed"] is True and len(calls) == start + 1
    # A new job for the same review is stale at admission: nothing is applied twice.
    with pytest.raises(NativeServiceBlocked) as again:
        await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                      idempotency_key="accept-2", host=host, jobs=jobs)
    assert again.value.reason_code == "native_memory_proposal_not_accepting"
    assert len(await _review_events(proposal["proposal_id"])) == 1


@pytest.mark.asyncio
async def test_reject_journey_records_the_rejection_at_the_sealed_revision(native_live_host):
    host, jobs, calls = native_live_host
    operator = await _operator()
    proposal = await _proposal(operator)
    value = await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal, "reject"),
                                          idempotency_key="reject-1", host=host, jobs=jobs)
    row = await _proposal_row(proposal["proposal_id"])
    [audit] = await _review_events(proposal["proposal_id"])
    assert value["job"]["status"] == "succeeded" and value["effect_committed"] is True
    assert value["result"]["value"] == {"record_ref": proposal["proposal_id"], "receipt_ref": audit.id}
    assert row.status is MemoryProposalStatus.rejected and row.reason_code == "operator_rejected"
    assert row.revision == proposal["revision"] + 1 == value["outcome"]["revision"]
    assert row.rejected_by_session_id == operator.session_id and row.accepted_memory_id is None
    assert audit.event_type == "memory_learning_rejected"
    assert value["outcome"]["binding_mac"] is None


@pytest.mark.asyncio
async def test_the_core_runs_under_the_writer_lock_on_the_callbacks_one_session(native_live_host, service_db, monkeypatch):
    """The ``*_in_session`` contract: the caller holds SQLite's writer lock and the
    core opens no second session (the #1276 self-lock). The lock is probed from a
    separate connection while the core runs; checkouts are counted for the
    callback's own task."""
    host, jobs, _ = native_live_host
    operator = await _operator()
    proposal = await _proposal(operator)
    async with get_session() as db:
        sync_engine = db.get_bind()
    window = {"task": None, "checkouts": 0, "callbacks": 0, "writer_held": None}

    def checkout(*_args):
        if window["task"] is not None and asyncio.current_task() is window["task"]:
            window["checkouts"] += 1
    real_dispatch = memory_mutations.dispatch_memory_mutation
    real_core = m5.apply_memory_proposal_action_in_session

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
    monkeypatch.setattr(m5, "apply_memory_proposal_action_in_session", probed_core)
    event.listen(sync_engine, "checkout", checkout)
    try:
        value = await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                              idempotency_key="one-session", host=host, jobs=jobs)
    finally:
        event.remove(sync_engine, "checkout", checkout)
    assert value["job"]["status"] == "succeeded"
    assert window == {"task": None, "checkouts": 1, "callbacks": 1, "writer_held": True}


# ------------------------------------------------------------------ changes after admission

@pytest.mark.asyncio
@pytest.mark.parametrize("case,reason", [
    ("preview", "native_memory_proposal_changed"),
    ("revision", "native_memory_proposal_changed"),
    ("task", "native_memory_stale_task_revision"),
    ("goal", "native_memory_stale_goal_revision"),
    ("key", "native_memory_mutation_key_unavailable"),
])
async def test_a_change_after_admission_applies_nothing(native_live_host, monkeypatch, case, reason):
    from src.vault import crypto
    host, jobs, _ = native_live_host
    operator = await _operator()
    proposal = await _proposal(operator)
    real = host.request_service

    async def change_then_cross(method, payload, *, original_scope):
        async with get_session() as db:
            if case == "preview":
                await db.execute(update(MemoryProposal).where(MemoryProposal.proposal_id == proposal["proposal_id"])
                                 .values(preview_text_digest="e" * 64))
            elif case == "revision":
                await db.execute(update(MemoryProposal).where(MemoryProposal.proposal_id == proposal["proposal_id"])
                                 .values(revision=MemoryProposal.revision + 1))
            elif case == "task":
                await db.execute(update(WorkBoardTask).where(WorkBoardTask.task_id == "s3-task")
                                 .values(task_revision=WorkBoardTask.task_revision + 1))
            elif case == "goal":
                await db.execute(update(Goal).where(Goal.id == "s3-goal").values(revision=Goal.revision + 1))
        if case == "key":
            def unavailable():
                raise RuntimeError("vault key unavailable")
            monkeypatch.setattr(crypto, "vault_key_material", unavailable)
        return await real(method, payload, original_scope=original_scope)
    host.request_service = change_then_cross
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                      idempotency_key="changed-" + case, host=host, jobs=jobs)
    assert denied.value.reason_code == reason and denied.value.effect_committed is False
    run = await _memory_run("changed-" + case)
    assert run.status == "blocked" and json.loads(run.checkpoint_context_json)["result"] is None
    row = await _proposal_row(proposal["proposal_id"])
    assert row.status is MemoryProposalStatus.proposed and row.accepted_memory_id is None
    assert await _review_events(proposal["proposal_id"]) == []


@pytest.mark.asyncio
async def test_a_journal_outage_commits_the_recorded_block_and_seals_it(native_live_host, monkeypatch):
    from src.extensions.capability_execution import CapabilityJournalError
    from src.memory import repository as memory_repository_module
    host, jobs, _ = native_live_host
    operator = await _operator()
    proposal = await _proposal(operator)

    def missing_key():
        raise CapabilityJournalError("execution journal MAC key unavailable")
    monkeypatch.setattr(memory_repository_module, "_effect_mac_key", missing_key)
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                      idempotency_key="outage", host=host, jobs=jobs)
    assert denied.value.reason_code == "native_memory_accepted_binding_unavailable"
    # The owner's recovery state is committed, so the effect is reported committed.
    assert denied.value.effect_committed is True
    row = await _proposal_row(proposal["proposal_id"])
    assert row.status is MemoryProposalStatus.blocked and row.reason_code == "accepted_binding_unavailable"
    assert row.recovery_action == "verify_source_and_reaccept" and row.accepted_memory_id is None
    run = await _memory_run("outage")
    assert run.status == "blocked" and run.failure_reason == "native_memory_accepted_binding_unavailable"
    sealed = json.loads(run.checkpoint_context_json)["result"]
    assert sealed["projection"] is None
    assert sealed["outcome"]["blocked"] == "native_memory_accepted_binding_unavailable"
    assert sealed["result_digest"] == memory_mutations._digest(
        {"status": "blocked", "reason_code": "native_memory_accepted_binding_unavailable",
         "memory_status": "no_learning"})
    # A blocked job never claims a readback.
    assert json.loads(run.effect_receipts_json or "[]") == []
    retry = await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                          idempotency_key="outage", host=host, jobs=jobs)
    assert retry["replayed"] is True and retry["effect_committed"] is True


@pytest.mark.asyncio
async def test_an_apply_held_while_its_correction_target_is_forgotten_is_refused(native_live_host, monkeypatch):
    from src.memory.control import forget_memory
    host, jobs, _ = native_live_host
    operator = await _operator()
    proposal = await _proposal(operator)
    async with get_session() as db:
        db.add(Memory(id="prior-memory", content="Prior operator-reviewed preference", kind=MemoryKind.fact,
                      status=MemoryStatus.active, source_session_id=operator.session_id,
                      scope_key="prior-memory-scope", metadata_json="{}"))
    arrived, release = asyncio.Event(), asyncio.Event()
    real = memory_mutations.dispatch_memory_mutation

    async def held(*args, **kwargs):
        # Held before the callback takes the writer, so the forget can commit.
        arrived.set()
        await release.wait()
        return await real(*args, **kwargs)
    monkeypatch.setattr(memory_mutations, "dispatch_memory_mutation", held)
    applying = asyncio.ensure_future(execute_memory_mutation(
        operator=operator, method=APPLY, request=_review(proposal, corrects_memory_id="prior-memory"),
        idempotency_key="held-apply", host=host, jobs=jobs))
    try:
        await within(arrived.wait(), what="the apply callback arriving and held")
        await forget_memory(memory_id="prior-memory", mode="archive")
        release.set()
        with pytest.raises(MemoryMutationBlocked) as denied:
            await within(applying, what="the held apply completing")
    finally:
        release.set()
        if not applying.done():
            applying.cancel()
        with suppress(asyncio.CancelledError, MemoryMutationBlocked):
            await applying
    assert denied.value.reason_code == "native_memory_correction_target_unavailable"
    assert denied.value.effect_committed is False
    await _assert_unreviewed(proposal)
    async with get_session() as db:
        prior = await db.get(Memory, "prior-memory", populate_existing=True)
    assert prior.status is MemoryStatus.archived


@pytest.mark.asyncio
async def test_a_root_revoked_after_commit_still_completes_the_committed_review(native_live_host):
    host, jobs, _ = native_live_host
    operator = await _operator()
    proposal = await _proposal(operator)
    real = host.request_service

    async def revoke_after(method, payload, *, original_scope):
        result = await real(method, payload, original_scope=original_scope)
        async with get_session() as db:
            await db.execute(update(OperatorSession).where(OperatorSession.id == operator.session_id)
                             .values(revoked_at=_now()))
        return result
    host.request_service = revoke_after
    value = await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                          idempotency_key="revoked-after", host=host, jobs=jobs)
    assert value["job"]["status"] == "succeeded" and value["effect_committed"] is True


@pytest.mark.asyncio
async def test_a_readback_mismatch_blocks_completion_and_reports_the_committed_review(native_live_host):
    host, jobs, _ = native_live_host
    operator = await _operator()
    proposal = await _proposal(operator)
    real = host.request_service

    async def roll_back_after(method, payload, *, original_scope):
        result = await real(method, payload, original_scope=original_scope)
        async with get_session() as db:
            await db.execute(update(MemoryProposal).where(MemoryProposal.proposal_id == proposal["proposal_id"])
                             .values(status=MemoryProposalStatus.rolled_back))
        return result
    host.request_service = roll_back_after
    with pytest.raises(MemoryMutationBlocked) as denied:
        await execute_memory_mutation(operator=operator, method=APPLY, request=_review(proposal),
                                      idempotency_key="readback", host=host, jobs=jobs)
    assert denied.value.reason_code == "native_memory_readback_mismatch"
    assert denied.value.effect_committed is True
    assert (await _memory_run("readback")).status == "blocked"

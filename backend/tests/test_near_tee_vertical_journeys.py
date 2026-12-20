"""ADR-035 #1159: Work and guardian verticals on the NEAR TEE text slot.

OpenRouter stays retired (no legacy marker). Each journey drives one vertical
family through its real owner to its model step on a ready NEAR TEE text slot
and proves:

- the model step reaches the intercepted NEAR gateway with the request
  contract (canonical model id, ``x-no-aliasing: true``, bearer NEAR key,
  identity encoding, the vertical's request shape);
- accounting settles from NEAR ``/v1/billing/costs`` inside the lease (the
  NEAR billing cost, never an OpenRouter usage field);
- the vertical's durable outcome is adopted;
- zero OpenRouter contact: the fixture refuses every other host and the real
  sync/async transports and litellm are backstopped.

No live, paid or catalog network call: every request is intercepted.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from config.settings import settings
from src.model_fabric import retirement
from tests.near_tee_support import (
    NEAR_TEE_TEXT_MODEL,
    assert_external_route_receipt,
    NEAR_TEE_VERTICAL_KEY,
    near_inference_requests,
    near_settled_rows,
    prepare_near_tee_vertical,
)
from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_general_task_planner import descriptor, forbid_external_inference  # noqa: F401
from tests.test_general_task_planner import task_input as _legacy_task_input
from tests.support.brokers import use_inference_broker


NEAR_COST_MICROUSD = 1500  # the fixture's 1_500_000 nano-USD billing record


def task_input(**changes):
    """The planner fixture input with a ceiling above the NEAR slot reserve."""
    from src.work_board.contracts import TaskLimits
    return _legacy_task_input(**{"limits": TaskLimits(max_cost_microusd=50_000), **changes})


@pytest.fixture(autouse=True)
def isolated_broker(monkeypatch):
    """A fresh durable broker per journey; an Unknown lease never leaks."""
    from src import llm_runtime
    from src.model_fabric import execution, remote_inference_admission
    broker = remote_inference_admission.RemoteInferenceAdmissionBroker(durable_accounting=True)
    use_inference_broker(monkeypatch, broker)
    return broker


def assert_near_contract(requests, *, expected_paths=("/v1/chat/completions", "/v1/billing/costs")):
    """The NEAR request contract on every inference and billing request."""
    assert [request.url.raw_path.decode() for request in requests] == list(expected_paths)
    for request in requests:
        assert request.url.host == "cloud-api.near.ai"
        assert request.headers["x-no-aliasing"] == "true"
        assert request.headers["authorization"] == f"Bearer {NEAR_TEE_VERTICAL_KEY}"
        assert request.headers["accept-encoding"] == "identity"
    body = json.loads(requests[0].content)
    assert body["model"] == NEAR_TEE_TEXT_MODEL and body["stream"] is False and body["n"] == 1
    return body


async def operator_owner(monkeypatch, secret="near-vertical-auth"):
    from src.auth.service import create_session
    from src.work_board.contracts import WorkBoardOwner
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", secret)
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    _token, operator = await create_session()
    return operator, WorkBoardOwner(principal_id=operator.principal.principal_id, session_id=operator.session_id)


# ── General task / repository work / specialist: the shared planner ──


async def _planner_world(accounting_db, monkeypatch, **near_options):
    from src.db.models import Goal, GoalLevel, GoalStatus
    from src.workflows.job_runtime import DurableJobRepository
    operator, owner = await operator_owner(monkeypatch)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs, **near_options)
    async with accounting_db[2]() as db:
        db.add(Goal(id="goal:fixture", title="Disposable planning goal", level=GoalLevel.daily,
            status=GoalStatus.active, revision=1, owner_principal_id=owner.principal_id,
            owner_session_id=owner.session_id))
        await db.commit()
    assert retirement.openrouter_retired() is True
    assert retirement.inactive_route_reason("general_task_planner") is None
    return jobs, owner, near


PLAN = {"schema_version": 1, "revision": 1, "steps": [{"step_id": "read", "tool_id": "fixture.read",
    "input": {"path": "notes.txt"}, "depends_on": [], "output_contract": {"type": "string"}}]}


@pytest.mark.asyncio
async def test_general_task_planning_reaches_near_and_settles_from_near_billing(accounting_db, monkeypatch):
    from src.db.models import WorkBoardTask, WorkflowRunState
    from src.work_board.contracts import TaskProposalGroupV1
    from src.work_board.general_task_planner import GeneralTaskPlanner
    from src.work_board.general_task_proposal import group_entry, proposal_provenance
    from src.work_board.repository import BoardError
    jobs, owner, near = await _planner_world(accounting_db, monkeypatch)
    near.answer = {"role": "assistant", "content": json.dumps(PLAN),
        "reasoning_content": "PRIVATE-REASONING-MUST-NOT-LEAK"}
    async with accounting_db[2]() as db:
        plan = await GeneralTaskPlanner().propose(db, owner, task_input(), [descriptor()], 1, "intent")
    assert plan.steps[0].tool_id == "fixture.read"
    body = assert_near_contract(near_inference_requests(near))
    assert body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] == 1024  # the slot's output bound caps the planner's 4096
    assert body["messages"][0]["role"] == "system" and "PlanSpec" in body["messages"][0]["content"]
    # Private evidence identity never leaves; only the public planning envelope does.
    assert "private/evidence" not in requests_text(near) and "secret-ref" not in requests_text(near)
    snapshot = await jobs.inference_accounting_snapshot()
    rows = near_settled_rows(snapshot, "general_task_planner")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "near_tee.text"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD and snapshot["unpriced_requests"] == 0
    # The durable group/provenance contract is unchanged on NEAR.
    group = TaskProposalGroupV1.model_validate(group_entry(rows[0])["group"])
    assert proposal_provenance(rows[0], group).reservation_sequence == rows[0]["sequence"]
    async with accounting_db[2]() as db:
        assert list((await db.execute(select(WorkBoardTask))).scalars()) == []
        roots = list((await db.execute(select(WorkflowRunState))).scalars())
    assert [(root.job_kind, root.status) for root in roots] == [("model_inference_ephemeral_v1", "succeeded")]
    # A replay cannot renew the contacted operation.
    with pytest.raises(BoardError, match="Original planning operation exists"):
        async with accounting_db[2]() as db:
            await GeneralTaskPlanner().propose(db, owner, task_input(), [descriptor()], 1, "intent")
    assert len(near_inference_requests(near)) == 2


def requests_text(near):
    return "".join(request.content.decode("utf-8", "replace") for request in near.requests)


@pytest.mark.asyncio
async def test_general_task_planning_near_echo_mismatch_settles_and_adopts_nothing(accounting_db, monkeypatch):
    from src.work_board.general_task_planner import GeneralTaskPlanner
    from src.work_board.repository import BoardError
    jobs, owner, near = await _planner_world(accounting_db, monkeypatch)
    near.answer = {"role": "assistant", "content": json.dumps(PLAN)}
    near.echo_model = "Qwen/Qwen3-30B-A3B-Instruct-2507"
    with pytest.raises(BoardError) as failed:
        async with accounting_db[2]() as db:
            await GeneralTaskPlanner().propose(db, owner, task_input(), [descriptor()], 1, "intent")
    assert failed.value.code == "general_task_planning_output_not_adopted"
    assert failed.value.extra["reason_code"] == "near_tee_model_mismatch"
    snapshot = await jobs.inference_accounting_snapshot()
    rows = near_settled_rows(snapshot, "general_task_planner")
    # Contact happened: the known NEAR cost settled and the lane is free.
    assert len(rows) == 1 and rows[0]["state"] == "settled"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD and snapshot["unpriced_requests"] == 0


@pytest.mark.asyncio
async def test_general_task_planning_without_structured_output_proof_is_sealed_precontact(accounting_db,
        monkeypatch):
    from src.db.models import WorkflowRunState
    from src.work_board.general_task_planner import GeneralTaskPlanner
    from src.work_board.repository import BoardError
    jobs, owner, near = await _planner_world(accounting_db, monkeypatch, capabilities=("text",))
    with pytest.raises(BoardError) as denied:
        async with accounting_db[2]() as db:
            await GeneralTaskPlanner().propose(db, owner, task_input(), [descriptor()], 1, "intent")
    assert denied.value.code == "general_task_planning_route_denied"
    assert denied.value.extra["reason_code"] == "proof_missing:structured_output"
    assert near_inference_requests(near) == []
    assert (await jobs.inference_accounting_snapshot())["operations"] == []
    async with accounting_db[2]() as db:
        assert list((await db.execute(select(WorkflowRunState))).scalars()) == []


@pytest.mark.asyncio
async def test_general_task_planning_missing_near_billing_is_unpriced_and_adopted(accounting_db,
        monkeypatch, isolated_broker):
    """#1284: no NEAR billing record means "not priced yet": the plan is
    adopted, the row is unknown and the lane is free for the next request."""
    from src.work_board.general_task_planner import GeneralTaskPlanner
    jobs, owner, near = await _planner_world(accounting_db, monkeypatch)
    near.answer = {"role": "assistant", "content": json.dumps(PLAN)}
    near.billing_missing = True
    async with accounting_db[2]() as db:
        plan = await GeneralTaskPlanner().propose(db, owner, task_input(), [descriptor()], 1, "intent")
    assert plan.steps[0].tool_id == "fixture.read"
    snapshot = await jobs.inference_accounting_snapshot()
    rows = near_settled_rows(snapshot, "general_task_planner")
    assert len(rows) == 1 and rows[0]["state"] == "unknown" and rows[0]["actual_cost_microusd"] is None
    assert snapshot["unpriced_requests"] == 1
    assert (await jobs.get_job(rows[0]["job_id"]))["status"] == "succeeded"
    await assert_unpriced_answer_frees_lane(snapshot, isolated_broker, "general_task_planner")


# ── Work Board card proposals (triage) ───────────────────────────


def specify_answer():
    """A valid one-card Specify answer whose typed input exists in the workspace."""
    import hashlib
    import os
    from pathlib import Path
    from src.work_board.dispatcher import GOAL_SNAPSHOT_CAPABILITY, REGISTERED_CAPABILITIES
    from src.work_board import triage as triage_service
    raw = json.dumps({"schema_version": 1, "capability_id": GOAL_SNAPSHOT_CAPABILITY,
        "input": {"file_path": "artifacts/specified.md"}}, sort_keys=True, separators=(",", ":")).encode()
    input_path = Path(settings.workspace_dir) / "inputs" / "specified.json"
    input_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(settings.workspace_dir, 0o700)
    input_path.write_bytes(raw)
    answer = {"title": "Specified operator task", "body": "A complete bounded execution specification.",
        "capability_id": GOAL_SNAPSHOT_CAPABILITY,
        "capability_version": REGISTERED_CAPABILITIES[GOAL_SNAPSHOT_CAPABILITY].version,
        "typed_input_ref": "workspace-json:inputs/specified.json",
        "typed_input_digest": hashlib.sha256(raw).hexdigest(),
        "executor_id": triage_service.registered_executor_id(GOAL_SNAPSHOT_CAPABILITY)}
    return answer


async def _card_proposal_world(accounting_db, monkeypatch, *, key="card-near", **near_options):
    from src.db.models import WorkBoardStatus
    from src.work_board.contracts import WorkBoardTaskCreate
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_work_board_m6_provider_free_journey import _goal

    sessions = accounting_db[2].accounting_sessions
    operator, owner = await operator_owner(monkeypatch)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs, **near_options)
    assert retirement.inactive_route_reason("work_board_proposal") is None
    goal = _goal("goal-card-near", "Specify a card on NEAR TEE")
    goal.owner_principal_id, goal.owner_session_id = owner.principal_id, owner.session_id
    async with sessions() as db:
        db.add(goal)
    async with sessions() as db:
        created = await WorkBoardRepository().create_task(db, owner, WorkBoardTaskCreate(
            title="Card awaiting a specification", goal_id=goal.id, goal_revision=1,
            status=WorkBoardStatus.triage, idempotency_key=key))
        task = created.task
    answer = specify_answer()
    near.answer = {"role": "assistant", "content": json.dumps(answer)}
    return sessions, jobs, operator, owner, task, near


@pytest.mark.asyncio
async def test_work_board_card_proposal_reaches_near_and_settles_from_near_billing(accounting_db, monkeypatch):
    from src.db.models import WorkBoardProposal, WorkBoardStatus, WorkBoardTask, WorkflowRunState
    from src.work_board.contracts import WorkBoardProposalRequest
    from src.work_board import triage as triage_service
    sessions, jobs, operator, owner, task, near = await _card_proposal_world(accounting_db, monkeypatch)
    request = WorkBoardProposalRequest(expected_revision=task.task_revision, idempotency_key="near-specify")
    result = await triage_service.create_proposal(owner, task.task_id, kind="specify", request=request,
        operator=operator)
    assert result["status"] == "proposed", result
    assert result["provider_contact_state"] == "succeeded"
    assert result["proposed_tasks"][0]["title"] == "Specified operator task"
    body = assert_near_contract(near_inference_requests(near))
    assert body["max_tokens"] == 1024 and body["messages"][0]["role"] == "system"
    assert "Seraph work-board proposal" in body["messages"][0]["content"]
    assert json.loads(body["messages"][1]["content"])["kind"] == "specify"
    snapshot = await jobs.inference_accounting_snapshot()
    rows = near_settled_rows(snapshot, "work_board_proposal")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "near_tee.text"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD and snapshot["unpriced_requests"] == 0
    await assert_external_route_receipt("work_board_proposal", "interactive")  # #1111
    async with sessions() as db:
        proposal = (await db.execute(select(WorkBoardProposal))).scalar_one()
        cards = list((await db.execute(select(WorkBoardTask))).scalars())
        runs = list((await db.execute(select(WorkflowRunState))).scalars())
    # The durable proposal job is bound to the NEAR slot contract and succeeded.
    assert proposal.capability_version == retirement_near_contract()
    assert proposal.provider_contact_started is True and proposal.status == "proposed"
    assert [(run.job_kind, run.status) for run in runs] == [("work_board_proposal", "succeeded")]
    assert rows[0]["job_id"] == proposal.admission_job_id
    # Advisory only: the parent card is unchanged until explicit acceptance.
    assert [(card.task_id, card.status) for card in cards] == [(task.task_id, WorkBoardStatus.triage)]
    # The idempotent replay returns the same proposal without a second contact.
    replay = await triage_service.create_proposal(owner, task.task_id, kind="specify", request=request,
        operator=operator)
    assert replay["proposal_id"] == result["proposal_id"] and replay["status"] == "proposed"
    assert len(near_inference_requests(near)) == 2


@pytest.mark.asyncio
async def test_a_scheduled_proposal_accepted_through_specify_is_not_returned_to_triage(accounting_db, monkeypatch):
    from src.db.models import WorkBoardStatus, WorkBoardTask
    from src.work_board.contracts import WorkBoardProposalAccept, WorkBoardProposalRequest
    from src.work_board.repository import WorkBoardRepository
    from src.work_board import triage as triage_service
    sessions, _jobs, operator, owner, task, _near = await _card_proposal_world(accounting_db, monkeypatch)
    async with sessions() as db:
        (await db.scalar(select(WorkBoardTask).where(
            WorkBoardTask.task_id == task.task_id))).idempotency_scope = "calendar-observation"
        await db.commit()
    proposal = await triage_service.create_proposal(owner, task.task_id, kind="specify", operator=operator,
        request=WorkBoardProposalRequest(expected_revision=task.task_revision, idempotency_key="near-specify"))
    await triage_service.accept_proposal(owner, proposal["proposal_id"], WorkBoardProposalAccept(
        expected_parent_revision=task.task_revision,
        expected_proposal_revision=proposal["proposal_revision"]), operator=operator)
    accepted = await _task(sessions, task.task_id)
    assert accepted.status is WorkBoardStatus.todo
    async with sessions() as db:
        promoted = await WorkBoardRepository().promote_task_ready(db, task.task_id,
            expected_revision=accepted.task_revision, actor_principal_id="service:work-board")
        assert promoted is not None and promoted.task.status is WorkBoardStatus.ready


def retirement_near_contract():
    from src.model_fabric.near_tee_vertical import near_tee_vertical_route
    return near_tee_vertical_route("work_board_proposal").profile_contract_hash


@pytest.mark.asyncio
async def test_work_board_card_proposal_near_echo_mismatch_blocks_with_settled_cost(accounting_db, monkeypatch):
    from src.work_board.contracts import WorkBoardProposalRequest
    from src.work_board import triage as triage_service
    sessions, jobs, operator, owner, task, near = await _card_proposal_world(accounting_db, monkeypatch)
    near.echo_model = "Qwen/Qwen3-30B-A3B-Instruct-2507"
    result = await triage_service.create_proposal(owner, task.task_id, kind="specify",
        request=WorkBoardProposalRequest(expected_revision=task.task_revision, idempotency_key="near-echo"),
        operator=operator)
    assert result["status"] == "blocked" and result["blocked_reason"] == "near_tee_model_mismatch", result
    assert result["proposed_tasks"] == []
    rows = near_settled_rows(await jobs.inference_accounting_snapshot(), "work_board_proposal")
    assert len(rows) == 1 and rows[0]["state"] == "settled"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD


@pytest.mark.asyncio
async def test_work_board_card_proposal_missing_near_proof_is_sealed_precontact(accounting_db, monkeypatch):
    from src.db.models import WorkflowRunState
    from src.work_board.contracts import WorkBoardProposalRequest
    from src.work_board import triage as triage_service
    # The strategist route requires structured output; without its proof the
    # sealed precontact gate refuses before any job, reservation or contact.
    sessions, jobs, operator, owner, task, near = await _card_proposal_world(accounting_db, monkeypatch,
        capabilities=("text",))
    result = await triage_service.create_proposal(owner, task.task_id, kind="specify",
        request=WorkBoardProposalRequest(expected_revision=task.task_revision, idempotency_key="near-proof"),
        operator=operator)
    assert result["status"] == "blocked" and result["blocked_reason"] == "proof_missing:structured_output", result
    assert result["provider_contact_state"] == "not_started"
    assert near_inference_requests(near) == []
    assert (await jobs.inference_accounting_snapshot())["operations"] == []
    async with sessions() as db:
        assert list((await db.execute(select(WorkflowRunState))).scalars()) == []


# ── Guardian opportunity assessment ──────────────────────────────


from tests.test_work_board_m6_provider_free_journey import isolated_runtime  # noqa: E402,F401


async def _guardian_world(isolated_runtime, monkeypatch, tmp_path, *, plans_per_day=0):
    from pathlib import Path
    from src.guardian.opportunity_runtime import read_snapshot
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    from tests import test_guardian_opportunity_policy as policy_fixture
    if plans_per_day:
        # The reviewed policy also permits plan proposals for this Goal.
        original = policy_fixture.setup_policy

        async def setup_policy(runtime, **kwargs):
            sessions, goal, watch, request, body = await original(runtime, **kwargs)
            policy = body.policy.model_copy(update={"max_plan_proposals_per_utc_day": plans_per_day})
            return sessions, goal, watch, request, body.model_copy(update={"policy": policy})
        monkeypatch.setattr(policy_fixture, "setup_policy", setup_policy)
    sessions, goal, _watch, _request, row, packet = await policy_fixture.publish_source(isolated_runtime)
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(tmp_path / "guardian-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=Path(settings.workspace_dir)))
    offered = read_snapshot(packet.opportunity_snapshot_artifact_id, packet.opportunity_snapshot_sha256)
    return sessions, row, offered


def assessment_answer(offered):
    source = offered.sources[0]
    return {"role": "assistant", "content": json.dumps({"schema_version": "seraph.opportunity.assessment.v1",
        "relevance": 3, "confidence": "medium", "summary": "A relevant cited public release is available.",
        "reason": "The supplied public release changed and warrants an operator review.",
        "citations": [{"source_id": source.source_key, "start_line": 1,
            "end_line": len(source.excerpt.split("\n")), "span_sha256": source.excerpt_sha256}],
        "suggested_blueprint": "public-browser-check", "abstain_reason": None})}


@pytest.mark.asyncio
async def test_guardian_assessment_reaches_near_and_settles_from_near_billing(isolated_runtime, monkeypatch,
        tmp_path):
    from src.db.models import GuardianOpportunity
    from src.guardian import opportunity_runtime
    from src.workflows.job_runtime import DurableJobRepository
    sessions, row, offered = await _guardian_world(isolated_runtime, monkeypatch, tmp_path)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs)
    assert opportunity_runtime.assessment_route_block() is None
    near.answer = assessment_answer(offered)
    await opportunity_runtime.execute_assessment(row.id)
    async with sessions() as db:
        final = await db.get(GuardianOpportunity, row.id)
    assert final.status == "proposed", (final.status, final.reason_code)
    body = assert_near_contract(near_inference_requests(near))
    assert body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert "seraph.opportunity.assessment.v1" in body["messages"][0]["content"]
    rows = near_settled_rows(await jobs.inference_accounting_snapshot(), "guardian_opportunity_assessment")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "near_tee.text"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD and rows[0]["job_id"] == final.job_id
    receipt = await assert_external_route_receipt("guardian_opportunity_assessment", "background")  # #1111
    assert receipt.content_origins == (
        "canonical_memory",
        "external_untrusted",
        "seraph_control",
    )  # Goal, public snapshot, and finalized transport payload (bind_final_inference_payload)
    job = await jobs.get_job(final.job_id)
    # The broker's admission receipt is adopted into the assessment job, then
    # the verified assessment write.
    assert job["status"] == "succeeded" and [effect["effect_type"] for effect in job["effects"]] == [
        "remote_inference_admission", "workspace_write"]


@pytest.mark.asyncio
async def test_guardian_assessment_near_echo_mismatch_blocks_with_settled_cost(isolated_runtime, monkeypatch,
        tmp_path):
    from src.db.models import GuardianOpportunity
    from src.guardian import opportunity_runtime
    from src.workflows.job_runtime import DurableJobRepository
    sessions, row, offered = await _guardian_world(isolated_runtime, monkeypatch, tmp_path)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs)
    near.answer = assessment_answer(offered)
    near.echo_model = "Qwen/Qwen3-30B-A3B-Instruct-2507"
    await opportunity_runtime.execute_assessment(row.id)
    async with sessions() as db:
        final = await db.get(GuardianOpportunity, row.id)
    # Contact happened and its known NEAR cost settled: an honest block.
    assert (final.status, final.reason_code) == ("blocked", "near_tee_model_mismatch")
    rows = near_settled_rows(await jobs.inference_accounting_snapshot(), "guardian_opportunity_assessment")
    assert len(rows) == 1 and rows[0]["state"] == "settled"


@pytest.mark.asyncio
async def test_guardian_held_candidate_resumes_on_near_route_and_blocks_at_deadline(isolated_runtime,
        monkeypatch, tmp_path):
    """#1156 follow-up: a candidate held queued for a route block resumes once
    the NEAR TEE route exists; a held candidate still closes at its deadline."""
    import asyncio
    from datetime import datetime, timedelta, timezone
    from src.db.models import GuardianOpportunity
    from src.guardian import opportunity_runtime
    from src.workflows.job_runtime import DurableJobRepository
    sessions, row, offered = await _guardian_world(isolated_runtime, monkeypatch, tmp_path)
    # No provider: held queued with the visible reason, no durable job.
    tick = await opportunity_runtime.run_opportunity_tick()
    async with sessions() as db:
        held = await db.get(GuardianOpportunity, row.id)
    assert tick["started"] == 0
    assert (held.status, held.reason_code, held.job_id) == ("queued", retirement.NO_ACTIVE_PROVIDER_REASON, None)
    # A NEAR TEE route appears: the next tick starts the held candidate.
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs)
    near.answer = assessment_answer(offered)
    tick = await opportunity_runtime.run_opportunity_tick()
    assert tick["started"] == 1
    await asyncio.gather(*list(opportunity_runtime._executions.values()))
    async with sessions() as db:
        resumed = await db.get(GuardianOpportunity, row.id)
    assert resumed.status == "proposed", (resumed.status, resumed.reason_code)
    assert len(near_inference_requests(near)) == 2


@pytest.mark.asyncio
async def test_guardian_held_candidate_blocks_at_deadline_while_held(isolated_runtime, monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from src.db.models import GuardianOpportunity
    from src.guardian import opportunity_runtime
    sessions, row, _offered = await _guardian_world(isolated_runtime, monkeypatch, tmp_path)
    await opportunity_runtime.run_opportunity_tick()
    async with sessions() as db:
        held = await db.get(GuardianOpportunity, row.id)
        assert (held.status, held.reason_code) == ("queued", retirement.NO_ACTIVE_PROVIDER_REASON)
        held.assessment_deadline_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.add(held)
    tick = await opportunity_runtime.run_opportunity_tick()
    async with sessions() as db:
        closed = await db.get(GuardianOpportunity, row.id)
    assert tick["started"] == 0
    assert (closed.status, closed.reason_code, closed.job_id) == ("blocked", "assessment_deadline_expired", None)


async def _assessed_opportunity(isolated_runtime, monkeypatch, tmp_path):
    """A proposed opportunity assessed on NEAR, ready for plan generation."""
    from src.db.models import GuardianOpportunity
    from src.guardian import opportunity_runtime
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_work_board_m6_provider_free_journey import SESSION
    monkeypatch.setattr(settings, "browser_site_allowlist", "example.com")
    sessions, row, offered = await _guardian_world(isolated_runtime, monkeypatch, tmp_path, plans_per_day=1)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs)
    near.answer = assessment_answer(offered)
    await opportunity_runtime.execute_assessment(row.id)
    async with sessions() as db:
        opportunity = await db.get(GuardianOpportunity, row.id)
    assert opportunity.status == "proposed", (opportunity.status, opportunity.reason_code)
    from src.auth.service import authenticate_token
    # The isolated root's bearer: plan generation rechecks the exact token.
    operator = await authenticate_token("m6-provider-free-root", touch=False)
    assert operator.session_id == SESSION
    source = offered.sources[0]
    near.answer = {"role": "assistant", "content": json.dumps({"schema_version": "seraph.opportunity.plan.v1",
        "blueprint_id": "public-browser-check", "title": "Review the cited public release",
        "reason": "Read the bound public source and retain a local result.",
        "citations": [{"source_id": source.source_key, "start_line": 1,
            "end_line": len(source.excerpt.split("\n")), "span_sha256": source.excerpt_sha256}]})}
    request = {"expected_opportunity_revision": opportunity.revision,
        "expected_goal_revision": opportunity.goal_revision, "idempotency_key": "4d6f1f0e-5b7a-4c1e-9f1d-1159a0000001"}
    return sessions, jobs, near, operator, opportunity, request


@pytest.mark.asyncio
async def test_guardian_plan_generation_reaches_near_and_settles_from_near_billing(isolated_runtime, monkeypatch,
        tmp_path):
    from src.db.models import WorkBoardProposal
    from src.guardian import opportunity_plans
    sessions, jobs, near, operator, opportunity, request = await _assessed_opportunity(isolated_runtime,
        monkeypatch, tmp_path)
    result = await opportunity_plans.generate_plan(operator=operator, opportunity_id=opportunity.id, request=request)
    assert result["reason_code"] is None, result
    plan_requests = near_inference_requests(near)[2:]
    body = assert_near_contract(plan_requests)
    assert body["response_format"] == {"type": "json_object"} and body["max_tokens"] == 1024
    assert "seraph.opportunity.plan.v1" in body["messages"][0]["content"]
    async with sessions() as db:
        proposal = (await db.execute(select(WorkBoardProposal))).scalar_one()
    assert proposal.status == "proposed" and proposal.provider_contact_state == "succeeded", (
        proposal.status, proposal.provider_contact_state, proposal.proposal_json)
    assert json.loads(proposal.proposal_json)["blueprint_id"] == "public-browser-check"
    rows = [row for row in near_settled_rows(await jobs.inference_accounting_snapshot(), "work_board_proposal")
        if row["job_id"] == proposal.admission_job_id]
    assert len(rows) == 1 and rows[0]["state"] == "settled"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD
    assert (await jobs.get_job(proposal.admission_job_id))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_guardian_plan_route_denial_is_an_honest_block_not_outcome_unknown(isolated_runtime, monkeypatch,
        tmp_path):
    """#1156 open risk: a route denial before admission names its reason."""
    from src.db.models import WorkBoardProposal
    from src.guardian import opportunity_plans
    from src.model_fabric import caller_context
    from src.model_fabric.contracts import NoCompliantModelRouteError
    sessions, jobs, near, operator, opportunity, request = await _assessed_opportunity(isolated_runtime,
        monkeypatch, tmp_path)
    before = len(near.requests)

    def denied(*_args, **_kwargs):
        raise NoCompliantModelRouteError(("near_tee_receipt_stale",))
    monkeypatch.setattr(caller_context, "build_canonical_inference_context", denied)
    result = await opportunity_plans.generate_plan(operator=operator, opportunity_id=opportunity.id, request=request)
    async with sessions() as db:
        proposal = (await db.execute(select(WorkBoardProposal))).scalar_one()
    assert json.loads(proposal.proposal_json)["blocked_reason"] == "near_tee_receipt_stale", proposal.proposal_json
    assert proposal.provider_contact_started is False and len(near.requests) == before
    assert result["reason_code"] in (None, "near_tee_receipt_stale")


# ── Research dossier (two children, one public source) ───────────


class ResearchNearFixture:
    """The NEAR fixture plus the one named public source behind its pin."""

    def __new__(cls):
        from tests.test_near_tee_text_slot import NearFixture
        from tests.test_research_native_vertical import SOURCE_FIXTURE, SOURCE_HOST, SOURCE_PATH, SOURCE_PIN

        class _Fixture(NearFixture):
            def __init__(self):
                super().__init__()
                self.source_reads = []

            def handler(self, request):
                import httpx
                if request.url.host == SOURCE_PIN:
                    assert request.method == "GET" and request.url.path == SOURCE_PATH
                    assert request.headers["host"] == SOURCE_HOST
                    self.source_reads.append(str(request.url))
                    return httpx.Response(200, headers={"content-type": "text/plain;charset=utf-8"},
                        content=SOURCE_FIXTURE)
                if request.url.path == "/v1/chat/completions":
                    # Answer each perspective with exact citations of its quote.
                    supplied = json.loads(json.loads(request.content)["messages"][1]["content"])
                    source = supplied["untrusted_quoted_sources"][0]
                    self.answer = {"role": "assistant", "content": json.dumps({"schema_version": 1,
                        "perspective": supplied["perspective_instruction"],
                        "claims": [{"text": "The selected public text establishes this attributed evidence.",
                            "citations": [{key: source[key] for key in
                                ("source_id", "first_line", "last_line", "span_sha256")}]}],
                        "uncertainty": ["Mechanical citation validation does not establish semantic truth."],
                        "contradictions": [], "no_learning": True})}
                    self.body_id = "chatcmpl-research-" + str(len(self.requests))
                return super().handler(request)
        return _Fixture()


def install_research_source(monkeypatch):
    """The named public source resolves to its fixed pin (no live DNS).

    Both lookups are answered: the pinned transport's resolver and the site
    policy's ``resolve_dns`` preflight (#1496).
    """
    from src.browser import pinned_transport
    from tests.support.network import answer_dns
    from tests.test_research_native_vertical import SOURCE_HOST, SOURCE_PIN
    monkeypatch.setattr(settings, "browser_site_allowlist", SOURCE_HOST)
    answer_dns(monkeypatch, {SOURCE_HOST: SOURCE_PIN})

    def named_source_dns(host, port):
        assert host == SOURCE_HOST and port == 443
        return [SOURCE_PIN]
    monkeypatch.setattr(pinned_transport, "_blocking_default_resolver", named_source_dns)


@pytest.mark.asyncio
async def test_research_dossier_children_reach_near_and_settle_from_near_billing(accounting_db, monkeypatch):
    from src.db.models import WorkBoardStatus, WorkBoardTask, WorkflowRunState
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_vertical_no_provider_journeys import _seed_research, _todo_capability_task
    install_research_source(monkeypatch)
    sessions = accounting_db[2].accounting_sessions
    operator, owner = await operator_owner(monkeypatch)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs, capabilities=("text",),
        near=ResearchNearFixture())
    assert retirement.inactive_route_reason("readonly_research_child") is None
    goal_id, typed_input = await _seed_research(sessions, owner)
    task_id = await _todo_capability_task(sessions, owner, capability="work.research-dossier.v1",
        goal_id=goal_id, typed_input=typed_input, key="research-near")
    dispatcher = WorkBoardDispatcher(repository=WorkBoardRepository(), jobs=jobs, session_provider=sessions,
        runner_id="service:work-board")
    receipt = await dispatcher.run_pass()
    async with sessions() as db:
        task = (await db.execute(select(WorkBoardTask).where(WorkBoardTask.task_id == task_id))).scalar_one()
        runs = list((await db.execute(select(WorkflowRunState))).scalars())
    assert near.source_reads, "the public source was read through its pin"
    inference = near_inference_requests(near)
    assert inference, (receipt, task.status, task.block_reason)
    # Two perspectives: one NEAR completion + billing readback per child.
    assert_near_contract(inference[:2])
    assert [request.url.raw_path.decode() for request in inference] == [
        "/v1/chat/completions", "/v1/billing/costs"] * 2
    bodies = [json.loads(request.content) for request in inference[::2]]
    assert all(body["max_tokens"] == 1024 and "response_format" not in body for body in bodies)
    snapshot = await jobs.inference_accounting_snapshot()
    rows = near_settled_rows(snapshot, "readonly_research_child")
    assert len(rows) == 2 and {row["state"] for row in rows} == {"settled"}, rows
    assert all(row["profile_id"] == "near_tee.text" and row["actual_cost_microusd"] == NEAR_COST_MICROUSD
        for row in rows)
    assert snapshot["unpriced_requests"] == 0
    children = [run for run in runs if run.job_kind == "readonly_research_child"]
    parent = next(run for run in runs if run.job_kind == "research_dossier")
    # Each child's stored prompt digest is the canonical digest of the exact
    # NEAR body sent, and the reservation binds the same digest.
    from src.security.trust_contract import canonical_digest
    from src.workflows.job_runtime import _serialize
    from src.workflows.research_native import checkpoint
    sent = {canonical_digest(body) for body in bodies}
    ready = [checkpoint(_serialize(child), "research:prompt-ready") for child in children]
    assert {item["payload_digest"] for item in ready} == sent and len(sent) == 2
    assert {row["payload_digest"] for row in rows} == sent
    assert [run.status for run in children] == ["succeeded", "succeeded"], [(r.job_kind, r.status) for r in runs]
    assert parent.status == "succeeded", parent.status
    # The verified dossier is adopted and the card completes.
    assert receipt.get("completed", 0) == 1 and task.status is WorkBoardStatus.done, (receipt, task.status)


# ── Mail reply draft ─────────────────────────────────────────────


MAIL_OUTPUT = {"subject": "Re: Architecture review", "body": "Thanks — I will follow up next week.",
    "caveats": ["Review before sending."]}


async def _mail_world(accounting_db, monkeypatch, key):
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    from tests import test_mail_reply_vertical as mail
    monkeypatch.setattr(mail.vault_crypto, "_fernet", None)
    sessions = accounting_db[2].accounting_sessions
    await mail._seed(sessions, monkeypatch)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs)
    near.answer = {"role": "assistant", "content": json.dumps(MAIL_OUTPUT)}
    created = await mail.mail_api.create_reply_task(mail._request(mail._reply_body(key)))
    assert created.status_code == 201, created.body
    task_id = json.loads(created.body)["task_id"]

    class SourceAdapter:
        reads = 0

        def __init__(self, _connection, *, contact_observer=None, **_kwargs):
            self.contact_observer = contact_observer

        async def get_message_full(self, _provider_message_id):
            type(self).reads += 1
            if self.contact_observer:
                self.contact_observer()
            return mail._body(type(self).reads)
    monkeypatch.setattr("src.integrations.gmail_read.GoogleGmailReadonlyAdapter", SourceAdapter)
    dispatcher = WorkBoardDispatcher(repository=WorkBoardRepository(), jobs=jobs, session_provider=sessions,
        runner_id="service:work-board")
    return sessions, jobs, near, task_id, dispatcher, SourceAdapter


async def _task(sessions, task_id):
    from src.db.models import WorkBoardTask
    async with sessions() as db:
        return (await db.execute(select(WorkBoardTask).where(WorkBoardTask.task_id == task_id))).scalar_one()


@pytest.mark.asyncio
async def test_mail_reply_reaches_near_and_settles_from_near_billing(accounting_db, monkeypatch):
    from src.db.models import WorkBoardStatus
    sessions, jobs, near, task_id, dispatcher, SourceAdapter = await _mail_world(accounting_db, monkeypatch,
        "reply-near")
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert receipt["completed"] == 1 and task.status is WorkBoardStatus.done, (receipt, task.block_reason)
    assert SourceAdapter.reads == 2
    body = assert_near_contract(near_inference_requests(near))
    assert body["response_format"] == {"type": "json_object"}
    assert "Draft a safe email reply" in body["messages"][0]["content"]
    rows = near_settled_rows(await jobs.inference_accounting_snapshot(), "mail_reply_draft")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "near_tee.text"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD
    await assert_external_route_receipt("mail_reply_draft", "interactive")  # #1111
    job = await jobs.get_job(rows[0]["job_id"])
    assert job["job_kind"] == "mail_reply_draft" and job["status"] == "succeeded"


@pytest.mark.asyncio
async def test_mail_reply_truncated_near_answer_is_named_and_settled(accounting_db, monkeypatch):
    """A JSON draft cut at the slot's output bound is near_tee_output_truncated:
    contact happened, the NEAR cost settled, nothing is adopted."""
    from src.db.models import WorkBoardStatus
    sessions, jobs, near, task_id, dispatcher, _source = await _mail_world(accounting_db, monkeypatch,
        "reply-near-truncated")
    near.finish_reason = "length"
    near.answer = {"role": "assistant", "content": '{"subject": "Re: Archi'}
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    rows = near_settled_rows(await jobs.inference_accounting_snapshot(), "mail_reply_draft")
    assert len(rows) == 1 and rows[0]["state"] == "settled", rows
    assert task.status is WorkBoardStatus.blocked and task.block_reason == "near_tee_output_truncated"


@pytest.mark.asyncio
async def test_mail_reply_missing_near_billing_is_unpriced_and_adopted(accounting_db, monkeypatch,
        isolated_broker):
    """#1284: no NEAR billing record never withholds the draft."""
    from src.db.models import WorkBoardStatus
    sessions, jobs, near, task_id, dispatcher, _source = await _mail_world(accounting_db, monkeypatch,
        "reply-near-unknown")
    near.billing_missing = True
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert receipt["completed"] == 1 and task.status is WorkBoardStatus.done, (receipt, task.block_reason)
    await assert_unpriced_answer_frees_lane(await jobs.inference_accounting_snapshot(), isolated_broker,
        "mail_reply_draft")


@pytest.mark.asyncio
async def test_mail_reply_near_reservation_resumes_after_crash_before_contact(accounting_db, monkeypatch,
        isolated_broker):
    from datetime import datetime, timedelta, timezone
    from src.db.models import WorkBoardStatus, WorkflowRunState
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    sessions, jobs, near, task_id, dispatcher, SourceAdapter = await _mail_world(accounting_db, monkeypatch,
        "reply-near-crash")

    class WorkerCrash(BaseException):
        pass
    original_prepare = isolated_broker._prepare_accounting

    async def crash_after_reservation(request):
        await original_prepare(request)
        raise WorkerCrash()
    monkeypatch.setattr(isolated_broker, "_prepare_accounting", crash_after_reservation)
    with pytest.raises(WorkerCrash):
        await dispatcher.run_pass()
    before = (await DurableJobRepository().inference_accounting_snapshot())["operations"]
    assert len(before) == 1 and before[0]["state"] == "reserved" and before[0]["profile_id"] == "near_tee.text"
    assert near_inference_requests(near) == []
    async with sessions() as db:
        run = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == before[0]["job_id"]))).scalar_one()
        run.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await accounting_db[1].dispose()
    recovered = await DurableJobRepository().recover_stale_jobs()
    assert recovered[0]["status"] == "queued", recovered
    restarted = RemoteInferenceAdmissionBroker(durable_accounting=True)
    from src import llm_runtime
    from src.model_fabric import execution, remote_inference_admission
    use_inference_broker(monkeypatch, restarted)
    dispatcher = WorkBoardDispatcher(repository=WorkBoardRepository(), jobs=DurableJobRepository(),
        session_provider=sessions, runner_id="service:work-board")
    reconciled = await dispatcher.reconcile_linked_attempts()
    assert before[0]["job_id"] in reconciled, reconciled
    task = await _task(sessions, task_id)
    assert task.status is WorkBoardStatus.done, (task.status, task.block_reason)
    assert len(near_inference_requests(near)) == 2  # one NEAR call + its billing readback
    rows = near_settled_rows(await DurableJobRepository().inference_accounting_snapshot(), "mail_reply_draft")
    assert len(rows) == 1 and rows[0]["state"] == "settled"
    assert (rows[0]["operation_id"], rows[0]["sequence"]) == (before[0]["operation_id"], before[0]["sequence"])


async def assert_unpriced_answer_frees_lane(snapshot, broker, runtime_path):
    """Contact happened and no NEAR cost arrived (#1284): the row is unknown
    ("not priced yet") and the serial lane is released for the next request."""
    rows = near_settled_rows(snapshot, runtime_path)
    assert len(rows) == 1 and rows[0]["state"] == "unknown", rows
    assert snapshot["unpriced_requests"] >= 1
    receipt = broker.receipt_for(rows[0]["operation_id"])
    assert receipt.status != "blocked", receipt
    assert (await broker.status())["active"] is None


# ── Calendar meeting prep ────────────────────────────────────────


def _find_key(value, key):
    if isinstance(value, dict):
        if key in value:
            return value[key]
        for item in value.values():
            if (found := _find_key(item, key)) is not None:
                return found
    return None


class CalendarNearFixture:
    """The NEAR fixture answering meeting prep for the offered event identity."""

    def __new__(cls):
        from tests.test_near_tee_text_slot import NearFixture

        class _Fixture(NearFixture):
            def handler(self, request):
                if request.url.path == "/v1/chat/completions":
                    offered = json.loads(json.loads(request.content)["messages"][-1]["content"])
                    self.answer = {"role": "assistant", "content": json.dumps({"schema_version": 1,
                        "event_key": _find_key(offered, "event_key"),
                        "event_revision": _find_key(offered, "event_revision"),
                        "summary": "Review the architecture decisions and open risks.",
                        "agenda": ["Decisions", "Risks"], "questions": ["What remains unresolved?"],
                        "risks": ["Unbounded scope"], "preparation_steps": ["Read the current design notes"]})}
                return super().handler(request)
        return _Fixture()


async def _calendar_world(accounting_db, monkeypatch, key="calendar-near", claimed=True):
    from types import SimpleNamespace
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_calendar_manual_vertical import _provider_event
    from tests.test_vertical_no_provider_journeys import _seed_calendar, _todo_capability_task
    sessions = accounting_db[2].accounting_sessions
    operator, owner = await operator_owner(monkeypatch)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs, near=CalendarNearFixture())
    goal_id, typed_input = await _seed_calendar(sessions, owner)
    task_id = await _todo_capability_task(sessions, owner, capability="calendar.meeting-prep.v1",
        goal_id=goal_id, typed_input=typed_input, key=key)
    calendar_reads = []
    from src.integrations.google_calendar import vault_repository
    vault_read = vault_repository.get

    async def vault_get(key, *args, **kwargs):
        # The shared vault object also serves the NEAR key; only the Calendar
        # OAuth secret is a fixture.
        if key != "vault:calendar-no-provider":
            return await vault_read(key, *args, **kwargs)
        return json.dumps({"client_id": "calendar-client", "refresh_token": "calendar-refresh"})

    async def calendar_request(url, **kwargs):
        calendar_reads.append((str(kwargs.get("method", "GET")), url))
        if kwargs.get("method") == "POST":
            return SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
                content=b'{"access_token":"calendar-access"}')
        return SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
            content=json.dumps(_provider_event()).encode())
    monkeypatch.setattr("src.integrations.google_calendar.vault_repository.get", vault_get)
    monkeypatch.setattr("src.integrations.google_calendar.request_pinned_https", calendar_request)
    repository = WorkBoardRepository()
    if not claimed:
        # The card stays in Todo for the ordinary dispatcher pass.
        return sessions, jobs, near, task_id, None, typed_input, WorkBoardDispatcher(repository=repository,
            jobs=jobs, session_provider=sessions, runner_id="service:work-board"), calendar_reads
    async with sessions() as db:
        current = await repository.get_task(db, owner, task_id)
        promoted = await repository.promote_task_ready(db, task_id, expected_revision=current.task_revision,
            actor_principal_id=owner.principal_id, actor_session_id=owner.session_id)
        await db.commit()
    async with sessions() as db:
        claim = await repository.claim_ready_task(db, task_id, expected_revision=promoted.task.task_revision,
            lease_owner="service:work-board", lease_seconds=300, actor_principal_id="service:work-board",
            actor_session_id="service-session:work-board")
        await db.commit()
    dispatcher = WorkBoardDispatcher(repository=repository, jobs=jobs, session_provider=sessions)
    return sessions, jobs, near, task_id, claim, typed_input, dispatcher, calendar_reads


def assert_calendar_on_near(near, calendar_reads, snapshot, *, event_reads=2):
    # Two event reads around the model (plus any read before a crash).
    assert len([read for read in calendar_reads if read[0] == "GET"]) == event_reads
    body = assert_near_contract(near_inference_requests(near))
    assert body["response_format"] == {"type": "json_object"} and body["max_tokens"] == 1024
    rows = near_settled_rows(snapshot, "meeting_prep")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "near_tee.text"
    assert rows[0]["actual_cost_microusd"] == NEAR_COST_MICROUSD
    return rows[0]


@pytest.mark.asyncio
async def test_calendar_meeting_prep_reaches_near_and_settles_from_near_billing(accounting_db, monkeypatch):
    from src.db.models import WorkBoardStatus
    sessions, jobs, near, task_id, claim, typed_input, dispatcher, calendar_reads = await _calendar_world(
        accounting_db, monkeypatch)
    result = await dispatcher._admit_execute_direct(claim, typed_input, runtime_seconds=120)
    task = await _task(sessions, task_id)
    assert result["completed"] is True and task.status is WorkBoardStatus.done, (result, task.block_reason)
    row = assert_calendar_on_near(near, calendar_reads, await jobs.inference_accounting_snapshot())
    await assert_external_route_receipt("meeting_prep", "interactive")  # #1111
    job = await jobs.get_job(row["job_id"])
    assert job["job_kind"] == "calendar_meeting_prep" and job["status"] == "succeeded"


@pytest.mark.asyncio
async def test_the_ordinary_dispatcher_runs_a_standalone_meeting_prep_card(accounting_db, monkeypatch):
    from src.db.models import WorkBoardStatus
    sessions, jobs, near, task_id, _claim, _input, dispatcher, calendar_reads = await _calendar_world(
        accounting_db, monkeypatch, key="calendar-ordinary-pass", claimed=False)
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert receipt["completed"] == 1 and task.status is WorkBoardStatus.done, (receipt, task.block_reason)
    row = assert_calendar_on_near(near, calendar_reads, await jobs.inference_accounting_snapshot())
    assert (await jobs.get_job(row["job_id"]))["status"] == "succeeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["consent_revoked", "consent_expired", "no_model_consent", "consent_revision",
    "connection_inactive", "connection_revision", "event_changed", "event_unselected", "other_calendar",
    "input_expired", "procedure_step"])
async def test_meeting_prep_without_current_authority_is_blocked_before_any_attempt(accounting_db, monkeypatch,
        changed):
    from datetime import datetime, timedelta, timezone
    from src.db.models import (CalendarEventBinding, CalendarReadConsent, GoogleServiceConnection,
        WorkBoardAttempt, WorkBoardInputArtifact, WorkBoardStatus, WorkBoardTask)
    from src.vault import encrypt
    from src.work_board.contracts import PROCEDURE_LEAF_SCOPE
    sessions, _jobs, near, task_id, _claim, _input, dispatcher, calendar_reads = await _calendar_world(
        accounting_db, monkeypatch, key=f"calendar-{changed}", claimed=False)
    async with sessions() as db:
        consent = await db.scalar(select(CalendarReadConsent))
        connection = await db.scalar(select(GoogleServiceConnection))
        event = await db.scalar(select(CalendarEventBinding))
        card = await db.scalar(select(WorkBoardTask).where(WorkBoardTask.task_id == task_id))
        saved_input = await db.scalar(select(WorkBoardInputArtifact).where(
            WorkBoardInputArtifact.artifact_id == card.input_artifact_id))
        row, name, value = {
            "input_expired": (saved_input, "expires_at", datetime.now(timezone.utc) - timedelta(minutes=1)),
            "consent_revoked": (consent, "state", "revoked"),
            "consent_expired": (consent, "expires_at", datetime.now(timezone.utc) - timedelta(minutes=1)),
            "no_model_consent": (consent, "allow_remote_model", False),
            "consent_revision": (consent, "revision", 2),
            "connection_inactive": (connection, "state", "revoked"),
            "connection_revision": (connection, "revision", 2),
            "event_changed": (event, "event_revision", "sha256:" + "c" * 64),
            "event_unselected": (event, "state", "stale"),
            "other_calendar": (consent, "calendar_id", encrypt("another")),
            # A step left behind by its procedure must not run outside it.
            "procedure_step": (card, "idempotency_scope", PROCEDURE_LEAF_SCOPE),
        }[changed]
        setattr(row, name, value)
        await db.commit()
    before = len(near_inference_requests(near))
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert task.status is WorkBoardStatus.blocked and receipt["claimed"] == 0, receipt
    async with sessions() as db:
        assert (await db.scalars(select(WorkBoardAttempt).where(WorkBoardAttempt.task_id == task_id))).all() == []
    assert calendar_reads == [] and len(near_inference_requests(near)) == before
    assert task.block_reason and "names no supported executable capability" not in task.block_reason
    # None of these is an approval to open or a retry that could work: the reason says what to do.
    assert (await board_card(task))["recovery_action"] is None


async def _board_request(task):
    """The card owner's own signed-in request."""
    from types import SimpleNamespace
    from src.auth.service import authenticate_session
    operator = await authenticate_session(task.owner_session_id, touch=False)
    return SimpleNamespace(state=SimpleNamespace(operator=operator))


async def board_card(task):
    """The card as the Board's detail route shows it."""
    from src.api import work_board as board_api
    return (await board_api.get_work_board_task(await _board_request(task), task.task_id))["task"]


async def board_action(task, action):
    from src.api import work_board as board_api
    from src.work_board.contracts import WorkBoardActionRequest
    return await board_api.action_work_board_task(await _board_request(task), task.task_id,
        WorkBoardActionRequest(action=action, expected_revision=task.task_revision))


@pytest.mark.asyncio
async def test_a_refused_standalone_meeting_prep_is_retried_by_the_ordinary_dispatcher(accounting_db, monkeypatch):
    from src.db.models import WorkBoardStatus
    from src.runtime_plugins.board_worker_turns import RUNTIME_UNAVAILABLE, BoardWorkerBlocked
    sessions, jobs, near, task_id, _claim, _input, dispatcher, calendar_reads = await _calendar_world(
        accounting_db, monkeypatch, key="calendar-refused", claimed=False)

    async def refused(*_args, **_kwargs):
        raise BoardWorkerBlocked(RUNTIME_UNAVAILABLE, "board_workers_composition_drift")
    with monkeypatch.context() as stopped:
        stopped.setattr("src.runtime_plugins.board_worker_turns.begin_board_worker", refused)
        await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert (task.status, task.block_reason) == (WorkBoardStatus.blocked, RUNTIME_UNAVAILABLE)
    assert (await board_card(task))["recovery_action"] == "restore_prerequisite" and calendar_reads == []
    assert (await board_action(task, "retry"))["task"]["status"] == "todo"
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert receipt["completed"] == 1 and task.status is WorkBoardStatus.done, (receipt, task.block_reason)
    assert_calendar_on_near(near, calendar_reads, await jobs.inference_accounting_snapshot())


@pytest.mark.asyncio
async def test_a_draft_the_server_will_not_retry_offers_close_and_frees_its_goal(accounting_db, monkeypatch):
    """A cut-off NEAR answer was paid for: no Retry is offered, and closing the run lets the Goal run the next card."""
    from fastapi import HTTPException
    from src.db.models import WorkBoardAttempt, WorkBoardStatus
    from tests import test_mail_reply_vertical as mail
    sessions, jobs, near, task_id, dispatcher, _source = await _mail_world(accounting_db, monkeypatch, "reply-cut-off")
    answer, near.finish_reason = near.answer, "length"
    near.answer = {"role": "assistant", "content": '{"subject": "Re: Archi'}
    await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert task.block_reason == "near_tee_output_truncated"
    async with sessions() as db:
        root_id = await db.scalar(select(WorkBoardAttempt.workflow_run_id).where(WorkBoardAttempt.task_id == task_id))
    assert (await jobs.get_job(root_id))["status"] == "blocked"
    with pytest.raises(HTTPException) as refused:
        await board_action(task, "retry")
    assert refused.value.detail["code"] == "retry_requires_no_effect_proof"
    assert (await board_card(task))["recovery_action"] == "cancel"
    # A card that meets the full Goal was never admitted, so it stays retryable.
    created = await mail.mail_api.create_reply_task(mail._request(mail._reply_body("reply-waiting")))
    waiting_id = json.loads(created.body)["task_id"]
    await dispatcher.run_pass()
    waiting = await _task(sessions, waiting_id)
    assert (waiting.status, waiting.block_reason) == (WorkBoardStatus.blocked, "goal_budget_outstanding_limit")
    closed = (await board_action(task, "cancel"))["task"]
    assert (closed["status"], closed["block_reason"], closed["recovery_action"]) == (
        "blocked", "near_tee_output_truncated", None)
    assert (await jobs.get_job(root_id))["status"] == "cancelled"
    # A second click on the closed run is the ordinary refusal, not a second close.
    with pytest.raises(HTTPException) as again:
        await board_action(await _task(sessions, task_id), "cancel")
    assert again.value.status_code == 409
    near.answer, near.finish_reason = answer, "stop"
    assert (await board_action(waiting, "retry"))["task"]["status"] == "todo"
    receipt = await dispatcher.run_pass()
    second = await _task(sessions, waiting_id)
    assert second.status is WorkBoardStatus.done, (receipt, second.block_reason)


@pytest.mark.asyncio
async def test_a_mail_draft_stopped_by_changed_consent_can_be_closed(accounting_db, monkeypatch):
    from src.db.models import MailReadConsent, WorkBoardAttempt, WorkBoardStatus
    from tests import test_mail_reply_vertical as mail
    sessions, jobs, near, task_id, dispatcher, SourceAdapter = await _mail_world(accounting_db, monkeypatch,
        "reply-consent-changed")
    read = SourceAdapter.get_message_full

    async def read_then_revoke(self, message_id):
        async with sessions() as db:
            consent = await db.get(MailReadConsent, mail.CONSENT)
            consent.model_egress_allowed = False
            consent.revision += 1
            await db.commit()
        return await read(self, message_id)
    monkeypatch.setattr(SourceAdapter, "get_message_full", read_then_revoke)
    await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert task.status is WorkBoardStatus.blocked and near_inference_requests(near) == []
    async with sessions() as db:
        root_id = await db.scalar(select(WorkBoardAttempt.workflow_run_id).where(WorkBoardAttempt.task_id == task_id))
    assert (await jobs.get_job(root_id))["status"] == "blocked"
    assert (await board_card(task))["recovery_action"] == "cancel"
    assert (await board_action(task, "cancel"))["task"]["recovery_action"] is None
    assert (await jobs.get_job(root_id))["status"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("goal_change", [None, {"title": "A renamed Goal"}, {"status": "paused"}])
async def test_a_meeting_prep_stopped_after_contact_can_be_closed_once_its_lease_ended(
        accounting_db, monkeypatch, goal_change):
    from datetime import datetime, timedelta, timezone
    from fastapi import HTTPException
    from src.db.models import CalendarReadConsent, WorkBoardAttempt, WorkBoardStatus, WorkflowRunState
    from src.integrations import google_calendar
    sessions, jobs, near, task_id, _claim, _input, dispatcher, _reads = await _calendar_world(
        accounting_db, monkeypatch, key="calendar-after-contact", claimed=False)
    request = google_calendar.request_pinned_https

    async def read_then_change(url, **kwargs):
        response = await request(url, **kwargs)
        if kwargs.get("method", "GET") == "GET":
            async with sessions() as db:
                (await db.scalar(select(CalendarReadConsent))).allow_remote_model = False
                await db.commit()
        return response
    monkeypatch.setattr("src.integrations.google_calendar.request_pinned_https", read_then_change)
    await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert (task.status, task.block_reason) == (WorkBoardStatus.blocked, "calendar_reconciliation_required")
    assert near_inference_requests(near) == []
    async with sessions() as db:
        root_id = await db.scalar(select(WorkBoardAttempt.workflow_run_id).where(WorkBoardAttempt.task_id == task_id))
    # While a worker may still hold the run, the card offers nothing it would refuse.
    assert (await jobs.get_job(root_id))["status"] == "running"
    assert (await board_card(task))["recovery_action"] == "reconcile_external_effect"
    with pytest.raises(HTTPException) as held:
        await board_action(task, "cancel")
    assert held.value.detail["code"] == "attempt_reconcile_required"
    async with sessions() as db:
        for run in (await db.scalars(select(WorkflowRunState).where(WorkflowRunState.status == "running"))).all():
            run.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()
    if goal_change:
        from src.goals.repository import goal_repository
        assert (await goal_repository.update(task.goal_id, **goal_change)).revision == task.goal_revision + 1
    assert (await board_card(task))["recovery_action"] == "cancel"
    assert (await board_action(task, "cancel"))["task"]["recovery_action"] is None
    assert (await jobs.get_job(root_id))["status"] == "cancelled"


@pytest.mark.asyncio
async def test_a_blocked_run_with_an_unresolved_effect_is_never_closed(accounting_db, monkeypatch):
    from fastapi import HTTPException
    from src.db.models import WorkBoardAttempt, WorkflowRunState
    sessions, jobs, near, task_id, dispatcher, _source = await _mail_world(accounting_db, monkeypatch, "reply-unknown")
    near.finish_reason, near.answer = "length", {"role": "assistant", "content": '{"subject": "Re: Archi'}
    await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    async with sessions() as db:
        root_id = await db.scalar(select(WorkBoardAttempt.workflow_run_id).where(WorkBoardAttempt.task_id == task_id))
        root = await db.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == root_id))
        root.effect_receipts_json = json.dumps([*json.loads(root.effect_receipts_json or "[]"),
            {"effect_id": "unresolved", "effect_type": "test_effect", "status": "unknown"}])
        await db.commit()
    assert (await board_card(task))["recovery_action"] is None  # an unresolved effect: never Close
    with pytest.raises(HTTPException) as refused:
        await board_action(task, "cancel")
    assert (refused.value.status_code, refused.value.detail["code"]) == (409, "attempt_reconcile_required")
    assert (await jobs.get_job(root_id))["status"] == "blocked"


@pytest.mark.asyncio
async def test_calendar_meeting_prep_missing_near_billing_is_unpriced_and_adopted(accounting_db,
        monkeypatch, isolated_broker):
    """#1284: no NEAR billing record never withholds the meeting prep."""
    from src.db.models import WorkBoardStatus
    sessions, jobs, near, task_id, claim, typed_input, dispatcher, _reads = await _calendar_world(
        accounting_db, monkeypatch, key="calendar-near-unknown")
    near.billing_missing = True
    result = await dispatcher._admit_execute_direct(claim, typed_input, runtime_seconds=120)
    task = await _task(sessions, task_id)
    assert result["completed"] is True and task.status is WorkBoardStatus.done, (result, task.block_reason)
    await assert_unpriced_answer_frees_lane(await jobs.inference_accounting_snapshot(), isolated_broker,
        "meeting_prep")


@pytest.mark.asyncio
async def test_calendar_meeting_prep_near_reservation_resumes_after_crash_before_contact(accounting_db,
        monkeypatch, isolated_broker):
    """A worker crash after the NEAR reservation and before contact resumes
    the same reservation after restart (inference_accounting typed resume):
    one NEAR call, the original operation and sequence, settled from NEAR."""
    from datetime import datetime, timedelta, timezone
    from src.db.models import WorkflowRunState
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.workflows.job_runtime import DurableJobRepository
    sessions, jobs, near, task_id, claim, typed_input, dispatcher, calendar_reads = await _calendar_world(
        accounting_db, monkeypatch, key="calendar-near-crash")

    class WorkerCrash(BaseException):
        pass
    original_prepare = isolated_broker._prepare_accounting

    async def crash_after_reservation(request):
        await original_prepare(request)
        raise WorkerCrash()
    monkeypatch.setattr(isolated_broker, "_prepare_accounting", crash_after_reservation)
    with pytest.raises(WorkerCrash):
        await dispatcher._admit_execute_direct(claim, typed_input, runtime_seconds=120)
    before = (await DurableJobRepository().inference_accounting_snapshot())["operations"]
    assert len(before) == 1 and before[0]["state"] == "reserved" and before[0]["profile_id"] == "near_tee.text"
    assert near_inference_requests(near) == []
    async with sessions() as db:
        run = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == before[0]["job_id"]))).scalar_one()
        run.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await accounting_db[1].dispose()
    recovered = await DurableJobRepository().recover_stale_jobs()
    assert recovered[0]["status"] == "queued", recovered
    restarted = RemoteInferenceAdmissionBroker(durable_accounting=True)
    from src import llm_runtime
    from src.model_fabric import execution, remote_inference_admission
    use_inference_broker(monkeypatch, restarted)
    dispatcher = WorkBoardDispatcher(repository=dispatcher.repository, jobs=DurableJobRepository(),
        session_provider=sessions)
    reconciled = await dispatcher.reconcile_linked_attempts()
    assert before[0]["job_id"] in reconciled
    after = await DurableJobRepository().inference_accounting_snapshot()
    # The crashed attempt read the event once before its reservation.
    row = assert_calendar_on_near(near, calendar_reads, after, event_reads=3)
    assert (row["operation_id"], row["sequence"]) == (before[0]["operation_id"], before[0]["sequence"])


def test_every_route_block_reason_has_work_board_text():
    """#1156 follow-up: each stable route-block code a card can carry has its
    cockpit explanation (provider_policy_revoked and the NEAR slot codes)."""
    from pathlib import Path
    panel = (Path(__file__).resolve().parents[2] / "frontend" / "src" / "components" / "cockpit"
        / "WorkBoardPanel.tsx").read_text()
    block = panel[panel.index("const BLOCK_REASON_TEXT"):panel.index("const blockReasonText")]
    # ADR-040: the own-server codes carry their plain host-naming label from
    # the backend (``own_server_reason_label``); their cockpit text lands with
    # the Settings → Model frontend (ADR-040 PR 3).
    missing = sorted(code for code in retirement.ROUTE_BLOCK_REASONS - retirement.OWN_SERVER_SLOT_BLOCK_REASONS
        if f"  {code}: \"{code} · " not in block)
    assert missing == []
    assert sorted(retirement.OWN_SERVER_SLOT_BLOCK_REASONS - set(retirement.OWN_SERVER_SLOT_LABELS)) == []


# ── Communication preparation (Mail source inside a general task) ─


from tests.test_document_build_native_capacity import build_admission_lifecycle  # noqa: E402,F401


@pytest.mark.asyncio
async def test_communication_preparation_mail_source_reaches_near_and_settles(accounting_db, monkeypatch,
        build_admission_lifecycle):
    """The selected Mail source of a communications task is published and
    drafted on NEAR TEE (communication_preparation._publish_source)."""
    import base64
    from types import SimpleNamespace
    import httpx
    from fastapi import FastAPI
    from src.api import work_board as board_api
    from src.auth import service as auth_service
    from src.auth.middleware import OperatorAuthMiddleware
    from src.db.models import InferenceCostReservation
    from src.integrations.gmail_read import GMAIL_READONLY_SCOPE, _metadata_from_payload
    from src.native_tools.registry import ToolRegistry
    from src.vault import crypto
    from src.work_board.communication_contracts import CommunicationCreate
    from src.work_board.communication_preparation import read_plan
    from src.work_board.contracts import CommunicationSelection, WorkBoardOwner
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.general_task import GeneralTaskService
    from src.workflows.job_runtime import DurableJobRepository
    from tests import test_mail_reply_vertical as mail
    monkeypatch.setattr(crypto, "_fernet", None)
    sessions = accounting_db[2].accounting_sessions
    message = {"id": "provider-message-1", "threadId": "provider-thread-1", "historyId": "stable-history",
        "labelIds": ["INBOX", "UNREAD"], "snippet": "Private preview", "payload": {"mimeType": "text/plain",
            "headers": [{"name": "Subject", "value": "Architecture review"}],
            "body": {"data": base64.urlsafe_b64encode(b"Private source body stable").decode()}}}
    monkeypatch.setattr(mail, "MESSAGE_REVISION", _metadata_from_payload(message).message_revision)
    issued = []
    create_session = auth_service.create_session

    async def capture_session(*args, **kwargs):
        result = await create_session(*args, **kwargs)
        issued.append(result[0])
        return result
    monkeypatch.setattr(auth_service, "create_session", capture_session)
    await mail._seed(sessions, monkeypatch)
    monkeypatch.setattr(settings, "deployment_environment", "test")
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs)
    near.answer = {"role": "assistant", "content": json.dumps(
        {"subject": "Private reply", "body": "Review this exact reply", "caveats": []})}
    await build_admission_lifecycle.start()
    operator = mail._operator()
    owner = WorkBoardOwner(principal_id=operator.principal.principal_id, session_id=operator.session_id)
    source_reads = []

    async def source_transport(url, **kwargs):
        await kwargs["authority_check"]()
        if kwargs["method"] == "POST":
            value = {"access_token": "mail-access", "scope": GMAIL_READONLY_SCOPE}
        else:
            source_reads.append(url)
            value = message
        return SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
            content=json.dumps(value).encode())
    from src.integrations.gmail_read import vault_repository
    vault_read = vault_repository.get

    async def vault_get(key, *args, **kwargs):
        if key != "mail-reply-vertical-secret":
            return await vault_read(key, *args, **kwargs)
        return json.dumps({"client_id": "fixture-client", "refresh_token": "fixture-refresh"})
    monkeypatch.setattr("src.integrations.gmail_read.request_pinned_https", source_transport)
    monkeypatch.setattr("src.integrations.gmail_read.vault_repository.get", vault_get)
    registry = ToolRegistry()
    service = GeneralTaskService(registry)
    dispatcher = WorkBoardDispatcher(session_provider=sessions, general_tasks=service)
    registry.communication_dispatcher = dispatcher
    registry.start()
    service.start()
    try:
        monkeypatch.setattr(board_api, "dispatcher", dispatcher)
        app = FastAPI()
        app.add_middleware(OperatorAuthMiddleware)
        app.include_router(board_api.router, prefix="/api")
        creation = CommunicationCreate(goal_id=mail.GOAL, goal_revision=1, selection=CommunicationSelection(
            reply_inputs=[{key: value for key, value in mail._reply_body("communication-near").items()
                if key != "idempotency_key"}], meeting_inputs=[], reschedule_inputs=[],
            acknowledge_private_review=True), max_cost_microusd=25_000, wall_seconds=120,
            idempotency_key="communication-near-mail")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8004",
                cookies={mail.settings.operator_auth_cookie_name: issued[0]},
                headers={"Origin": "http://127.0.0.1:3001"}) as client:
            response = await client.post("/api/work-board/general-tasks/communications",
                json=creation.model_dump(mode="json"))
            assert response.status_code == 200, response.text
            task_id = response.json()["task"]["task_id"]
        result = await dispatcher.run_pass()
        assert result["completed"] == 1, result
        async with sessions() as db:
            plan = await read_plan(db, owner, task_id, service=service)
            paid = list((await db.execute(select(InferenceCostReservation).where(
                InferenceCostReservation.runtime_path == "mail_reply_draft"))).scalars())
    finally:
        service.stop()
        registry.stop()
    assert len(plan.reply_drafts) == 1 and plan.reply_drafts[0].body == "Review this exact reply"
    assert len(source_reads) == 2
    body = assert_near_contract(near_inference_requests(near))
    assert "Draft a safe email reply" in body["messages"][0]["content"]
    assert len(paid) == 1 and paid[0].state == "settled" and paid[0].profile_id == "near_tee.text"
    assert paid[0].actual_cost_microusd == NEAR_COST_MICROUSD


# ── Not priced yet (no NEAR billing readback) per vertical, #1284 ──


@pytest.mark.asyncio
async def test_work_board_card_proposal_missing_near_billing_is_unpriced_and_adopted(accounting_db,
        monkeypatch, isolated_broker):
    """#1284: no NEAR billing record never withholds the proposal."""
    from src.work_board.contracts import WorkBoardProposalRequest
    from src.work_board import triage as triage_service
    sessions, jobs, operator, owner, task, near = await _card_proposal_world(accounting_db, monkeypatch)
    near.billing_missing = True
    result = await triage_service.create_proposal(owner, task.task_id, kind="specify",
        request=WorkBoardProposalRequest(expected_revision=task.task_revision, idempotency_key="near-unknown"),
        operator=operator)
    assert result["status"] == "proposed" and result["provider_contact_state"] == "succeeded", result
    assert result["proposed_tasks"][0]["title"] == "Specified operator task"
    await assert_unpriced_answer_frees_lane(await jobs.inference_accounting_snapshot(), isolated_broker,
        "work_board_proposal")


@pytest.mark.asyncio
async def test_guardian_assessment_missing_near_billing_is_unpriced_and_adopted(isolated_runtime, monkeypatch,
        tmp_path, isolated_broker):
    from src.db.models import GuardianOpportunity
    from src.guardian import opportunity_runtime
    from src.workflows.job_runtime import DurableJobRepository
    sessions, row, offered = await _guardian_world(isolated_runtime, monkeypatch, tmp_path)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs)
    near.answer = assessment_answer(offered)
    near.billing_missing = True
    await opportunity_runtime.execute_assessment(row.id)
    async with sessions() as db:
        final = await db.get(GuardianOpportunity, row.id)
    # #1284: no NEAR billing record never withholds the assessment.
    assert final.status == "proposed", (final.status, final.reason_code)
    assert (await jobs.get_job(final.job_id))["status"] == "succeeded"
    await assert_unpriced_answer_frees_lane(await jobs.inference_accounting_snapshot(), isolated_broker,
        "guardian_opportunity_assessment")


@pytest.mark.asyncio
async def test_research_missing_near_billing_is_unpriced_and_adopted(accounting_db, monkeypatch,
        isolated_broker):
    """#1284: no NEAR billing record never withholds the dossier and never
    holds the lane: both children run and the card completes."""
    from src.db.models import WorkBoardStatus, WorkflowRunState
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_vertical_no_provider_journeys import _seed_research, _todo_capability_task
    install_research_source(monkeypatch)
    sessions = accounting_db[2].accounting_sessions
    operator, owner = await operator_owner(monkeypatch)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs, capabilities=("text",),
        near=ResearchNearFixture())
    near.billing_missing = True
    goal_id, typed_input = await _seed_research(sessions, owner)
    task_id = await _todo_capability_task(sessions, owner, capability="work.research-dossier.v1",
        goal_id=goal_id, typed_input=typed_input, key="research-near-unknown")
    dispatcher = WorkBoardDispatcher(repository=WorkBoardRepository(), jobs=jobs, session_provider=sessions,
        runner_id="service:work-board")
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    async with sessions() as db:
        runs = list((await db.execute(select(WorkflowRunState))).scalars())
    snapshot = await jobs.inference_accounting_snapshot()
    rows = near_settled_rows(snapshot, "readonly_research_child")
    contacted = [row for row in rows if row["contact_started_at"] is not None]
    # Both children were contacted (the lane was not held) and neither is priced.
    assert len(contacted) == 2 and {row["state"] for row in contacted} == {"unknown"}, contacted
    assert snapshot["unpriced_requests"] == 2
    assert len([r for r in near_inference_requests(near) if r.url.path == "/v1/chat/completions"]) == 2
    assert all(isolated_broker.receipt_for(row["operation_id"]).status != "blocked" for row in contacted)
    assert (await isolated_broker.status())["active"] is None
    children = [run.status for run in runs if run.job_kind == "readonly_research_child"]
    assert children == ["succeeded", "succeeded"], [(run.job_kind, run.status) for run in runs]
    assert receipt.get("completed", 0) == 1 and task.status is WorkBoardStatus.done, (receipt, task.block_reason)


@pytest.mark.asyncio
async def test_research_near_body_mismatch_fails_closed_before_contact(accounting_db, monkeypatch):
    """A NEAR request body that differs from the stored prompt is refused
    before admission: no NEAR chat request and no settled research cost."""
    from src.db.models import WorkBoardStatus
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows import research_provider
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_vertical_no_provider_journeys import _seed_research, _todo_capability_task
    install_research_source(monkeypatch)
    sessions = accounting_db[2].accounting_sessions
    operator, owner = await operator_owner(monkeypatch)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs, capabilities=("text",),
        near=ResearchNearFixture())
    original = research_provider._near_call

    async def drifted(context, body, **kwargs):
        from dataclasses import replace as dc_replace
        call = await original(context, body, **kwargs)
        return dc_replace(call, body={**call.body, "temperature": float(call.body["temperature"]) + 0.5})
    monkeypatch.setattr(research_provider, "_near_call", drifted)
    goal_id, typed_input = await _seed_research(sessions, owner)
    task_id = await _todo_capability_task(sessions, owner, capability="work.research-dossier.v1",
        goal_id=goal_id, typed_input=typed_input, key="research-near-drift")
    dispatcher = WorkBoardDispatcher(repository=WorkBoardRepository(), jobs=jobs, session_provider=sessions,
        runner_id="service:work-board")
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert receipt.get("completed", 0) == 0 and task.status is not WorkBoardStatus.done
    assert [r for r in near_inference_requests(near) if r.url.path == "/v1/chat/completions"] == []
    rows = near_settled_rows(await jobs.inference_accounting_snapshot(), "readonly_research_child")
    assert all(row["contact_started_at"] is None for row in rows), rows


# ── Repository repair is offered on NEAR TEE (#1184) ─────────────


@pytest.mark.asyncio
async def test_repository_repair_is_offered_on_near_with_near_consent(accounting_db, monkeypatch):
    """#1184: the repair iteration runs on the NEAR TEE text slot serving
    repository_repair (#1111), so the stock selector offers repository_work and the
    code-egress consent names NEAR. Its full journey (exact consented NEAR
    body, settled from NEAR billing) is pinned in the repository suites
    (test_repo_work_task_publication and dependents); without a usable slot
    it is blocked by the shared route reasons (test_vertical_no_provider_journeys)."""
    from src.model_fabric import near_tee_vertical
    from src.native_tools.task_adapters import _repository_work_block_reason
    from src.workflows.repo_repair import repo_repair_effective_route
    near = await prepare_near_tee_vertical(monkeypatch)
    assert near_tee_vertical.repository_repair_route_block() is None
    assert retirement.inactive_route_reason("repository_repair") is None
    monkeypatch.setattr(settings, "repo_sandbox", settings.repo_sandbox.model_copy(update={"enabled": True}))
    with monkeypatch.context() as scoped:
        scoped.setattr("src.tools.policy.is_tool_allowed", lambda tool, mode: True)
        assert _repository_work_block_reason("full") is None
    assert repo_repair_effective_route() == ("near_tee.text", "near_tee")
    assert near_inference_requests(near) == []


# ── Repository Tasks whose NEAR TEE route is lost after planning (#1184) ──


from tests.repository_admission_lifecycle import repository_admission_signer  # noqa: E402,F401


async def _repository_task_then_near(accounting_db, monkeypatch, *, world, admit_child=False):
    """Publish (and optionally admit the child of) a repository Task while the
    NEAR TEE strategist route serves it, then lose that route in a new
    reviewed policy revision: the slot disabled, or egress revoked (#1184).

    Returns the stable block reason the shared precedence names."""
    from dataclasses import replace
    from src.model_fabric import near_tee_vertical
    from src.model_fabric.configuration import read_model_fabric_configuration, write_model_fabric_configuration
    from tests.test_repo_work_task_publication import actual_native_source, actual_publication
    if admit_child:
        factory, owner, service, jobs, binding, _request = await actual_native_source(accounting_db, monkeypatch,
            claim_child=False)
        task_id, parent_id = binding.task_id, binding.parent_job_id
    else:
        factory, _, owner, service, request = await actual_publication(accounting_db, monkeypatch)
        async with factory.accounting_sessions() as db:
            created = await service.create(db, owner, request.model_copy(update={"accept": True}))
        task_id, parent_id, binding = created.task.task_id, None, None
    near = factory.repository_near_gateway
    # The signer fixture assumes a usable route; use the real route block.
    from tests.near_tee_support import restore_repository_repair_route_block
    restore_repository_repair_route_block(monkeypatch)
    assert near_tee_vertical.repository_repair_route_block() is None
    configured = read_model_fabric_configuration()
    revision = configured.egress_revision + 1
    if world == "slot_disabled":
        slot = replace(configured.near_tee.slots["text"], enabled=False, purpose_consent_revision=None)
        changed = replace(configured, egress_revision=revision,
            near_tee=replace(configured.near_tee, slots={"text": slot}))
    else:
        changed = replace(configured, egress_revision=revision, egress_revoked=True)
    write_model_fabric_configuration(changed, expected_revision=configured.egress_revision)
    reason = near_tee_vertical.repository_repair_route_block()
    assert reason == {"slot_disabled": "near_tee_slot_disabled",
        "egress_revoked": retirement.PROVIDER_POLICY_REVOKED_REASON}[world]
    return factory, owner, service, task_id, parent_id, binding, near, reason


async def _assert_repository_closed_blocked(factory, task_id, near, reason, *, parent_id=None):
    from src.db.models import InferenceCostReservation, WorkBoardAttempt, WorkBoardStatus, WorkBoardTask
    from src.workflows.job_runtime import DurableJobRepository
    async with factory.accounting_sessions() as db:
        task = (await db.execute(select(WorkBoardTask).where(WorkBoardTask.task_id == task_id))).scalar_one()
        attempts = list((await db.execute(select(WorkBoardAttempt).where(
            WorkBoardAttempt.task_id == task_id))).scalars())
        reservations = list((await db.execute(select(InferenceCostReservation))).scalars())
    assert task.status is WorkBoardStatus.blocked and task.block_reason == reason, (task.status,
        task.block_kind, task.block_reason)
    root_id = parent_id or attempts[-1].workflow_run_id
    root = await DurableJobRepository().get_job(root_id)
    assert root["status"] == "blocked" and root["failure_reason"] == reason, (root["status"], root["failure_reason"])
    assert reservations == [] and near_inference_requests(near) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["slot_disabled", "egress_revoked"])
async def test_repository_ready_step_closes_blocked_on_near_without_contact(accounting_db, monkeypatch,
        repository_admission_signer, world):
    from src.work_board.dispatcher import WorkBoardDispatcher
    factory, owner, service, task_id, _parent, _binding, near, reason = await _repository_task_then_near(
        accounting_db, monkeypatch, world=world)
    dispatcher = WorkBoardDispatcher(session_provider=factory.accounting_sessions, general_tasks=service)
    receipt = await dispatcher.run_pass()
    assert receipt["claimed"] == 1 and receipt.get("completed", 0) == 0, receipt
    await _assert_repository_closed_blocked(factory, task_id, near, reason)


async def _assert_child_untouched(factory, binding, near):
    from src.db.models import InferenceCostReservation
    from src.workflows.job_runtime import DurableJobRepository
    child = await DurableJobRepository().get_job(binding.invocation_id)
    # Never claimed: no lease, attempt, effect, reservation or contact.
    assert child["status"] == "accepted" and child["attempt_count"] == 0 and child["effects"] == []
    async with factory.accounting_sessions() as db:
        assert list((await db.execute(select(InferenceCostReservation))).scalars()) == []
    assert near_inference_requests(near) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["slot_disabled", "egress_revoked"])
async def test_repository_pending_child_resume_is_blocked_on_near_without_contact(accounting_db, monkeypatch,
        repository_admission_signer, world):
    """continue_native_wait: an admitted, never-claimed repository child (as
    after a crash) resumes into a blocked no-contact outcome with the stable
    reason instead of a lease/permission error."""
    from src.auth.service import authenticate_session
    from src.work_board.general_task_native import execute_interpreter
    from src.workflows.job_runtime import DurableJobRepository
    factory, owner, service, task_id, parent_id, binding, near, reason = await _repository_task_then_near(
        accounting_db, monkeypatch, world=world, admit_child=True)
    jobs = DurableJobRepository()
    parent = await jobs.get_job(parent_id)
    assert parent["status"] == "paused"
    principal = (await authenticate_session(owner.session_id, touch=False)).principal
    outcome = await execute_interpreter(service, jobs, job_id=parent_id, owner=None, fence=None,
        principal=principal)
    assert outcome["blocked"] is True and outcome["reason"] == reason
    assert outcome["provider_contact_state"] == "not_started" and outcome["verified"] is False
    await _assert_child_untouched(factory, binding, near)


@pytest.mark.asyncio
@pytest.mark.parametrize("world", ["slot_disabled", "egress_revoked"])
async def test_repository_approved_child_resume_is_blocked_on_near_without_contact(accounting_db, monkeypatch,
        repository_admission_signer, world):
    """The resume_child branch: an approved repository child is refused when its
    NEAR TEE route was lost, before its repair step runs, with the stable reason."""
    from src.auth.service import authenticate_session
    from src.work_board.general_task_native import execute_interpreter
    from src.workflows.job_runtime import DurableJobRepository
    factory, owner, service, task_id, parent_id, binding, near, reason = await _repository_task_then_near(
        accounting_db, monkeypatch, world=world, admit_child=True)
    jobs = DurableJobRepository()
    principal = (await authenticate_session(owner.session_id, touch=False)).principal
    outcome = await execute_interpreter(service, jobs, job_id=parent_id, owner=None, fence=None,
        principal=principal, resume_child={"binding": binding, "runtime_owner": "approved-resume-owner"})
    assert outcome["blocked"] is True and outcome["reason"] == reason
    assert outcome["provider_contact_state"] == "not_started"
    await _assert_child_untouched(factory, binding, near)


@pytest.mark.asyncio
async def test_resume_projection_only_closes_proven_precontact_refusals():
    """Both dispatcher resume paths project a card blocked only for a
    no-contact refusal; verified or contacted outcomes keep their own paths."""
    from src.work_board.dispatcher import WorkBoardDispatcher
    dispatcher = WorkBoardDispatcher()
    refused = {"verified": False, "blocked": True, "reason": retirement.NEAR_TEE_ROUTE_UNSUPPORTED_REASON,
        "provider_contact_state": "not_started", "native_execution": True}
    for outcome in ({**refused, "verified": True}, {**refused, "provider_contact_state": "unknown"},
            {**refused, "blocked": False}):
        assert await dispatcher._project_precontact_block(None, None, outcome) is None

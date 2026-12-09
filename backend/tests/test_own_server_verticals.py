"""ADR-040 PR 2: Work verticals and repository repair follow the text slot.

With the text slot on the operator's own server, the shared vertical helper
(``near_tee_vertical``) serves the verticals through the own-server adapter:
the same durable job, reservation and adoption contract, settled at zero
cost, with no fallback to NEAR or OpenRouter. Repository repair consents to
the exact own-server body and target, and its code-egress consent names the
own server and its host.

Provider-free: the own server is an httpx MockTransport that only accepts
the pinned fixture address; every name lookup is the injected resolver.
"""

from __future__ import annotations

import json

import pytest

from src.model_fabric import retirement
from src.model_fabric.configuration import (
    ModelFabricConfiguration,
    OwnServerEndpoint,
    OwnServerSetup,
    OwnServerSlot,
    read_model_fabric_configuration,
    write_model_fabric_configuration,
    write_own_server_endpoint,
)
from tests.support.accounting import accounting_db  # noqa: F401
from tests.support.brokers import use_inference_broker
from tests.test_general_task_planner import descriptor, forbid_external_inference  # noqa: F401
from tests.test_near_tee_vertical_journeys import PLAN, operator_owner, task_input
from tests.test_own_server_text_slot import (  # noqa: F401
    ADDRESS,
    BASE_URL,
    HOST,
    MODEL,
    PORT,
    REASONING,
    OwnServer,
    no_real_network,
)


@pytest.fixture(autouse=True)
def isolated_broker(monkeypatch):
    from src.model_fabric import remote_inference_admission
    broker = remote_inference_admission.RemoteInferenceAdmissionBroker(durable_accounting=True)
    use_inference_broker(monkeypatch, broker)
    return broker


async def own_server_text_slot(monkeypatch, jobs, *, egress_revision: int = 2):
    """A ready, consented own-server text slot (keyless) behind a checked endpoint; no contact."""
    server = OwnServer().install(monkeypatch)
    write_own_server_endpoint(OwnServerEndpoint(base_url=BASE_URL, scheme="http", host=HOST, port=PORT,
        path="/v1", addresses=(ADDRESS,), checked_at="2026-12-09T00:00:00+00:00", revision=1, models=(MODEL,),
        last_revision=1))
    write_model_fabric_configuration(ModelFabricConfiguration(status="ready", egress_revision=egress_revision,
        own_server=OwnServerSetup(base_url=BASE_URL, slot_providers={"text": "own_server"},
            endpoint_revision_floor=1, slots={"text": OwnServerSlot(model_id=MODEL, max_input_tokens=8192,
                max_output_tokens=1024, enabled=True, timeout_seconds=30.0,
                purpose_consent_revision=egress_revision, consent_endpoint_revision=1)})))
    await jobs.ensure_inference_ledger()
    assert server.requests == []
    return server


async def _planner_world(accounting_db, monkeypatch):
    from src.db.models import Goal, GoalLevel, GoalStatus
    from src.workflows.job_runtime import DurableJobRepository
    operator, owner = await operator_owner(monkeypatch, secret="own-server-vertical-auth")
    jobs = DurableJobRepository()
    server = await own_server_text_slot(monkeypatch, jobs)
    async with accounting_db[2]() as db:
        db.add(Goal(id="goal:fixture", title="Disposable planning goal", level=GoalLevel.daily,
            status=GoalStatus.active, revision=1, owner_principal_id=owner.principal_id,
            owner_session_id=owner.session_id))
        await db.commit()
    assert retirement.openrouter_retired() is True
    assert retirement.inactive_route_reason("general_task_planner") is None
    return jobs, owner, server, operator


def _posts(server):
    return [request for request in server.requests if request.method == "POST"]


@pytest.mark.asyncio
async def test_general_task_planning_reaches_own_server_and_settles_at_zero(accounting_db, monkeypatch,
        isolated_broker):
    from src.model_fabric.near_tee_vertical import near_tee_vertical_route
    from src.work_board.general_task_planner import GeneralTaskPlanner
    jobs, owner, server, _operator = await _planner_world(accounting_db, monkeypatch)
    route = near_tee_vertical_route("general_task_planner")
    assert route.provider_kind == "own_server" and route.profile_id == "own_server.text"
    server.answer = {"role": "assistant", "content": json.dumps(PLAN), "reasoning_content": REASONING}
    async with accounting_db[2]() as db:
        plan = await GeneralTaskPlanner().propose(db, owner, task_input(), [descriptor()], 1, "intent")
    assert plan.steps[0].tool_id == "fixture.read"
    (sent,) = _posts(server)
    assert sent.url.host == ADDRESS and sent.headers["host"] == f"{HOST}:{PORT}"
    assert "x-no-aliasing" not in sent.headers and "authorization" not in sent.headers
    body = json.loads(sent.content)
    assert body["model"] == MODEL and body["stream"] is False and body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"} and body["max_tokens"] == 1024
    snapshot = await jobs.inference_accounting_snapshot()
    rows = [row for row in snapshot["operations"] if row["runtime_path"] == "general_task_planner"]
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "own_server.text"
    assert rows[0]["actual_cost_microusd"] == 0 and snapshot["unpriced_requests"] == 0
    assert isolated_broker._active_operation_id is None


@pytest.mark.asyncio
async def test_general_task_planning_server_down_fails_at_zero_cost_without_fallback(accounting_db, monkeypatch,
        isolated_broker):
    from src.work_board.general_task_planner import GeneralTaskPlanner
    from src.work_board.repository import BoardError
    jobs, owner, server, _operator = await _planner_world(accounting_db, monkeypatch)
    server.mode = "down"
    with pytest.raises(BoardError) as failed:
        async with accounting_db[2]() as db:
            await GeneralTaskPlanner().propose(db, owner, task_input(), [descriptor()], 1, "intent")
    assert failed.value.code == "general_task_planning_output_not_adopted"
    assert "own_server_unreachable" in str(failed.value)
    snapshot = await jobs.inference_accounting_snapshot()
    rows = [row for row in snapshot["operations"] if row["runtime_path"] == "general_task_planner"]
    assert [row["state"] for row in rows] == ["settled"] and rows[0]["actual_cost_microusd"] == 0
    assert snapshot["unpriced_requests"] == 0 and isolated_broker._active_operation_id is None
    assert {request.url.host for request in server.requests} == {ADDRESS}


@pytest.mark.asyncio
async def test_vertical_policy_labels_and_chat_follow_the_own_server_slot(accounting_db, monkeypatch):
    from src.agent.direct_chat import (_route_block_body, direct_chat_context_timeout, direct_chat_turn_timeout,
        own_server_failure_fields)
    from src.guardian.goal_programmes import programme_policy_facts
    from src.model_fabric.configuration import effective_workload_policy
    from src.model_fabric.effective_policy import own_server_policy_from_configuration
    from src.model_fabric.near_tee_vertical import vertical_inference_policy, vertical_route_block
    from src.model_fabric.own_server_endpoint import OwnServerError
    from src.work_board.dispatcher import _stable_reason_code, _strategist_model_route_ready
    from src.workflows.job_runtime import DurableJobRepository
    server = await own_server_text_slot(monkeypatch, DurableJobRepository())
    configured = read_model_fabric_configuration()
    _configured, digest = own_server_policy_from_configuration(configured, "text")
    _configured, policy_digest, setup = vertical_inference_policy("readonly_research_child")
    assert setup.governed_slot and setup.provider_kind == "own_server" and policy_digest == digest
    assert setup.model_id == MODEL and setup.max_output_tokens == 1024
    assert programme_policy_facts(configured) == (configured.egress_revision, digest, None)
    for runtime_path in ("strategist_agent", "general_task_planner", "readonly_research_child"):
        assert vertical_route_block(runtime_path) is None
    assert _strategist_model_route_ready(effective_workload_policy("strategist_agent")) is True
    # Route-block codes stay stable on the Work Board and name the host.
    assert _stable_reason_code("own_server_not_checked") == "own_server_not_checked"
    assert HOST in retirement.inactive_route_label("own_server_not_checked")
    # Chat: a denial and a contact failure both say where, and open Settings → Model.
    message, action = _route_block_body("own_server_address_changed")
    assert HOST in message and "Settings → Model" in message and action == "check_own_server"
    try:
        try:
            raise OwnServerError("own_server_unreachable")
        except OwnServerError as error:
            raise RuntimeError("agent step failed") from error
    except RuntimeError as wrapped:
        fields = own_server_failure_fields(wrapped)
    assert fields["code"] == "own_server_unreachable" and HOST in fields["content"]
    assert fields["settings_section"] == "model" and "Nothing was sent" not in fields["content"]
    assert own_server_failure_fields(RuntimeError("other")) is None
    # The lightweight chat deadline is the slot timeout inside the outer cut.
    assert direct_chat_context_timeout("chat_agent") == min(30.0, direct_chat_turn_timeout() - 2.0)
    assert server.requests == []


@pytest.mark.asyncio
async def test_repository_repair_consents_to_the_exact_own_server_body_and_target(accounting_db, monkeypatch):
    from dataclasses import replace
    from src.model_fabric.caller_context import build_canonical_inference_context
    from src.model_fabric.near_tee_egress import (bind_near_tee_egress, own_server_target, slot_egress_reason,
        transport_route_digest)
    from src.model_fabric.near_tee_vertical import (repository_iteration_near_transport, repository_repair_egress_disclosure,
        repository_repair_model, repository_repair_route_block, repository_repair_route_identity)
    from src.model_fabric.own_server import own_server_precontact_reason, prepare_own_server_call
    from src.security.trust_contract import canonical_digest
    from src.workflows.job_runtime import DurableJobRepository
    operator, _owner = await operator_owner(monkeypatch, secret="own-server-repair-auth")
    server = await own_server_text_slot(monkeypatch, DurableJobRepository())
    assert repository_repair_route_block() is None
    profile_id, upstream = repository_repair_route_identity()
    assert (profile_id, upstream) == ("own_server.text", "own_server")
    disclosure = repository_repair_egress_disclosure(upstream)
    assert HOST in disclosure and "unencrypted" in disclosure and "NEAR" not in disclosure
    messages = [{"role": "system", "content": "Repair."}, {"role": "user", "content": "source and diagnostics"}]
    response_format = {"type": "json_object"}
    prepared = repository_iteration_near_transport(messages, temperature=0.2, max_tokens=1024,
        response_format=response_format)
    configured = read_model_fabric_configuration()
    from src.model_fabric.configuration import own_server_endpoint_for, own_server_profile_for_slot
    profile = own_server_profile_for_slot("text", configured.own_server.slots["text"], configured.own_server,
        own_server_endpoint_for(configured))
    target = own_server_target(profile_id=profile.id, profile_contract_hash=profile.contract_hash, model_id=MODEL,
        base_url=BASE_URL)
    assert prepared["route_digest"] == transport_route_digest(target, "strategist_agent")
    assert repository_repair_model(consented_route_digest=prepared["route_digest"]) == MODEL
    # The prepared own-server call is exactly the consented request.
    context = build_canonical_inference_context("strategist_agent", payload=messages, output_tokens=1024,
        timeout_seconds=30, principal=operator.principal, session_id=operator.session_id)
    with bind_near_tee_egress(runtime_path="strategist_agent", body_digest=canonical_digest(prepared["body"]),
            route_digest=prepared["route_digest"], refusal_code="repository_iteration_final_transport_changed"):
        call = await prepare_own_server_call(context=context, messages=messages, temperature=0.2, max_tokens=1024,
            response_format=response_format)
        assert call.body == prepared["body"]
        assert slot_egress_reason(call) is None and own_server_precontact_reason(call) is None
        other = await prepare_own_server_call(context=context, messages=[*messages[:1],
            {"role": "user", "content": "other source"}], temperature=0.2, max_tokens=1024,
            response_format=response_format)
        assert slot_egress_reason(other) == "repository_iteration_final_transport_changed"
        assert own_server_precontact_reason(other) == "repository_iteration_final_transport_changed"
    # Another base URL is another route: the consent no longer names this model.
    moved = replace(configured.own_server, base_url=f"http://other.tail1234.ts.net:{PORT}/v1")
    write_model_fabric_configuration(replace(configured, own_server=moved,
        egress_revision=configured.egress_revision + 1), expected_revision=configured.egress_revision)
    assert repository_repair_model(consented_route_digest=prepared["route_digest"]) is None
    assert server.requests == []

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

import httpx
import pytest

from config.settings import settings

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
    _json,
    no_real_network,
)


@pytest.fixture(autouse=True)
def isolated_broker(monkeypatch):
    from src.model_fabric import remote_inference_admission
    broker = remote_inference_admission.RemoteInferenceAdmissionBroker(durable_accounting=True)
    use_inference_broker(monkeypatch, broker)
    return broker


async def own_server_text_slot(monkeypatch, jobs, *, egress_revision: int = 2, server=None,
        max_input_tokens: int = 8192):
    """A ready, consented own-server text slot (keyless) behind a checked endpoint; no contact."""
    server = (server or OwnServer()).install(monkeypatch)
    write_own_server_endpoint(OwnServerEndpoint(base_url=BASE_URL, scheme="http", host=HOST, port=PORT,
        path="/v1", addresses=(ADDRESS,), checked_at="2026-12-09T00:00:00+00:00", revision=1, models=(MODEL,),
        last_revision=1))
    write_model_fabric_configuration(ModelFabricConfiguration(status="ready", egress_revision=egress_revision,
        own_server=OwnServerSetup(base_url=BASE_URL, slot_providers={"text": "own_server"},
            endpoint_revision_floor=1, slots={"text": OwnServerSlot(model_id=MODEL, max_input_tokens=max_input_tokens,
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
    from src.work_board.dispatcher import _draft_model_route_ready, _stable_reason_code
    from src.workflows.job_runtime import DurableJobRepository
    server = await own_server_text_slot(monkeypatch, DurableJobRepository())
    configured = read_model_fabric_configuration()
    _configured, digest = own_server_policy_from_configuration(configured, "text")
    _configured, policy_digest, setup = vertical_inference_policy("readonly_research_child")
    assert setup.governed_slot and setup.provider_kind == "own_server" and policy_digest == digest
    assert setup.model_id == MODEL and setup.max_output_tokens == 1024
    assert programme_policy_facts(configured) == (configured.egress_revision, digest, None)
    for runtime_path in ("strategist_agent", "general_task_planner", "readonly_research_child", "mail_reply_draft",
                         "meeting_prep", "guardian_opportunity_assessment", "work_board_proposal", "repository_repair"):
        assert vertical_route_block(runtime_path) is None
    for runtime_path in ("mail_reply_draft", "meeting_prep"):  # #1111
        assert _draft_model_route_ready(effective_workload_policy(runtime_path)) is True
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
    assert prepared["route_digest"] == transport_route_digest(target, "repository_repair")
    assert repository_repair_model(consented_route_digest=prepared["route_digest"]) == MODEL
    # The prepared own-server call is exactly the consented request.
    context = build_canonical_inference_context("repository_repair", payload=messages, output_tokens=1024,
        timeout_seconds=30, principal=operator.principal, session_id=operator.session_id)
    with bind_near_tee_egress(runtime_path="repository_repair", body_digest=canonical_digest(prepared["body"]),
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


@pytest.mark.asyncio
async def test_repository_repair_digest_matches_reasoning_effort_and_hangar_defaults(accounting_db, monkeypatch):
    from dataclasses import replace
    from src.model_fabric.caller_context import build_canonical_inference_context
    from src.model_fabric.configuration import (
        read_own_server_endpoint,
        write_own_server_endpoint,
    )
    from src.model_fabric.near_tee_egress import bind_near_tee_egress, slot_egress_reason
    from src.model_fabric.near_tee_vertical import repository_iteration_near_transport
    from src.model_fabric.own_server import own_server_precontact_reason, prepare_own_server_call
    from src.security.trust_contract import canonical_digest
    from src.workflows.job_runtime import DurableJobRepository

    operator, _owner = await operator_owner(monkeypatch, secret="own-server-repair-reasoning")
    await own_server_text_slot(monkeypatch, DurableJobRepository())
    configured = read_model_fabric_configuration()
    record = read_own_server_endpoint()
    assert record is not None
    updated_endpoint = replace(
        record,
        revision=record.revision + 1,
        last_revision=record.last_revision + 1,
        model_metadata={
            MODEL: {
                "default_parameters": {"temperature": 1.0, "top_p": 0.95, "presence_penalty": 0.0},
            }
        },
    )
    write_own_server_endpoint(updated_endpoint)
    text_slot = replace(
        configured.own_server.slots["text"],
        reasoning_effort="high",
        consent_endpoint_revision=updated_endpoint.revision,
        purpose_consent_revision=configured.egress_revision + 1,
    )
    write_model_fabric_configuration(
        replace(
            configured,
            own_server=replace(
                configured.own_server,
                slots={**configured.own_server.slots, "text": text_slot},
                endpoint_revision_floor=updated_endpoint.last_revision,
            ),
            egress_revision=configured.egress_revision + 1,
        ),
        expected_revision=configured.egress_revision,
    )
    messages = [{"role": "system", "content": "Repair."}, {"role": "user", "content": "source"}]
    response_format = {"type": "json_object"}
    prepared = repository_iteration_near_transport(
        messages, temperature=0.2, max_tokens=1024, response_format=response_format,
    )
    assert prepared["body"]["reasoning_effort"] == "high"
    assert prepared["body"]["temperature"] == 1.0
    assert prepared["body"]["top_p"] == 0.95
    context = build_canonical_inference_context(
        "repository_repair", payload=messages, output_tokens=1024,
        timeout_seconds=30, principal=operator.principal, session_id=operator.session_id,
    )
    with bind_near_tee_egress(
        runtime_path="repository_repair",
        body_digest=canonical_digest(prepared["body"]),
        route_digest=prepared["route_digest"],
        refusal_code="repository_iteration_final_transport_changed",
    ):
        call = await prepare_own_server_call(
            context=context, messages=messages, temperature=0.2, max_tokens=1024,
            response_format=response_format,
        )
        assert call.body == prepared["body"]
        assert slot_egress_reason(call) is None and own_server_precontact_reason(call) is None


# ── Mail reply draft ─────────────────────────────────────────────


async def _own_server_mail_world(accounting_db, monkeypatch, key):
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    from tests import test_mail_reply_vertical as mail
    from tests.test_near_tee_vertical_journeys import MAIL_OUTPUT
    monkeypatch.setattr(mail.vault_crypto, "_fernet", None)
    sessions = accounting_db[2].accounting_sessions
    await mail._seed(sessions, monkeypatch)
    jobs = DurableJobRepository()
    server = await own_server_text_slot(monkeypatch, jobs)
    assert retirement.inactive_route_reason("mail_reply_draft") is None
    server.answer = {"role": "assistant", "content": json.dumps(MAIL_OUTPUT)}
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
    return sessions, jobs, server, task_id, dispatcher


def _route_rows(snapshot, runtime_path):
    return [row for row in snapshot["operations"] if row["runtime_path"] == runtime_path]


@pytest.mark.asyncio
async def test_mail_reply_reaches_own_server_and_settles_at_zero(accounting_db, monkeypatch, isolated_broker):
    from src.db.models import WorkBoardStatus
    from tests.test_near_tee_vertical_journeys import _task
    sessions, jobs, server, task_id, dispatcher = await _own_server_mail_world(accounting_db, monkeypatch,
        "reply-own-server")
    receipt = await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    assert receipt["completed"] == 1 and task.status is WorkBoardStatus.done, (receipt, task.block_reason)
    (sent,) = _posts(server)
    assert sent.url.host == ADDRESS and sent.headers["host"] == f"{HOST}:{PORT}"
    body = json.loads(sent.content)
    assert body["model"] == MODEL and body["response_format"] == {"type": "json_object"}
    assert "Draft a safe email reply" in body["messages"][0]["content"]
    rows = _route_rows(await jobs.inference_accounting_snapshot(), "mail_reply_draft")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "own_server.text"
    assert rows[0]["actual_cost_microusd"] == 0
    from src.security.trust_contract import canonical_digest
    # The ledger binds exactly the body that left for the own server.
    assert rows[0]["payload_digest"] == canonical_digest(body)
    job = await jobs.get_job(rows[0]["job_id"])
    assert job["job_kind"] == "mail_reply_draft" and job["status"] == "succeeded"
    assert isolated_broker._active_operation_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "finish", "code"), [
    ("error", "stop", "own_server_http_error"),
    ("ok", "length", "own_server_output_truncated"),
])
async def test_mail_reply_own_server_failure_blocks_the_card_with_its_code(accounting_db, monkeypatch,
        isolated_broker, mode, finish, code):
    """A settled own-server failure closes the draft blocked under its own code
    (zero cost, nothing adopted) instead of leaving it to reconciliation."""
    from src.db.models import WorkBoardStatus
    from tests.test_near_tee_vertical_journeys import _task
    sessions, jobs, server, task_id, dispatcher = await _own_server_mail_world(accounting_db, monkeypatch,
        f"reply-own-server-{finish}-{mode}")
    server.mode = mode
    if finish == "length":
        real = server.handler

        def truncated(request):
            if request.method != "POST":
                return real(request)
            server.requests.append(request)
            return _json({"id": "c3", "model": server.response_model, "choices": [{"index": 0,
                "finish_reason": "length", "message": {"role": "assistant", "content": '{"subject": "Re: Archi'}}]})
        server.handler = truncated
    await dispatcher.run_pass()
    task = await _task(sessions, task_id)
    rows = _route_rows(await jobs.inference_accounting_snapshot(), "mail_reply_draft")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["actual_cost_microusd"] == 0, rows
    assert task.status is WorkBoardStatus.blocked and task.block_reason == code, (task.status, task.block_reason)
    job = await jobs.get_job(rows[0]["job_id"])
    assert job["status"] == "blocked" and job["failure_reason"] == code, job
    assert "NEAR" not in json.dumps(job, default=str)
    assert isolated_broker._active_operation_id is None


# ── Research dossier children ────────────────────────────────────


class ResearchOwnServer(OwnServer):
    """The own server plus the one named public source behind its pin."""

    def __init__(self):
        super().__init__()
        from tests.test_research_native_vertical import SOURCE_PIN
        self.allowed = {ADDRESS, SOURCE_PIN}
        self.source_reads: list[str] = []
        self.sent_bodies: list[dict] = []

    def handler(self, request):
        from tests.test_research_native_vertical import SOURCE_FIXTURE, SOURCE_HOST, SOURCE_PATH, SOURCE_PIN
        if request.url.host == SOURCE_PIN:
            assert request.method == "GET" and request.url.path == SOURCE_PATH
            assert request.headers["host"] == SOURCE_HOST
            self.source_reads.append(str(request.url))
            return httpx.Response(200, headers={"content-type": "text/plain;charset=utf-8"}, content=SOURCE_FIXTURE)
        if request.method == "POST":
            body = json.loads(request.content)
            self.sent_bodies.append(body)
            supplied = json.loads(body["messages"][1]["content"])
            source = supplied["untrusted_quoted_sources"][0]
            self.answer = {"role": "assistant", "content": json.dumps({"schema_version": 1,
                "perspective": supplied["perspective_instruction"],
                "claims": [{"text": "The selected public text establishes this attributed evidence.",
                    "citations": [{key: source[key] for key in
                        ("source_id", "first_line", "last_line", "span_sha256")}]}],
                "uncertainty": ["Mechanical citation validation does not establish semantic truth."],
                "contradictions": [], "no_learning": True})}
        return super().handler(request)


@pytest.mark.asyncio
async def test_research_dossier_children_reach_own_server_with_the_stored_body(accounting_db, monkeypatch,
        isolated_broker):
    """Each child sends exactly its stored prompt body (the ``call.body != body``
    gate in research_provider), settles at zero, and the dossier is adopted."""
    from src.db.models import WorkBoardStatus, WorkBoardTask, WorkflowRunState
    from src.security.trust_contract import canonical_digest
    from src.work_board.dispatcher import WorkBoardDispatcher
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository, _serialize
    from src.workflows.research_native import checkpoint
    from sqlmodel import select
    from tests.test_near_tee_vertical_journeys import install_research_source
    from tests.test_vertical_no_provider_journeys import _seed_research, _todo_capability_task
    install_research_source(monkeypatch)
    # The site policy's DNS check sees only the source's fixed public pin.
    import socket
    from tests.test_research_native_vertical import SOURCE_HOST, SOURCE_PIN
    guarded = socket.getaddrinfo

    def source_dns(host, *args, **kwargs):
        if host == SOURCE_HOST:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (SOURCE_PIN, 443))]
        return guarded(host, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", source_dns)
    sessions = accounting_db[2].accounting_sessions
    _operator, owner = await operator_owner(monkeypatch, secret="own-server-research-auth")
    jobs = DurableJobRepository()
    server = await own_server_text_slot(monkeypatch, jobs, server=ResearchOwnServer())
    assert retirement.inactive_route_reason("readonly_research_child") is None
    goal_id, typed_input = await _seed_research(sessions, owner)
    task_id = await _todo_capability_task(sessions, owner, capability="work.research-dossier.v1",
        goal_id=goal_id, typed_input=typed_input, key="research-own-server")
    dispatcher = WorkBoardDispatcher(repository=WorkBoardRepository(), jobs=jobs, session_provider=sessions,
        runner_id="service:work-board")
    receipt = await dispatcher.run_pass()
    async with sessions() as db:
        task = (await db.execute(select(WorkBoardTask).where(WorkBoardTask.task_id == task_id))).scalar_one()
        runs = list((await db.execute(select(WorkflowRunState))).scalars())
    assert server.source_reads, "the public source was read through its pin"
    posts = _posts(server)
    assert len(posts) == 2, (receipt, task.status, task.block_reason)
    assert all(sent.url.host == ADDRESS and sent.headers["host"] == f"{HOST}:{PORT}" for sent in posts)
    bodies = server.sent_bodies
    assert all(body["model"] == MODEL and body["max_tokens"] == 1024 and "response_format" not in body
        for body in bodies)
    snapshot = await jobs.inference_accounting_snapshot()
    rows = [row for row in snapshot["operations"] if row["runtime_path"] == "readonly_research_child"]
    assert len(rows) == 2 and {row["state"] for row in rows} == {"settled"}, rows
    assert all(row["profile_id"] == "own_server.text" and row["actual_cost_microusd"] == 0 for row in rows)
    children = [run for run in runs if run.job_kind == "readonly_research_child"]
    # Each stored prompt digest is the canonical digest of the exact body sent.
    sent = {canonical_digest(body) for body in bodies}
    ready = [checkpoint(_serialize(child), "research:prompt-ready") for child in children]
    assert {item["payload_digest"] for item in ready} == sent and len(sent) == 2
    assert {row["payload_digest"] for row in rows} == sent
    assert [run.status for run in children] == ["succeeded", "succeeded"]
    assert receipt.get("completed", 0) == 1 and task.status is WorkBoardStatus.done, (receipt, task.status)
    assert isolated_broker._active_operation_id is None


# ── Repository repair: one full generation through the runtime ───


@pytest.mark.asyncio
async def test_repository_repair_generation_sends_only_the_consented_own_server_body(async_db, tmp_path,
        monkeypatch, isolated_broker):
    """Consent → ``generate_proposal`` → ``FallbackLiteLLMModel.generate`` → the
    own-server adapter: the one request sent is byte-for-byte the consented,
    pinned body (its temperature and output bound, no stop sequence)."""
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import uuid
    from src.auth.service import _principal
    from src.db.models import RepoRepairEgressConsent
    from src.execution.repo_sandbox import RootlessDockerRepoSandbox
    from src.security.trust_contract import canonical_digest
    from src.work_board.contracts import WorkBoardOwner
    from src.workflows.job_runtime import DurableJobRepository
    from src.workflows.repo_repair import (REPO_REPAIR_MAX_OUTPUT_TOKENS, RepoRepairInput, RepoRepairService,
        single_shot_transport)
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    from tests.test_repo_repair import _repair_input, _seed_canonical_repair
    from tests.test_repo_repair_near_egress import _proposal
    key = "own-server-exact"
    workspace = tmp_path / "workspace"
    (workspace / "repo" / "src").mkdir(parents=True)
    (workspace / "repo" / "tests").mkdir()
    (workspace / "repo" / "src" / "app.py").write_text("VALUE = 1\n")
    (workspace / "repo" / "tests" / "test_app.py").write_text("def test_value():\n    assert True\n")
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(tmp_path / "deployment-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=workspace))
    server = await own_server_text_slot(monkeypatch, DurableJobRepository(), max_input_tokens=32768)
    real = server.handler

    def proposing(request):
        if request.method == "POST":
            server.answer = {"role": "assistant", "content": _proposal(json.loads(request.content))}
        return real(request)
    server.handler = proposing
    # The service clock must agree with the job runtime, which checks lease
    # expiry against the real time; a fixed date would expire the lease.
    now = datetime.now(timezone.utc)
    sandbox = RootlessDockerRepoSandbox()
    sandbox.preflight = lambda: SimpleNamespace(ok=True, status="verified", reason="",
        as_receipt=lambda: {"ok": True, "status": "verified", "reason": "", "operator_visible": True})
    service = RepoRepairService(sandbox=sandbox, secret_scanner=lambda value: value, session_factory=async_db,
        workspace_dir=str(workspace), clock=lambda: now)
    owner = WorkBoardOwner(principal_id="operator:root:" + uuid.uuid4().hex, session_id=f"session-{key}")
    request = _repair_input()
    async with async_db() as db:
        await _seed_canonical_repair(db, workspace, request, owner=owner, task_id=f"task:{key}",
            attempt_id=f"attempt:{key}", run_id=f"job:{key}", goal_id=f"goal:{key}", now=now)
        packet = await service.inspect_and_prepare(request, owner=owner, work_board_task_id=f"task:{key}",
            work_board_attempt_id=f"attempt:{key}", workflow_run_id=f"job:{key}", goal_id=f"goal:{key}",
            goal_revision=1, db=db)
        await db.commit()
        consent = await service.grant_egress_consent(owner=owner, work_board_task_id=f"task:{key}",
            work_board_attempt_id=f"attempt:{key}", workflow_run_id=f"job:{key}", packet=packet,
            effective_profile_id="own_server.text", effective_upstream="own_server", request_key=f"request:{key}",
            expires_at=now + timedelta(minutes=5), db=db)
        await db.commit()
    expected = single_shot_transport(service, packet, RepoRepairInput.model_validate(request))
    assert expected["body"]["model"] == MODEL and expected["body"]["temperature"] == 0.2
    # The repair asks for its output bound; the slot's own bound (1024) caps it.
    assert REPO_REPAIR_MAX_OUTPUT_TOKENS > 1024 and expected["body"]["max_tokens"] == 1024
    assert "stop" not in expected["body"]
    async with async_db() as db:
        row = await db.get(RepoRepairEgressConsent, consent.id)
    assert row.serialized_request_sha256 == expected["body_digest"]
    assert row.request_route_digest == expected["route_digest"]
    assert (row.effective_profile_id, row.effective_upstream) == ("own_server.text", "own_server")
    principal = replace(_principal(owner.session_id, owner.principal_id), job_id=f"job:{key}")
    async with async_db() as db:
        await service.generate_proposal(packet, request, owner=owner, principal=principal,
            lease_owner="worker:repo-repair", fencing_token=1, consent=consent, db=db)
    (sent,) = _posts(server)
    assert sent.url.host == ADDRESS and sent.headers["host"] == f"{HOST}:{PORT}"
    body = json.loads(sent.content)
    assert body == expected["body"] and canonical_digest(body) == row.serialized_request_sha256
    assert "x-no-aliasing" not in sent.headers
    assert isolated_broker._active_operation_id is None


# ── Work-board proposal (triage) ─────────────────────────────────


@pytest.mark.asyncio
async def test_work_board_card_proposal_reaches_own_server_and_settles_at_zero(accounting_db, monkeypatch,
        isolated_broker):
    """The triage proposal path (``completion_with_fallback``) follows the text
    slot to the own server: one request, settled at zero, advisory only."""
    from sqlmodel import select
    from src.db.models import WorkBoardProposal, WorkBoardStatus, WorkBoardTask
    from src.work_board import triage as triage_service
    from src.work_board.contracts import WorkBoardProposalRequest, WorkBoardTaskCreate
    from src.work_board.repository import WorkBoardRepository
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_near_tee_vertical_journeys import specify_answer
    from tests.test_work_board_m6_provider_free_journey import _goal
    sessions = accounting_db[2].accounting_sessions
    operator, owner = await operator_owner(monkeypatch, secret="own-server-proposal-auth")
    jobs = DurableJobRepository()
    server = await own_server_text_slot(monkeypatch, jobs)
    assert retirement.inactive_route_reason("work_board_proposal") is None
    goal = _goal("goal-card-own-server", "Specify a card on the own server")
    goal.owner_principal_id, goal.owner_session_id = owner.principal_id, owner.session_id
    async with sessions() as db:
        db.add(goal)
    async with sessions() as db:
        created = await WorkBoardRepository().create_task(db, owner, WorkBoardTaskCreate(
            title="Card awaiting a specification", goal_id=goal.id, goal_revision=1,
            status=WorkBoardStatus.triage, idempotency_key="card-own-server"))
        task = created.task
    server.answer = {"role": "assistant", "content": json.dumps(specify_answer())}
    request = WorkBoardProposalRequest(expected_revision=task.task_revision, idempotency_key="own-server-specify")
    result = await triage_service.create_proposal(owner, task.task_id, kind="specify", request=request,
        operator=operator)
    assert result["status"] == "proposed", result
    assert result["proposed_tasks"][0]["title"] == "Specified operator task"
    (sent,) = _posts(server)
    assert sent.url.host == ADDRESS and sent.headers["host"] == f"{HOST}:{PORT}"
    body = json.loads(sent.content)
    assert body["model"] == MODEL and body["max_tokens"] == 1024
    assert "Seraph work-board proposal" in body["messages"][0]["content"]
    snapshot = await jobs.inference_accounting_snapshot()
    rows = _route_rows(snapshot, "work_board_proposal")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["profile_id"] == "own_server.text"
    assert rows[0]["actual_cost_microusd"] == 0 and snapshot["unpriced_requests"] == 0
    async with sessions() as db:
        proposal = (await db.execute(select(WorkBoardProposal))).scalar_one()
        cards = list((await db.execute(select(WorkBoardTask))).scalars())
    assert proposal.status == "proposed" and rows[0]["job_id"] == proposal.admission_job_id
    assert [(card.task_id, card.status) for card in cards] == [(task.task_id, WorkBoardStatus.triage)]
    assert isolated_broker._active_operation_id is None

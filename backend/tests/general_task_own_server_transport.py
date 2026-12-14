"""Literal planner replies from the operator's own server, keeping proposal/accounting owners real.

The live counterpart of ``general_task_test_transport.prepare_literal_planner``
(which still builds the retired OpenRouter route, #1484): the governed text
slot is the operator's own server (ADR-040), so planning runs through the real
vertical, admission broker and durable ledger and settles at zero cost. Only
the server's name lookup and its HTTP transport are simulated; every other
destination fails the test.
"""
import json

import httpx

from tests.support.http_clients import async_client_with_transport

HOST = "planner.tail1234.ts.net"
PORT = 18081
ADDRESS = "100.101.102.104"
BASE_URL = f"http://{HOST}:{PORT}/v1"
MODEL = "literal-planner-fixture"


class _Reply(httpx.AsyncByteStream):
    """A one-shot streamed reply, read the way the own-server adapter reads a server."""

    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body


async def prepare_own_server_planner(sessions, workspace, monkeypatch, owner, plan):
    """Return ``(GeneralTaskPlanner(), state)``; ``state["content"]`` is the reply and
    ``state["contacts"]`` receives each request body before the reply is read."""
    from config.settings import settings
    from src.auth.service import authenticate_session
    from src.model_fabric import own_server_endpoint
    from src.model_fabric.configuration import (ModelFabricConfiguration, OwnServerEndpoint, OwnServerSetup,
        OwnServerSlot, write_model_fabric_configuration, write_own_server_endpoint)
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.workflows.job_runtime import DurableJobRepository
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    from tests.support.brokers import use_inference_broker
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(workspace.parent / "planning-deployment-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=workspace))
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "planner-disposable-password")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    state = {"content": json.dumps(plan.model_dump(mode="json")), "contacts": []}

    def handler(request):
        assert (request.method, request.url.scheme, request.url.host, request.url.port,
            request.url.raw_path.decode()) == ("POST", "http", ADDRESS, PORT, "/v1/chat/completions"), str(request.url)
        assert request.headers["host"] == f"{HOST}:{PORT}"
        state["contacts"].append(json.loads(request.content))
        reply = json.dumps({"id": "gen-functional-proposal", "model": MODEL,
            "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": state["content"]}}]}).encode()
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Reply(reply))

    async def resolve(host, port):
        assert (host, port) == (HOST, PORT), f"unexpected lookup {host}:{port}"
        return [ADDRESS]
    monkeypatch.setattr(httpx, "AsyncClient",
        async_client_with_transport(lambda: httpx.MockTransport(handler), base=httpx.AsyncClient))
    monkeypatch.setattr(own_server_endpoint, "system_resolver", resolve)
    write_own_server_endpoint(OwnServerEndpoint(base_url=BASE_URL, scheme="http", host=HOST, port=PORT,
        path="/v1", addresses=(ADDRESS,), checked_at="2026-12-09T00:00:00+00:00", revision=1, models=(MODEL,),
        last_revision=1))
    write_model_fabric_configuration(ModelFabricConfiguration(status="ready", egress_revision=2,
        own_server=OwnServerSetup(base_url=BASE_URL, slot_providers={"text": "own_server"},
            endpoint_revision_floor=1, slots={"text": OwnServerSlot(model_id=MODEL, max_input_tokens=131072,
                max_output_tokens=4096, enabled=True, timeout_seconds=30.0,
                purpose_consent_revision=2, consent_endpoint_revision=1)})))
    await DurableJobRepository().ensure_inference_ledger()
    use_inference_broker(monkeypatch, RemoteInferenceAdmissionBroker(durable_accounting=True))
    operator = await authenticate_session(owner.session_id, touch=False)
    assert operator.principal.principal_id == owner.principal_id
    from src.db.models import Goal, GoalLevel, GoalStatus
    async with sessions() as db:
        db.add(Goal(id="goal:fixture", title="Disposable planning goal", level=GoalLevel.daily,
            status=GoalStatus.active, revision=1, owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id))
        await db.commit()
    from src.model_fabric.near_tee_vertical import near_tee_vertical_route
    route = near_tee_vertical_route("general_task_planner")
    assert route is not None and route.provider_kind == "own_server", route
    from src.work_board.general_task_planner import GeneralTaskPlanner
    return GeneralTaskPlanner(), state


async def own_server_specialist_fixture(task_runtime, monkeypatch):
    """``test_general_task_specialist_planning.specialist_fixture`` with the own-server planner."""
    import tests.test_general_task_specialist_planning as planning
    monkeypatch.setattr(planning, "prepare_literal_planner", prepare_own_server_planner)
    return await planning.specialist_fixture(task_runtime, monkeypatch)

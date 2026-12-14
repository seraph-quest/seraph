"""Live planning vehicles for general-task tests (#1484).

OpenRouter is retired (ADR-035), so the literal planner fixtures that used it
as their vehicle now run on a live governed text slot:

- the operator's own server (ADR-040), keyless: the real planner, vertical,
  admission broker and durable ledger run and every call settles at zero
  cost, as the old OpenRouter fixture's ``usage.cost == "0"`` did. Only the
  server's name lookup and its HTTP transport are simulated; any other
  destination, address or path fails the test;
- the NEAR TEE text slot, for checks that exist only there (its sealed
  capability proofs): ``tests.near_tee_support.prepare_near_tee_vertical``.

``tests.test_general_task_planner.prepare`` still writes the retired
OpenRouter route for setup-only callers that never plan through it.
"""
from __future__ import annotations

import json

import httpx

from tests.support.http_clients import async_client_with_transport

HOST = "planner.tail1234.ts.net"
PORT = 18081
ADDRESS = "100.101.102.105"
BASE_URL = f"http://{HOST}:{PORT}/v1"
MODEL = "literal-planner-fixture"


class _Body(httpx.AsyncByteStream):
    """An unread response body: the pinned reader streams it (a ``json=`` response is pre-read)."""

    def __init__(self, raw: bytes):
        self.raw = raw

    async def __aiter__(self):
        yield self.raw


def install_own_server_planner(monkeypatch, state: dict, *, egress_revision: int = 2) -> None:
    """A ready, consented own-server text slot answering ``state["content"]``.

    Each completion body is appended to ``state["contacts"]`` just before the
    reply; an optional ``state["before_reply"]`` (``async (body) -> None``)
    sees the body first, inside the admitted provider callback.
    """
    from src.model_fabric import own_server_endpoint
    from src.model_fabric.configuration import (ModelFabricConfiguration, OwnServerEndpoint, OwnServerSetup,
        OwnServerSlot, write_model_fabric_configuration, write_own_server_endpoint)

    async def handler(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.scheme, request.url.host, request.url.port,
            request.url.raw_path.decode()) == ("POST", "http", ADDRESS, PORT, "/v1/chat/completions"), str(request.url)
        assert request.headers["host"] == f"{HOST}:{PORT}"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        if state.get("before_reply") is not None:
            await state["before_reply"](body)
        state["contacts"].append(body)
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=_Body(json.dumps(
            {"id": "gen-functional-proposal", "model": MODEL, "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": state["content"]}}]}).encode()))

    async def resolve(host, port):
        assert (host, port) == (HOST, PORT), f"unexpected lookup {host}:{port}"
        return [ADDRESS]

    monkeypatch.setattr(httpx, "AsyncClient",
        async_client_with_transport(lambda: httpx.MockTransport(handler), base=httpx.AsyncClient))
    monkeypatch.setattr(own_server_endpoint, "system_resolver", resolve)
    write_own_server_endpoint(OwnServerEndpoint(base_url=BASE_URL, scheme="http", host=HOST, port=PORT,
        path="/v1", addresses=(ADDRESS,), checked_at="2026-12-09T00:00:00+00:00", revision=1, models=(MODEL,),
        last_revision=1))
    write_model_fabric_configuration(ModelFabricConfiguration(status="ready", egress_revision=egress_revision,
        own_server=OwnServerSetup(base_url=BASE_URL, slot_providers={"text": "own_server"},
            endpoint_revision_floor=1, slots={"text": OwnServerSlot(model_id=MODEL, max_input_tokens=131072,
                max_output_tokens=4096, enabled=True, timeout_seconds=30.0,
                purpose_consent_revision=egress_revision, consent_endpoint_revision=1)})))


async def _operator_owner(monkeypatch, existing_owner):
    from config.settings import settings
    from src.auth.service import authenticate_session, create_session
    from src.work_board.contracts import WorkBoardOwner
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "planner-disposable-password")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    if existing_owner is None:
        _, operator = await create_session()
    else:
        operator = await authenticate_session(existing_owner.session_id, touch=False)
        assert operator.principal.principal_id == existing_owner.principal_id
    return operator, WorkBoardOwner(principal_id=operator.principal.principal_id, session_id=operator.session_id)


async def _planning_goal(sessions, operator):
    from src.db.models import Goal, GoalLevel, GoalStatus
    async with sessions() as db:
        db.add(Goal(id="goal:fixture", title="Disposable planning goal", level=GoalLevel.daily,
            status=GoalStatus.active, revision=1, owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id))
        await db.commit()


async def prepare_own_server_planning(accounting_db, monkeypatch, *, existing_owner=None, content: str = ""):
    """The own-server counterpart of ``test_general_task_planner.prepare``.

    Returns ``(jobs, owner, state)``: the durable job repository, the
    authenticated owner (new, or ``existing_owner`` re-authenticated) with
    the ``goal:fixture`` goal, and the server ``state`` (``content``,
    ``contacts``, optional ``before_reply``). No contact is made here.
    """
    from src.model_fabric.near_tee_vertical import near_tee_vertical_route
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.workflows.job_runtime import DurableJobRepository
    from tests.support.brokers import use_inference_broker
    state = {"content": content, "contacts": []}
    install_own_server_planner(monkeypatch, state)
    jobs = DurableJobRepository()
    await jobs.ensure_inference_ledger()
    use_inference_broker(monkeypatch, RemoteInferenceAdmissionBroker(durable_accounting=True))
    operator, owner = await _operator_owner(monkeypatch, existing_owner)
    await _planning_goal(accounting_db[2], operator)
    route = near_tee_vertical_route("general_task_planner")
    assert route is not None and route.provider_kind == "own_server", route
    assert state["contacts"] == []
    return jobs, owner, state


async def prepare_own_server_literal_planner(sessions, workspace, monkeypatch, owner, plan):
    """A literal planner on the operator's own server (the retired OpenRouter route cannot plan).

    Returns ``(GeneralTaskPlanner(), state)``: ``state["content"]`` is the
    literal reply (initially ``plan``) and ``state["contacts"]`` receives each
    request body.
    """
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(workspace.parent / "planning-deployment-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=workspace))
    # ``sessions`` opens the test's default database, which every get_session
    # caller already reaches through the production path (#1222, #1241).
    _jobs, _owner, state = await prepare_own_server_planning((workspace, None, sessions), monkeypatch,
        existing_owner=owner, content=json.dumps(plan.model_dump(mode="json")))
    from src.work_board.general_task_planner import GeneralTaskPlanner
    return GeneralTaskPlanner(), state


async def prepare_near_tee_planning(accounting_db, monkeypatch, **near_options):
    """A ready NEAR TEE text slot serving planning; returns ``(jobs, owner, near)``. No contact."""
    from src.model_fabric.near_tee_vertical import near_tee_vertical_route
    from src.workflows.job_runtime import DurableJobRepository
    from tests.near_tee_support import prepare_near_tee_vertical
    operator, owner = await _operator_owner(monkeypatch, None)
    jobs = DurableJobRepository()
    near = await prepare_near_tee_vertical(monkeypatch, jobs=jobs, **near_options)
    await _planning_goal(accounting_db[2], operator)
    route = near_tee_vertical_route("general_task_planner")
    assert route is not None and route.provider_kind == "near_tee", route
    return jobs, owner, near


async def prepare_near_tee_literal_planner(sessions, workspace, monkeypatch, owner, plan, *, cost_nano: int = 0):
    """``prepare_own_server_literal_planner`` on the NEAR TEE text slot.

    For guards whose observable outcome depends on the NEAR slot (an
    uncertain-on-error provider, as the retired OpenRouter route was, or its
    sealed precontact gates). The scripted gateway answers ``state["content"]``,
    records each completion body in ``state["contacts"]`` and bills
    ``cost_nano``. Returns ``(GeneralTaskPlanner(), state)``.

    A specialist handoff binds the exact vault state: call
    ``store_near_tee_planner_key()`` before such a fixture binds it, and the
    slot preparation here leaves the already stored key untouched.
    """
    from src.model_fabric.near_tee_vertical import near_tee_vertical_route
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.vault.repository import vault_repository
    from src.workflows.job_runtime import DurableJobRepository
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    from tests.near_tee_support import prepare_near_tee_vertical, scripted_near_gateway
    from tests.support.brokers import use_inference_broker
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(workspace.parent / "planning-deployment-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=workspace))
    state = {"content": json.dumps(plan.model_dump(mode="json")), "contacts": []}

    def answer(body):
        state["contacts"].append(body)
        return state["content"]
    real_store = vault_repository.store

    async def store_once(key, value, *args, **kwargs):
        if await vault_repository.get(key) == value:
            return None
        return await real_store(key, value, *args, **kwargs)
    with monkeypatch.context() as patched:
        patched.setattr(vault_repository, "store", store_once)
        await prepare_near_tee_vertical(monkeypatch, jobs=DurableJobRepository(),
            near=scripted_near_gateway(answer, cost_nano=cost_nano))
    use_inference_broker(monkeypatch, RemoteInferenceAdmissionBroker(durable_accounting=True))
    operator, _owner = await _operator_owner(monkeypatch, owner)
    await _planning_goal(sessions, operator)
    route = near_tee_vertical_route("general_task_planner")
    assert route is not None and route.provider_kind == "near_tee", route
    from src.work_board.general_task_planner import GeneralTaskPlanner
    return GeneralTaskPlanner(), state


async def store_near_tee_planner_key():
    """Store the intercepted NEAR key before a fixture binds the vault state
    (a specialist handoff); ``prepare_near_tee_literal_planner`` keeps it."""
    from src.vault.repository import vault_repository
    from tests.near_tee_support import NEAR_TEE_VERTICAL_KEY
    await vault_repository.store("near_api_key", NEAR_TEE_VERTICAL_KEY)

"""ADR-040 PR 2: the operator's own model server as the text-slot provider.

Provider-free: every own-server request is answered by an httpx MockTransport
that only accepts the pinned test address, every name lookup goes through an
injected resolver, and any real DNS lookup or real network transport fails
the test. No NEAR, Hangar or other model server is ever contacted.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import ipaddress
import json
import socket

import httpx
import pytest

from config.settings import settings
from src.model_fabric import own_server_endpoint
from src.model_fabric.configuration import (
    OwnServerSetup,
    OwnServerSlot,
    _configuration_payload,
    effective_workload_policy,
    own_server_profile_for_slot,
    read_model_fabric_configuration,
    read_own_server_endpoint,
    validate_own_server_setup,
    write_model_fabric_configuration,
)
from src.model_fabric.contracts import provider_uncertain_on_error
from src.model_fabric.own_server_endpoint import (
    OwnServerError,
    address_refusal,
    own_server_http_client,
    parse_base_url,
    parse_models,
)
from src.vault.repository import vault_repository
from tests.model_fabric_support import keyless_openrouter, model_fabric_workspace  # noqa: F401
from tests.support.brokers import use_inference_broker
from tests.support.http_clients import client_with_transport


HOST = "gpu.tail1234.ts.net"
PORT = 18081
ADDRESS = "100.101.102.103"
BASE_URL = f"http://{HOST}:{PORT}/v1"
MODEL = "qwen3-coder-parked"
OTHER_MODEL = "llama-4-scout"
SERVER_KEY = "private-intercepted-own-server-key"
REASONING = "PRIVATE-REASONING-MUST-NOT-LEAK"
_REAL_ASYNC_CLIENT = httpx.AsyncClient


class _Body(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def _json(value, status=200, **kwargs):
    return httpx.Response(status, stream=_Body([json.dumps(value, separators=(",", ":")).encode()]), **kwargs)


class OwnServer:
    """The intercepted operator server; refuses every other destination."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.addresses = [ADDRESS]
        self.allowed = {ADDRESS}
        self.models = [{"id": MODEL, "status": {"value": "unloaded"}}, {"id": OTHER_MODEL},
            {"id": "has space"}, {"id": "x" * 300}]
        self.mode = "ok"
        self.answer = {"role": "assistant", "content": "Answer from your own server.", "reasoning_content": REASONING}
        self.response_model = "/models/qwen3-coder.gguf"
        self.tool_calls: list[list[dict]] = []
        self.stream_parts = ["Hello ", "from your server"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host in self.allowed, f"unexpected destination {request.url.host}"
        assert request.url.port == PORT
        if self.mode == "down":
            raise httpx.ConnectError("connection refused", request=request)
        if self.mode == "redirect":
            return httpx.Response(302, headers={"location": "http://203.0.113.9/v1/models"})
        if self.mode == "error":
            return _json({"error": "boom"}, status=500)
        path = request.url.raw_path.decode()
        if request.method == "GET" and path == "/v1/models":
            return _json({"object": "list", "data": self.models})
        assert request.method == "POST" and path == "/v1/chat/completions", path
        body = json.loads(request.content)
        if body.get("stream"):
            events = []
            for index, part in enumerate(self.stream_parts):
                delta = {"role": "assistant", "content": part} if index == 0 else {"content": part,
                    "reasoning_content": REASONING}
                events.append({"id": "c1", "model": self.response_model, "choices": [{"index": 0, "delta": delta}]})
            events.append({"id": "c1", "model": self.response_model, "choices": [{"index": 0, "delta": {},
                "finish_reason": "stop"}]})
            chunks = [("data: " + json.dumps(event) + "\n\n").encode() for event in events] + [b"data: [DONE]\n\n"]
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Body(chunks))
        if body.get("tools"):
            calls = self.tool_calls.pop(0)
            return _json({"id": "c2", "model": self.response_model, "choices": [{"index": 0,
                "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                "reasoning_content": REASONING, "tool_calls": calls}}]})
        return _json({"id": "c3", "model": self.response_model, "choices": [{"index": 0, "finish_reason": "stop",
            "message": dict(self.answer)}]})

    async def resolve(self, host, port):
        assert host == HOST and port == PORT, f"unexpected lookup {host}:{port}"
        return list(self.addresses)

    def install(self, monkeypatch):
        # A real subclass, so a module that subclasses httpx.AsyncClient still imports under the patch (#1461).
        monkeypatch.setattr(httpx, "AsyncClient",
                            client_with_transport(lambda: httpx.MockTransport(self.handler), base=_REAL_ASYNC_CLIENT))
        monkeypatch.setattr(own_server_endpoint, "system_resolver", self.resolve)
        return self


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch):
    """Real DNS and every real transport fail the test; litellm is refused."""
    def forbidden(*_args, **_kwargs):
        raise AssertionError("real network or provider transport used")

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        if host in (None, "localhost", "127.0.0.1", "::1"):
            return real_getaddrinfo(host, *args, **kwargs)
        raise AssertionError(f"real DNS lookup of {host}")
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    from src.security import http_transport
    monkeypatch.setattr(http_transport, "default_resolver", forbidden)

    async def unresolved(_host, _port):
        raise AssertionError("own-server resolver not injected")
    monkeypatch.setattr(own_server_endpoint, "system_resolver", unresolved)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(httpx.Client, "post", forbidden)
    monkeypatch.setattr(httpx.Client, "stream", forbidden)
    import litellm
    monkeypatch.setattr(litellm, "completion", forbidden)
    monkeypatch.setattr(litellm, "acompletion", forbidden)


@pytest.fixture(autouse=True)
def isolated_broker(monkeypatch):
    from src.model_fabric import remote_inference_admission
    broker = remote_inference_admission.RemoteInferenceAdmissionBroker(durable_accounting=True)
    use_inference_broker(monkeypatch, broker)
    return broker


# ── Pure contract checks ─────────────────────────────────────────


def test_base_url_normalizes_and_refuses_ambiguous_forms():
    assert parse_base_url(f"http://{HOST}:{PORT}").base_url == BASE_URL  # /v1 appended
    assert parse_base_url(f"http://{HOST}:{PORT}/v1/").base_url == BASE_URL
    assert parse_base_url("https://GPU.example.lan/v1").base_url == "https://gpu.example.lan/v1"
    for raw, code in (
        (f"http://{HOST}:{PORT}/api", "own_server_url_path_not_v1"),
        (f"http://{HOST}:{PORT}/v1/../v1", "own_server_url_dot_segment"),
        (f"http://{HOST}:{PORT}/./v1", "own_server_url_dot_segment"),
        (f"http://{HOST}:{PORT}/v1%2fx", "own_server_url_encoded_separator"),
        (f"http://{HOST}:{PORT}/%2e%2e/v1", "own_server_url_encoded_separator"),
        (f"http://{HOST}:{PORT}\\v1", "own_server_url_encoded_separator"),
        ("http://[fe80::1%25eth0]:8080/v1", "own_server_url_zone_id_forbidden"),
        (f"http://user:pw@{HOST}:{PORT}/v1", "own_server_url_credentials_forbidden"),
        (f"http://{HOST}:{PORT}/v1?x=1", "own_server_url_query_forbidden"),
        (f"ftp://{HOST}/v1", "own_server_url_scheme_invalid"),
    ):
        with pytest.raises(OwnServerError) as raised:
            parse_base_url(raw)
        assert raised.value.code == code, raw


@pytest.mark.parametrize("address, reason", [
    ("100.101.102.103", None),
    ("10.0.0.5", None),
    ("192.168.1.20", None),
    ("::ffff:10.0.0.5", None),  # IPv4-mapped is judged by its IPv4 address
    ("::ffff:8.8.8.8", "own_server_address_public"),
    ("8.8.8.8", "own_server_address_public"),
    ("169.254.169.254", "own_server_address_link_local"),
    ("fe80::1", "own_server_address_link_local"),
    ("100.100.100.100", "own_server_address_tailscale_service"),
    ("fd7a:115c:a1e0::53", "own_server_address_tailscale_service"),
    ("64:ff9b::808:808", "own_server_address_translated"),
    ("0.0.0.0", "own_server_address_unspecified"),
    ("::", "own_server_address_unspecified"),
    ("224.0.0.1", "own_server_address_multicast"),
    ("ff02::1", "own_server_address_multicast"),
    ("64:ff9b:1::a00:5", "own_server_address_translated"),
    ("fe80::1%eth0", "own_server_address_zone_id_forbidden"),
])
def test_address_judgement(address, reason):
    assert address_refusal(address, PORT, seraph_ports=frozenset()) == reason


def test_seraph_loopback_port_is_refused():
    from src.execution.agent_network_allowlist import seraph_ports
    port = sorted(seraph_ports())[0]
    assert address_refusal("127.0.0.1", port) == "own_server_address_seraph_port"
    assert address_refusal("127.0.0.1", 18081, seraph_ports=frozenset({port})) is None


def test_model_list_is_bounded_and_counts_dropped():
    listed, dropped = parse_models(json.dumps({"data": [{"id": MODEL}, {"id": MODEL}, {"id": "a b"},
        {"id": "y" * 257}, {"nope": 1}, {"id": OTHER_MODEL}]}).encode())
    assert listed == (MODEL, OTHER_MODEL) and dropped == 4
    with pytest.raises(OwnServerError):
        parse_models(b'{"data": 5}')


def test_client_ignores_environment_and_never_follows_redirects():
    client = own_server_http_client()
    try:
        assert client.trust_env is False and client.follow_redirects is False
    finally:
        asyncio.run(client.aclose())


def test_own_server_errors_are_failures_not_unknown_liability():
    assert provider_uncertain_on_error("own_server") is False


def _slot(**changes):
    values = dict(model_id=MODEL, max_input_tokens=32768, max_output_tokens=2048, enabled=True)
    values.update(changes)
    return OwnServerSlot(**values)


def test_setup_is_closed_and_batch_size_is_embedding_only():
    validate_own_server_setup(OwnServerSetup())
    validate_own_server_setup(OwnServerSetup(base_url=BASE_URL, slot_providers={"text": "own_server"},
        slots={"text": _slot()}))
    # ADR-040 PR 4: vision and embedding are implemented own-server slots.
    validate_own_server_setup(OwnServerSetup(base_url=BASE_URL, slot_providers={"vision": "own_server",
        "embedding": "own_server"}, slots={"vision": _slot(), "embedding": _slot(max_batch_size=8)}))
    for bad in (
        OwnServerSetup(slots={"text": _slot(max_batch_size=4)}),  # batch size is embedding-only
        OwnServerSetup(slots={"embedding": _slot(max_batch_size=65)}),
        OwnServerSetup(slots={"embedding": _slot(max_batch_size=0)}),
        OwnServerSetup(base_url="http://gpu:18081"),  # not normalized
        OwnServerSetup(slots={"text": _slot(timeout_seconds=601)}),
        OwnServerSetup(slots={"text": _slot(purpose_consent_revision=3)}),  # consent needs its endpoint
        OwnServerSetup(slot_providers={"text": "openrouter"}),
    ):
        with pytest.raises(ValueError):
            validate_own_server_setup(bad)


def test_profile_is_exact_and_labelled_honestly():
    setup = OwnServerSetup(base_url=BASE_URL, slot_providers={"text": "own_server"}, slots={"text": _slot()})
    profile = own_server_profile_for_slot("text", _slot(), setup)
    assert profile.id == "own_server.text" and profile.provider_kind == "own_server"
    assert profile.api_base == BASE_URL and profile.keyless and profile.secret_env == ""
    assert not profile.fallback_models and not profile.follow_redirects
    assert profile.safety_notes == f"Your own server — text is sent unencrypted to {HOST}"
    https = replace(setup, base_url="https://gpu.example.lan/v1")
    assert own_server_profile_for_slot("text", _slot(), https).safety_notes == (
        "Your own server — text is sent over HTTPS to gpu.example.lan")
    for word in ("private", "local-only", "TEE", "verified"):
        assert word not in profile.safety_notes


# ── Settings, check, dispatch: real vault/accounting/witness ─────


async def _login(client, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-auth-password")
    client.headers["origin"] = "http://localhost:3001"
    login = await client.post("/api/auth/login", json={"password": "fixture-auth-password"})
    assert login.status_code == 200, login.text
    return login.json()


def slot_payload(**changes):
    body = {"model_id": MODEL, "enabled": True, "max_input_tokens": 32768, "max_output_tokens": 2048,
        "timeout_seconds": 120, "data_egress_acknowledged": True}
    body.update(changes)
    return body


async def _check(client, revision, **body):
    return await client.post("/api/settings/model-fabric/own-server/check",
        json={"expected_policy_revision": revision, **body})


async def _configure(client, server, *, key=None):
    lane = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1, "inference_lane": {}})
    assert lane.status_code == 200, lane.text
    checked = await _check(client, 3, base_url=BASE_URL, **({"api_key": key} if key else {}))
    assert checked.status_code == 200, checked.text
    own = {"base_url": BASE_URL, "slot_providers": {"text": "own_server"}, "slots": {"text": slot_payload()}}
    if key:
        own["api_key"] = key
    saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3, "own_server": own})
    assert saved.status_code == 200, saved.text
    return saved.json()


def _report(operator, runtime_path="end_of_day_goal_report"):
    from src.llm_runtime import completion_with_fallback
    from src.model_fabric.caller_context import build_canonical_inference_context
    messages = [{"role": "user", "content": "Summarize today's fixture activity."}]

    async def call():
        context = build_canonical_inference_context(runtime_path, payload=messages, output_tokens=900,
            timeout_seconds=60, principal=operator.principal, session_id=operator.session_id)
        return await completion_with_fallback(messages=messages, temperature=0.4, max_tokens=900,
            runtime_path=runtime_path, request_context=context)
    return call


async def _ready(client, monkeypatch, *, key=None):
    from src.auth.service import authenticate_session
    server = OwnServer().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    payload = await _configure(client, server, key=key)
    operator = await authenticate_session(owner["session_id"], touch=False)
    return server, operator, payload


def _bind(operator):
    from src.approval.runtime import set_runtime_context
    return set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)


async def _rows(runtime_path):
    from src.workflows.job_runtime import durable_job_repository
    snapshot = await durable_job_repository.inference_accounting_snapshot()
    return snapshot, [row for row in snapshot["operations"] if row["runtime_path"] == runtime_path]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_fresh_workspace_check_and_save_before_first_settings_file(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch):
    server = OwnServer().install(monkeypatch)
    await _login(client, monkeypatch)
    settings_path = model_fabric_workspace / "model-fabric-settings.json"
    assert not settings_path.exists()
    initial = (await client.get("/api/settings/model-fabric")).json()
    assert initial["configuration_status"] == "missing" and initial["egress_revision"] == 1
    assert initial["own_server"]["status"] == "not_configured"

    checked = await _check(client, 1, base_url=BASE_URL)
    assert checked.status_code == 200, checked.text
    assert checked.json()["own_server_check"]["models"] == [MODEL, OTHER_MODEL]

    saved = await client.put("/api/settings/model-fabric", json={
        "expected_policy_revision": 1,
        "own_server": {"base_url": BASE_URL, "slot_providers": {"text": "own_server"}, "slots": {"text": slot_payload()}},
    })
    assert saved.status_code == 200, saved.text
    payload = saved.json()
    assert payload["configuration_status"] == "ready" and payload["own_server"]["status"] == "ready"
    assert payload["own_server"]["slots"]["text"]["model_id"] == MODEL

    # Degraded/corrupt configuration continues to fail closed on check.
    settings_path.write_text("{not-json", encoding="utf-8")
    degraded = await _check(client, 1, base_url=BASE_URL)
    assert degraded.status_code == 409 and degraded.json()["detail"] == "provider_policy_revision_changed"
    assert len(server.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_existing_settings_file_reads_back_unchanged(client, model_fabric_workspace, keyless_openrouter):
    lane = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1, "inference_lane": {}})
    assert lane.status_code == 200, lane.text
    raw = json.loads((model_fabric_workspace / "model-fabric-settings.json").read_text())
    configured = read_model_fabric_configuration()
    assert configured.own_server is None and "own_server" not in raw
    assert _configuration_payload(configured) == raw
    from src.model_fabric.effective_policy import _policy_digest
    digest = _policy_digest(configured)
    status = (await client.get("/api/settings/model-fabric")).json()
    assert status["own_server"]["status"] == "not_configured"
    assert _policy_digest(read_model_fabric_configuration()) == digest
    assert json.loads((model_fabric_workspace / "model-fabric-settings.json").read_text()) == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_check_pins_magicdns_name_and_lists_parked_models(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch):
    server = OwnServer().install(monkeypatch)
    await _login(client, monkeypatch)
    assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
        "inference_lane": {}})).status_code == 200
    stale = await _check(client, 2, base_url=BASE_URL)
    assert stale.status_code == 409 and server.requests == []
    checked = await _check(client, 3, base_url=f"http://{HOST}:{PORT}")
    assert checked.status_code == 200, checked.text
    result = checked.json()["own_server_check"]
    assert result["models"] == [MODEL, OTHER_MODEL] and result["models_dropped"] == 2
    assert result["endpoint_revision"] == 1 and result["base_url"] == BASE_URL
    (request,) = server.requests
    assert request.url.host == ADDRESS and request.headers["host"] == f"{HOST}:{PORT}"
    assert request.method == "GET" and request.url.raw_path == b"/v1/models"
    assert "authorization" not in request.headers
    record = read_own_server_endpoint()
    assert record.addresses == (ADDRESS,) and record.models == (MODEL, OTHER_MODEL) and record.revision == 1
    # Re-check, same address set: the endpoint revision stays.
    assert (await _check(client, 3, base_url=BASE_URL)).json()["own_server_check"]["endpoint_revision"] == 1
    # The configuration revision is untouched by a check.
    assert read_model_fabric_configuration().egress_revision == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
@pytest.mark.parametrize("addresses, code", [
    (["8.8.8.8"], "own_server_address_public"),
    ([ADDRESS, "8.8.8.8"], "own_server_address_public"),
    (["169.254.169.254"], "own_server_address_link_local"),
    (["100.100.100.100"], "own_server_address_tailscale_service"),
    (["fd7a:115c:a1e0::53"], "own_server_address_tailscale_service"),
])
async def test_check_refuses_unsafe_addresses_and_stores_nothing(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch, addresses, code):
    server = OwnServer().install(monkeypatch)
    server.addresses = addresses
    await _login(client, monkeypatch)
    assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
        "inference_lane": {}})).status_code == 200
    refused = await _check(client, 3, base_url=BASE_URL)
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == code
    assert server.requests == [] and read_own_server_endpoint() is None
    # http to a public IP literal is refused the same way, before contact.
    literal = await _check(client, 3, base_url="http://8.8.8.8:18081/v1")
    assert literal.status_code == 422 and server.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_failed_check_keeps_the_earlier_list(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    server = OwnServer().install(monkeypatch)
    await _login(client, monkeypatch)
    assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
        "inference_lane": {}})).status_code == 200
    assert (await _check(client, 3, base_url=BASE_URL)).status_code == 200
    before = read_own_server_endpoint()
    for mode, code in (("down", "own_server_unreachable"), ("redirect", "own_server_redirect_refused"),
            ("error", "own_server_http_error")):
        server.mode = mode
        failed = await _check(client, 3, base_url=BASE_URL)
        assert failed.status_code == 502 and failed.json()["detail"]["code"] == code
        assert read_own_server_endpoint() == before
    # A redirect is never followed: only the original address was contacted.
    assert {request.url.host for request in server.requests} == {ADDRESS}


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_settings_save_consent_binding_and_key_never_returned(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch):
    server = OwnServer().install(monkeypatch)
    await _login(client, monkeypatch)
    assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
        "inference_lane": {}})).status_code == 200
    own = {"base_url": BASE_URL, "slot_providers": {"text": "own_server"}, "slots": {"text": slot_payload()},
        "api_key": SERVER_KEY}
    not_checked = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3, "own_server": own})
    assert not_checked.status_code == 409 and not_checked.json()["detail"] == "own_server_not_checked"
    assert (await _check(client, 3, base_url=BASE_URL)).status_code == 200
    unlisted = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3, "own_server": {
        **own, "slots": {"text": slot_payload(model_id="not-listed")}}})
    assert unlisted.status_code == 422 and unlisted.json()["detail"] == "own_server_model_not_listed"
    unacknowledged = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "own_server": {**own, "slots": {"text": slot_payload(data_egress_acknowledged=False)}}})
    assert unacknowledged.status_code == 403
    batch = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "own_server": {**own, "slots": {"text": slot_payload(max_batch_size=4)}}})
    assert batch.status_code == 422 and batch.json()["detail"] == "own_server_batch_size_embedding_only"
    warm = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "own_server": {**own, "slot_providers": {"embedding": "own_server"},
            "slots": {"embedding": slot_payload(temperature=0.5)}}})
    assert warm.status_code == 422 and warm.json()["detail"] == "own_server_embedding_temperature_unsupported"
    saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3, "own_server": own})
    assert saved.status_code == 200, saved.text
    assert SERVER_KEY not in saved.text
    status = saved.json()["own_server"]
    assert status["status"] == "ready" and status["key_present"] is True
    assert status["label"] == f"Your own server — text is sent unencrypted to {HOST}"
    assert status["slots"]["text"]["consent_current"] is True
    assert saved.json()["active_inference_provider"] == "own_server"
    assert await vault_repository.get("own_server_api_key") == SERVER_KEY
    got = await client.get("/api/settings/model-fabric")
    assert SERVER_KEY not in got.text
    policy = effective_workload_policy("end_of_day_goal_report")
    assert policy.allowed_provider_kinds == ("own_server",) and policy.allowed_profile_ids == ("own_server.text",)
    assert not policy.fallback_allowed
    # GET, PUT and the stored check never sent inference.
    assert all(request.method == "GET" for request in server.requests)

    # An unchanged re-save carries consent without a new acknowledgement.
    resaved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 5, "own_server": {
        "slots": {"text": slot_payload(data_egress_acknowledged=False)}}})
    assert resaved.status_code == 200 and resaved.json()["own_server"]["slots"]["text"]["consent_current"] is True
    # Another model withdraws it.
    other = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 7, "own_server": {
        "slots": {"text": slot_payload(model_id=OTHER_MODEL, data_egress_acknowledged=False)}}})
    assert other.status_code == 403
    # Switching the provider withdraws it; switching back needs a new acknowledgement.
    switched = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 7, "own_server": {
        "slot_providers": {"text": "near_tee"}}})
    assert switched.status_code == 200
    assert switched.json()["own_server"]["slots"]["text"]["status"] == "not_selected"
    assert effective_workload_policy("end_of_day_goal_report").allowed_provider_kinds != ("own_server",)
    back = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 9, "own_server": {
        "slot_providers": {"text": "own_server"}, "slots": {"text": slot_payload(data_egress_acknowledged=False)}}})
    assert back.status_code == 403
    back = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 9, "own_server": {
        "slot_providers": {"text": "own_server"}, "slots": {"text": slot_payload()}}})
    assert back.status_code == 200 and back.json()["own_server"]["status"] == "ready"
    # A new endpoint revision (another address set) withdraws it.
    server.addresses = ["100.101.102.104"]
    server.allowed = {"100.101.102.104"}
    rechecked = await _check(client, 11, base_url=BASE_URL)
    assert rechecked.status_code == 200 and rechecked.json()["own_server_check"]["endpoint_revision"] == 2
    slot = rechecked.json()["own_server"]["slots"]["text"]
    assert slot["reason_code"] == "own_server_purpose_consent_required"
    assert "Settings → Model" in slot["reason_label"]
    # Global revoke blocks it, and no save resurrects the revoked consent.
    current = read_model_fabric_configuration()
    write_model_fabric_configuration(replace(current, egress_revision=12, egress_revoked=True), expected_revision=11)
    assert effective_workload_policy("end_of_day_goal_report").allowed_provider_kinds == ()
    resurrect = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 12, "own_server": {
        "slots": {"text": slot_payload(data_egress_acknowledged=False)}}})
    assert resurrect.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_report_reaches_pinned_server_zero_cost_receipts(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch, isolated_broker):
    from src.approval.runtime import reset_runtime_context
    server, operator, _ = await _ready(client, monkeypatch, key=SERVER_KEY)
    tokens = _bind(operator)
    try:
        before = len(server.requests)
        response = await _report(operator)()
        assert response.choices[0].message.content == "Answer from your own server."
        assert REASONING not in json.dumps(str(response.choices[0].message))
        (sent,) = server.requests[before:]
        assert sent.url.host == ADDRESS and sent.headers["host"] == f"{HOST}:{PORT}"
        assert sent.url.raw_path == b"/v1/chat/completions"
        assert sent.headers["authorization"] == f"Bearer {SERVER_KEY}"
        assert sent.headers["accept-encoding"] == "identity" and "x-no-aliasing" not in sent.headers
        body = json.loads(sent.content)
        assert body["model"] == MODEL and body["stream"] is False and body["max_tokens"] == 900
        snapshot, rows = await _rows("end_of_day_goal_report")
        assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["actual_cost_microusd"] == 0
        assert rows[0]["profile_id"] == "own_server.text" and snapshot["unpriced_requests"] == 0
        assert isolated_broker._active_operation_id is None
        from src.model_fabric.repository import model_fabric_repository
        receipt = (await model_fabric_repository.latest_routes_for_runtime_paths(
            ("end_of_day_goal_report",)))["end_of_day_goal_report"]
        assert receipt.outcome == "succeeded"
        dumped = json.dumps(receipt.__dict__, default=str)
        assert "own_server.text" in dumped and "own_server_no_charge" in dumped and REASONING not in dumped

        # Server down: the request fails, nothing goes to NEAR, no fallback,
        # and the contact error is a failed request at zero cost.
        server.mode = "down"
        from src.model_fabric.own_server import OwnServerError as AdapterError
        with pytest.raises(AdapterError) as down:
            await _report(operator)()
        assert down.value.code == "own_server_unreachable"
        snapshot, rows = await _rows("end_of_day_goal_report")
        assert [row["state"] for row in rows] == ["settled", "settled"]
        assert all(row["actual_cost_microusd"] == 0 for row in rows) and snapshot["unpriced_requests"] == 0
        assert isolated_broker._active_operation_id is None
        assert {request.url.host for request in server.requests} == {ADDRESS}
        server.mode = "ok"

        # Address change after the check: refused before anything is sent,
        # and the slot stays blocked until the next check.
        server.addresses = ["100.101.102.104"]
        before = len(server.requests)
        from src.model_fabric.contracts import NoCompliantModelRouteError
        with pytest.raises(NoCompliantModelRouteError) as moved:
            await _report(operator)()
        assert "own_server_address_changed" in repr(moved.value.reason_codes)
        assert len(server.requests) == before
        server.addresses = [ADDRESS]
        status = (await client.get("/api/settings/model-fabric")).json()["own_server"]
        assert status["slots"]["text"]["reason_code"] == "own_server_address_changed"
        assert read_own_server_endpoint().address_changed is True
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_streaming_and_tool_turns_use_the_own_server_slot(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch, isolated_broker):
    from src.approval.runtime import reset_runtime_context
    from src.llm_runtime import FallbackLiteLLMModel, stream_completion_with_fallback
    from src.model_fabric.caller_context import build_canonical_inference_context
    from tests.test_near_tee_streaming_tools import _tools

    server, operator, _ = await _ready(client, monkeypatch)
    tokens = _bind(operator)
    try:
        messages = [{"role": "user", "content": "Say hello."}]
        context = build_canonical_inference_context("chat_agent", payload=messages, output_tokens=64,
            timeout_seconds=60, principal=operator.principal, session_id=operator.session_id, streaming=True)
        parts = [delta async for delta in stream_completion_with_fallback(messages, 0.3, 64, "chat_agent", context)]
        assert parts == ["Hello ", "from your server"]
        streamed = json.loads(server.requests[-1].content)
        assert streamed["stream"] is True and server.requests[-1].headers["accept"] == "text/event-stream"
        assert "authorization" not in server.requests[-1].headers  # keyless setup sends no key

        model = FallbackLiteLLMModel(model_id="openrouter/retired-placeholder",
            api_base="https://openrouter.ai/api/v1", api_key=None, runtime_path="chat_agent", max_tokens=256)
        server.tool_calls = [[{"id": "call_1", "type": "function",
            "function": {"name": "get_weather", "arguments": '{"city":"Paris"}'}}]]
        first = await asyncio.to_thread(model.generate, [{"role": "user", "content": "Weather in Paris?"}],
            tools_to_call_from=_tools())
        assert first.tool_calls[0].function.name == "get_weather"
        assert first.tool_calls[0].function.arguments == {"city": "Paris"}
        assert REASONING not in repr(first)
        body = json.loads(server.requests[-1].content)
        assert body["tool_choice"] == "required" and body["model"] == MODEL
        snapshot, rows = await _rows("chat_agent")
        assert [row["state"] for row in rows] == ["settled", "settled"]
        assert all(row["actual_cost_microusd"] == 0 and row["profile_id"] == "own_server.text" for row in rows)
        assert isolated_broker._active_operation_id is None
    finally:
        reset_runtime_context(tokens)
    assert {request.url.host for request in server.requests} == {ADDRESS}


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_credential_binding_both_directions(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    from src.model_fabric.configuration import NearTeeSlot, near_tee_profile_for_slot
    from src.model_fabric.selector import _credential_destination_reason, candidate_from_profile
    await _ready(client, monkeypatch, key=SERVER_KEY)
    configured = read_model_fabric_configuration()
    own = own_server_profile_for_slot("text", configured.own_server.slots["text"], configured.own_server)
    assert own.secret_env == "OWN_SERVER_API_KEY"
    assert _credential_destination_reason(candidate_from_profile(own)) is None
    # NEAR_API_KEY never to the own server.
    assert _credential_destination_reason(candidate_from_profile(replace(own, secret_env="NEAR_API_KEY"))) == (
        "credential_destination_mismatch")
    # The own-server key never to another host or port, nor to NEAR.
    for moved in (replace(own, api_base="http://gpu.tail1234.ts.net:18082/v1"),
            replace(own, api_base="http://other.tail1234.ts.net:18081/v1")):
        assert _credential_destination_reason(candidate_from_profile(moved)) == "credential_destination_mismatch"
    near = near_tee_profile_for_slot("text", NearTeeSlot(model_id="Qwen/Qwen3.8-27B", max_input_tokens=8192,
        max_output_tokens=1024, enabled=True))
    assert _credential_destination_reason(candidate_from_profile(replace(near, secret_env="OWN_SERVER_API_KEY"))) == (
        "credential_destination_mismatch")


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_test_button_runs_one_fixed_request_through_broker(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch, isolated_broker):
    server, _operator, _ = await _ready(client, monkeypatch)
    before = len(server.requests)
    response = await client.post("/api/settings/model-fabric/canary", json={"profile_id": "own_server.text",
        "capability": "text", "timeout_seconds": 40})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["outcome"] == "passed", result
    assert result["own_server_test"]["response_model"] == server.response_model
    assert result["own_server_test"]["message"].startswith("Your server answered in ")
    (sent,) = server.requests[before:]
    body = json.loads(sent.content)
    assert sent.url.host == ADDRESS and body["messages"] == [{"role": "user",
        "content": "Reply with the single word: ready"}]
    snapshot, rows = await _rows("capability_probe")
    assert len(rows) == 1 and rows[0]["state"] == "settled" and rows[0]["actual_cost_microusd"] == 0
    unsupported = await client.post("/api/settings/model-fabric/canary", json={"profile_id": "own_server.text",
        "capability": "vision", "timeout_seconds": 40})
    assert unsupported.status_code == 422


def test_ipv6_literal_unique_local_is_accepted():
    base = parse_base_url("http://[fd00::5]:18081/v1")
    assert base.ip_literal and ipaddress.ip_address(base.host) == ipaddress.ip_address("fd00::5")
    assert address_refusal(base.host, base.port, seraph_ports=frozenset()) is None


# ── Review follow-ups: pinning, resolution, deadlines, caps ─────


@pytest.mark.asyncio
async def test_https_pinning_sends_sni_and_host_to_the_pinned_ip():
    base = parse_base_url("https://gpu.example.lan:8443/v1")
    target = own_server_endpoint.pinned_target(base, ("10.0.0.5",))
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _json({"data": [{"id": MODEL}]})
    async with _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), trust_env=False,
            follow_redirects=False) as client:
        raw = await own_server_endpoint.read_pinned_response(client, target, "/models", body=None, key=None,
            timeout=5, cap=1024, method="GET")
    assert parse_models(raw) == ((MODEL,), 0)
    (request,) = seen
    assert request.url.scheme == "https" and request.url.host == "10.0.0.5" and request.url.port == 8443
    assert request.headers["host"] == "gpu.example.lan:8443"
    assert request.extensions["sni_hostname"] == "gpu.example.lan"
    # http never carries an SNI override.
    assert own_server_endpoint.pinned_target(parse_base_url(BASE_URL), (ADDRESS,)).extensions() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("addresses, code", [
    (["10.0.0.5", "fe80::1%eth0"], "own_server_address_zone_id_forbidden"),
    (["10.0.0.5", "224.0.0.1"], "own_server_address_multicast"),
    (["10.0.0.5", "::"], "own_server_address_unspecified"),
    (["10.0.0.5", "64:ff9b:1::a00:5"], "own_server_address_translated"),
    (["10.0.0.5", "192.168.1.9", "::ffff:8.8.8.8"], "own_server_address_public"),
])
async def test_resolver_results_refuse_the_whole_set(monkeypatch, addresses, code):
    async def resolve(_host, _port):
        return list(addresses)
    monkeypatch.setattr(own_server_endpoint, "system_resolver", resolve)
    with pytest.raises(OwnServerError) as refused:
        await own_server_endpoint.resolve_addresses(parse_base_url(BASE_URL))
    assert refused.value.code == code


@pytest.mark.asyncio
async def test_resolver_failure_and_deadline_before_contact(monkeypatch):
    from src.utils.clock import get_clock
    base = parse_base_url(BASE_URL)

    async def unresolvable(_host, _port):
        raise OSError("no such host")
    monkeypatch.setattr(own_server_endpoint, "system_resolver", unresolvable)
    with pytest.raises(OwnServerError) as changed:
        await own_server_endpoint.confirm_pinned_addresses(base, (ADDRESS,))
    assert changed.value.code == "own_server_address_changed"
    # No time left: refused before any lookup with the stable code.
    with pytest.raises(OwnServerError) as late:
        await own_server_endpoint.confirm_pinned_addresses(base, (ADDRESS,), deadline=get_clock().time() - 1)
    assert late.value.code == "own_server_deadline_insufficient"
    # A lookup still running at the deadline is cut there: the lookup is
    # bounded by the time left, and its timeout is the stable code.
    bounds: list[float] = []

    async def never(_host, _port):
        raise AssertionError("the bounded lookup is not awaited past its deadline")

    async def expired_wait(awaitable, timeout):
        bounds.append(timeout)
        awaitable.close()
        raise asyncio.TimeoutError()
    monkeypatch.setattr(own_server_endpoint, "system_resolver", never)
    monkeypatch.setattr(own_server_endpoint, "_wait_for", expired_wait)
    deadline = get_clock().time() + 5
    with pytest.raises(OwnServerError) as cut:
        await own_server_endpoint.resolve_addresses(base, deadline=deadline)
    assert cut.value.code == "own_server_deadline_insufficient"
    assert len(bounds) == 1 and 0 < bounds[0] <= 5


@pytest.mark.asyncio
async def test_ip_literal_is_judged_again_before_each_request():
    from src.execution.agent_network_allowlist import seraph_ports
    port = sorted(seraph_ports())[0]
    loopback = parse_base_url(f"http://127.0.0.1:{port}/v1")
    with pytest.raises(OwnServerError) as refused:
        await own_server_endpoint.confirm_pinned_addresses(loopback, ("127.0.0.1",))
    assert refused.value.code == "own_server_address_seraph_port"
    await own_server_endpoint.confirm_pinned_addresses(parse_base_url("http://10.0.0.5:18081/v1"), ("10.0.0.5",))


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_seraph_loopback_port_is_refused_by_the_check_api(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch):
    from src.execution.agent_network_allowlist import seraph_ports
    server = OwnServer().install(monkeypatch)
    await _login(client, monkeypatch)
    assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
        "inference_lane": {}})).status_code == 200
    port = sorted(seraph_ports())[0]
    refused = await _check(client, 3, base_url=f"http://127.0.0.1:{port}/v1")
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == "own_server_address_seraph_port"
    assert server.requests == [] and read_own_server_endpoint() is None


def _transport_call(*, deadline_at, body=None, stream=False):
    from types import SimpleNamespace
    from src.model_fabric.own_server import OwnServerCall
    return OwnServerCall(context=SimpleNamespace(deadline_at=deadline_at), decision=None, proof_hashes=(),
        body=body or {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": stream},
        key=None, base=parse_base_url(BASE_URL), addresses=(ADDRESS,), endpoint_revision=1,
        inference_timeout_seconds=30.0, stream=stream)


@pytest.mark.asyncio
async def test_caps_duplicate_keys_and_deadlines_fail_without_adopting(monkeypatch):
    from src.model_fabric.own_server import OwnServerStreamState, own_server_stream_transport, own_server_transport
    from src.utils.clock import get_clock
    server = OwnServer().install(monkeypatch)
    target = own_server_endpoint.pinned_target(parse_base_url(BASE_URL), (ADDRESS,))
    replies: list[httpx.Response] = []
    server.handler = lambda request: (server.requests.append(request), replies.pop(0))[1]

    # A response past its cap.
    replies.append(httpx.Response(200, stream=_Body([b'{"x":"' + b"a" * 2048 + b'"}'])))
    async with own_server_http_client() as http:
        with pytest.raises(OwnServerError) as large:
            await own_server_endpoint.read_pinned_response(http, target, "/chat/completions", body=b"{}", key=None,
                timeout=5, cap=1024)
    assert large.value.code == "own_server_response_too_large"
    # A stream past its cap.
    event = b"data: " + json.dumps({"id": "c", "model": MODEL, "choices": [{"index": 0,
        "delta": {"content": "x" * 200}}]}).encode() + b"\n\n"
    replies.append(httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Body([event] * 8)))
    async with own_server_http_client() as http:
        with pytest.raises(OwnServerError) as long_stream:
            async for _event in own_server_endpoint.stream_pinned_events(http, target, "/chat/completions",
                    body=b"{}", key=None, stream_deadline=get_clock().monotonic() + 5, cap=512,
                    on_open=lambda _headers: None):
                pass
    assert long_stream.value.code == "own_server_response_too_large"
    # A stream already past its deadline is never sent.
    sent = len(server.requests)
    async with own_server_http_client() as http:
        with pytest.raises(OwnServerError) as expired:
            async for _event in own_server_endpoint.stream_pinned_events(http, target, "/chat/completions",
                    body=b"{}", key=None, stream_deadline=get_clock().monotonic() - 1, cap=512,
                    on_open=lambda _headers: None):
                pass
    assert expired.value.code == "own_server_timeout" and len(server.requests) == sent
    # Duplicate JSON keys are an invalid response, never an answer.
    replies.append(httpx.Response(200, stream=_Body([b'{"model":"m","model":"n","choices":[]}'])))
    with pytest.raises(OwnServerError) as duplicate:
        await own_server_transport(_transport_call(deadline_at=get_clock().time() + 30))
    assert duplicate.value.code == "own_server_response_invalid"
    # The caller's deadline already passed: refused before contact.
    sent = len(server.requests)
    with pytest.raises(OwnServerError) as late:
        await own_server_transport(_transport_call(deadline_at=get_clock().time() - 1))
    assert late.value.code == "own_server_deadline_insufficient" and len(server.requests) == sent
    with pytest.raises(OwnServerError) as late_stream:
        async for _text in own_server_stream_transport(_transport_call(deadline_at=get_clock().time() - 1,
                stream=True), OwnServerStreamState()):
            pass
    assert late_stream.value.code == "own_server_deadline_insufficient" and len(server.requests) == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_recheck_during_an_in_flight_request_is_refused_by_the_precontact_guard(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch):
    from src.approval.runtime import reset_runtime_context
    from src.model_fabric.caller_context import build_canonical_inference_context
    from src.model_fabric.own_server import own_server_precontact_reason, prepare_own_server_call
    server, operator, _ = await _ready(client, monkeypatch)
    tokens = _bind(operator)
    try:
        messages = [{"role": "user", "content": "Summarize."}]
        context = build_canonical_inference_context("end_of_day_goal_report", payload=messages, output_tokens=64,
            timeout_seconds=60, principal=operator.principal, session_id=operator.session_id)
        call = await prepare_own_server_call(context=context, messages=messages, temperature=0.2, max_tokens=64)
        assert own_server_precontact_reason(call) is None
        # Same addresses: the revision stays and the prepared call still may go.
        revision = read_model_fabric_configuration().egress_revision
        assert (await _check(client, revision, base_url=BASE_URL)).status_code == 200
        assert own_server_precontact_reason(call) is None
        # Another address set while the request waits: refused before contact.
        server.addresses = ["100.101.102.104"]
        server.allowed = {ADDRESS, "100.101.102.104"}
        assert (await _check(client, revision, base_url=BASE_URL)).status_code == 200
        assert own_server_precontact_reason(call) == "own_server_not_checked"
    finally:
        reset_runtime_context(tokens)
    assert all(request.method == "GET" for request in server.requests)


class TwoHostServer(OwnServer):
    """The same fixture server reachable under a second name."""

    OTHER_HOST = "gpu2.tail1234.ts.net"

    async def resolve(self, host, port):
        assert host in (HOST, self.OTHER_HOST) and port == PORT, f"unexpected lookup {host}:{port}"
        return list(self.addresses)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_stored_key_never_follows_a_new_address(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch):
    from src.approval.runtime import reset_runtime_context
    from src.auth.service import authenticate_session
    server = TwoHostServer().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    await _configure(client, server, key=SERVER_KEY)
    operator = await authenticate_session(owner["session_id"], touch=False)
    other_url = f"http://{TwoHostServer.OTHER_HOST}:{PORT}/v1"
    revision = read_model_fabric_configuration().egress_revision
    # Checking another address never sends the stored key, and never
    # replaces the record the working saved slot uses.
    saved_record = read_own_server_endpoint()
    checked = await _check(client, revision, base_url=other_url)
    assert checked.status_code == 200 and checked.json()["own_server_check"]["saved"] is False
    assert "authorization" not in server.requests[-1].headers
    assert server.requests[-1].headers["host"] == f"{TwoHostServer.OTHER_HOST}:{PORT}"
    assert read_own_server_endpoint() == saved_record
    assert checked.json()["own_server"]["status"] == "ready"
    candidate_revision = checked.json()["own_server_check"]["endpoint_revision"]
    assert candidate_revision > saved_record.revision
    # A second unsaved check never hands out a revision twice.
    server.addresses = ["100.101.102.104"]
    server.allowed = {ADDRESS, "100.101.102.104"}
    again = await _check(client, revision, base_url=other_url)
    assert again.json()["own_server_check"]["endpoint_revision"] > candidate_revision
    # Saving the new address without a key drops the stored key.
    moved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": revision,
        "own_server": {"base_url": other_url, "slots": {"text": slot_payload()}}})
    assert moved.status_code == 200, moved.text
    status = moved.json()["own_server"]
    assert status["key_present"] is False and status["status"] == "ready"
    assert await vault_repository.get("own_server_api_key") is None
    assert read_own_server_endpoint().base_url == other_url
    tokens = _bind(operator)
    try:
        before = len(server.requests)
        await _report(operator)()
        (sent,) = server.requests[before:]
        assert sent.headers["host"] == f"{TwoHostServer.OTHER_HOST}:{PORT}"
        assert "authorization" not in sent.headers
    finally:
        reset_runtime_context(tokens)
    # The stored key only ever went to the address it was entered for.
    for request in server.requests:
        if request.headers["host"].startswith(TwoHostServer.OTHER_HOST):
            assert "authorization" not in request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_a_new_or_cleared_key_withdraws_consent(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch):
    server, _operator, _ = await _ready(client, monkeypatch, key=SERVER_KEY)
    revision = read_model_fabric_configuration().egress_revision
    changed = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": revision,
        "own_server": {"api_key": "another-private-own-server-key"}})
    assert changed.status_code == 200, changed.text
    slot = changed.json()["own_server"]["slots"]["text"]
    assert slot["consent_current"] is False and slot["reason_code"] == "own_server_purpose_consent_required"
    assert HOST in slot["reason_label"] and "Settings → Model" in slot["reason_label"]
    revision = read_model_fabric_configuration().egress_revision
    again = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": revision,
        "own_server": {"slots": {"text": slot_payload()}}})
    assert again.json()["own_server"]["slots"]["text"]["consent_current"] is True
    revision = read_model_fabric_configuration().egress_revision
    cleared = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": revision,
        "own_server": {"clear_api_key": True}})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["own_server"]["slots"]["text"]["consent_current"] is False
    assert cleared.json()["own_server"]["key_present"] is False
    assert await vault_repository.get("own_server_api_key") is None
    assert all(request.method == "GET" for request in server.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_endpoint_record_writes_never_go_backwards(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch):
    from src.model_fabric.configuration import mark_own_server_address_changed, write_own_server_endpoint
    await _ready(client, monkeypatch)
    current = read_own_server_endpoint()
    newer = replace(current, revision=current.last_revision + 1, last_revision=current.last_revision + 1,
        addresses=("100.101.102.104",))
    write_own_server_endpoint(newer)
    # A marker for the older record never touches the newer one.
    mark_own_server_address_changed(current)
    assert read_own_server_endpoint() == newer
    # An older record is refused outright.
    with pytest.raises(ValueError):
        write_own_server_endpoint(current)
    assert read_own_server_endpoint() == newer
    # No staging file is left behind.
    assert [path.name for path in model_fabric_workspace.iterdir() if path.name.endswith(".tmp")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_receipts_are_no_charge_with_the_pricing_basis(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch):
    from src.approval.runtime import reset_runtime_context
    from src.model_fabric.receipts import OWN_SERVER_PRICING_BASIS
    from src.model_fabric.repository import model_fabric_repository
    _server, operator, _ = await _ready(client, monkeypatch)
    tokens = _bind(operator)
    try:
        await _report(operator)()
    finally:
        reset_runtime_context(tokens)
    receipt = (await model_fabric_repository.latest_routes_for_runtime_paths(
        ("end_of_day_goal_report",)))["end_of_day_goal_report"]
    assert receipt.cost.kind == "no_charge" and receipt.cost.amount == 0
    assert receipt.cost.pricing_basis == OWN_SERVER_PRICING_BASIS
    assert receipt.cost.as_safe_dict()["pricing_basis"] == OWN_SERVER_PRICING_BASIS


@pytest.mark.asyncio
async def test_runtime_status_reports_the_own_server_chat_route(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch, isolated_broker):
    """ADR-040: with text on the own server, ``/api/runtime/status`` reports chat
    ready on the own-server route, naming the host; a blocked slot reports its
    plain reason. Reading status never contacts the server."""
    from src.model_fabric.configuration import mark_own_server_address_changed, read_own_server_endpoint

    server, _operator, _ = await _ready(client, monkeypatch)
    before = len(server.requests)
    payload = (await client.get("/api/runtime/status")).json()
    status = payload["effective_runtime"]
    assert payload["provider"] == "own_server" and payload["model"] == MODEL
    assert payload["active_profile"] == "own_server.text"
    assert status["provider"] == "own_server" and status["model"] == MODEL
    assert status["active_profile"] == "own_server.text" and status["inference_ready"] is True, status
    assert status["inference_readiness"]["status"] == "ready" and status["inference_readiness"]["reasons"] == []
    # #1484: the nested model-fabric readiness reports the route in use —
    # the own-server text slot — not the retired OpenRouter profile.
    assert payload["model_fabric"]["status"] == "ready"
    assert payload["model_fabric"]["inference_readiness"] == {
        **status["inference_readiness"], "profile_id": "own_server.text",
    }
    assert status["active_provider_policy"] == "own_server_only" and HOST in status["route_label"]
    assert status["own_server_label"] == f"Your own server — text is sent unencrypted to {HOST}"
    assert status["api_base"] == BASE_URL and status["tee_hosting_label"] is None and status["tee_verified"] is False
    assert status["cost_label"] == "operator's own server, no charge"
    from src.runtime_plugins.agent_turns import chat_runtime_status_text
    assert chat_runtime_status_text(status) == f"Chat is using {MODEL} via your own server."

    mark_own_server_address_changed(read_own_server_endpoint())
    blocked_payload = (await client.get("/api/runtime/status")).json()
    blocked = blocked_payload["effective_runtime"]
    assert blocked["inference_ready"] is False and blocked["provider"] == "none" and blocked["model"] == ""
    assert blocked["inference_readiness"]["reasons"] == ["own_server_address_changed"]
    assert blocked_payload["model_fabric"]["status"] == "blocked"
    assert blocked_payload["model_fabric"]["inference_readiness"] == {
        **blocked["inference_readiness"], "profile_id": "own_server.text",
    }
    assert HOST in blocked["inference_readiness"]["reason_label"]
    assert "Settings → Model" in blocked["inference_readiness"]["reason_label"]
    assert blocked_payload["provider"] == "none" and blocked_payload["model_label"] == "not configured"
    assert len(server.requests) == before  # status is local: no contact, no DNS


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["turn_too_short", "corrupt_base_url"])
async def test_runtime_status_blocks_instead_of_failing(client, model_fabric_workspace, keyless_openrouter,
        monkeypatch, isolated_broker, case):
    """A chat turn too short for any request reports a blocked own-server
    route; a stored base URL that no longer parses claims no own-server route.
    Either way the status endpoint answers and chat is not ready."""
    from src.model_fabric.own_server import own_server_chat_route_status

    server, _operator, _ = await _ready(client, monkeypatch)
    assert own_server_chat_route_status({})["inference_ready"] is True
    if case == "turn_too_short":
        monkeypatch.setattr("src.agent.direct_chat.direct_chat_turn_timeout", lambda: 2.5)
        route = own_server_chat_route_status({})
        assert route["inference_ready"] is False and route["provider"] == "none" and route["model"] == ""
        assert route["inference_readiness"]["status"] == "blocked"
        assert route["inference_readiness"]["reasons"] == ["own_server_deadline_insufficient"]
        assert "Settings → Model" in route["inference_readiness"]["reason_label"]
    else:
        # A stored URL that no longer parses makes the whole configuration
        # unreadable: no own-server route is claimed, and status still answers.
        def unparseable(_raw):
            raise own_server_endpoint.OwnServerError("own_server_base_url_invalid")
        monkeypatch.setattr(own_server_endpoint, "parse_base_url", unparseable)
        assert own_server_chat_route_status({}) is None
    response = await client.get("/api/runtime/status")
    assert response.status_code == 200
    status = response.json()["effective_runtime"]
    assert status["inference_ready"] is False and status["provider"] != "own_server"
    assert status["inference_readiness"]["status"] == "blocked"
    if case == "turn_too_short":
        assert status["inference_readiness"]["reasons"] == ["own_server_deadline_insufficient"]
    assert [request for request in server.requests if request.url.path.endswith("/chat/completions")] == []


def test_job_runtime_imports_first_in_a_fresh_process():
    """The provider worker imports job_runtime before anything else; the
    own-server pricing constants must not make that import circular."""
    import pathlib
    import subprocess
    import sys

    backend = pathlib.Path(__file__).resolve().parents[1]
    completed = subprocess.run([sys.executable, "-c", "import src.workflows.job_runtime"],
        cwd=backend, capture_output=True, text=True, timeout=120)
    assert completed.returncode == 0, completed.stderr[-2000:]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_canonical_chat_prefers_configured_own_server_without_openrouter_key(
    client,
    model_fabric_workspace,
    monkeypatch,
):
    from src.llm_runtime import build_model_kwargs, resolve_runtime_profile

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    await _ready(client, monkeypatch)

    assert resolve_runtime_profile(runtime_path="chat_agent") == "own_server.text"
    kwargs = build_model_kwargs(temperature=0.2, max_tokens=256, runtime_path="chat_agent")
    assert kwargs["runtime_profile"] == "own_server.text"
    assert kwargs["model_id"] == MODEL

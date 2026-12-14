"""Actual HTTPX transport interception; no claim of complete research admission.

#1484: the bounded nonstreaming transfer, its one-POST/unknown/bounded failure
guards and the final-policy deadline guard run on the live NEAR TEE text slot
transport (``near_tee_transport`` over ``read_near_response``). The retained
OpenRouter-only bounded transfer keeps its fallback-flag guard below.
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from tests.test_inference_accounting import accounting_db, request
from tests.near_tee_support import NEAR_TEE_TEXT_MODEL, write_near_tee_text_configuration
from src.llm_runtime import _governed_research_chat_completion, ProviderProfileConfigurationError
from src.model_fabric.accounting import bind_accounting_profile, bind_precontact_guard
from src.model_fabric.contracts import provider_uncertain_on_error
from src.model_fabric.near_client import near_request_headers
from src.model_fabric.near_tee import NEAR_TEE_RESPONSE_CAP, NearTeeCall, near_tee_precontact_reason, near_tee_transport
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.model_fabric.gpu_admission import GpuAdmissionUncertainError
from src.workflows.job_runtime import DurableJobRepository
from src.utils.clock import get_clock
from tests.support.clock import advance_until_done, fake_clock  # noqa: F401
from tests.support.sync import within
from tests.support.http_clients import async_client_with_transport


class ResponseStream(httpx.AsyncByteStream):
    def __init__(self, content, *, delay=0, drop=False):
        self.content, self.delay, self.drop = content, delay, drop
        self.yielded = 0
        self.closed = False

    async def __aiter__(self):
        if self.drop:
            raise httpx.ReadError("intercepted accepted POST dropped before response data")
        for offset in range(0, len(self.content), 4096):
            # The provider's pacing runs on the process clock, so under a fake
            # clock it moves only when the test advances time.
            await get_clock().sleep(self.delay)
            chunk = self.content[offset:offset+4096]
            self.yielded += len(chunk)
            yield chunk

    async def aclose(self):
        self.closed = True


NEAR_COMPLETIONS = "https://cloud-api.near.ai/v1/chat/completions"
NEAR_BILLING = "https://cloud-api.near.ai/v1/billing/costs"


def intercept_near(monkeypatch, stream, *, status=200, headers=None):
    """The NEAR TEE gateway: the completion POST answers with ``stream``;
    a billing readback finds the request (2 µUSD). Every completion POST is
    recorded in the returned list."""
    calls = []
    def handler(http_request):
        assert http_request.method == "POST"
        assert http_request.headers["accept-encoding"] == "identity"
        if str(http_request.url) == NEAR_BILLING:
            identity = json.loads(http_request.content)["requestIds"][0]
            return httpx.Response(200, stream=ResponseStream(json.dumps(
                {"requests": [{"requestId": identity, "costNanoUsd": 2_000}]}).encode()))
        assert str(http_request.url) == NEAR_COMPLETIONS
        calls.append(http_request)
        return httpx.Response(status, headers=headers, stream=stream)
    original = httpx.AsyncClient
    def check(kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        assert "transport" not in kwargs
    monkeypatch.setattr(httpx, "AsyncClient", async_client_with_transport(
        lambda: httpx.MockTransport(handler), base=original, check=check))
    return calls


def near_call(*, seconds=2):
    """One admitted NEAR TEE text-slot call whose request window is ``seconds``."""
    return NearTeeCall(context=SimpleNamespace(deadline_at=get_clock().time()+seconds),
        decision=SimpleNamespace(allowed=True), proof_hashes=(),
        body={"model": NEAR_TEE_TEXT_MODEL, "messages": [{"role": "user", "content": "quoted evidence"}],
            "max_tokens": 1024, "temperature": 0.0, "n": 1, "stream": False},
        key="intercepted-test-key", slot_name="text", inference_timeout_seconds=float(seconds),
        headers=near_request_headers(key="intercepted-test-key", no_aliasing=True, json_body=True))


async def near_slot_ledger():
    write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()
    return repository, RemoteInferenceAdmissionBroker(durable_accounting=True)


def near_execute(broker, operation_id, call):
    """The NEAR vertical's admitted execution: the slot binding, its precontact
    guard under the contact writer, and NEAR's uncertain-on-error lease."""
    bind_accounting_profile(operation_id, "near_tee.text")
    async def guarded():
        with bind_precontact_guard(lambda: near_tee_precontact_reason(call)):
            return await broker.execute(request(operation_id), lambda: near_tee_transport(call),
                uncertain_on_error=provider_uncertain_on_error("near_tee"))
    return guarded()


@pytest.mark.asyncio
async def test_bounded_research_http_positive_has_one_actual_post(accounting_db, monkeypatch):
    payload = {"id": "chatcmpl-envelope", "model": NEAR_TEE_TEXT_MODEL,
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "literal synthesis"}}]}
    stream = ResponseStream(json.dumps(payload).encode())
    calls = intercept_near(monkeypatch, stream)
    repository, broker = await near_slot_ledger()
    outcome = await near_execute(broker, "response-positive", near_call(seconds=30))
    assert outcome.text == "literal synthesis" and outcome.failure_code is None and outcome.cost_microusd == 2
    assert len(calls) == 1 and stream.closed
    (row,) = (await repository.inference_accounting_snapshot())["operations"]
    assert row["state"] == "settled" and row["actual_cost_microusd"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["oversized", "compressed", "truncated", "trickle", "drop", "5xx"])
async def test_actual_http_failure_is_one_post_unknown_and_bounded(accounting_db, monkeypatch, kind, fake_clock):
    repository, broker = await near_slot_ledger()
    headers = None
    status = 200
    oversized = NEAR_TEE_RESPONSE_CAP + 128 * 1024
    stream = ResponseStream(b"x" * oversized if kind == "oversized" else b"{}")
    if kind == "compressed":
        headers = {"content-encoding": "gzip"}
    elif kind == "truncated":
        headers = {"content-length": "100"}
    elif kind == "trickle":
        # Three 4 KiB chunks 0.6 s apart (1.8 s) against a 1.5 s request
        # window: the body keeps arriving and the absolute deadline still
        # cuts it mid-body.
        stream = ResponseStream(b"x" * (12 * 1024), delay=0.6)
    elif kind == "drop":
        stream = ResponseStream(b"", drop=True)
    elif kind == "5xx":
        status = 503
    calls = intercept_near(monkeypatch, stream, status=status, headers=headers)
    # The deadline is absolute from here; NEAR's precontact guard needs at
    # least one second of it left for the request itself.
    call = near_call(seconds=1.5 if kind == "trickle" else 2)
    # The deadline and the provider's pacing read the fake clock: time moves
    # only from one parked timer to the next, so the proof is the fake time
    # spent, not a wall-clock bound.
    executing = asyncio.ensure_future(near_execute(broker, "response-"+kind, call))
    if kind == "trickle":
        spent = await advance_until_done(fake_clock, executing, what=f"bounded research HTTP failure ({kind})")
    else:
        # Every other failure must end on its own: the clock is never advanced,
        # so a failure that waited for its deadline would hang to the liveness
        # bound instead of passing. (Advancing here raced the response close,
        # which still has awaits after the deadline timer is armed, #1223.)
        started_at = fake_clock.monotonic()
        await within(asyncio.wait({executing}), what=f"bounded research HTTP failure ({kind}) ending on its own")
        spent = fake_clock.monotonic() - started_at
    with pytest.raises(GpuAdmissionUncertainError):
        await executing
    # The absolute deadline cut the trickle mid-body; every other failure ends
    # on its own, with no time spent.
    assert spent == (1.5 if kind == "trickle" else 0)
    assert len(calls) == 1 and stream.closed
    assert stream.yielded <= NEAR_TEE_RESPONSE_CAP + 8192
    if kind == "oversized":
        assert stream.yielded < oversized
    if kind == "compressed":
        assert stream.yielded == 0
    if kind == "trickle":
        # Data was flowing when the deadline cut it, and it was cut early.
        assert 0 < stream.yielded < 12 * 1024
    snapshot = await repository.inference_accounting_snapshot()
    assert snapshot["accounting_continuity_verified"] is True
    assert snapshot["unpriced_requests"] == 1
    row = snapshot["operations"][0]
    assert row["state"] == "unknown" and row["contact_started_at"] is not None
    assert row["actual_cost_microusd"] is None


def intercept(monkeypatch, stream, *, status=200, headers=None):
    calls = []
    def handler(http_request):
        calls.append(http_request)
        return httpx.Response(status, headers=headers, stream=stream)
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", async_client_with_transport(
        lambda: httpx.MockTransport(handler), base=original))
    return calls


def arguments(*, seconds=1):
    return dict(decision=SimpleNamespace(allowed=True, selected=SimpleNamespace(
        adapter="openai_compatible_chat", endpoint="https://openrouter.ai/api/v1/chat/completions",
        profile=SimpleNamespace(provider_kind="openrouter"))),
        context=SimpleNamespace(deadline_at=get_clock().time()+seconds, fallback_allowed=False),
        body={"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "quoted evidence"}], "max_tokens": 1024},
        api_key="intercepted-test-key")


@pytest.mark.asyncio
async def test_research_fallback_flag_rejected_before_any_http(monkeypatch):
    stream = ResponseStream(b"{}")
    calls = intercept(monkeypatch, stream)
    kwargs = arguments()
    kwargs["context"].fallback_allowed = True
    with pytest.raises(ProviderProfileConfigurationError):
        await _governed_research_chat_completion(**kwargs)
    assert calls == []


@pytest.mark.asyncio
async def test_final_policy_check_consumes_original_transfer_deadline(accounting_db, monkeypatch, fake_clock):
    repository, broker = await near_slot_ledger()
    stream = ResponseStream(b"{}")
    calls = intercept_near(monkeypatch, stream)
    def slow_current_policy():
        fake_clock.advance(0.04)  # the final policy check outlasts the original request window
    monkeypatch.setattr("src.model_fabric.accounting.assert_current_inference_policy", slow_current_policy)
    # 1.02 s admitted; the final check leaves under the one second NEAR needs.
    with pytest.raises(Exception) as denied:
        await near_execute(broker, "response-final-policy", near_call(seconds=1.02))
    assert "near_tee_deadline_insufficient" in repr(denied.value) + repr(denied.value.__cause__)
    assert calls == []
    (row,) = (await repository.inference_accounting_snapshot())["operations"]
    assert row["contact_started_at"] is None and row["state"] != "unknown"

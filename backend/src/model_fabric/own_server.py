"""The operator's own model server as a text-slot provider (ADR-040).

A typed adapter of the existing model fabric beside the NEAR TEE one
(``near_tee.py``): the caller's canonical context is preflighted here before
any admission (slot policy, consent, checked endpoint, listed model, address
unchanged, input bound, selector), then the transport runs inside the one
shared broker lease with the same receipts and ledger. There is no fallback
between providers, slots or models: a connection error, HTTP error or
timeout fails the request with a precise ``own_server_*`` code.

Request contract: the OpenAI-compatible body the NEAR adapter builds, without
the NEAR-only parts (no ``x-no-aliasing``, no billing readback). The response
must name a model; Seraph records it but does not refuse another name.
Reasoning fields are never answer text. Every call settles at zero cost.

No import-time side effects; no global credential holder.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing, suppress
from dataclasses import dataclass, field
import json
import threading

from src.utils.clock import get_clock

from .contracts import (
    OWN_SERVER_PROVIDER_KIND,
    InferenceRequestContext,
    ModelCapability,
    NoCompliantModelRouteError,
    RouteDecision,
    bind_final_inference_payload,
)
from .gpu_admission import (
    GPU_PREEMPTED_BY_INTERACTIVE_REASON,
    GpuAdmissionLease,
    GpuPreemptedError,
    check_gpu_preemption,
    current_preemptible_lease,
)
from .own_server_endpoint import OwnServerBase, OwnServerError, bounded_model_id


OWN_SERVER_RESPONSE_CAP = 262144
OWN_SERVER_REQUEST_CAP = 4 * 1024 * 1024
OWN_SERVER_STREAM_CAP = 2 * 1024 * 1024
# The capability Test: one fixed request, no operator data (ADR-040 "Test").
OWN_SERVER_TEST_CAPABILITIES = frozenset({"text"})
# Per slot: text answers a fixed prompt; vision answers a fixed one-pixel
# image (``vision``) or runs the json_schema structured-output check
# (``structured_output``); embedding embeds one fixed text and measures the
# vector dimension (``embedding``).
OWN_SERVER_SLOT_TEST_CAPABILITIES: dict[str, frozenset[str]] = {
    "text": OWN_SERVER_TEST_CAPABILITIES,
    "vision": frozenset({"vision", "structured_output"}),
    "embedding": frozenset({"embedding"}),
}
OWN_SERVER_TEST_PROMPT = "Reply with the single word: ready"
OWN_SERVER_EMBEDDING_RESPONSE_CAP = 8 * 1024 * 1024


class OwnServerDenied(NoCompliantModelRouteError):
    """Precontact denial: nothing was reserved or sent."""

    def __init__(self, code: str, decision: RouteDecision | None = None):
        super().__init__((code,))
        self.code = code
        self.decision = decision


def _own_code(code: str) -> str:
    return "own_server_" + code.removeprefix("near_tee_") if code.startswith("near_tee_") else code


@dataclass(frozen=True)
class OwnServerCall:
    context: InferenceRequestContext
    decision: RouteDecision
    proof_hashes: tuple[str, ...]
    body: dict[str, object] = field(repr=False)
    key: str | None = field(repr=False)
    base: OwnServerBase | None = None
    addresses: tuple[str, ...] = ()
    endpoint_revision: int = 0
    slot_name: str = "text"
    inference_timeout_seconds: float = 0.0
    stream: bool = False
    tool_names: tuple[str, ...] = ()
    tool_choice: object = None
    # Embedding calls: inputs sent and the dimension the slot's Test measured.
    expected_count: int = 0
    dimension: int = 0


@dataclass(frozen=True)
class OwnServerOutcome:
    text: str | None = field(repr=False)
    failure_code: str | None
    response_model: str | None
    message: dict | None = field(default=None, repr=False)
    # ADR-040: the operator's own server never charges.
    cost_microusd: int = 0


@dataclass
class OwnServerStreamState:
    """Outcome of one admitted own-server stream, read after the lease closes."""

    failure_code: str | None = None
    response_model: str | None = None
    delivered: bool = False
    stream_ended_at: float | None = None
    stop_requested: bool = False
    caller_cancelled: bool = False


def _named_model(payload: object) -> tuple[dict | None, str | None, str | None]:
    """(payload with the expected model, recorded response model, failure).

    The response must name a model; any bounded name is recorded and none is
    refused, because many servers report a path or an alias (ADR-040).
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str) or not payload["model"]:
        return None, None, "own_server_model_missing"
    return payload, bounded_model_id(payload["model"]), None


def own_server_answer(payload: object, model: str) -> tuple[str | None, str | None, str | None]:
    """Return (answer, failure, response model). Reasoning is never answer text."""
    from .near_tee import near_tee_answer
    named, response_model, failure = _named_model(payload)
    if failure is not None:
        return None, failure, None
    text, failure = near_tee_answer({**named, "model": model}, model)
    return text, (_own_code(failure) if failure else None), response_model


def own_server_agent_message(payload: object, model: str, *, tool_names: tuple[str, ...],
                             tool_choice: object) -> tuple[dict | None, str | None, str | None]:
    from .near_tee import near_tee_agent_message
    named, response_model, failure = _named_model(payload)
    if failure is not None:
        return None, failure, None
    message, failure = near_tee_agent_message({**named, "model": model}, model, tool_names=tool_names,
        tool_choice=tool_choice)
    return message, (_own_code(failure) if failure else None), response_model


async def prepare_own_server_call(
    *,
    context: InferenceRequestContext,
    messages: list[dict[str, object]],
    temperature: float,
    max_tokens: int,
    now: float | None = None,
    stream: bool = False,
    allow_tool_streaming: bool = False,
    tools: list[dict[str, object]] | None = None,
    tool_choice: object = None,
    stop: list[str] | None = None,
    response_format: dict[str, object] | None = None,
) -> OwnServerCall:
    """All precontact gates; raises ``OwnServerDenied`` before any admission."""
    from .configuration import (OWN_SERVER_IMPLEMENTED_SLOTS, capture_own_server_credential,
        mark_own_server_address_changed, own_server_endpoint_for, own_server_profile_for_slot, own_server_slot,
        route_slot_for_task_class)
    from .effective_policy import current_own_server_policy
    from .near_tee import NearTeeDenied, _transport_tool_choice, _transport_tools, near_tee_response_format, near_tee_text_body
    from .own_server_endpoint import confirm_pinned_addresses, parse_base_url
    from .selector import candidate_from_profile, select_route

    if context.allowed_provider_kinds != (OWN_SERVER_PROVIDER_KIND,) or context.fallback_allowed:
        raise OwnServerDenied("own_server_route_invalid")
    try:
        slot_name = route_slot_for_task_class(context.requirements.task_class)
    except ValueError as exc:
        raise OwnServerDenied(str(exc)) from None
    if slot_name not in OWN_SERVER_IMPLEMENTED_SLOTS:
        raise OwnServerDenied("own_server_slot_not_implemented")
    if slot_name != "text":
        # Vision and embedding have their own adapters (own_server_vision,
        # own_server_embeddings); this is the text-slot request shape only.
        raise OwnServerDenied("own_server_slot_adapter_mismatch")
    capabilities = set(context.requirements.capabilities)
    if (ModelCapability.STREAMING.value in capabilities) != bool(stream):
        raise OwnServerDenied("own_server_streaming_mismatch")
    if (ModelCapability.TOOL_USE.value in capabilities) != bool(tools):
        raise OwnServerDenied("own_server_tool_use_mismatch")
    if stream and tools and not allow_tool_streaming:
        raise OwnServerDenied("own_server_streaming_tools_unsupported")
    try:
        configured, _digest = current_own_server_policy(slot_name)
    except PermissionError as exc:
        raise OwnServerDenied(str(exc) or "own_server_policy_unavailable") from None
    setup = configured.own_server
    slot = own_server_slot(configured, slot_name)
    record = own_server_endpoint_for(configured)
    profile = own_server_profile_for_slot(slot_name, slot, setup, record)
    if context.allowed_profile_ids != (profile.id,):
        raise OwnServerDenied("profile_not_allowed")
    try:
        key = await capture_own_server_credential(expected_revision=configured.egress_revision,
            expected_fingerprint=setup.credential_fingerprint)
    except PermissionError as exc:
        raise OwnServerDenied(str(exc) or "own_server_credential_unavailable") from None
    try:
        body = near_tee_text_body(slot, messages=messages, temperature=temperature, max_tokens=max_tokens,
            stream=stream, tools=bool(tools))
        tool_names: tuple[str, ...] = ()
        if tools:
            body["tools"], tool_names = _transport_tools(tools)
            tool_choice = _transport_tool_choice("auto" if tool_choice is None else tool_choice, tool_names)
            body["tool_choice"] = tool_choice
        else:
            tool_choice = None
        if response_format is not None:
            if ModelCapability.STRUCTURED_OUTPUT.value not in capabilities:
                raise OwnServerDenied("own_server_request_invalid")
            body["response_format"] = near_tee_response_format(response_format)
        apply_own_server_text_options(body, slot=slot, record=record)
    except NearTeeDenied as denied:
        raise OwnServerDenied(_own_code(denied.code)) from None
    if stop:
        if (not isinstance(stop, list) or len(stop) > 4
                or any(not isinstance(item, str) or not item or len(item) > 256 for item in stop)):
            raise OwnServerDenied("own_server_request_invalid")
        body["stop"] = list(stop)
    if len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) > OWN_SERVER_REQUEST_CAP:
        raise OwnServerDenied("own_server_request_too_large")
    bound = bind_final_inference_payload(context, body)
    checked = get_clock().time() if now is None else now
    inference_timeout = min(float(slot.timeout_seconds), bound.deadline_at - checked)
    if inference_timeout < 1:
        raise OwnServerDenied("own_server_deadline_insufficient")
    base = parse_base_url(setup.base_url)
    try:
        # A local resolver lookup bounded by the caller's deadline; the server
        # itself is not contacted.
        await confirm_pinned_addresses(base, record.addresses, deadline=bound.deadline_at)
    except OwnServerError as exc:
        if exc.code == "own_server_address_changed":
            mark_own_server_address_changed(record)
        raise OwnServerDenied(exc.code) from None
    candidate = candidate_from_profile(profile)
    decision = select_route(bound, (candidate,), (), now=now, target_model_id=slot.model_id, target_api_key=key)
    if not decision.allowed:
        reason = next((item.reason_code for item in decision.rejections), "no_compliant_route")
        raise OwnServerDenied(reason, decision)
    return OwnServerCall(context=bound, decision=decision, proof_hashes=decision.proof_hashes, body=body, key=key,
        base=base, addresses=record.addresses, endpoint_revision=record.revision, slot_name=slot_name,
        inference_timeout_seconds=inference_timeout, stream=bool(stream), tool_names=tool_names,
        tool_choice=tool_choice)


def own_server_precontact_reason(call: OwnServerCall, *, now: float | None = None) -> str | None:
    """Checks that must hold when bytes would leave; run under the contact writer."""
    from .accounting import assert_current_inference_policy
    from .configuration import read_own_server_endpoint
    from .near_tee_egress import slot_egress_reason
    if reason := slot_egress_reason(call):
        # #1184: a consented code-egress request is still its exact body and target.
        return reason
    try:
        assert_current_inference_policy()
    except Exception as exc:
        return getattr(exc, "code", None) or "provider_policy_revision_changed"
    record = read_own_server_endpoint()
    if record is None or record.revision != call.endpoint_revision or record.addresses != call.addresses:
        return "own_server_not_checked"
    if record.address_changed:
        return "own_server_address_changed"
    checked = get_clock().time() if now is None else now
    if min(call.inference_timeout_seconds, call.context.deadline_at - checked) < 1:
        return "own_server_deadline_insufficient"
    return None


async def _pinned(call_base: OwnServerBase, addresses: tuple[str, ...], revision: int, *, deadline: float):
    """Re-check right before contact, bounded by ``deadline``; any refusal is before anything is sent."""
    from .configuration import mark_own_server_address_changed, read_own_server_endpoint
    from .own_server_endpoint import confirm_pinned_addresses, pinned_target
    try:
        await confirm_pinned_addresses(call_base, addresses, deadline=deadline)
    except OwnServerError as exc:
        if exc.code != "own_server_address_changed":
            raise
        record = read_own_server_endpoint()
        if record is not None and record.revision == revision:
            mark_own_server_address_changed(record)
        raise OwnServerError("own_server_address_changed") from None
    return pinned_target(call_base, addresses)


def _window(call: OwnServerCall) -> float:
    """Seconds this request may still use: the slot timeout and the caller's
    deadline, whichever ends first. None left refuses before contact."""
    remaining = min(call.inference_timeout_seconds, call.context.deadline_at - get_clock().time())
    if remaining <= 0:
        raise OwnServerError("own_server_deadline_insufficient")
    return remaining


async def _await_abort_event(event: asyncio.Event | threading.Event) -> None:
    """Wait for either an asyncio.Event (zero-poll) or a threading.Event (no leaked thread)."""
    if isinstance(event, asyncio.Event):
        await event.wait()
        return
    while not event.is_set():
        await asyncio.sleep(0.01)


async def _run_preemptible(
    coro,
    *,
    preemption_lease: GpuAdmissionLease | None,
    cancel_event: threading.Event | None = None,
):
    """Await ``coro`` while watching cooperative preemption and optional cancel events.

    Always cancels and drains ``coro`` before returning or raising so HTTP
    streams and sockets close deterministically.
    """
    try:
        check_gpu_preemption(preemption_lease)
        preemption_event = (
            preemption_lease.preemption_event
            if preemption_lease is not None
            else None
        )
        if preemption_event is None and cancel_event is None:
            return await coro
        work_task = asyncio.create_task(coro)
    except BaseException:
        coro.close()
        raise
    waiters: list[asyncio.Task[str]] = []

    async def _watch(event: asyncio.Event | threading.Event, kind: str) -> str:
        await _await_abort_event(event)
        return kind

    if preemption_event is not None:
        waiters.append(asyncio.create_task(_watch(preemption_event, "preempt")))
    if cancel_event is not None:
        waiters.append(asyncio.create_task(_watch(cancel_event, "cancel")))

    try:
        done, _pending = await asyncio.wait(
            {work_task, *waiters},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work_task in done:
            result = work_task.result()
            check_gpu_preemption(preemption_lease)
            return result
        aborted_by_preemption = preemption_lease is not None and preemption_lease.preemption_requested
        work_task.cancel()
        with suppress(asyncio.CancelledError):
            await work_task
        if aborted_by_preemption:
            raise GpuPreemptedError(reason=GPU_PREEMPTED_BY_INTERACTIVE_REASON)
        return None
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await waiter
        if not work_task.done():
            work_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await work_task


async def own_server_transport(call: OwnServerCall) -> OwnServerOutcome:
    """The admitted provider callback; runs only inside the broker lease."""
    from .near_client import strict_json_object
    from .near_tee import near_tee_finish_reason
    from .own_server_endpoint import own_server_http_client, read_pinned_response

    preemption_lease = current_preemptible_lease()
    check_gpu_preemption(preemption_lease)
    target = await _pinned(call.base, call.addresses, call.endpoint_revision,
        deadline=min(call.context.deadline_at, get_clock().time() + call.inference_timeout_seconds))
    encoded = json.dumps(call.body, ensure_ascii=False, separators=(",", ":")).encode()
    model = str(call.body["model"])
    timeout = _window(call)
    check_gpu_preemption(preemption_lease)

    async def _fetch() -> bytes:
        async with own_server_http_client() as client:
            return await read_pinned_response(
                client,
                target,
                "/chat/completions",
                body=encoded,
                key=call.key,
                timeout=timeout,
                cap=OWN_SERVER_RESPONSE_CAP,
                preemption_check=(lambda: check_gpu_preemption(preemption_lease))
                if preemption_lease is not None
                else None,
            )

    raw = await _run_preemptible(_fetch(), preemption_lease=preemption_lease)
    try:
        payload = strict_json_object(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise OwnServerError("own_server_response_invalid") from None
    message = None
    if call.tool_names:
        message, failure, response_model = own_server_agent_message(payload, model, tool_names=call.tool_names,
            tool_choice=call.tool_choice)
        text = message.get("content") if message is not None else None
    else:
        text, failure, response_model = own_server_answer(payload, model)
    if failure is None and near_tee_finish_reason(payload) == "length" and "response_format" in call.body:
        failure = "own_server_output_truncated"
    del raw, payload
    if failure is not None:
        text = message = None
    return OwnServerOutcome(text=text, failure_code=failure, response_model=response_model, message=message)


async def own_server_tool_stream_transport(call: OwnServerCall, *, on_delta=None) -> OwnServerOutcome:
    """Stream an own-server agent/direct completion, emitting live deltas and returning the assembled outcome."""
    from .near_tee import near_tee_finish_reason
    from .own_server_endpoint import own_server_http_client, stream_pinned_events
    from .own_server_stream_tools import OwnServerToolStreamReader, get_own_server_stream_cancel_event

    if not call.stream or call.body.get("stream") is not True:
        raise OwnServerError("own_server_stream_request_invalid")
    preemption_lease = current_preemptible_lease()
    check_gpu_preemption(preemption_lease)
    cancel_event = get_own_server_stream_cancel_event()
    if cancel_event is not None and cancel_event.is_set():
        return OwnServerOutcome(text=None, failure_code="own_server_stream_cancelled", response_model=None, message=None)
    target = await _pinned(
        call.base,
        call.addresses,
        call.endpoint_revision,
        deadline=min(call.context.deadline_at, get_clock().time() + call.inference_timeout_seconds),
    )
    encoded = json.dumps(call.body, ensure_ascii=False, separators=(",", ":")).encode()
    model = str(call.body["model"])
    stream_seconds = _window(call)
    stream_deadline = get_clock().monotonic() + stream_seconds
    reader = OwnServerToolStreamReader(model, expect_tools=bool(call.tool_names), on_delta=on_delta)
    opened: list = []
    failure: str | None = None
    preemption_check = (
        (lambda: check_gpu_preemption(preemption_lease))
        if preemption_lease is not None
        else None
    )

    async def _pump_stream() -> str | None:
        async with own_server_http_client() as client:
            async with aclosing(
                stream_pinned_events(
                    client,
                    target,
                    "/chat/completions",
                    body=encoded,
                    key=call.key,
                    stream_deadline=stream_deadline,
                    cap=OWN_SERVER_STREAM_CAP,
                    on_open=opened.append,
                    preemption_check=preemption_check,
                )
            ) as events:
                async for event in events:
                    check_gpu_preemption(preemption_lease)
                    if cancel_event is not None and cancel_event.is_set():
                        return "own_server_stream_cancelled"
                    err = reader.feed_event(event)
                    if err is not None:
                        return err
                    check_gpu_preemption(preemption_lease)
                    if cancel_event is not None and cancel_event.is_set():
                        return "own_server_stream_cancelled"
        return None

    if cancel_event is not None or (
        preemption_lease is not None and preemption_lease.preemption_event is not None
    ):
        failure = await _run_preemptible(
            _pump_stream(),
            preemption_lease=preemption_lease,
            cancel_event=cancel_event,
        )
        if failure is None and cancel_event is not None and cancel_event.is_set():
            failure = "own_server_stream_cancelled"
    else:
        failure = await _pump_stream()
    if failure is not None:
        return OwnServerOutcome(
            text=None,
            failure_code=failure,
            response_model=reader.response_model,
            message=None,
        )
    payload = reader.build_payload()
    message = None
    if call.tool_names:
        message, failure, response_model = own_server_agent_message(
            payload, model, tool_names=call.tool_names, tool_choice=call.tool_choice
        )
        text = message.get("content") if message is not None else None
    else:
        text, failure, response_model = own_server_answer(payload, model)
    if failure is None and near_tee_finish_reason(payload) == "length" and "response_format" in call.body:
        failure = "own_server_output_truncated"
    if failure is not None:
        text = message = None
    return OwnServerOutcome(text=text, failure_code=failure, response_model=response_model, message=message)


class _OwnServerStreamReader:
    """Validates stream events like the NEAR reader; the model is recorded, not enforced."""

    def __init__(self, model: str):
        from .near_tee import _StreamReader
        self.model = model
        self.inner = _StreamReader(model)
        self.response_model: str | None = None

    @property
    def finish_reason(self):
        return self.inner.finish_reason

    def delta(self, event: object) -> tuple[str | None, str | None]:
        if isinstance(event, dict) and "model" in event:
            if not isinstance(event["model"], str) or not event["model"]:
                return None, "own_server_model_missing"
            self.response_model = self.response_model or bounded_model_id(event["model"])
            event = {**event, "model": self.model}
        text, failure = self.inner.delta(event)
        return text, (_own_code(failure) if failure else None)


async def _own_server_stream_deltas(client, target, *, body: dict[str, object], key: str | None,
                                    stream_seconds: float, reader: _OwnServerStreamReader, opened: list,
                                    preemption_check=None):
    from .own_server_endpoint import stream_pinned_events
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    stream_deadline = get_clock().monotonic() + stream_seconds
    async with aclosing(stream_pinned_events(client, target, "/chat/completions", body=encoded, key=key,
            stream_deadline=stream_deadline, cap=OWN_SERVER_STREAM_CAP, on_open=opened.append,
            preemption_check=preemption_check)) as events:
        async for event in events:
            text, failure = reader.delta(event)
            if failure is not None:
                raise OwnServerError(failure)
            if text:
                yield text


async def own_server_stream_transport(call: OwnServerCall, state: OwnServerStreamState):
    """The admitted streaming callback; runs only inside the broker lease.

    Answer deltas are yielded as they arrive and never retracted. A failure
    after the response opened is recorded on ``state`` (the request failed at
    zero cost); one before any response is raised. A consumer that stops
    reading ends the server stream at the next delta.
    """
    from .own_server_endpoint import own_server_http_client
    from .own_server_stream_tools import get_own_server_stream_cancel_event

    if not call.stream or call.tool_names or call.body.get("stream") is not True:
        raise OwnServerError("own_server_stream_request_invalid")
    preemption_lease = current_preemptible_lease()
    check_gpu_preemption(preemption_lease)
    cancel_event = get_own_server_stream_cancel_event()
    if cancel_event is not None and cancel_event.is_set():
        raise OwnServerError("own_server_stream_cancelled")
    target = await _pinned(call.base, call.addresses, call.endpoint_revision,
        deadline=min(call.context.deadline_at, get_clock().time() + call.inference_timeout_seconds))
    reader = _OwnServerStreamReader(str(call.body["model"]))
    opened: list = []
    failure = None
    preemption_check = (
        (lambda: check_gpu_preemption(preemption_lease))
        if preemption_lease is not None
        else None
    )
    async with own_server_http_client() as client:
        stream_seconds = _window(call)
        try:
            async with aclosing(_own_server_stream_deltas(client, target, body=call.body, key=call.key,
                    stream_seconds=stream_seconds, reader=reader, opened=opened,
                    preemption_check=preemption_check)) as deltas:
                while True:
                    check_gpu_preemption(preemption_lease)
                    try:
                        text = await _run_preemptible(
                            deltas.__anext__(),
                            preemption_lease=preemption_lease,
                            cancel_event=cancel_event,
                        )
                    except StopAsyncIteration:
                        break
                    if text is None and cancel_event is not None and cancel_event.is_set():
                        failure = "own_server_stream_cancelled"
                        break
                    if text is None:
                        continue
                    check_gpu_preemption(preemption_lease)
                    if cancel_event is not None and cancel_event.is_set():
                        failure = "own_server_stream_cancelled"
                        break
                    state.delivered = True
                    yield text
                    check_gpu_preemption(preemption_lease)
                    if state.stop_requested or (cancel_event is not None and cancel_event.is_set()):
                        failure = "own_server_stream_cancelled"
                        break
        except GpuPreemptedError:
            state.failure_code = GPU_PREEMPTED_BY_INTERACTIVE_REASON
            state.response_model = reader.response_model
            state.stream_ended_at = get_clock().time()
            raise
        except OwnServerError as exc:
            if not opened:
                raise
            failure = exc.code
        except asyncio.CancelledError:
            if not opened:
                raise
            state.caller_cancelled = True
            failure = "own_server_stream_cancelled"
    state.stream_ended_at = get_clock().time()
    if failure is None and not state.delivered:
        failure = "own_server_output_truncated" if reader.finish_reason == "length" else "own_server_empty_output"
    if failure is None and reader.finish_reason not in ("stop", "length"):
        failure = "own_server_stream_incomplete"
    state.failure_code = failure
    state.response_model = reader.response_model


def own_server_slot_of(profile) -> str:
    from .configuration import own_server_slot_for_profile
    return own_server_slot_for_profile(getattr(profile, "id", None)) or "text"


def own_server_test_body(profile, *, max_tokens: int, capability: str = "text") -> dict[str, object]:
    """The fixed Test request of ``capability``: no operator data (ADR-040 "Test")."""
    slot = own_server_slot_of(profile)
    if slot == "embedding":
        from .near_tee_embeddings import EMBEDDING_CANARY_TEXT
        return {"model": profile.model, "input": EMBEDDING_CANARY_TEXT}
    controls = (profile.options or {}).get("_seraph_own_server", {})
    temperature = controls.get("temperature")
    tokens = max(1, min(int(max_tokens), int(profile.max_output_tokens or 1)))
    if slot == "vision":
        from .near_tee_vision import structured_check_body
        body = structured_check_body(model=profile.model, structured=capability == "structured_output",
            max_tokens=tokens)
        if capability == "vision":
            body["messages"][0]["content"][0]["text"] = OWN_SERVER_TEST_PROMPT
    else:
        body = {"model": profile.model, "messages": [{"role": "user", "content": OWN_SERVER_TEST_PROMPT}],
            "max_tokens": tokens}
    body.update({
        "temperature": float(0.0 if temperature is None else temperature),
        "n": 1,
        "stream": False,
        "reasoning_effort": "none",
    })
    return body


def _structured_check_passed(text: str | None) -> bool:
    from .near_client import strict_json_object
    try:
        value = strict_json_object((text or "").strip().encode())
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False
    return isinstance(value, dict) and set(value) == {"ok"} and type(value["ok"]) is bool


def own_server_embedding_vectors(payload: object, *, model: str, expected_count: int,
                                 dimension: int | None) -> tuple[list[list[float]] | None, str | None, str | None]:
    """(unit vectors, failure, response model): the NEAR shape rules, but the
    response model is recorded rather than enforced (ADR-040)."""
    from .near_tee_embeddings import near_tee_embedding_vectors
    named, response_model, failure = _named_model(payload)
    if failure is not None or named is None:
        return None, failure or "own_server_response_invalid", None
    vectors, failure = near_tee_embedding_vectors({**named, "model": model}, model=model,
        expected_count=expected_count, dimension=dimension)
    return vectors, (_own_code(failure) if failure else None), response_model


async def own_server_capability_check_transport(*, profile, capability: str, body: dict[str, object],
                                                key: str | None, deadline_at: float, observed: dict):
    """Operator-triggered "Test" of an own-server slot (mechanics only, never an eval).

    Runs inside the probe's broker lease, over the pinned client only. Puts the
    elapsed milliseconds, the response model and, for the embedding slot, the
    measured dimension (vision structured output: the mode) into ``observed``.
    """
    from .configuration import own_server_endpoint_for, read_model_fabric_configuration
    from .near_client import strict_json_object
    from .own_server_endpoint import own_server_http_client, parse_base_url, read_pinned_response
    from .probe import CapabilityProbeObservation

    slot = own_server_slot_of(profile)
    if (capability not in OWN_SERVER_SLOT_TEST_CAPABILITIES.get(slot, frozenset()) or body.get("model") != profile.model
            or body.get("stream")):
        raise OwnServerError("own_server_capability_check_unsupported")
    configured = read_model_fabric_configuration()
    record = own_server_endpoint_for(configured)
    if record is None or configured.own_server is None:
        return CapabilityProbeObservation(False, error_code="own_server_not_checked")
    try:
        target = await _pinned(parse_base_url(configured.own_server.base_url), record.addresses, record.revision,
            deadline=deadline_at)
    except OwnServerError as exc:
        return CapabilityProbeObservation(False, error_code=exc.code)
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    window = deadline_at - get_clock().time()
    if window <= 0:
        return CapabilityProbeObservation(False, error_code="own_server_deadline_insufficient")
    embedding = slot == "embedding"
    started = get_clock().monotonic()
    try:
        async with own_server_http_client() as client:
            raw = await read_pinned_response(client, target, "/embeddings" if embedding else "/chat/completions",
                body=encoded, key=key, timeout=window,
                cap=OWN_SERVER_EMBEDDING_RESPONSE_CAP if embedding else OWN_SERVER_RESPONSE_CAP)
    except OwnServerError as exc:
        observed["elapsed_ms"] = max(int((get_clock().monotonic() - started) * 1000), 0)
        return CapabilityProbeObservation(False, error_code=exc.code)
    observed["elapsed_ms"] = max(int((get_clock().monotonic() - started) * 1000), 0)
    try:
        payload = strict_json_object(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return CapabilityProbeObservation(False, error_code="own_server_response_invalid")
    if embedding:
        vectors, failure, response_model = own_server_embedding_vectors(payload, model=profile.model,
            expected_count=1, dimension=None)
        observed["response_model"] = response_model
        del raw, payload
        if failure is not None or not vectors:
            return CapabilityProbeObservation(False, error_code=failure or "own_server_response_invalid")
        observed["dimension"] = len(vectors[0])
        return CapabilityProbeObservation(True, proven_value=len(vectors[0]))
    text, failure, response_model = own_server_answer(payload, profile.model)
    observed["response_model"] = response_model
    del raw, payload
    if failure is not None:
        return CapabilityProbeObservation(False, error_code=failure)
    if capability == "structured_output":
        from .near_tee_vision import STRUCTURED_MODE_JSON_SCHEMA
        observed["structured_mode"] = STRUCTURED_MODE_JSON_SCHEMA
        if not _structured_check_passed(text):
            # A parsed answer that does not follow the schema: the only
            # failure that counts as a failing structured-output check.
            observed["schema_mismatch"] = True
            return CapabilityProbeObservation(False, error_code="own_server_structured_output_invalid")
        return CapabilityProbeObservation(True, proven_value=STRUCTURED_MODE_JSON_SCHEMA)
    return CapabilityProbeObservation(True, proven_value="verified")


def record_own_server_test_result(profile, capability: str, *, passed: bool, observed: dict) -> None:
    """Keep the embedding Test's measured dimension, or the vision
    structured-output check's outcome, bound to the exact profile (ADR-040).

    The text and vision ``vision`` Tests need no record (they gate nothing).
    Only a passing embedding Test replaces the embedding entry: a failed one
    (server down, timeout, bad answer) keeps the last passing result, because
    a Test is needed again only when the endpoint revision, model or profile
    changes. A structured-output check is recorded as failing only when the
    server's parsed answer did not follow the schema; a contact or transport
    failure records nothing.
    """
    from datetime import datetime, timezone
    from .configuration import record_own_server_test
    slot = own_server_slot_of(profile)
    key = {("embedding", "embedding"): "embedding",
        ("vision", "structured_output"): "vision_structured_output"}.get((slot, capability))
    if key is None:
        return
    if not passed and (key == "embedding" or not observed.get("schema_mismatch")):
        return
    controls = (profile.options or {}).get("_seraph_own_server", {})
    entry = {"passed": bool(passed), "profile_hash": profile.contract_hash, "model": profile.model,
        "endpoint_revision": controls.get("endpoint_revision"), "checked_at": datetime.now(timezone.utc).isoformat(),
        "response_model": observed.get("response_model"), "latency_ms": observed.get("elapsed_ms")}
    if key == "embedding":
        entry["dimension"] = observed.get("dimension") if passed else None
    record_own_server_test(key, entry)


async def check_own_server_with_metadata(base_url: str, *, key: str | None, timeout: float = 30.0):
    """"Check server": resolve, judge every address, read ``GET <base>/models``.

    No inference and no operator content; returns
    ``(base, addresses, models, dropped, model_metadata)`` or raises ``OwnServerError``.
    """
    from .own_server_endpoint import (MODELS_RESPONSE_CAP, own_server_http_client, parse_base_url,
        parse_models_with_metadata, pinned_target, read_pinned_response, resolve_addresses)
    base = parse_base_url(base_url)
    deadline = get_clock().time() + timeout
    addresses = await resolve_addresses(base, deadline=deadline)
    target = pinned_target(base, addresses)
    timeout = deadline - get_clock().time()
    if timeout <= 0:
        raise OwnServerError("own_server_timeout")
    async with own_server_http_client() as client:
        raw = await read_pinned_response(client, target, "/models", body=None, key=key, timeout=timeout,
            cap=MODELS_RESPONSE_CAP, method="GET")
    models, dropped, model_metadata = parse_models_with_metadata(raw)
    return base, addresses, models, dropped, model_metadata


async def check_own_server(base_url: str, *, key: str | None, timeout: float = 30.0):
    """"Check server": resolve, judge every address, read ``GET <base>/models``."""
    base, addresses, models, dropped, _ = await check_own_server_with_metadata(
        base_url, key=key, timeout=timeout,
    )
    return base, addresses, models, dropped


def apply_own_server_sampling_defaults(
    body: dict[str, object],
    *,
    slot,
    record,
    effective_reasoning_effort: str | None,
) -> None:
    """Apply Hangar ``GET /models`` recommended defaults without overriding explicit slot settings."""
    from .own_server_endpoint import _sanitize_sampling_params

    metadata_map = getattr(record, "model_metadata", None) if record is not None else None
    if not isinstance(metadata_map, dict):
        return
    model_meta = metadata_map.get(getattr(slot, "model_id", ""))
    if not isinstance(model_meta, dict):
        return
    defaults = _sanitize_sampling_params(model_meta.get("default_parameters"))
    merged: dict[str, float | int] = dict(defaults)
    if effective_reasoning_effort == "none":
        mode_params = model_meta.get("mode_parameters")
        if isinstance(mode_params, dict):
            merged.update(_sanitize_sampling_params(mode_params.get("non_thinking")))
    if getattr(slot, "temperature", None) is None and "temperature" in merged:
        body["temperature"] = float(merged["temperature"])
    for key in ("top_p", "presence_penalty"):
        if key in merged:
            body[key] = float(merged[key])


def apply_own_server_text_options(body: dict[str, object], *, slot, record) -> None:
    """Apply own-server reasoning_effort and Hangar sampling defaults to a text body."""
    reasoning_effort = getattr(slot, "reasoning_effort", None)
    if reasoning_effort is not None:
        body["reasoning_effort"] = reasoning_effort
    apply_own_server_sampling_defaults(
        body,
        slot=slot,
        record=record,
        effective_reasoning_effort=reasoning_effort,
    )


def own_server_chat_route_status(vlm_status: dict[str, object]) -> dict[str, object] | None:
    """ADR-040: the ``chat_agent`` route of ``/api/runtime/status`` when the
    operator chose their own server for the text slot.

    None while the text slot runs on NEAR AI (the NEAR route reports it).
    Otherwise the effective own-server route when the slot is ready, or the
    slot's plain block reason with no provider. Local reads only: no DNS
    lookup and no contact with the server.
    """
    from src.agent.direct_chat import direct_chat_context_timeout, direct_chat_turn_timeout
    from .configuration import (OWN_SERVER_PROVIDER_KIND, effective_workload_policy, own_server_endpoint_for,
        own_server_label, own_server_profile_id, own_server_slot, own_server_slot_block_reason,
        read_model_fabric_configuration, slot_provider)
    from .own_server_endpoint import parse_base_url
    from .receipts import OWN_SERVER_PRICING_BASIS
    from .retirement import own_server_reason_label

    configured = read_model_fabric_configuration()
    if configured.status != "ready" or getattr(configured, "own_server", None) is None \
            or slot_provider(configured, "text") != OWN_SERVER_PROVIDER_KIND:
        return None
    setup = configured.own_server
    slot = own_server_slot(configured, "text")
    reason = own_server_slot_block_reason(configured, "text", own_server_endpoint_for(configured))
    policy = effective_workload_policy("chat_agent")
    profile_id = own_server_profile_id("text")
    active = reason is None and tuple(policy.allowed_provider_kinds) == (OWN_SERVER_PROVIDER_KIND,) \
        and tuple(policy.allowed_profile_ids) == (profile_id,)
    inactive_label = "Your own server is not the active chat route yet — see Settings → Model."
    if reason is None and not active:
        reason = "own_server_route_inactive"
    base_url = setup.base_url
    try:
        host = parse_base_url(base_url).host if base_url else ""
    except Exception:
        # Defensive: reading the configuration already validates the URL, so a
        # corrupt stored URL normally makes the configuration unreadable and
        # returns None above. Never fail the status call here.
        host, base_url, reason, active = "", None, "own_server_base_url_required", False
    model = slot.model_id if slot is not None else ""
    model_label = model.split("/")[-1]
    turn_timeout = direct_chat_turn_timeout()
    turn_deadline = max(turn_timeout - 2.0, 0.1)
    window = min(float(slot.timeout_seconds), turn_deadline) if slot is not None else 0.0
    if active and window < 1:
        # The same floor ``prepare_own_server_call`` refuses below, so status
        # never says ready while every turn would be refused.
        reason, active = "own_server_deadline_insufficient", False
    reasons = [reason] if reason else []
    route_label = f"Your own server ({host})" if active else "blocked"
    return {
        "runtime_path": "chat_agent",
        "active_profile": profile_id if active else "",
        "configured_profile": profile_id,
        "provider": OWN_SERVER_PROVIDER_KIND if active else "none",
        # Plain wording: the chat status line and cockpit show this label.
        "provider_label": "your own server" if active else "none",
        "model": model if active else "",
        "configured_model": model,
        "model_label": model_label if active else "",
        "mode": "operator_server" if active else "blocked",
        "route_label": route_label,
        "summary_label": f"{route_label} · {model_label}" if active else "blocked · " + (
            own_server_reason_label(reason, base_url=base_url) or inactive_label),
        "api_base": (base_url or "") if active else "",
        "own_server_host": host,
        "own_server_label": own_server_label(base_url, "text"),
        "vlm_configured": bool(vlm_status.get("configured")),
        "active_provider_policy": "own_server_only",
        "chat_turn_cap": {
            "turn_timeout_seconds": turn_timeout,
            "inference_deadline_seconds": direct_chat_context_timeout("chat_agent") if active else turn_deadline,
            "stream_window_seconds": max(window, 0.0),
        },
        "tee_hosting_label": None,
        "tee_verified": False,
        "e2ee": False,
        "provider_receives_plaintext": True,
        "cost_label": OWN_SERVER_PRICING_BASIS,
        "inference_ready": not reasons,
        "inference_readiness": {
            "status": "ready" if not reasons else "blocked",
            "reasons": reasons,
            "reason_label": (own_server_reason_label(reason, base_url=base_url) or inactive_label)
                if reason else None,
            "provider": OWN_SERVER_PROVIDER_KIND if active else None,
            "active_only": True,
            "cloud_egress": policy.egress_class.value,
            "cloud_consent": bool(policy.cloud_egress_acknowledged),
        },
        "legacy_local_route_blocked": True,
    }

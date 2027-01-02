"""NEAR TEE text-slot provider adapter (ADR-035).

A typed adapter of the existing model fabric: the caller's canonical context
(``completion_with_fallback`` -> selector) is preflighted here before any
admission, then the transport runs inside the one shared broker lease with
the durable accounting reservation. There is no fallback between slots,
models or providers and no new lane, queue, budget or ledger.

Request contract: the stored canonical id with ``x-no-aliasing: true``; the
response ``model`` must equal it; ``reasoning_content`` (or any reasoning
field) is never answer text and is never retained. NEAR ``/v1/billing/costs``
readback runs inside the lease; no authoritative cost makes the operation an
Unknown liability and keeps the serial lease blocked until fenced
settlement. Known-cost failures (echo mismatch, empty output, overrun) are
returned as outcomes so the lease is released with the settled charge and
no output is adopted.

No import-time side effects; no global credential holder: the write-only
vault key is captured per request with a fingerprint/revision fence.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
import contextvars
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
import json
import re
import ssl
from typing import TYPE_CHECKING
from urllib.parse import quote

from src.utils.clock import get_clock

from .contracts import (
    NEAR_TEE_PROVIDER_KIND,
    InferenceRequestContext,
    ModelCapability,
    NoCompliantModelRouteError,
    RouteDecision,
    bind_final_inference_payload,
)
from .near_attestation_policy import (
    OUTDATED_TCB_AMBER_DISCLOSURE,
    OUTDATED_TCB_REFUSAL_MESSAGE,
    AttestedNearRecipient,
    NearAttestationDenied,
    StreamVerificationState,
    TcbVerificationStatus,
    inspect_payload_sensitivity,
    is_non_overridable_sensitive_route,
)
from .near_client import NO_ALIASING_HEADER, near_request_headers

if TYPE_CHECKING:
    from .near_attestation_evidence import VerifiedGatewayReport, VerifiedModelReport
    from .near_e2ee_v4 import PrepareSdkV4


# Extra time a caller adds to a request's own deadline so the best-effort
# billing lookup after it usually fits. Sizing only: nothing is denied for it
# (#1284), and the lookup is skipped when no time is left.
NEAR_TEE_BILLING_LOOKUP_SECONDS = 16.0
NEAR_TEE_RESPONSE_CAP = 262144
NEAR_TEE_REQUEST_CAP = 4 * 1024 * 1024
NEAR_TEE_ANSWER_CAP = 262144
NEAR_TEE_STREAM_CAP = 2 * 1024 * 1024
NEAR_TEE_MAX_TOOLS = 64
NEAR_TEE_MAX_TOOL_CALLS = 16
NEAR_TEE_TOOL_ARGUMENTS_CAP = 65536
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TOOL_CALL_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_COMPLETION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class NearTeeError(RuntimeError):
    """Content-safe NEAR TEE failure code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class NearTeeDenied(NoCompliantModelRouteError):
    """Precontact denial: nothing was reserved or sent."""

    def __init__(self, code: str, decision: RouteDecision | None = None):
        super().__init__((code,))
        self.code = code
        self.decision = decision


@dataclass(frozen=True)
class NearTeeCall:
    context: InferenceRequestContext
    decision: RouteDecision
    proof_hashes: tuple[str, ...]
    body: dict[str, object] = field(repr=False)
    key: str = field(repr=False)
    slot_name: str = "text"
    inference_timeout_seconds: float = 0.0
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    # PR3c: streaming answer deltas, or one agent message that may carry
    # OpenAI-compatible tool calls (never both).
    stream: bool = False
    tool_names: tuple[str, ...] = ()
    tool_choice: object = None


@dataclass(frozen=True)
class NearTeeOutcome:
    text: str | None = field(repr=False)
    failure_code: str | None
    provider_request_id: str | None
    cost_microusd: int | None
    message: dict | None = field(default=None, repr=False)
    tcb_status: TcbVerificationStatus = TcbVerificationStatus.UNVERIFIED
    tee_verified: bool = False
    amber_disclosure: str | None = None
    verification_state: StreamVerificationState | None = None


@dataclass
class NearTeeStreamState:
    """Outcome of one admitted NEAR TEE stream, read after the lease closes.

    Deltas already yielded are never retracted on the unattested legacy path;
    under ADR-042 D4 attested plaintext SSE streaming, terminal receipt failure
    sets ``verification_state = StreamVerificationState.RECEIPT_FAILED`` and
    ``retract_stream = True`` so unverified tokens are retracted/quarantined
    and excluded from TTS, caches, follow-up context, and tool execution.
    """

    failure_code: str | None = None
    provider_request_id: str | None = None
    cost_microusd: int | None = None
    delivered: bool = False
    stream_ended_at: float | None = None
    # Set by the consumer side when it stops reading (closed generator):
    # the transport ends the provider stream at its next resumption and
    # still reads billing back inside the lease.
    stop_requested: bool = False
    # The caller's task was cancelled while the stream was open; billing
    # was still read back and the cancellation is re-raised by the caller.
    caller_cancelled: bool = False
    verification_state: StreamVerificationState = StreamVerificationState.UNVERIFIED_STREAM
    retract_stream: bool = False
    tcb_status: TcbVerificationStatus = TcbVerificationStatus.UNVERIFIED
    tee_verified: bool = False
    amber_disclosure: str | None = None
    durable_output_adopted: bool = False
    verified_tool_calls: tuple[dict[str, object], ...] = ()


def assert_no_aliasing(headers: dict[str, str]) -> None:
    """A request built without ``x-no-aliasing: true`` is rejected before contact."""
    if headers.get(NO_ALIASING_HEADER) != "true":
        raise NearTeeError("near_tee_no_aliasing_required")


def near_tee_finish_reason(payload: object) -> object:
    """The single choice's ``finish_reason`` (None when the shape is unusual)."""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict):
        return choices[0].get("finish_reason")
    return None


def near_tee_answer(payload: object, model: str) -> tuple[str | None, str | None]:
    """Return (answer, failure). Reasoning fields are never read as answer text."""
    if not isinstance(payload, dict) or payload.get("model") != model:
        return None, "near_tee_model_mismatch"
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return None, "near_tee_answer_invalid"
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
        return None, "near_tee_answer_invalid"
    if message.get("tool_calls") or message.get("function_call") is not None:
        return None, "near_tee_tools_unavailable"
    if message.get("refusal") is not None:
        return None, "near_tee_answer_refused"
    if choice.get("finish_reason") not in ("stop", "length"):
        return None, "near_tee_answer_invalid"
    content = message.get("content")
    if content is None or isinstance(content, str) and not content.strip():
        if choice.get("finish_reason") == "length":
            # The output bound ended the answer before any content, e.g. a
            # reasoning model spent max_tokens on reasoning (#1167).
            return None, "near_tee_output_truncated"
        # Reasoning with empty answer content is an empty output.
        return None, "near_tee_empty_output"
    if not isinstance(content, str):
        return None, "near_tee_answer_invalid"
    try:
        if len(content.encode("utf-8")) > NEAR_TEE_ANSWER_CAP:
            return None, "near_tee_answer_invalid"
    except UnicodeEncodeError:
        return None, "near_tee_answer_invalid"
    return content, None


def _text_content(content: object) -> str | list[dict[str, str]] | None:
    """Plain text or a list of text parts; images belong to the vision slot (PR4)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list) and content and all(isinstance(part, dict) and part.get("type") == "text"
            and set(part) == {"type", "text"} and isinstance(part["text"], str) for part in content):
        return [{"type": "text", "text": part["text"]} for part in content]
    return None


def _transport_tool_calls(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list) or not 1 <= len(value) <= NEAR_TEE_MAX_TOOL_CALLS:
        raise NearTeeDenied("near_tee_request_invalid")
    calls = []
    for item in value:
        function = item.get("function") if isinstance(item, dict) else None
        if (not isinstance(function, dict) or item.get("type", "function") != "function"
                or not isinstance(item.get("id"), str) or not isinstance(function.get("name"), str)):
            raise NearTeeDenied("near_tee_request_invalid")
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments if arguments is not None else {}, ensure_ascii=False,
                separators=(",", ":"), allow_nan=False)
        calls.append({"id": item["id"], "type": "function",
            "function": {"name": function["name"], "arguments": arguments}})
    return calls


def _transport_messages(messages: list[dict[str, object]], *, tools: bool = False) -> list[dict[str, object]]:
    sanitized = []
    for message in messages:
        if not isinstance(message, dict):
            raise NearTeeDenied("near_tee_request_invalid")
        role, content = message.get("role"), _text_content(message.get("content"))
        if tools and role == "assistant" and message.get("tool_calls"):
            sanitized.append({"role": "assistant", "content": content if content else None,
                "tool_calls": _transport_tool_calls(message["tool_calls"])})
            continue
        if tools and role == "tool":
            if content is None or not isinstance(message.get("tool_call_id"), str):
                raise NearTeeDenied("near_tee_request_invalid")
            sanitized.append({"role": "tool", "tool_call_id": message["tool_call_id"], "content": content})
            continue
        if role not in {"system", "user", "assistant"} or content is None:
            # Images belong to the vision slot (PR4); tool turns need a tools request.
            raise NearTeeDenied("near_tee_request_unsupported")
        sanitized.append({"role": role, "content": content})
    if not sanitized:
        raise NearTeeDenied("near_tee_request_invalid")
    return sanitized


def _transport_tools(tools: object) -> tuple[list[dict[str, object]], tuple[str, ...]]:
    if not isinstance(tools, list) or not 1 <= len(tools) <= NEAR_TEE_MAX_TOOLS:
        raise NearTeeDenied("near_tee_request_invalid")
    sanitized, names = [], []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if (not isinstance(function, dict) or tool.get("type") != "function"
                or not isinstance(function.get("name"), str) or _TOOL_NAME.fullmatch(function["name"]) is None
                or function["name"] in names or not isinstance(function.get("parameters", {}), dict)
                or not isinstance(function.get("description", ""), str)):
            raise NearTeeDenied("near_tee_request_invalid")
        entry = {"name": function["name"], "parameters": function.get("parameters", {"type": "object", "properties": {}})}
        if function.get("description"):
            entry["description"] = function["description"]
        sanitized.append({"type": "function", "function": entry})
        names.append(function["name"])
    return sanitized, tuple(names)


def _transport_tool_choice(choice: object, names: tuple[str, ...]) -> object:
    if choice in ("auto", "required", "none"):
        return choice
    if (isinstance(choice, dict) and choice.get("type") == "function" and isinstance(choice.get("function"), dict)
            and choice["function"].get("name") in names):
        return {"type": "function", "function": {"name": choice["function"]["name"]}}
    raise NearTeeDenied("near_tee_request_invalid")


def near_tee_agent_message(payload: object, model: str, *, tool_names: tuple[str, ...],
                           tool_choice: object) -> tuple[dict | None, str | None]:
    """Return (assistant message, failure) for a tools-capable agent turn.

    Reasoning fields are never read. Tool-call arguments are parsed as strict
    JSON objects (duplicate keys, non-finite constants and invalid JSON are
    rejected); a call to a tool that was not offered fails closed, and a
    forced ``tool_choice`` must be honoured exactly.
    """
    from .near_client import strict_json_object

    if not isinstance(payload, dict) or payload.get("model") != model:
        return None, "near_tee_model_mismatch"
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return None, "near_tee_answer_invalid"
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
        return None, "near_tee_answer_invalid"
    if message.get("function_call") is not None:
        return None, "near_tee_answer_invalid"
    if message.get("refusal") is not None:
        return None, "near_tee_answer_refused"
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        return None, "near_tee_answer_invalid"
    try:
        if content is not None and len(content.encode("utf-8")) > NEAR_TEE_ANSWER_CAP:
            return None, "near_tee_answer_invalid"
    except UnicodeEncodeError:
        return None, "near_tee_answer_invalid"
    raw_calls = message.get("tool_calls") or []
    if not isinstance(raw_calls, list) or len(raw_calls) > NEAR_TEE_MAX_TOOL_CALLS:
        return None, "near_tee_answer_invalid"
    calls = []
    for item in raw_calls:
        function = item.get("function") if isinstance(item, dict) else None
        if (not isinstance(function, dict) or item.get("type", "function") != "function"
                or not isinstance(item.get("id"), str) or _TOOL_CALL_ID.fullmatch(item["id"]) is None
                or not isinstance(function.get("name"), str) or not isinstance(function.get("arguments"), str)):
            return None, "near_tee_tool_call_invalid"
        if function["name"] not in tool_names:
            return None, "near_tee_tool_call_not_offered"
        raw_arguments = function["arguments"].encode("utf-8", errors="strict") if function["arguments"] else b"{}"
        if len(raw_arguments) > NEAR_TEE_TOOL_ARGUMENTS_CAP:
            return None, "near_tee_tool_arguments_invalid"
        try:
            arguments = strict_json_object(raw_arguments)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None, "near_tee_tool_arguments_invalid"
        if not isinstance(arguments, dict):
            return None, "near_tee_tool_arguments_invalid"
        calls.append({"id": item["id"], "type": "function",
            "function": {"name": function["name"], "arguments": arguments}})
    if tool_choice == "none" and calls:
        return None, "near_tee_tool_choice_violated"
    if tool_choice == "required" and not calls:
        return None, "near_tee_tool_call_required"
    if isinstance(tool_choice, dict) and [call["function"]["name"] for call in calls] != [tool_choice["function"]["name"]]:
        return None, "near_tee_tool_choice_violated"
    finish = choice.get("finish_reason")
    if calls:
        if finish not in ("tool_calls", "stop"):
            return None, "near_tee_answer_invalid"
    else:
        if finish not in ("stop", "length"):
            return None, "near_tee_answer_invalid"
        if content is None or not content.strip():
            # Reasoning with empty answer content is an empty output.
            return None, "near_tee_empty_output"
    result: dict[str, object] = {"role": "assistant", "content": content if content else None}
    if calls:
        result["tool_calls"] = calls
    return result, None


def near_tee_text_body(slot, *, messages: list[dict[str, object]], temperature: float, max_tokens: int,
                       stream: bool = False, tools: bool = False,
                       response_format: dict[str, object] | None = None) -> dict[str, object]:
    """The exact NEAR TEE chat-completions body for ``slot`` (pure, no contact).

    The one body shape ``prepare_near_tee_call`` sends: the stored canonical
    model id, sanitized messages, the slot's output bound and temperature.
    Repository repair (#1184) consents to the bytes this builds before any
    contact; its NEAR call is then checked against the consented digest.
    """
    body: dict[str, object] = {
        "model": slot.model_id,
        "messages": _transport_messages(messages, tools=tools),
        "max_tokens": max(1, min(int(max_tokens), slot.max_output_tokens)),
        "temperature": float(slot.temperature if slot.temperature is not None else temperature),
        "n": 1,
        "stream": bool(stream),
    }
    if response_format is not None:
        body["response_format"] = near_tee_response_format(response_format)
    return body


def near_tee_response_format(response_format: object) -> dict[str, object]:
    if not isinstance(response_format, dict) or response_format.get("type") not in {"json_object", "json_schema"}:
        raise NearTeeDenied("near_tee_request_invalid")
    return response_format


async def prepare_near_tee_call(
    *,
    context: InferenceRequestContext,
    messages: list[dict[str, object]],
    temperature: float,
    max_tokens: int,
    now: float | None = None,
    stream: bool = False,
    tools: list[dict[str, object]] | None = None,
    tool_choice: object = None,
    stop: list[str] | None = None,
    response_format: dict[str, object] | None = None,
) -> NearTeeCall:
    """All precontact gates; raises ``NearTeeDenied`` before any admission.

    ``stream`` must match the context's streaming capability and ``tools``
    its tool-use capability. Tool requests need a current catalog receipt
    whose ``supportedFeatures`` include ``tools``; streaming with tools is
    not offered (the agent tool turn is one non-streaming message).
    """
    from .configuration import (
        NEAR_TEE_IMPLEMENTED_SLOTS, capture_near_tee_credential, near_tee_profile_for_slot,
        near_tee_slot, route_slot_for_task_class,
    )
    from .effective_policy import current_near_tee_policy
    from .near_tee_catalog import catalog_receipt_block_reason
    from .repository import model_fabric_repository
    from .selector import candidate_from_profile, select_route

    if context.allowed_provider_kinds != (NEAR_TEE_PROVIDER_KIND,) or context.fallback_allowed:
        raise NearTeeDenied("near_tee_route_invalid")
    try:
        slot_name = route_slot_for_task_class(context.requirements.task_class)
    except ValueError as exc:
        raise NearTeeDenied(str(exc)) from None
    if slot_name not in NEAR_TEE_IMPLEMENTED_SLOTS:
        raise NearTeeDenied("near_tee_slot_not_implemented")
    if slot_name != "text":
        # Chat completions serve the text slot only; the vision slot has its
        # own image adapter (near_tee_vision.py) and embeddings use theirs.
        raise NearTeeDenied("near_tee_slot_adapter_mismatch")
    capabilities = set(context.requirements.capabilities)
    if (ModelCapability.STREAMING.value in capabilities) != bool(stream):
        raise NearTeeDenied("near_tee_streaming_mismatch")
    if (ModelCapability.TOOL_USE.value in capabilities) != bool(tools):
        raise NearTeeDenied("near_tee_tool_use_mismatch")
    if stream and tools:
        raise NearTeeDenied("near_tee_streaming_tools_unsupported")
    try:
        configured, _digest = current_near_tee_policy(slot_name)
    except PermissionError as exc:
        raise NearTeeDenied(str(exc) or "near_tee_policy_unavailable") from None
    slot = near_tee_slot(configured, slot_name)
    profile = near_tee_profile_for_slot(slot_name, slot)
    if context.allowed_profile_ids != (profile.id,):
        raise NearTeeDenied("profile_not_allowed")
    if reason := catalog_receipt_block_reason(slot_name, profile, now=now, revision=configured.egress_revision):
        raise NearTeeDenied(reason)
    if tools:
        from .near_tee_catalog import catalog_receipt_feature_block_reason
        if reason := catalog_receipt_feature_block_reason(slot_name, "tools"):
            raise NearTeeDenied(reason)
    try:
        key = await capture_near_tee_credential(expected_revision=configured.egress_revision,
            expected_fingerprint=configured.near_tee.credential_fingerprint)
    except PermissionError as exc:
        raise NearTeeDenied(str(exc) or "near_tee_credential_unavailable") from None
    body = near_tee_text_body(slot, messages=messages, temperature=temperature, max_tokens=max_tokens,
        stream=stream, tools=bool(tools))
    tool_names: tuple[str, ...] = ()
    if tools:
        body["tools"], tool_names = _transport_tools(tools)
        tool_choice = _transport_tool_choice("auto" if tool_choice is None else tool_choice, tool_names)
        body["tool_choice"] = tool_choice
    else:
        tool_choice = None
    if stop:
        if (not isinstance(stop, list) or len(stop) > 4
                or any(not isinstance(item, str) or not item or len(item) > 256 for item in stop)):
            raise NearTeeDenied("near_tee_request_invalid")
        body["stop"] = list(stop)
    if response_format is not None:
        if ModelCapability.STRUCTURED_OUTPUT.value not in capabilities:
            raise NearTeeDenied("near_tee_request_invalid")
        body["response_format"] = near_tee_response_format(response_format)
    if len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) > NEAR_TEE_REQUEST_CAP:
        raise NearTeeDenied("near_tee_request_too_large")
    bound = bind_final_inference_payload(context, body)
    checked = get_clock().time() if now is None else now
    inference_timeout = min(float(slot.timeout_seconds), bound.deadline_at - checked)
    if inference_timeout < 1:
        # Less than one second is left for the request itself (#1284: no
        # billing window is reserved; the billing lookup uses what is left).
        raise NearTeeDenied("near_tee_deadline_insufficient")
    candidate = candidate_from_profile(profile)
    proofs = []
    for capability in sorted(capabilities | {"health", "latency_ms"}):
        proof = await model_fabric_repository.latest_capability_proof(
            profile_schema_version=profile.schema_version, profile_contract_hash=profile.contract_hash,
            profile_id=profile.id, model=profile.model, endpoint=candidate.endpoint,
            endpoint_class=candidate.endpoint_class, adapter=candidate.adapter, capability=capability)
        if proof is not None:
            proofs.append(proof)
    decision = select_route(bound, (candidate,), tuple(proofs), now=now,
        target_model_id=slot.model_id, target_api_key=key)
    if not decision.allowed:
        reason = next((item.reason_code for item in decision.rejections), "no_compliant_route")
        raise NearTeeDenied(reason, decision)
    headers = near_request_headers(key=key, no_aliasing=True, json_body=True)
    call = NearTeeCall(context=bound, decision=decision, proof_hashes=decision.proof_hashes, body=body,
        key=key, slot_name=slot_name,
        inference_timeout_seconds=inference_timeout, headers=headers, stream=bool(stream),
        tool_names=tool_names, tool_choice=tool_choice)
    from .near_tee_egress import near_tee_egress_reason
    if reason := near_tee_egress_reason(call):
        # #1184: a consented code-egress request is only its exact body and
        # NEAR target; refused before any admission or reservation.
        raise NearTeeDenied(reason, decision)
    return call


def near_tee_precontact_reason(call: NearTeeCall, *, now: float | None = None) -> str | None:
    # #1184: under a consented code-egress binding only that exact body and
    # NEAR target may leave (every NEAR text path runs this guard).
    from .near_tee_egress import near_tee_egress_reason
    if reason := near_tee_egress_reason(call):
        return reason
    return precontact_reason(headers=call.headers, deadline_at=call.context.deadline_at,
        inference_timeout_seconds=call.inference_timeout_seconds, now=now)


def precontact_reason(*, headers: dict[str, str], deadline_at: float, inference_timeout_seconds: float,
                      now: float | None = None) -> str | None:
    """Checks that must hold when bytes would leave; run under the contact writer.

    Evaluated before contact is recorded, so a failure is a durable
    never-contacted denial (request record released, lease not blocked).
    """
    from .accounting import assert_current_inference_policy
    try:
        assert_no_aliasing(headers)
    except NearTeeError as exc:
        return exc.code
    try:
        assert_current_inference_policy()
    except Exception as exc:
        return getattr(exc, "code", None) or "provider_policy_revision_changed"
    checked = get_clock().time() if now is None else now
    if min(inference_timeout_seconds, deadline_at - checked) < 1:
        # Admitted with less than one second left for the request itself.
        return "near_tee_deadline_insufficient"
    return None


async def near_tee_transport(call: NearTeeCall) -> NearTeeOutcome:
    """The admitted provider callback; runs only inside the broker lease."""
    from .accounting import current_near_accounting_operation_id
    from .near_client import near_http_client, read_near_response, strict_json_object

    # The precontact guard already ran under the contact writer; the header
    # is fixed here and the accounting layer rechecks policy after contact.
    operation_id = current_near_accounting_operation_id()
    encoded = json.dumps(call.body, ensure_ascii=False, separators=(",", ":")).encode()
    deadline = call.context.deadline_at
    async with near_http_client() as client:
        # The guard proved >= 1s at contact; never let elapsed contact
        # bookkeeping turn into a zero/negative pre-send timeout.
        timeout = max(0.5, min(call.inference_timeout_seconds, deadline - get_clock().time()))
        raw, headers = await read_near_response(client, "/chat/completions", body=encoded, key=call.key,
            timeout=timeout, cap=NEAR_TEE_RESPONSE_CAP, no_aliasing=True, error=NearTeeError, prefix="near_tee")
        try:
            payload = strict_json_object(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise NearTeeError("near_tee_response_invalid") from None
        del raw
        return await _finish_near_tee_json(call, payload, headers.get("inference-id"), client, operation_id)


async def near_tee_attested_completion(
    call: NearTeeCall,
    *,
    authorize_write: Callable[[], Awaitable[bool]],
    verify_gateway: Callable[[bytes, bytes, float], Awaitable[VerifiedGatewayReport]],
    verify_model: Callable[[bytes, bytes, float], Awaitable[VerifiedModelReport]],
    prepare_sdk: PrepareSdkV4,
    allow_outdated_tcb: bool = False,
    read_receipt: Callable[[str], Awaitable[bytes]] | None = None,
    expected_recipient: AttestedNearRecipient | None = None,
) -> NearTeeOutcome:
    """Prepared JSON entry point for the reviewed verifier and codec composition.

    Run only as the callback to `execute_attested_near`. The current plaintext
    owner does not select this entry point. Evidence must be bound to the
    requested model, without passing the approved body to the resolver.
    """
    import httpx
    from src.security.trust_contract import canonical_digest
    from src.utils.http_body import closing_body
    from .accounting import assert_current_inference_policy, require_attested_near_accounting_operation
    from .near_attestation_evidence import resolve_attested_near_recipient
    from .near_attestation_policy import NearAttestationDenied
    from .near_attestation_transport import NearAttestedWriteTransport
    from .near_client import near_http_client, read_near_response
    from .near_e2ee_v4 import prepare_near_v4_write

    selected = call.decision.selected
    if call.stream or call.body.get("stream", False) is not False:
        raise NearAttestationDenied("e2ee_v4_streaming_unsupported")
    if (
        selected is None or selected.profile.provider_kind != NEAR_TEE_PROVIDER_KIND
        or call.slot_name not in {"text", "vision"}
        or call.body.get("model") != selected.profile.model
        or call.context.data_digest != canonical_digest(call.body)
    ):
        raise NearAttestationDenied("near_attestation_call_binding_invalid")
    if reason := near_tee_precontact_reason(call):
        raise NearAttestationDenied(reason)
    operation_id = require_attested_near_accounting_operation(
        runtime_path=call.context.runtime_path, profile_id=selected.profile.id,
        data_digest=call.context.data_digest, deadline_at=call.context.deadline_at,
        authorize_write=authorize_write,
    )
    plaintext = json.dumps(call.body, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(plaintext) > NEAR_TEE_REQUEST_CAP:
        raise NearAttestationDenied("near_tee_request_too_large")
    model = selected.profile.model
    deadline = call.context.deadline_at
    requirements = getattr(call.context, "requirements", None)
    task_class = getattr(requirements, "task_class", None)
    payload_inspection = inspect_payload_sensitivity(
        task_class,
        payload=call.body,
        runtime_path=call.context.runtime_path,
    )
    resolve_kwargs: dict[str, object] = {
        "model": model,
        "key": call.key,
        "deadline_at": deadline,
        "verify_gateway": verify_gateway,
        "verify_model": verify_model,
    }
    if allow_outdated_tcb is True:
        resolve_kwargs["allow_outdated_tcb"] = True
        resolve_kwargs["task_class"] = task_class
        resolve_kwargs["runtime_path"] = call.context.runtime_path
        resolve_kwargs["payload_inspection"] = payload_inspection
    recipient = await resolve_attested_near_recipient(**resolve_kwargs)  # type: ignore[arg-type]
    if expected_recipient is not None:
        if expected_recipient.model != recipient.model:
            raise NearAttestationDenied("near_attestation_model_mismatch")
        if len(expected_recipient.gateway_spki) != 32 or not compare_digest(
            expected_recipient.gateway_spki, recipient.gateway_spki
        ):
            raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
        if len(expected_recipient.model_key) != 32 or not compare_digest(
            expected_recipient.model_key, recipient.model_key
        ):
            raise NearAttestationDenied("near_attestation_model_key_mismatch")
        if (
            expected_recipient.tcb_status is TcbVerificationStatus.UP_TO_DATE
            and recipient.tcb_status is not TcbVerificationStatus.UP_TO_DATE
        ):
            raise NearAttestationDenied("near_attestation_tcb_rejected")
    effective_allow_outdated = bool(
        allow_outdated_tcb is True and not payload_inspection.is_sensitive
    )
    approval_digest = sha256(plaintext).digest()
    prepared = await prepare_near_v4_write(
        plaintext=plaintext, approved_sha256=approval_digest, operation_id=operation_id,
        profile_hash=selected.profile.contract_hash, path="/chat/completions", recipient=recipient,
        credential_sha256=sha256(call.key.encode("ascii")).digest(), prepare_sdk=prepare_sdk,
    )
    remaining = min(call.inference_timeout_seconds, deadline - get_clock().time())
    if remaining <= 0:
        raise NearAttestationDenied("near_tee_deadline_insufficient")
    transport = NearAttestedWriteTransport(
        plan=prepared.write_plan,
        operation_id=operation_id,
        profile_hash=selected.profile.contract_hash,
        approved_body_sha256=approval_digest,
        authorize_write=authorize_write,
        get_bearer_credential=lambda: call.key,
        allow_outdated_tcb=effective_allow_outdated,
        task_class=task_class,
        runtime_path=call.context.runtime_path,
        payload=call.body,
    )
    try:
        async with get_clock().timeout(remaining):
            async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=remaining) as client:
                response = await client.send(prepared.request, stream=True, follow_redirects=False)
                async with aclosing(response):
                    if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                        raise NearAttestationDenied("near_attestation_response_invalid")
                    wire = bytearray()
                    async with closing_body(response.aiter_raw()) as chunks:
                        async for chunk in chunks:
                            if len(wire) + len(chunk) > NEAR_TEE_RESPONSE_CAP:
                                raise NearAttestationDenied("near_e2ee_response_size_invalid")
                            wire.extend(chunk)
    except (httpx.HTTPError, TimeoutError):
        raise NearAttestationDenied("near_attestation_transport_failed") from None

    async with near_http_client() as client:
        async def _default_read_receipt(completion_id: str) -> bytes:
            assert_current_inference_policy()
            receipt, _headers = await read_near_response(
                client, "/signature/" + quote(completion_id, safe=""), body=None, key=call.key,
                timeout=deadline - get_clock().time(), cap=8192, no_aliasing=True,
                error=NearAttestationDenied, prefix="near_attestation_signature", method="GET",
                query={"signing_algo": "ed25519"},
            )
            return receipt

        effective_read_receipt = read_receipt if read_receipt is not None else _default_read_receipt
        payload = await prepared.open_signed_completion(
            bytes(wire), status_code=response.status_code, content_type=response.headers.get("content-type", ""),
            byte_limit=NEAR_TEE_RESPONSE_CAP, read_receipt=effective_read_receipt,
        )
        return await _finish_near_tee_json(
            call, payload, response.headers.get("inference-id"), client, operation_id, recipient=recipient,
        )


async def _finish_near_tee_json(
    call: NearTeeCall,
    payload: object,
    inference_id: str | None,
    client,
    operation_id: str,
    *,
    recipient: AttestedNearRecipient | None = None,
) -> NearTeeOutcome:
    from .accounting import capture_near_billing_evidence
    from .near_client import read_near_billing
    from .near_text_billing import NearTextBillingError, derive_near_inference_id

    model = str(call.body["model"])
    try:
        identity = derive_near_inference_id(
            body_id=payload.get("id") if isinstance(payload, dict) else None, inference_id_header=inference_id)
    except NearTextBillingError:
        raise NearTeeError("near_tee_billing_identity_invalid") from None
    message = None
    if call.tool_names:
        message, failure = near_tee_agent_message(payload, model, tool_names=call.tool_names,
            tool_choice=call.tool_choice)
        text = message.get("content") if message is not None else None
    else:
        text, failure = near_tee_answer(payload, model)
    if failure is None and near_tee_finish_reason(payload) == "length" \
            and ("response_format" in call.body or call.slot_name == "vision"):
        # A JSON answer cut at the output bound is never a valid object (#1159, #1167).
        failure = "near_tee_output_truncated"
    evidence = await read_near_billing(client, key=call.key, identity=identity,
        operation_id=operation_id, deadline_at=call.context.deadline_at,
        no_aliasing=True, error=NearTeeError, prefix="near_tee", capture=capture_near_billing_evidence)
    # ADR-037 (#1284): the answer is delivered whatever NEAR reports. No
    # charge recorded means the request is "not priced yet" (cost None).
    if failure is not None:
        text = message = None
    tcb_status = recipient.tcb_status if recipient is not None else TcbVerificationStatus.UNVERIFIED
    tee_verified = bool(
        recipient is not None
        and recipient.tcb_status is TcbVerificationStatus.UP_TO_DATE
        and recipient.tee_verified
        and failure is None
    )
    amber_disclosure = (
        OUTDATED_TCB_AMBER_DISCLOSURE
        if recipient is not None and recipient.tcb_status is TcbVerificationStatus.OUT_OF_DATE
        else None
    )
    verification_state = (
        StreamVerificationState.RECEIPT_VERIFIED
        if recipient is not None and failure is None
        else StreamVerificationState.RECEIPT_FAILED if recipient is not None else None
    )
    return NearTeeOutcome(
        text=text,
        failure_code=failure,
        provider_request_id=identity.provider_request_id,
        cost_microusd=evidence.cost_microusd if evidence is not None else None,
        message=message,
        tcb_status=tcb_status,
        tee_verified=tee_verified,
        amber_disclosure=amber_disclosure,
        verification_state=verification_state,
    )


class _StreamReader:
    """Validates NEAR TEE stream events; answer deltas only, reasoning dropped."""

    def __init__(self, model: str):
        self.model = model
        self.body_id: str | None = None
        self.echo_checked = False
        self.finish_reason: str | None = None
        self.answer_bytes = 0

    def delta(self, event: object) -> tuple[str | None, str | None]:
        """Return (answer delta, failure code) for one parsed event."""
        if not isinstance(event, dict):
            return None, "near_tee_stream_invalid"
        if "error" in event:
            return None, "near_tee_stream_error"
        event_id = event.get("id")
        if event_id is not None:
            if not isinstance(event_id, str) or (self.body_id is not None and event_id != self.body_id):
                return None, "near_tee_stream_invalid"
            self.body_id = event_id
        if "model" in event:
            # The first chunk carrying ``model`` (and every later one) must
            # echo the canonical id; a mismatch stops the stream.
            if event["model"] != self.model:
                return None, "near_tee_model_mismatch"
            self.echo_checked = True
        choices = event.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 1:
            return None, "near_tee_stream_invalid"
        if not choices:
            return None, None
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            return None, "near_tee_stream_invalid"
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict) or delta.get("role", "assistant") not in ("assistant", None):
            return None, "near_tee_stream_invalid"
        if delta.get("tool_calls") or delta.get("function_call") is not None:
            return None, "near_tee_tools_unavailable"
        if delta.get("refusal") is not None:
            return None, "near_tee_answer_refused"
        finish = choice.get("finish_reason")
        if finish is not None:
            self.finish_reason = finish
        # ``reasoning_content`` / ``reasoning`` deltas are never read.
        content = delta.get("content")
        if content is None or content == "":
            return None, None
        if not isinstance(content, str):
            return None, "near_tee_stream_invalid"
        if not self.echo_checked:
            return None, "near_tee_model_echo_missing"
        try:
            self.answer_bytes += len(content.encode("utf-8"))
        except UnicodeEncodeError:
            return None, "near_tee_stream_invalid"
        if self.answer_bytes > NEAR_TEE_ANSWER_CAP:
            return None, "near_tee_answer_invalid"
        return content, None


async def _near_tee_stream_deltas(client, *, body: dict[str, object], key: str, stream_seconds: float,
                                  reader: _StreamReader, opened: list):
    """Yield validated answer deltas; raise ``NearTeeError`` on a stream failure."""
    from .near_client import stream_near_events

    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    stream_deadline = get_clock().monotonic() + stream_seconds
    async with aclosing(stream_near_events(client, "/chat/completions", body=encoded, key=key,
            stream_deadline=stream_deadline, cap=NEAR_TEE_STREAM_CAP, error=NearTeeError, prefix="near_tee",
            on_open=opened.append)) as events:
        async for event in events:
            text, failure = reader.delta(event)
            if failure is not None:
                raise NearTeeError(failure)
            if text:
                yield text


async def near_tee_stream_transport(call: NearTeeCall, state: NearTeeStreamState):
    """The admitted streaming callback; runs only inside the broker lease.

    Answer deltas are yielded as they arrive. The stream is ended no later
    than the original deadline, then NEAR billing is read back, best effort,
    inside the same lease with whatever time is left. A failure after contact
    is recorded on ``state`` (deltas already delivered stay delivered). No
    reported charge leaves the request "not priced yet" (#1284); it never
    holds the lane.

    Caller stop or cancellation once the response exists is not an
    uncertain outcome: the HTTP stream is closed, billing is read back
    (shielded, within the original deadline) and ``near_tee_stream_cancelled``
    is recorded and the lease is released. A cancellation is flagged on
    ``state`` for the caller to re-raise.
    """
    from .accounting import capture_near_billing_evidence, current_near_accounting_operation_id
    from .near_client import near_http_client, read_near_billing
    from .near_text_billing import NearTextBillingError, derive_near_inference_id

    if not call.stream or call.tool_names or call.body.get("stream") is not True:
        raise NearTeeError("near_tee_stream_request_invalid")
    operation_id = current_near_accounting_operation_id()
    deadline = call.context.deadline_at
    reader = _StreamReader(str(call.body["model"]))
    opened: list = []
    failure = None
    async with near_http_client() as client:
        stream_seconds = max(0.5, min(call.inference_timeout_seconds, deadline - get_clock().time()))
        try:
            async with aclosing(_near_tee_stream_deltas(client, body=call.body, key=call.key,
                    stream_seconds=stream_seconds, reader=reader, opened=opened)) as deltas:
                async for text in deltas:
                    state.delivered = True
                    yield text
                    if state.stop_requested:
                        # The consumer stopped reading; end the provider stream.
                        failure = "near_tee_stream_cancelled"
                        break
        except NearTeeError as exc:
            if not opened:
                # No response: the outcome of the request is uncertain.
                raise
            failure = exc.code
        except asyncio.CancelledError:
            if not opened:
                raise
            # The aclosing exit above already closed the HTTP response.
            state.caller_cancelled = True
            failure = "near_tee_stream_cancelled"
        state.stream_ended_at = get_clock().time()
        try:
            identity = derive_near_inference_id(body_id=reader.body_id,
                inference_id_header=opened[0].get("inference-id"))
        except NearTextBillingError:
            raise NearTeeError("near_tee_billing_identity_invalid") from None
        billing = read_near_billing(client, key=call.key, identity=identity, operation_id=operation_id,
            deadline_at=deadline, no_aliasing=True, error=NearTeeError, prefix="near_tee",
            capture=capture_near_billing_evidence)
        # Shielded whenever the caller stopped or cancelled, so a second cancel
        # (e.g. task cleanup after a WS send failure) cannot abandon it.
        evidence = (await asyncio.shield(billing)) if (state.caller_cancelled or state.stop_requested) else await billing
    if failure is None and not state.delivered:
        # Nothing delivered because the output bound ended the stream (e.g.
        # reasoning used max_tokens) is a truncation, not an empty answer.
        failure = "near_tee_output_truncated" if reader.finish_reason == "length" else "near_tee_empty_output"
    if failure is None and reader.finish_reason not in ("stop", "length"):
        failure = "near_tee_stream_incomplete"
    state.failure_code = failure
    state.provider_request_id = identity.provider_request_id
    state.cost_microusd = evidence.cost_microusd if evidence is not None else None


def assert_near_streaming_mode_supported(*, e2ee_v4: bool = False) -> None:
    """Fail closed when E2EE v4 streaming is requested before a reviewed codec exists."""
    if e2ee_v4:
        raise NearAttestationDenied("e2ee_v4_streaming_unsupported")


@dataclass(frozen=True)
class AttestedStreamEvent:
    """Typed incremental or terminal event emitted by ``AttestedStreamController`` (ADR-042 D4)."""

    verification_state: StreamVerificationState
    delta: str = ""
    is_terminal: bool = False
    retract_stream: bool = False
    reason_code: str | None = None
    tcb_status: TcbVerificationStatus = TcbVerificationStatus.UNVERIFIED
    tee_verified: bool = False
    amber_disclosure: str | None = None
    tts_eligible: bool = False
    cache_eligible: bool = False
    context_eligible: bool = False
    durable_output_adopted: bool = False
    verified_text: str | None = field(default=None, repr=False)
    tool_calls: tuple[dict[str, object], ...] = field(default=(), repr=False)
    completion_id: str | None = None

    def __post_init__(self) -> None:
        if self.verification_state is StreamVerificationState.UNVERIFIED_STREAM:
            if (
                self.is_terminal
                or self.retract_stream
                or self.tts_eligible
                or self.cache_eligible
                or self.context_eligible
                or self.durable_output_adopted
                or self.tee_verified
                or self.tool_calls
                or self.verified_text is not None
            ):
                raise NearAttestationDenied("near_attestation_stream_state_invalid")
        elif self.verification_state is StreamVerificationState.RECEIPT_FAILED:
            if (
                not self.is_terminal
                or not self.retract_stream
                or self.tts_eligible
                or self.cache_eligible
                or self.context_eligible
                or self.durable_output_adopted
                or self.tee_verified
                or self.tool_calls
                or self.verified_text is not None
            ):
                raise NearAttestationDenied("near_attestation_stream_state_invalid")
        elif self.verification_state is StreamVerificationState.RECEIPT_VERIFIED:
            if self.tcb_status not in (
                TcbVerificationStatus.UP_TO_DATE,
                TcbVerificationStatus.OUT_OF_DATE,
            ):
                raise NearAttestationDenied("near_attestation_stream_state_invalid")
            expected_tee_verified = self.tcb_status is TcbVerificationStatus.UP_TO_DATE
            expected_disclosure = (
                OUTDATED_TCB_AMBER_DISCLOSURE
                if self.tcb_status is TcbVerificationStatus.OUT_OF_DATE
                else None
            )
            if (
                not self.is_terminal
                or self.retract_stream
                or not self.durable_output_adopted
                or self.tee_verified is not expected_tee_verified
                or self.amber_disclosure != expected_disclosure
            ):
                raise NearAttestationDenied("near_attestation_stream_state_invalid")
        else:
            raise NearAttestationDenied("near_attestation_stream_state_invalid")

    def to_wire_fields(self) -> dict[str, object]:
        """Project typed stream verification fields for WS/chat wire payloads."""
        fields: dict[str, object] = {
            "verification_state": self.verification_state.value,
            "retract_stream": self.retract_stream,
            "tcb_status": self.tcb_status.value,
            "tee_verified": self.tee_verified,
        }
        if self.amber_disclosure is not None:
            fields["amber_disclosure"] = self.amber_disclosure
        if self.reason_code is not None:
            fields["reason_code"] = self.reason_code
        if self.completion_id is not None:
            fields["completion_id"] = self.completion_id
        return fields


_ATTESTED_STREAM_EVENT_CALLBACK: contextvars.ContextVar[
    Callable[[AttestedStreamEvent], None] | None
] = contextvars.ContextVar("near_attested_stream_event_callback", default=None)


def set_attested_stream_event_callback(
    callback: Callable[[AttestedStreamEvent], None] | None,
) -> contextvars.Token[Callable[[AttestedStreamEvent], None] | None]:
    """Bind a per-task callback receiving ``AttestedStreamEvent`` frames when attested streaming is active."""
    return _ATTESTED_STREAM_EVENT_CALLBACK.set(callback)


def reset_attested_stream_event_callback(
    token: contextvars.Token[Callable[[AttestedStreamEvent], None] | None],
) -> None:
    """Restore the previous attested stream event callback binding."""
    _ATTESTED_STREAM_EVENT_CALLBACK.reset(token)


def emit_attested_stream_event(event: AttestedStreamEvent) -> None:
    """Forward an ``AttestedStreamEvent`` to the active task callback, if bound."""
    callback = _ATTESTED_STREAM_EVENT_CALLBACK.get()
    if callback is not None:
        callback(event)


class AttestedStreamController:
    """Release 3 D4 plaintext SSE controller with incremental badge + terminal receipt gate.

    - Incremental text deltas are emitted immediately tagged
      ``StreamVerificationState.UNVERIFIED_STREAM`` with ``tts_eligible=False``,
      ``cache_eligible=False``, and ``context_eligible=False``.
    - Bounded exact request/response wire bytes are retained for terminal Ed25519
      provider-TEE receipt verification.
    - Tool calls and durable output are strictly withheld until terminal receipt
      verification succeeds; on any verification failure, tampered bytes, wrong
      signer, or gateway-only signature, ``RECEIPT_FAILED`` is emitted with
      ``retract_stream=True`` and all buffered tokens/tool calls are quarantined
      and cleared.
    - E2EE v4 streaming fails closed immediately with ``e2ee_v4_streaming_unsupported``.
    """

    def __init__(
        self,
        *,
        recipient: AttestedNearRecipient,
        wire_request: bytes,
        tool_names: tuple[str, ...] = (),
        tool_choice: object = None,
        wire_cap: int = NEAR_TEE_STREAM_CAP,
        e2ee_v4: bool = False,
        slot_name: str | None = None,
    ) -> None:
        assert_near_streaming_mode_supported(e2ee_v4=e2ee_v4)
        if not isinstance(wire_request, bytes) or not 0 < len(wire_request) <= NEAR_TEE_REQUEST_CAP:
            raise NearAttestationDenied("near_attestation_stream_request_invalid")
        if not 1 <= wire_cap <= NEAR_TEE_STREAM_CAP:
            raise NearAttestationDenied("near_attestation_stream_cap_invalid")
        self._recipient = recipient
        self._slot_name = slot_name
        self._wire_request = wire_request
        self._wire_response = bytearray()
        self._wire_cap = wire_cap
        self._tool_names = tuple(tool_names)
        self._tool_choice = tool_choice
        self._completion_id: str | None = None
        self._echo_checked = False
        self._finish_reason: str | None = None
        self._content_parts: list[str] = []
        self._answer_bytes = 0
        self._pending_tool_calls: dict[int, dict[str, object]] = {}
        self._tool_arg_bytes: dict[int, int] = {}
        self._verification_state: StreamVerificationState = StreamVerificationState.UNVERIFIED_STREAM
        self._terminal_event: AttestedStreamEvent | None = None
        self._retracted = False
        self._quarantined_reason: str | None = None
        self._verified_text: str | None = None
        self._verified_tool_calls: tuple[dict[str, object], ...] = ()

    @property
    def recipient(self) -> AttestedNearRecipient:
        return self._recipient

    @property
    def completion_id(self) -> str | None:
        return self._completion_id

    @property
    def finish_reason(self) -> str | None:
        return self._finish_reason

    @property
    def wire_sink(self) -> bytearray:
        """Bounded raw wire byte buffer passed into ``stream_near_events``."""
        return self._wire_response

    @property
    def wire_request_bytes(self) -> bytes:
        return self._wire_request

    @property
    def wire_response_bytes(self) -> bytes:
        return bytes(self._wire_response)

    @property
    def verification_state(self) -> StreamVerificationState:
        return self._verification_state

    @property
    def is_retracted(self) -> bool:
        return self._retracted

    @property
    def durable_output_adopted(self) -> bool:
        return self._verification_state is StreamVerificationState.RECEIPT_VERIFIED

    @property
    def terminal_event(self) -> AttestedStreamEvent | None:
        return self._terminal_event

    def record_wire_chunk(self, chunk: bytes) -> None:
        """Append exact incoming SSE wire bytes within the bounded capture cap."""
        if self._terminal_event is not None:
            raise NearAttestationDenied("near_attestation_stream_already_finalized")
        if len(self._wire_response) + len(chunk) > self._wire_cap:
            raise NearAttestationDenied("near_attestation_stream_wire_too_large")
        self._wire_response.extend(chunk)

    def consume_sse_event(self, event: object) -> AttestedStreamEvent | None:
        """Process one parsed SSE event; emit unverified text deltas immediately, withhold tools."""
        if self._terminal_event is not None:
            raise NearAttestationDenied("near_attestation_stream_already_finalized")
        if not isinstance(event, dict):
            raise NearTeeError("near_tee_stream_invalid")
        if "error" in event:
            raise NearTeeError("near_tee_stream_error")
        event_id = event.get("id")
        if event_id is not None:
            if not isinstance(event_id, str) or (
                self._completion_id is not None and event_id != self._completion_id
            ):
                raise NearTeeError("near_tee_stream_invalid")
            self._completion_id = event_id
        if "model" in event:
            if event["model"] != self._recipient.model:
                raise NearTeeError("near_tee_model_mismatch")
            self._echo_checked = True
        choices = event.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 1:
            raise NearTeeError("near_tee_stream_invalid")
        if not choices:
            return None
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise NearTeeError("near_tee_stream_invalid")
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict) or delta.get("role", "assistant") not in ("assistant", None):
            raise NearTeeError("near_tee_stream_invalid")
        if delta.get("function_call") is not None:
            raise NearTeeError("near_tee_tools_unavailable")
        if delta.get("refusal") is not None:
            raise NearTeeError("near_tee_answer_refused")
        finish = choice.get("finish_reason")
        if finish is not None:
            self._finish_reason = str(finish)

        raw_tool_calls = delta.get("tool_calls")
        if raw_tool_calls is not None:
            if not self._tool_names:
                raise NearTeeError("near_tee_tools_unavailable")
            if not self._echo_checked:
                raise NearTeeError("near_tee_model_echo_missing")
            if not isinstance(raw_tool_calls, list):
                raise NearTeeError("near_tee_tool_call_invalid")
            self._buffer_tool_call_deltas(raw_tool_calls)

        # Reasoning fields are never emitted or retained.
        content = delta.get("content")
        if content is None or content == "":
            return None
        if not isinstance(content, str):
            raise NearTeeError("near_tee_stream_invalid")
        if not self._echo_checked:
            raise NearTeeError("near_tee_model_echo_missing")
        try:
            self._answer_bytes += len(content.encode("utf-8"))
        except UnicodeEncodeError:
            raise NearTeeError("near_tee_stream_invalid") from None
        if self._answer_bytes > NEAR_TEE_ANSWER_CAP:
            raise NearTeeError("near_tee_answer_invalid")
        self._content_parts.append(content)
        return AttestedStreamEvent(
            verification_state=StreamVerificationState.UNVERIFIED_STREAM,
            delta=content,
            is_terminal=False,
            retract_stream=False,
            reason_code=None,
            tcb_status=self._recipient.tcb_status,
            tee_verified=False,
            amber_disclosure=self._recipient.amber_disclosure,
            tts_eligible=False,
            cache_eligible=False,
            context_eligible=False,
            durable_output_adopted=False,
            verified_text=None,
            tool_calls=(),
            completion_id=self._completion_id,
        )

    def _buffer_tool_call_deltas(self, raw_tool_calls: list[object]) -> None:
        """Buffer streamed tool calls internally; never released until terminal receipt verifies."""
        for item in raw_tool_calls:
            if not isinstance(item, dict):
                raise NearTeeError("near_tee_tool_call_invalid")
            raw_index = item.get("index", 0)
            if type(raw_index) is not int or not 0 <= raw_index < NEAR_TEE_MAX_TOOL_CALLS:
                raise NearTeeError("near_tee_tool_call_invalid")
            entry = self._pending_tool_calls.setdefault(
                raw_index,
                {"id": "", "type": "function", "function": {"name": "", "arguments": []}},
            )
            if len(self._pending_tool_calls) > NEAR_TEE_MAX_TOOL_CALLS:
                raise NearTeeError("near_tee_answer_invalid")
            raw_id = item.get("id")
            if raw_id is not None:
                if not isinstance(raw_id, str):
                    raise NearTeeError("near_tee_tool_call_invalid")
                if raw_id:
                    if _TOOL_CALL_ID.fullmatch(raw_id) is None:
                        raise NearTeeError("near_tee_tool_call_invalid")
                    existing_id = entry["id"]
                    if isinstance(existing_id, str) and existing_id and existing_id != raw_id:
                        raise NearTeeError("near_tee_tool_call_invalid")
                    entry["id"] = raw_id
            raw_type = item.get("type")
            if raw_type is not None:
                if raw_type != "function":
                    raise NearTeeError("near_tee_tool_call_invalid")
                entry["type"] = raw_type
            fn_delta = item.get("function")
            if fn_delta is not None:
                if not isinstance(fn_delta, dict):
                    raise NearTeeError("near_tee_tool_call_invalid")
                fn_entry = entry["function"]
                if not isinstance(fn_entry, dict):
                    raise NearTeeError("near_tee_tool_call_invalid")
                raw_name = fn_delta.get("name")
                if raw_name is not None:
                    if not isinstance(raw_name, str):
                        raise NearTeeError("near_tee_tool_call_invalid")
                    if raw_name:
                        if _TOOL_NAME.fullmatch(raw_name) is None:
                            raise NearTeeError("near_tee_tool_call_invalid")
                        existing_name = fn_entry["name"]
                        if isinstance(existing_name, str) and existing_name and existing_name != raw_name:
                            raise NearTeeError("near_tee_tool_call_invalid")
                        fn_entry["name"] = raw_name
                raw_arguments = fn_delta.get("arguments")
                if raw_arguments is not None:
                    if not isinstance(raw_arguments, str):
                        raise NearTeeError("near_tee_tool_call_invalid")
                    if raw_arguments:
                        encoded_len = len(raw_arguments.encode("utf-8", errors="strict"))
                        total_arg_bytes = self._tool_arg_bytes.get(raw_index, 0) + encoded_len
                        if total_arg_bytes > NEAR_TEE_TOOL_ARGUMENTS_CAP:
                            raise NearTeeError("near_tee_tool_arguments_invalid")
                        self._tool_arg_bytes[raw_index] = total_arg_bytes
                        arg_chunks = fn_entry["arguments"]
                        if isinstance(arg_chunks, list):
                            arg_chunks.append(raw_arguments)

    def _assemble_agent_payload(self) -> dict[str, object]:
        content = "".join(self._content_parts)
        message: dict[str, object] = {
            "role": "assistant",
            "content": content if content else None,
        }
        if self._pending_tool_calls:
            assembled_calls: list[dict[str, object]] = []
            for idx in sorted(self._pending_tool_calls):
                raw = self._pending_tool_calls[idx]
                fn = raw["function"]
                if not isinstance(fn, dict):
                    raise NearTeeError("near_tee_tool_call_invalid")
                arg_parts = fn["arguments"]
                arguments_text = "".join(arg_parts) if isinstance(arg_parts, list) else ""
                assembled_calls.append(
                    {
                        "id": raw["id"],
                        "type": raw["type"],
                        "function": {
                            "name": fn["name"],
                            "arguments": arguments_text or "{}",
                        },
                    }
                )
            message["tool_calls"] = assembled_calls
        return {
            "id": self._completion_id,
            "model": self._recipient.model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": self._finish_reason,
                }
            ],
        }

    def fail(self, reason_code: str, *, force: bool = False) -> AttestedStreamEvent:
        """Emit terminal ``RECEIPT_FAILED``, retract stream, and quarantine all buffered data."""
        if self._terminal_event is not None and not force:
            return self._terminal_event
        self._verification_state = StreamVerificationState.RECEIPT_FAILED
        self._retracted = True
        self._quarantined_reason = reason_code
        self._wire_response.clear()
        self._content_parts.clear()
        self._pending_tool_calls.clear()
        self._tool_arg_bytes.clear()
        self._verified_text = None
        self._verified_tool_calls = ()
        event = AttestedStreamEvent(
            verification_state=StreamVerificationState.RECEIPT_FAILED,
            delta="",
            is_terminal=True,
            retract_stream=True,
            reason_code=reason_code,
            tcb_status=self._recipient.tcb_status,
            tee_verified=False,
            amber_disclosure=self._recipient.amber_disclosure,
            tts_eligible=False,
            cache_eligible=False,
            context_eligible=False,
            durable_output_adopted=False,
            verified_text=None,
            tool_calls=(),
            completion_id=self._completion_id,
        )
        self._terminal_event = event
        return event

    def finalize_with_receipt(
        self,
        receipt: bytes | None,
        *,
        wire_response: bytes | None = None,
    ) -> AttestedStreamEvent:
        """Verify the terminal Ed25519 provider-TEE receipt over exact wire bytes.

        Releases verified text and verified tool calls ONLY if the cryptographic
        provider-TEE receipt passes; otherwise retracts and quarantines the stream.
        """
        from .near_attested_signature import verify_near_completion_signature

        if self._terminal_event is not None:
            return self._terminal_event
        if not isinstance(self._completion_id, str) or _COMPLETION_ID.fullmatch(self._completion_id) is None:
            return self.fail("near_attestation_signature_completion_id_invalid")
        if wire_response is not None and len(self._wire_response) > 0:
            return self.fail("near_attestation_signature_body_mismatch")
        raw_wire = bytes(self._wire_response) if wire_response is None else wire_response
        if not 0 < len(raw_wire) <= self._wire_cap:
            return self.fail("near_attestation_signature_body_mismatch")
        if not isinstance(receipt, bytes) or not receipt:
            return self.fail("near_attestation_signature_missing")
        try:
            verify_near_completion_signature(
                receipt=receipt,
                wire_request=self._wire_request,
                wire_response=raw_wire,
                recipient=self._recipient,
                slot_name=self._slot_name,
                model=self._recipient.model,
            )
        except NearAttestationDenied as denied:
            return self.fail(denied.code)

        validated_calls: tuple[dict[str, object], ...] = ()
        verified_text: str | None = "".join(self._content_parts) if self._content_parts else None
        if self._tool_names:
            assembled = self._assemble_agent_payload()
            message, failure = near_tee_agent_message(
                assembled,
                self._recipient.model,
                tool_names=self._tool_names,
                tool_choice=self._tool_choice,
            )
            if failure is not None or message is None:
                return self.fail(failure or "near_tee_answer_invalid")
            raw_verified_content = message.get("content")
            verified_text = raw_verified_content if isinstance(raw_verified_content, str) else None
            raw_verified_calls = message.get("tool_calls")
            if isinstance(raw_verified_calls, list):
                validated_calls = tuple(
                    item for item in raw_verified_calls if isinstance(item, dict)
                )
        else:
            if not verified_text or not verified_text.strip():
                failure = "near_tee_output_truncated" if self._finish_reason == "length" else "near_tee_empty_output"
                return self.fail(failure)
            if self._finish_reason not in ("stop", "length"):
                return self.fail("near_tee_stream_incomplete")

        tee_verified = bool(
            self._recipient.tcb_status is TcbVerificationStatus.UP_TO_DATE
            and self._recipient.tee_verified
        )
        amber_disclosure = (
            OUTDATED_TCB_AMBER_DISCLOSURE
            if self._recipient.tcb_status is TcbVerificationStatus.OUT_OF_DATE
            else None
        )
        self._verification_state = StreamVerificationState.RECEIPT_VERIFIED
        self._verified_text = verified_text
        self._verified_tool_calls = validated_calls
        self._pending_tool_calls.clear()
        event = AttestedStreamEvent(
            verification_state=StreamVerificationState.RECEIPT_VERIFIED,
            delta="",
            is_terminal=True,
            retract_stream=False,
            reason_code=None,
            tcb_status=self._recipient.tcb_status,
            tee_verified=tee_verified,
            amber_disclosure=amber_disclosure,
            tts_eligible=True,
            cache_eligible=True,
            context_eligible=True,
            durable_output_adopted=True,
            verified_text=self._verified_text,
            tool_calls=self._verified_tool_calls,
            completion_id=self._completion_id,
        )
        self._terminal_event = event
        return event

    async def verify_and_finalize(
        self,
        read_receipt: Callable[[str], Awaitable[bytes]],
        *,
        wire_response: bytes | None = None,
    ) -> AttestedStreamEvent:
        """Fetch detached receipt by completion ID and run terminal signature verification."""
        if self._terminal_event is not None:
            return self._terminal_event
        if not isinstance(self._completion_id, str) or _COMPLETION_ID.fullmatch(self._completion_id) is None:
            return self.fail("near_attestation_signature_completion_id_invalid")
        try:
            receipt = await read_receipt(self._completion_id)
        except NearAttestationDenied as denied:
            return self.fail(denied.code)
        except NearTeeError as error:
            return self.fail(error.code)
        except Exception:
            return self.fail("near_attestation_signature_unavailable")
        return self.finalize_with_receipt(receipt, wire_response=wire_response)

    def tts_output(self) -> str | None:
        """Return text for voice/TTS readout ONLY after terminal receipt verification."""
        return self._verified_text if self._verification_state is StreamVerificationState.RECEIPT_VERIFIED else None

    def cache_output(self) -> str | None:
        """Return text for client caching ONLY after terminal receipt verification."""
        return self._verified_text if self._verification_state is StreamVerificationState.RECEIPT_VERIFIED else None

    def followup_context_output(self) -> str | None:
        """Return text for follow-up turn context assembly ONLY after terminal receipt verification."""
        return self._verified_text if self._verification_state is StreamVerificationState.RECEIPT_VERIFIED else None

    def released_tool_calls(self) -> tuple[dict[str, object], ...]:
        """Return verified tool calls ONLY after terminal receipt verification."""
        return self._verified_tool_calls if self._verification_state is StreamVerificationState.RECEIPT_VERIFIED else ()

    def durable_adoption_payload(self) -> dict[str, object] | None:
        """Return durable output payload ONLY after terminal receipt verification."""
        if self._verification_state is not StreamVerificationState.RECEIPT_VERIFIED:
            return None
        return {
            "text": self._verified_text,
            "tool_calls": [dict(call) for call in self._verified_tool_calls],
            "tcb_status": self._recipient.tcb_status.value,
            "tee_verified": bool(
                self._recipient.tcb_status is TcbVerificationStatus.UP_TO_DATE
                and self._recipient.tee_verified
            ),
            "amber_disclosure": self._recipient.amber_disclosure,
            "verification_state": StreamVerificationState.RECEIPT_VERIFIED.value,
            "completion_id": self._completion_id,
        }


def assert_near_attested_stream_call_allowed(
    call: NearTeeCall,
    *,
    recipient: AttestedNearRecipient,
    encoded_body: bytes | None = None,
) -> bytes:
    """Validate model identity and OutOfDate TCB route/payload eligibility before contact."""
    from .configuration import near_tee_slot, read_model_fabric_configuration

    if not call.stream or call.body.get("stream") is not True:
        raise NearTeeError("near_tee_stream_request_invalid")
    if call.body.get("model") != recipient.model:
        raise NearAttestationDenied("near_attestation_model_mismatch")
    encoded = (
        encoded_body
        if encoded_body is not None
        else json.dumps(call.body, ensure_ascii=False, separators=(",", ":")).encode()
    )
    if recipient.tcb_status is not TcbVerificationStatus.UP_TO_DATE:
        if recipient.tcb_status is not TcbVerificationStatus.OUT_OF_DATE:
            raise NearAttestationDenied("near_attestation_tcb_rejected")
        configured = read_model_fabric_configuration()
        active_slot = near_tee_slot(configured, call.slot_name)
        if active_slot is None or active_slot.allow_outdated_tcb is not True:
            raise NearAttestationDenied(
                "near_attestation_tcb_rejected",
                operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
            )
        requirements = getattr(call.context, "requirements", None)
        task_class = getattr(requirements, "task_class", None)
        runtime_path = getattr(call.context, "runtime_path", None)
        if is_non_overridable_sensitive_route(
            task_class,
            payload_text=encoded.decode("utf-8", errors="replace"),
            payload=call.body,
            runtime_path=runtime_path,
        ):
            raise NearAttestationDenied(
                "near_attestation_tcb_sensitive_route_denied",
                operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
            )
    return encoded


async def near_tee_attested_plaintext_stream_transport(
    call: NearTeeCall,
    state: NearTeeStreamState,
    *,
    recipient: AttestedNearRecipient,
    read_receipt: Callable[[str], Awaitable[bytes]] | None = None,
    e2ee_v4: bool = False,
    verify: ssl.SSLContext | bool = True,
) -> AsyncIterator[AttestedStreamEvent]:
    """Admitted plaintext SSE stream with immediate unverified deltas and terminal receipt gate.

    Pins TLS peer SPKI pre-write via ``NearPinnedGatewayTransport`` and reuses the
    single reviewed ``stream_near_events`` and ``read_near_response`` leaves in
    ``near_client.py`` inside the existing broker lease.
    """
    import httpx

    from .accounting import (
        assert_current_inference_policy,
        capture_near_billing_evidence,
        current_near_accounting_operation_id,
    )
    from .near_attestation_transport import NearPinnedGatewayTransport
    from .near_client import read_near_billing, read_near_response, stream_near_events
    from .near_text_billing import NearTextBillingError, derive_near_inference_id

    assert_near_streaming_mode_supported(e2ee_v4=e2ee_v4)
    encoded = assert_near_attested_stream_call_allowed(call, recipient=recipient)

    operation_id = current_near_accounting_operation_id()
    deadline = call.context.deadline_at
    controller = AttestedStreamController(
        recipient=recipient,
        wire_request=encoded,
        tool_names=call.tool_names,
        tool_choice=call.tool_choice,
        e2ee_v4=e2ee_v4,
        slot_name=call.slot_name,
    )
    pinned_transport = NearPinnedGatewayTransport(
        expected_spki=recipient.gateway_spki,
        verify=verify,
    )
    state.tcb_status = recipient.tcb_status
    state.amber_disclosure = recipient.amber_disclosure
    state.tee_verified = False
    state.verification_state = StreamVerificationState.UNVERIFIED_STREAM
    opened: list[object] = []
    failure: str | None = None
    post_open_error: BaseException | None = None
    terminal: AttestedStreamEvent | None = None
    identity = None
    evidence = None
    async with httpx.AsyncClient(
        transport=pinned_transport,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        stream_seconds = max(0.5, min(call.inference_timeout_seconds, deadline - get_clock().time()))
        stream_deadline = get_clock().monotonic() + stream_seconds
        try:
            async with aclosing(
                stream_near_events(
                    client,
                    "/chat/completions",
                    body=encoded,
                    key=call.key,
                    stream_deadline=stream_deadline,
                    cap=NEAR_TEE_STREAM_CAP,
                    error=NearTeeError,
                    prefix="near_tee",
                    on_open=opened.append,
                    wire_sink=controller.wire_sink,
                )
            ) as events:
                async for sse_event in events:
                    emitted = controller.consume_sse_event(sse_event)
                    if emitted is not None:
                        state.delivered = True
                        yield emitted
                    if state.stop_requested:
                        failure = "near_tee_stream_cancelled"
                        break
        except NearTeeError as exc:
            if not opened:
                raise
            failure = exc.code
        except asyncio.CancelledError:
            if not opened:
                raise
            state.caller_cancelled = True
            failure = "near_tee_stream_cancelled"
        except Exception as exc:
            if not opened:
                raise
            post_open_error = exc
            error_code = getattr(exc, "code", None)
            failure = (
                error_code
                if isinstance(error_code, str) and error_code
                else "near_attestation_stream_post_open_failed"
            )
        state.stream_ended_at = get_clock().time()

        try:
            if failure is not None:
                terminal = controller.fail(failure, force=True)
            else:
                async def _fetch_receipt(completion_id: str) -> bytes:
                    assert_current_inference_policy()
                    raw_receipt, _headers = await read_near_response(
                        client,
                        "/signature/" + quote(completion_id, safe=""),
                        body=None,
                        key=call.key,
                        timeout=deadline - get_clock().time(),
                        cap=8192,
                        no_aliasing=True,
                        error=NearAttestationDenied,
                        prefix="near_attestation_signature",
                        method="GET",
                        query={"signing_algo": "ed25519"},
                    )
                    return raw_receipt

                receipt_reader = read_receipt if read_receipt is not None else _fetch_receipt
                terminal = await controller.verify_and_finalize(receipt_reader)
                if terminal.verification_state is StreamVerificationState.RECEIPT_FAILED:
                    failure = terminal.reason_code or "near_attestation_signature_invalid"

            header_inference_id = None
            if opened:
                first_headers = opened[0]
                getter = getattr(first_headers, "get", None)
                if callable(getter):
                    header_value = getter("inference-id")
                    header_inference_id = header_value if isinstance(header_value, str) else None
            try:
                identity = derive_near_inference_id(
                    body_id=controller.completion_id,
                    inference_id_header=header_inference_id,
                )
            except NearTextBillingError:
                raise NearTeeError("near_tee_billing_identity_invalid") from None
            billing = read_near_billing(
                client,
                key=call.key,
                identity=identity,
                operation_id=operation_id,
                deadline_at=deadline,
                no_aliasing=True,
                error=NearTeeError,
                prefix="near_tee",
                capture=capture_near_billing_evidence,
            )
            evidence = (
                await asyncio.shield(billing)
                if (state.caller_cancelled or state.stop_requested)
                else await billing
            )
        except Exception as exc:
            if post_open_error is None:
                post_open_error = exc
            error_code = getattr(exc, "code", None)
            fail_reason = (
                failure
                or (
                    error_code
                    if isinstance(error_code, str) and error_code
                    else "near_attestation_stream_post_open_failed"
                )
            )
            failure = fail_reason
            terminal = controller.fail(fail_reason, force=True)

    if terminal is None:
        fail_reason = failure or "near_attestation_stream_post_open_failed"
        failure = fail_reason
        terminal = controller.fail(fail_reason, force=True)
    state.verification_state = terminal.verification_state
    state.retract_stream = terminal.retract_stream
    state.tcb_status = terminal.tcb_status
    state.tee_verified = terminal.tee_verified
    state.amber_disclosure = terminal.amber_disclosure
    state.durable_output_adopted = terminal.durable_output_adopted
    state.verified_tool_calls = terminal.tool_calls
    state.failure_code = failure
    state.provider_request_id = identity.provider_request_id if identity is not None else None
    state.cost_microusd = evidence.cost_microusd if evidence is not None else None
    if not state.caller_cancelled:
        yield terminal
    if post_open_error is not None:
        raise post_open_error


# Capability checks each chat-completions slot may run (mechanics only,
# never evals). The embedding slot's set lives in near_tee_embeddings.
NEAR_TEE_CHECK_CAPABILITIES = frozenset({"text", "structured_output", "streaming", "tool_use", "health", "latency_ms"})
NEAR_TEE_VISION_CHECK_CAPABILITIES = frozenset({"vision", "structured_output", "health", "latency_ms"})
NEAR_TEE_SLOT_CHECK_CAPABILITIES = {
    "text": NEAR_TEE_CHECK_CAPABILITIES,
    "vision": NEAR_TEE_VISION_CHECK_CAPABILITIES,
}


async def near_tee_capability_check_transport(*, profile, capability: str, body: dict[str, object],
                                              key: str, deadline_at: float):
    """Operator-triggered capability check mechanics for a NEAR TEE slot.

    Runs inside the probe's broker lease with its reservation; request and
    response mechanics only (no quality score, corpus or judge). A missing
    charge leaves the request "not priced yet" (#1284); failures are failed
    observations.
    """
    from .accounting import capture_near_billing_evidence, current_near_accounting_operation_id
    from .near_client import near_http_client, read_near_billing, read_near_response, strict_json_object
    from .near_text_billing import NearTextBillingError, derive_near_inference_id
    from .probe import CapabilityProbeObservation

    streaming = capability == "streaming"
    allowed = NEAR_TEE_VISION_CHECK_CAPABILITIES if profile.id == "near_tee.vision" else NEAR_TEE_CHECK_CAPABILITIES
    if (capability not in allowed or body.get("model") != profile.model
            or bool(body.get("stream")) != streaming or bool(body.get("tools")) != (capability == "tool_use")):
        raise NearTeeError("near_tee_capability_check_unsupported")
    # Header, policy and deadline checks run as the precontact guard
    # bound by the capability-check endpoint, before contact is recorded.
    operation_id = current_near_accounting_operation_id()
    encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    window = max(0.5, deadline_at - get_clock().time())
    async with near_http_client() as client:
        started = get_clock().monotonic()
        if streaming:
            # Mechanics only: at least one answer delta under the same SSE
            # rules as chat streaming; the deltas are counted, never kept.
            reader = _StreamReader(profile.model)
            opened: list = []
            failure = None
            observed = False
            try:
                async with aclosing(_near_tee_stream_deltas(client, body=body, key=key, stream_seconds=window,
                        reader=reader, opened=opened)) as deltas:
                    async for _text in deltas:
                        observed = True
            except NearTeeError as exc:
                if not opened:
                    raise
                failure = exc.code
            if failure is None and not observed:
                failure = "stream_empty"
            text = None
            try:
                identity = derive_near_inference_id(body_id=reader.body_id,
                    inference_id_header=opened[0].get("inference-id"))
            except NearTextBillingError:
                raise NearTeeError("near_tee_billing_identity_invalid") from None
        else:
            raw, response_headers = await read_near_response(client, "/chat/completions", body=encoded, key=key,
                timeout=window, cap=NEAR_TEE_RESPONSE_CAP, no_aliasing=True, error=NearTeeError, prefix="near_tee")
            try:
                payload = strict_json_object(raw)
                identity = derive_near_inference_id(
                    body_id=payload.get("id") if isinstance(payload, dict) else None,
                    inference_id_header=response_headers.get("inference-id"))
            except (ValueError, UnicodeDecodeError, RecursionError, NearTextBillingError):
                raise NearTeeError("near_tee_billing_identity_invalid") from None
            if capability == "tool_use":
                names = tuple(tool["function"]["name"] for tool in body["tools"])
                message, failure = near_tee_agent_message(payload, profile.model, tool_names=names,
                    tool_choice=body.get("tool_choice", "auto"))
                if failure is None and not message.get("tool_calls"):
                    failure = "canary_shape_invalid"
                text = None
            else:
                text, failure = near_tee_answer(payload, profile.model)
                if failure is None and capability == "structured_output" \
                        and near_tee_finish_reason(payload) == "length":
                    failure = "near_tee_output_truncated"
            del raw, payload
        elapsed_ms = max(int((get_clock().monotonic() - started) * 1000), 0)
        evidence = await read_near_billing(client, key=key, identity=identity, operation_id=operation_id,
            deadline_at=deadline_at, no_aliasing=True, error=NearTeeError, prefix="near_tee",
            capture=capture_near_billing_evidence)
    del evidence  # recorded by the capture hook when NEAR reported a charge
    vision_mode = None
    if capability == "structured_output" and profile.id == "near_tee.vision":
        from .near_tee_vision import structured_check_mode
        vision_mode = structured_check_mode(body)
        if vision_mode is None:
            return CapabilityProbeObservation(False, error_code="near_tee_vision_check_mode_invalid")
    if failure is not None:
        # A failed vision structured_output check records the mode it
        # exercised, so a failed json_schema check cancels json_schema (#1167).
        return CapabilityProbeObservation(False, proven_value=vision_mode, error_code=failure)
    if capability == "structured_output":
        try:
            candidate_text = text
            if vision_mode == "vision_prompt_json":
                # Same fence tolerance as the runtime's strict contract parser.
                from src.observer.screenshot_analysis_contract import _strip_json_fence
                candidate_text = _strip_json_fence(text)
            if not isinstance(json.loads(candidate_text), dict):
                return CapabilityProbeObservation(False, proven_value=vision_mode, error_code="canary_shape_invalid")
        except (TypeError, ValueError):
            return CapabilityProbeObservation(False, proven_value=vision_mode, error_code="canary_shape_invalid")
    # A vision structured_output proof is bound to the request mode it exercised.
    value = vision_mode or {"latency_ms": elapsed_ms, "health": "healthy"}.get(capability, "verified")
    return CapabilityProbeObservation(True, proven_value=value)

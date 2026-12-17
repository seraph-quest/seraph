"""The operator's own server as the vision-slot provider (ADR-040, PR 4).

Builds the one screenshot request the vision slot may send to the operator's
server: the slot's model, one image as a base64 data URL in an ``image_url``
content part, and either ``response_format`` json_schema (only when a
passing structured-output check exists for the exact profile) or the
prompt's strict-JSON instruction, whose answer Seraph validates strictly.
All gates run here before admission and raise ``OwnServerDenied`` (nothing
reserved or sent): slot policy and consent, checked endpoint and listed
model, the conservative image-aware input estimate against
``max_input_tokens``, the request byte cap, the deadline, the
fingerprint-fenced optional key, unchanged addresses and the selector.

The transport is the shared non-streaming own-server transport
(``own_server_transport``): the pinned client, the model recorded but not
enforced, reasoning never read as answer text, zero cost. There is no
fallback to NEAR or another slot.

No import-time side effects; no global credential holder.
"""

from __future__ import annotations

import base64
from dataclasses import replace
import json

from src.utils.clock import get_clock

from .contracts import OWN_SERVER_PROVIDER_KIND, bind_final_inference_payload
from .own_server import OwnServerCall, OwnServerDenied, apply_own_server_sampling_defaults
from .own_server_endpoint import OwnServerError


VISION_SLOT = "vision"
VISION_RUNTIME_PATH = "screenshot_image_analysis"
OWN_SERVER_VISION_REQUEST_CAP = 8 * 1024 * 1024
BACKGROUND_SCREENSHOT_MAX_OUTPUT_TOKENS = 250


def _denied(code: str, context=None, decision=None) -> OwnServerDenied:
    denied = OwnServerDenied(code, decision)
    denied.denied_context = context
    return denied


async def prepare_own_server_vision_call(
    *,
    prompt: str,
    image_bytes: bytes,
    media_type: str,
    width: int,
    height: int,
    response_schema: dict[str, object],
    max_timeout_seconds: float | None = None,
    max_output_tokens_cap: int | None = BACKGROUND_SCREENSHOT_MAX_OUTPUT_TOKENS,
    now: float | None = None,
) -> tuple[OwnServerCall, bool]:
    """All precontact gates; returns the call and whether it is structured.

    ``OwnServerDenied`` carries a stable reason and, once a canonical context
    exists, that context in ``denied_context`` for a denied route receipt.
    ``max_timeout_seconds`` bounds the request by the caller's job budget.
    """
    from .caller_context import build_canonical_inference_context
    from .configuration import (capture_own_server_credential, mark_own_server_address_changed,
        own_server_endpoint_for, own_server_profile_for_slot, own_server_slot, own_server_vision_structured)
    from .effective_policy import current_own_server_policy
    from .near_tee import NearTeeDenied
    from .near_tee_vision import STRUCTURED_SCHEMA_NAME, estimate_vision_input_tokens
    from .own_server_endpoint import confirm_pinned_addresses, parse_base_url
    from .selector import candidate_from_profile, select_route

    if media_type not in {"image/png", "image/jpeg"}:
        raise _denied("own_server_vision_media_type_unsupported")
    try:
        configured, _digest = current_own_server_policy(VISION_SLOT)
    except PermissionError as exc:
        raise _denied(str(exc) or "own_server_policy_unavailable") from None
    setup = configured.own_server
    slot = own_server_slot(configured, VISION_SLOT)
    record = own_server_endpoint_for(configured)
    profile = own_server_profile_for_slot(VISION_SLOT, slot, setup, record)
    # ADR-040: json_schema only with a passing check of this exact profile;
    # otherwise strictly validated prompt JSON.
    structured = own_server_vision_structured(configured, record) is not None
    try:
        estimate = estimate_vision_input_tokens(prompt, width=width, height=height)
    except NearTeeDenied:
        raise _denied("own_server_vision_image_dimensions_invalid") from None
    if estimate > slot.max_input_tokens:
        raise _denied("own_server_input_too_large")
    effective_max_tokens = int(slot.max_output_tokens)
    if max_output_tokens_cap is not None:
        effective_max_tokens = max(1, min(effective_max_tokens, int(max_output_tokens_cap)))
    data_url = f"data:{media_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
    body: dict[str, object] = {
        "model": slot.model_id,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}],
        "max_tokens": effective_max_tokens,
        "temperature": float(slot.temperature if slot.temperature is not None else 0.0),
        "n": 1,
        "stream": False,
        "reasoning_effort": slot.reasoning_effort if slot.reasoning_effort is not None else "none",
    }
    if structured:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": STRUCTURED_SCHEMA_NAME,
            "strict": True, "schema": response_schema}}
    apply_own_server_sampling_defaults(
        body,
        slot=slot,
        record=record,
        effective_reasoning_effort=str(body["reasoning_effort"]),
    )
    if len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) > OWN_SERVER_VISION_REQUEST_CAP:
        raise _denied("own_server_request_too_large")
    timeout = float(slot.timeout_seconds)
    if max_timeout_seconds is not None:
        timeout = min(timeout, float(max_timeout_seconds))
    context = build_canonical_inference_context(VISION_RUNTIME_PATH, payload=body,
        output_tokens=effective_max_tokens, timeout_seconds=timeout)
    # The image-aware estimate replaces the byte-length proxy (base64 is not text).
    context = replace(context, requirements=replace(context.requirements, context_tokens=estimate))
    context = bind_final_inference_payload(context, body)
    if context.allowed_provider_kinds != (OWN_SERVER_PROVIDER_KIND,) or context.fallback_allowed \
            or context.allowed_profile_ids != (profile.id,):
        raise _denied("own_server_route_invalid", context)
    checked = get_clock().time() if now is None else now
    inference_timeout = min(timeout, context.deadline_at - checked)
    if inference_timeout < 1:
        raise _denied("own_server_deadline_insufficient", context)
    try:
        key = await capture_own_server_credential(expected_revision=configured.egress_revision,
            expected_fingerprint=setup.credential_fingerprint)
    except PermissionError as exc:
        raise _denied(str(exc) or "own_server_credential_unavailable", context) from None
    base = parse_base_url(setup.base_url)
    try:
        await confirm_pinned_addresses(base, record.addresses, deadline=context.deadline_at)
    except OwnServerError as exc:
        if exc.code == "own_server_address_changed":
            mark_own_server_address_changed(record)
        raise _denied(exc.code, context) from None
    candidate = candidate_from_profile(profile)
    decision = select_route(context, (candidate,), (), now=now, target_model_id=slot.model_id, target_api_key=key)
    if not decision.allowed:
        reason = next((item.reason_code for item in decision.rejections), "no_compliant_route")
        raise _denied(reason, context, decision)
    call = OwnServerCall(context=context, decision=decision, proof_hashes=decision.proof_hashes, body=body, key=key,
        base=base, addresses=record.addresses, endpoint_revision=record.revision, slot_name=VISION_SLOT,
        inference_timeout_seconds=inference_timeout)
    return call, structured

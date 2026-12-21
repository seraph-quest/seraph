"""The operator's own server as the embedding-slot provider (ADR-040, PR 4).

A typed adapter beside ``near_tee_embeddings``: the canonical
``memory_embedding`` context is preflighted here before admission (slot
policy and consent, checked endpoint, listed model, unchanged addresses, the
one-time embedding Test that measured the vector dimension, batch and input
bounds, selector), then one OpenAI-compatible ``POST <base>/embeddings`` runs
inside the one shared broker lease at the route's background priority, with
the same receipts and ledger and a zero-cost settlement. No fallback between
providers, slots or models.

Response contract: the NEAR shape rules (one vector per input, unique
indices, finite values, every vector of the dimension the Test measured);
the response must name a model, which is recorded but not enforced, because
many servers report a path or an alias.

No import-time side effects; no global credential holder.
"""

from __future__ import annotations

import json

from src.utils.clock import get_clock

from .contracts import (
    OWN_SERVER_PROVIDER_KIND,
    InferenceRequestContext,
    bind_final_inference_payload,
    finalized_openai_compatible_embeddings_body,
)
from .gpu_admission import (
    GpuPreemptedError,
    check_gpu_preemption,
    current_preemptible_lease,
)
from .own_server import (
    OWN_SERVER_EMBEDDING_RESPONSE_CAP,
    OwnServerCall,
    OwnServerDenied,
    _pinned,
    _run_preemptible,
    _window,
    own_server_embedding_vectors,
)
from .own_server_endpoint import OwnServerError


EMBEDDING_SLOT = "embedding"
EMBEDDING_RUNTIME_PATH = "memory_embedding"
OWN_SERVER_EMBEDDING_REQUEST_CAP = 4 * 1024 * 1024


async def prepare_own_server_embedding_call(*, context: InferenceRequestContext, texts: list[str],
                                            now: float | None = None) -> OwnServerCall:
    """All precontact gates; raises ``OwnServerDenied`` before any admission."""
    from .configuration import (capture_own_server_credential, own_server_batch_size, own_server_embedding_test,
        own_server_endpoint_for, own_server_profile_for_slot, own_server_slot, route_slot_for_task_class,
        OWN_SERVER_EMBEDDING_TEST_REQUIRED, mark_own_server_address_changed)
    from .effective_policy import current_own_server_policy
    from .near_tee_embeddings import estimate_input_tokens
    from .own_server_endpoint import confirm_pinned_addresses, parse_base_url
    from .selector import candidate_from_profile, select_route

    if context.allowed_provider_kinds != (OWN_SERVER_PROVIDER_KIND,) or context.fallback_allowed:
        raise OwnServerDenied("own_server_route_invalid")
    try:
        slot_name = route_slot_for_task_class(context.requirements.task_class)
    except ValueError as exc:
        raise OwnServerDenied(str(exc)) from None
    if slot_name != EMBEDDING_SLOT or context.runtime_path != EMBEDDING_RUNTIME_PATH:
        raise OwnServerDenied("own_server_slot_adapter_mismatch")
    try:
        configured, _digest = current_own_server_policy(EMBEDDING_SLOT)
    except PermissionError as exc:
        raise OwnServerDenied(str(exc) or "own_server_policy_unavailable") from None
    setup = configured.own_server
    slot = own_server_slot(configured, EMBEDDING_SLOT)
    record = own_server_endpoint_for(configured)
    profile = own_server_profile_for_slot(EMBEDDING_SLOT, slot, setup, record)
    if context.allowed_profile_ids != (profile.id,):
        raise OwnServerDenied("profile_not_allowed")
    test = own_server_embedding_test(configured, record)
    if test is None:
        # ADR-040: the measured dimension keys the namespace; no Test, no vectors.
        raise OwnServerDenied(OWN_SERVER_EMBEDDING_TEST_REQUIRED)
    if not texts or not isinstance(texts, list) or any(not isinstance(text, str) or not text for text in texts):
        raise OwnServerDenied("own_server_embedding_input_invalid")
    if len(texts) > own_server_batch_size(slot):
        raise OwnServerDenied("own_server_embedding_batch_too_large")
    if estimate_input_tokens(texts) > slot.max_input_tokens:
        raise OwnServerDenied("own_server_input_too_large")
    try:
        key = await capture_own_server_credential(expected_revision=configured.egress_revision,
            expected_fingerprint=setup.credential_fingerprint)
    except PermissionError as exc:
        raise OwnServerDenied(str(exc) or "own_server_credential_unavailable") from None
    body = finalized_openai_compatible_embeddings_body(model_id=slot.model_id, inputs=list(texts))
    if len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()) > OWN_SERVER_EMBEDDING_REQUEST_CAP:
        raise OwnServerDenied("own_server_request_too_large")
    bound = bind_final_inference_payload(context, body)
    checked = get_clock().time() if now is None else now
    inference_timeout = min(float(slot.timeout_seconds), bound.deadline_at - checked)
    if inference_timeout < 1:
        raise OwnServerDenied("own_server_deadline_insufficient")
    base = parse_base_url(setup.base_url)
    try:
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
        base=base, addresses=record.addresses, endpoint_revision=record.revision, slot_name=EMBEDDING_SLOT,
        inference_timeout_seconds=inference_timeout, expected_count=len(texts), dimension=int(test["dimension"]))


async def own_server_embedding_transport(call: OwnServerCall) -> tuple[list[list[float]] | None, str | None, str | None]:
    """The admitted provider callback; runs only inside the broker lease.

    Returns (vectors, failure code, response model); nothing is adopted on a failure.
    """
    from .near_client import strict_json_object
    from .own_server_endpoint import own_server_http_client, read_pinned_response

    if call.slot_name != EMBEDDING_SLOT or call.dimension < 1 or "input" not in call.body:
        raise OwnServerError("own_server_request_invalid")
    preemption_lease = current_preemptible_lease()
    check_gpu_preemption(preemption_lease)
    target = await _pinned(call.base, call.addresses, call.endpoint_revision,
        deadline=min(call.context.deadline_at, get_clock().time() + call.inference_timeout_seconds))
    encoded = json.dumps(call.body, ensure_ascii=False, separators=(",", ":")).encode()
    timeout = _window(call)
    check_gpu_preemption(preemption_lease)

    async def _fetch() -> bytes:
        async with own_server_http_client() as client:
            return await read_pinned_response(
                client,
                target,
                "/embeddings",
                body=encoded,
                key=call.key,
                timeout=timeout,
                cap=OWN_SERVER_EMBEDDING_RESPONSE_CAP,
                preemption_check=(lambda: check_gpu_preemption(preemption_lease))
                if preemption_lease is not None
                else None,
            )

    raw = await _run_preemptible(_fetch(), preemption_lease=preemption_lease)
    try:
        payload = strict_json_object(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise OwnServerError("own_server_response_invalid") from None
    vectors, failure, response_model = own_server_embedding_vectors(payload, model=str(call.body["model"]),
        expected_count=call.expected_count, dimension=call.dimension)
    del raw, payload
    return (None if failure else vectors), failure, response_model


def embed_texts_own_server_sync(texts: list[str], *, principal, request_id: str):
    """Embed one bounded batch on the own-server embedding slot (worker thread).

    Returns ``(vectors, dimension)``. Precontact gates run before admission
    and become durable route denials; the transport runs inside the shared
    broker lease at the ``memory_embedding`` route's background priority
    (below chat). Raises ``OwnServerDenied`` before contact and
    ``OwnServerError`` for a failed request; there is no fallback.
    """
    from src.llm_runtime import (
        _execute_sync_with_gpu_admission, _finalize_route_receipt_sync, _new_route_receipt_session,
        _persist_denied_route_sync, _run_receipt_hook_sync,
    )
    from .accounting import bind_precontact_guard
    from .caller_context import build_canonical_inference_context
    from .configuration import own_server_route_block_reason, own_server_slot, read_model_fabric_configuration
    from .execution import _run_awaitable_sync
    from .own_server import own_server_precontact_reason

    configured = read_model_fabric_configuration()
    slot = own_server_slot(configured, EMBEDDING_SLOT)
    if reason := own_server_route_block_reason(configured, EMBEDDING_SLOT):
        # The slot's own stable reason, before any context, admission or contact.
        raise OwnServerDenied(reason)
    context = build_canonical_inference_context(EMBEDDING_RUNTIME_PATH,
        payload={"model": slot.model_id, "input": list(texts)}, output_tokens=1,
        timeout_seconds=float(slot.timeout_seconds),
        principal=principal, session_id=principal.session_id, job_id=principal.job_id, request_id=request_id)
    receipt_session = _new_route_receipt_session(context)
    try:
        call = _run_receipt_hook_sync(prepare_own_server_embedding_call(context=context, texts=texts))
    except OwnServerDenied as denied:
        _persist_denied_route_sync(context, denied.decision, (denied.code,))
        raise
    started = False

    def operation():
        nonlocal started
        receipt_session.attempt_started(call.decision, capability_proof_hashes=call.proof_hashes)
        started = True
        return _run_awaitable_sync(own_server_embedding_transport(call))

    try:
        with bind_precontact_guard(lambda: own_server_precontact_reason(call)):
            vectors, failure, _response_model = _execute_sync_with_gpu_admission(context=call.context,
                decision=call.decision,
                operation_id=str(call.decision.attempt_id or f"{call.context.request_id}:own_server_embedding"),
                operation=operation)
    except BaseException as error:
        if started and receipt_session is not None:
            if isinstance(error, GpuPreemptedError):
                preempt_code = str(error.reason)
                receipt_session.attempt_finished(
                    outcome="failed",
                    error_code=preempt_code,
                    decision=call.decision,
                    degradation_code=preempt_code,
                )
                _finalize_route_receipt_sync(
                    receipt_session,
                    outcome="failed",
                    request_id=None,
                    degradation_codes=(preempt_code,),
                )
            else:
                transport_code = str(
                    (getattr(error, "code", None) if isinstance(error, OwnServerError) else None)
                    or "transport_failed"
                )
                receipt_session.attempt_finished(outcome="failed", error_code=transport_code,
                    decision=call.decision, degradation_code="transport_failed")
                _finalize_route_receipt_sync(receipt_session, outcome="failed", request_id=None,
                    degradation_codes=("own_server_transport_failed",))
        raise
    if failure is not None or vectors is None:
        code = failure or "own_server_embedding_invalid"
        receipt_session.attempt_finished(outcome="failed", error_code=code, decision=call.decision,
            degradation_code="own_server_output_not_adopted")
        _finalize_route_receipt_sync(receipt_session, outcome="failed", request_id=None, degradation_codes=(code,))
        raise OwnServerError(code)
    receipt_session.attempt_finished(outcome="succeeded", error_code=None, decision=call.decision)
    _finalize_route_receipt_sync(receipt_session, outcome="succeeded", request_id=None)
    return vectors, call.dimension

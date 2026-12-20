"""Governed text-slot model step for Work and guardian verticals (#1159, ADR-035, ADR-040).

The verticals (general task / specialist planning, Work Board proposals,
guardian assessment and plans, research, Mail, Calendar, communication
preparation, repository work and, since #1184, the repository repair
iteration) own their durable job, reservation,
adoption and accounting bindings and call the one shared broker directly.
This module gives them the existing slot adapter path without a new
lane, queue, budget or ledger and without any fallback. The text slot is
served by NEAR TEE or, under ADR-040, by the operator's own server; a
route follows its slot, so the same helpers serve both:

1. ``near_tee_vertical_route`` reads the usable text slot serving a
   canonical route (local, no contact) and names its ``provider_kind``.
2. ``prepare_near_tee_vertical_call`` runs every precontact gate of the
   slot's adapter (``prepare_near_tee_call`` or ``prepare_own_server_call``)
   and persists a zero-transport denial receipt.
3. ``execute_near_tee_vertical_call`` runs the transport inside the caller's
   admitted broker lease under the slot's sealed precontact guard. NEAR
   billing is read back inside that lease and settles the reservation; a
   missing NEAR cost is an Unknown liability that keeps the serial lease
   blocked. An own-server call settles at zero cost and a contact error is
   a failed request, never an Unknown liability. A known-cost failure (echo
   mismatch, empty output, overrun, own-server contact error) settles,
   releases the lease and is raised as ``NearTeeError`` (its code names the
   provider) so no output is adopted.

No import-time side effects.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from .contracts import NEAR_TEE_PROVIDER_KIND, OWN_SERVER_PROVIDER_KIND


@dataclass(frozen=True)
class NearTeeVerticalRoute:
    """The usable governed text slot serving one canonical route.

    NEAR TEE (ADR-035) or, since ADR-040, the operator's own server: a
    route follows its slot, so ``provider_kind`` names which one. The
    verticals' durable job, reservation, adoption and accounting contract is
    the same for both; an own-server call settles at zero cost.
    """

    runtime_path: str
    profile_id: str
    profile_contract_hash: str
    model_id: str
    max_output_tokens: int
    timeout_seconds: float
    provider_kind: str = NEAR_TEE_PROVIDER_KIND
    temperature: float | None = None


def near_tee_vertical_route(runtime_path: str, configured: Any = None) -> NearTeeVerticalRoute | None:
    """The governed text slot serving ``runtime_path``, or None (local, no contact).

    The NEAR TEE text slot or the own-server text slot (ADR-040), whichever
    the text slot is assigned to; never both and never a fallback.
    """
    from .caller_context import canonical_route_spec
    from .configuration import (near_tee_policy_for_runtime, near_tee_profile_for_slot, near_tee_slot,
        own_server_endpoint_for, own_server_policy_for_runtime, own_server_profile_for_slot, own_server_slot,
        read_model_fabric_configuration, route_slot_for_task_class)
    try:
        configured = configured if configured is not None else read_model_fabric_configuration()
        if route_slot_for_task_class(canonical_route_spec(runtime_path).task_class) != "text":
            # Vision and embeddings have their own adapters; verticals use text.
            return None
        policy = near_tee_policy_for_runtime(configured, runtime_path)
        if policy is not None and tuple(policy.allowed_provider_kinds) == (NEAR_TEE_PROVIDER_KIND,):
            slot = near_tee_slot(configured, "text")
            profile = near_tee_profile_for_slot("text", slot)
            provider_kind = NEAR_TEE_PROVIDER_KIND
        else:
            policy = own_server_policy_for_runtime(configured, runtime_path)
            if policy is None or tuple(policy.allowed_provider_kinds) != (OWN_SERVER_PROVIDER_KIND,):
                return None
            slot = own_server_slot(configured, "text")
            profile = own_server_profile_for_slot("text", slot, configured.own_server,
                own_server_endpoint_for(configured))
            provider_kind = OWN_SERVER_PROVIDER_KIND
    except Exception:
        return None
    return NearTeeVerticalRoute(runtime_path=runtime_path, profile_id=profile.id,
        profile_contract_hash=profile.contract_hash, model_id=slot.model_id,
        max_output_tokens=int(slot.max_output_tokens), timeout_seconds=float(slot.timeout_seconds),
        provider_kind=provider_kind,
        temperature=float(slot.temperature) if slot.temperature is not None else None)


def vertical_slot_policy(configured: Any, route: NearTeeVerticalRoute) -> tuple[Any, str]:
    """The canonical slot authority projection of ``route``'s provider; fails closed."""
    if route.provider_kind == OWN_SERVER_PROVIDER_KIND:
        from .effective_policy import own_server_policy_from_configuration
        return own_server_policy_from_configuration(configured, "text")
    from .effective_policy import near_tee_policy_from_configuration
    return near_tee_policy_from_configuration(configured, "text")


@dataclass(frozen=True)
class VerticalRouteSetup:
    """The reviewed route bounds a vertical binds into its durable authority.

    For a governed text slot (NEAR TEE or the operator's own server): the
    slot's model, output bound, timeout and temperature. No amount is
    carried (ADR-037, #1284). In the explicit legacy test mode the retained
    OpenRouter setup is used instead (``governed_slot`` False).
    """

    governed_slot: bool
    profile_id: str
    model_id: str
    max_output_tokens: int
    timeout_seconds: float
    temperature: float
    provider_kind: str = ""


def vertical_inference_policy(runtime_path: str) -> tuple[Any, str, VerticalRouteSetup]:
    """``current_inference_policy`` for a vertical served by a governed slot (#1159, ADR-040).

    Returns ``(configured, policy_digest, setup)``. The governed text slot
    serving ``runtime_path`` (NEAR TEE or own server) wins; otherwise the
    retained OpenRouter projection, in the explicit legacy test mode only.
    Raises ``PermissionError`` (with the stable route-block reason) when no
    reviewed policy is current, including OpenRouter retired with no slot.
    """
    from .configuration import read_model_fabric_configuration
    configured = read_model_fabric_configuration()
    route = near_tee_vertical_route(runtime_path, configured)
    if route is not None:
        # The canonical slot authority projection; fails closed.
        configured, digest = vertical_slot_policy(configured, route)
        return configured, digest, VerticalRouteSetup(governed_slot=True,
            profile_id=route.profile_id, model_id=route.model_id, max_output_tokens=route.max_output_tokens,
            timeout_seconds=route.timeout_seconds,
            temperature=route.temperature if route.temperature is not None else 0.0,
            provider_kind=route.provider_kind)
    from .retirement import openrouter_retired
    if openrouter_retired():
        # No governed slot and OpenRouter retired: no reviewed policy is
        # current; never fall back to the retained OpenRouter projection.
        raise PermissionError(vertical_route_block(runtime_path) or "no_active_provider")
    from .effective_policy import inference_policy_from_configuration
    configured, digest = inference_policy_from_configuration(configured)
    setup = configured.openrouter_setup
    return configured, digest, VerticalRouteSetup(governed_slot=False, profile_id=setup.profile_id,
        model_id="", max_output_tokens=setup.max_output_tokens,
        timeout_seconds=setup.timeout_seconds, temperature=setup.temperature, provider_kind="openrouter")


def vertical_route_block(runtime_path: str) -> str | None:
    """Why a NEAR-adapted vertical's model step has no usable route, or None.

    The shared ``inactive_route_reason`` precedence (egress revoked, the NEAR
    TEE slot's own reason, ``openrouter_retired`` / ``no_active_provider``);
    None when the NEAR TEE text slot serves ``runtime_path`` or in the explicit
    legacy test mode. Local and provider-free.
    """
    from .retirement import NO_ACTIVE_PROVIDER_REASON, inactive_route_reason, openrouter_retired
    if reason := inactive_route_reason(runtime_path):
        return reason
    if near_tee_vertical_route(runtime_path) is None and openrouter_retired():
        return NO_ACTIVE_PROVIDER_REASON
    return None


# #1111: repository repair's own route (was strategist_agent).
REPOSITORY_REPAIR_RUNTIME_PATH = "repository_repair"
REPOSITORY_REPAIR_NEAR_TEE_UPSTREAM = "near_tee"
REPOSITORY_REPAIR_OWN_SERVER_UPSTREAM = "own_server"


def repository_repair_route_block() -> str | None:
    """Why repository repair cannot run, or None.

    #1184: the repository repair iteration model step (``repo_repair_source``)
    runs on the governed text slot serving ``repository_repair`` (NEAR TEE, or
    the operator's own server under ADR-040): its consented exact request
    body is that slot's body, its route digest names that slot's target and
    its code-egress consent names that provider. The shared
    ``vertical_route_block`` precedence applies (egress revoked, the slot's
    own reason, ``openrouter_retired`` / ``no_active_provider``); None when a
    governed text slot serves the route or in the explicit legacy test mode.
    """
    return vertical_route_block(REPOSITORY_REPAIR_RUNTIME_PATH)


def repository_repair_route_identity() -> tuple[str, str] | None:
    """``(profile_id, upstream)`` the repository code-egress consent names.

    The governed text slot serving ``repository_repair`` (local, no contact):
    upstream ``near_tee`` or ``own_server``; None when none serves it:
    repository repair has no other route.
    """
    route = near_tee_vertical_route(REPOSITORY_REPAIR_RUNTIME_PATH)
    if route is None:
        return None
    upstream = (REPOSITORY_REPAIR_OWN_SERVER_UPSTREAM if route.provider_kind == OWN_SERVER_PROVIDER_KIND
        else REPOSITORY_REPAIR_NEAR_TEE_UPSTREAM)
    return route.profile_id, upstream


# What the code-egress consent discloses about NEAR TEE (#1195); the cockpit shows this text as sent.
REPOSITORY_REPAIR_NEAR_TEE_DISCLOSURE = (
    "Sent to NEAR AI (TEE-hosted per NEAR catalog). The NEAR gateway receives this exact source and these diagnostics "
    "as plaintext; attestation is not verified by Seraph; no end-to-end encryption.")


def repository_repair_own_server_disclosure(base_url: str | None) -> str:
    """What the code-egress consent discloses about the operator's own server (ADR-040)."""
    host, how = "the address set in Settings → Model", "as set there"
    if base_url:
        try:
            from .own_server_endpoint import parse_base_url
            base = parse_base_url(base_url)
            host, how = base.host, ("over HTTPS" if base.scheme == "https" else "unencrypted")
        except Exception:
            pass
    return (f"Sent to your own model server at {host}, {how}. That server receives this exact source and these "
        "diagnostics as plaintext; Seraph does not control what it keeps.")


def repository_repair_egress_disclosure(upstream: str | None) -> str | None:
    """The plaintext disclosure for a consent's upstream; None for any other upstream."""
    if upstream == REPOSITORY_REPAIR_NEAR_TEE_UPSTREAM:
        return REPOSITORY_REPAIR_NEAR_TEE_DISCLOSURE
    if upstream == REPOSITORY_REPAIR_OWN_SERVER_UPSTREAM:
        from .configuration import read_model_fabric_configuration
        try:
            setup = read_model_fabric_configuration().own_server
        except Exception:
            setup = None
        return repository_repair_own_server_disclosure(getattr(setup, "base_url", None))
    return None


def _repository_route_target(route: NearTeeVerticalRoute, configured: Any = None) -> dict[str, Any]:
    """The slot target a repository repair route digest binds (NEAR TEE or own server)."""
    if route.provider_kind == OWN_SERVER_PROVIDER_KIND:
        from .configuration import read_model_fabric_configuration
        from .near_tee_egress import own_server_target
        configured = configured if configured is not None else read_model_fabric_configuration()
        return own_server_target(profile_id=route.profile_id, profile_contract_hash=route.profile_contract_hash,
            model_id=route.model_id, base_url=str(configured.own_server.base_url))
    return repository_repair_near_target(profile_id=route.profile_id,
        profile_contract_hash=route.profile_contract_hash, model_id=route.model_id)


def repository_repair_model(*, consented_route_digest: str | None = None) -> str | None:
    """The model id of the slot repository repair runs on (local, no contact).

    With ``consented_route_digest``, only when the current slot is still the
    route that consent pinned: a changed slot never names another model as
    the consented one.
    """
    from .near_tee_egress import transport_route_digest
    route = near_tee_vertical_route(REPOSITORY_REPAIR_RUNTIME_PATH)
    if route is None:
        return None
    if consented_route_digest is not None:
        try:
            target = _repository_route_target(route)
        except Exception:
            return None
        if transport_route_digest(target, REPOSITORY_REPAIR_RUNTIME_PATH) != consented_route_digest:
            return None
    return route.model_id


def repository_repair_output_tokens(maximum: int) -> int:
    """Output tokens a repository repair request reserves: ``maximum`` capped
    by the slot's output bound (the body never asks for more)."""
    route = near_tee_vertical_route(REPOSITORY_REPAIR_RUNTIME_PATH)
    return min(int(maximum), route.max_output_tokens) if route is not None else int(maximum)


def repository_repair_near_target(*, profile_id: str, profile_contract_hash: str, model_id: str) -> dict[str, Any]:
    """The NEAR TEE target a repository repair route digest binds (#1184)."""
    from .near_tee_egress import near_tee_target
    return near_tee_target(profile_id=profile_id, profile_contract_hash=profile_contract_hash, model_id=model_id)


def repository_iteration_near_transport(messages: list[dict[str, Any]], *, temperature: float, max_tokens: int,
                                        response_format: dict[str, Any]) -> dict[str, Any]:
    """The exact slot body and route digest of one repository iteration (#1184).

    Pure and provider-free: the body ``prepare_near_tee_call`` (or, on the
    operator's own server, ``prepare_own_server_call``) builds for these
    messages on the text slot serving ``repository_repair``. The owner stages
    and consents these bytes; the sync path refuses any other body or target
    before contact. Raises ``PermissionError`` when no usable slot serves it.
    """
    from .configuration import near_tee_slot, own_server_endpoint_for, own_server_slot, read_model_fabric_configuration
    from .near_tee import NearTeeDenied, near_tee_text_body
    from .near_tee_egress import transport_route_digest
    from .own_server import apply_own_server_text_options
    configured = read_model_fabric_configuration()
    route = near_tee_vertical_route(REPOSITORY_REPAIR_RUNTIME_PATH, configured)
    if route is None or configured.egress_revoked:
        raise PermissionError(vertical_route_block(REPOSITORY_REPAIR_RUNTIME_PATH) or "no_active_provider")
    own = route.provider_kind == OWN_SERVER_PROVIDER_KIND
    slot = own_server_slot(configured, "text") if own else near_tee_slot(configured, "text")
    try:
        body = near_tee_text_body(slot, messages=messages, temperature=temperature, max_tokens=max_tokens,
            response_format=response_format)
    except NearTeeDenied as denied:
        code = denied.code
        raise PermissionError("own_server_" + code.removeprefix("near_tee_") if own else code) from None
    if own:
        apply_own_server_text_options(body, slot=slot, record=own_server_endpoint_for(configured))
    target = _repository_route_target(route, configured)
    return {"body": body, "route_digest": transport_route_digest(target, REPOSITORY_REPAIR_RUNTIME_PATH),
        "profile_id": route.profile_id}


def is_near_tee_context(context: Any) -> bool:
    """True when the context is served by a governed text slot: NEAR TEE or,
    since ADR-040, the operator's own server (the shared vertical path)."""
    return tuple(getattr(context, "allowed_provider_kinds", ()) or ()) in (
        (NEAR_TEE_PROVIDER_KIND,), (OWN_SERVER_PROVIDER_KIND,))


def is_own_server_context(context: Any) -> bool:
    return tuple(getattr(context, "allowed_provider_kinds", ()) or ()) == (OWN_SERVER_PROVIDER_KIND,)


def context_provider_kind(context: Any) -> str:
    """``near_tee``, ``own_server`` or ``openrouter`` for a governed context."""
    kinds = tuple(getattr(context, "allowed_provider_kinds", ()) or ())
    return kinds[0] if kinds in ((NEAR_TEE_PROVIDER_KIND,), (OWN_SERVER_PROVIDER_KIND,)) else "openrouter"


def _is_own_server_call(call: Any) -> bool:
    from .own_server import OwnServerCall
    return isinstance(call, OwnServerCall)


async def prepare_near_tee_vertical_call(context: Any, *, messages: list[dict[str, Any]], temperature: float,
                                         max_tokens: int, response_format: dict[str, Any] | None = None,
                                         persist_denial: bool = True):
    """All slot precontact gates; raises ``NearTeeDenied`` before admission.

    The context's slot provider decides the adapter: NEAR TEE
    (``prepare_near_tee_call``) or the operator's own server
    (``prepare_own_server_call``, ADR-040). Verticals see one denial type for
    both; its ``code`` names the provider (``own_server_*`` for the own
    server). The returned call's ``context`` is bound to the exact final
    body; callers build their ``GpuAdmissionRequest`` from it so the
    accounting payload digest is the body actually sent.
    """
    from .hooks import persist_denied_route
    from .near_tee import NearTeeDenied, prepare_near_tee_call
    try:
        if is_own_server_context(context):
            from .own_server import OwnServerDenied, prepare_own_server_call
            from .own_server_endpoint import OwnServerError
            try:
                call = await prepare_own_server_call(context=context, messages=messages, temperature=temperature,
                    max_tokens=max_tokens, response_format=response_format)
            except OwnServerDenied as denied:
                raise NearTeeDenied(denied.code, denied.decision) from None
            except OwnServerError as error:
                raise NearTeeDenied(error.code) from None
            from .near_tee_egress import slot_egress_reason
            if reason := slot_egress_reason(call):
                # #1184: a consented code-egress request is only its exact
                # body and own-server target; refused before admission.
                raise NearTeeDenied(reason, call.decision)
            return call
        return await prepare_near_tee_call(context=context, messages=messages, temperature=temperature,
            max_tokens=max_tokens, response_format=response_format)
    except NearTeeDenied as denied:
        if persist_denial:
            try:
                await persist_denied_route(context=context, decision=denied.decision, reason_codes=(denied.code,))
            except Exception:
                # The denial itself is authoritative; receipt persistence is best effort.
                pass
        raise


async def execute_near_tee_vertical_call(call, *, request, broker, hooks=None, on_started=None,
                                         before_contact=None):
    """Run one admitted slot request inside the caller's broker lease.

    Returns ``(response, outcome)`` where ``response.choices[0].message`` is a
    literal assistant message. ``hooks`` (a ``RouteReceiptSession``) records
    the attempt; the caller finalizes it. ``on_started`` runs inside the lease
    immediately before transport (after the durable contact record);
    ``before_contact`` (async) runs first inside the lease, for callers that
    recheck their own authority and fence once admitted.

    An own-server call (ADR-040) runs under its own precontact guard (policy
    revision, checked endpoint, unchanged addresses, deadline); a contact
    error is a failed request settled at zero cost, never an Unknown
    liability, and is raised as ``NearTeeError`` with its ``own_server_*``
    code so no output is adopted.
    """
    from .accounting import bind_precontact_guard
    from .near_tee import NearTeeError, near_tee_precontact_reason, near_tee_transport
    own = _is_own_server_call(call)
    if own:
        from .own_server import own_server_precontact_reason, own_server_transport
        from .own_server_endpoint import OwnServerError

    async def invoke():
        if before_contact is not None:
            await before_contact()
        if hooks is not None:
            hooks.attempt_started(call.decision, capability_proof_hashes=call.proof_hashes)
        if on_started is not None:
            on_started()
        return await (own_server_transport(call) if own else near_tee_transport(call))

    if own:
        try:
            with bind_precontact_guard(lambda: own_server_precontact_reason(call)):
                outcome = await broker.execute(request, invoke, uncertain_on_error=False)
        except OwnServerError as error:
            if hooks is not None and hooks.attempt_active:
                hooks.attempt_finished(outcome="failed", error_code=error.code, decision=call.decision,
                    degradation_code="own_server_output_not_adopted")
            raise NearTeeError(error.code) from None
    else:
        with bind_precontact_guard(lambda: near_tee_precontact_reason(call)):
            outcome = await broker.execute(request, invoke)
    if outcome.failure_code is not None or outcome.text is None:
        code = outcome.failure_code or ("own_server_empty_output" if own else "near_tee_empty_output")
        if hooks is not None:
            hooks.attempt_finished(outcome="failed", error_code=code, decision=call.decision,
                degradation_code="own_server_output_not_adopted" if own else "near_tee_output_not_adopted")
        # Contact happened and its cost was settled (NEAR billing, or zero on
        # the operator's own server); no output is adopted.
        raise NearTeeError(code)
    if hooks is not None:
        hooks.attempt_finished(outcome="succeeded", error_code=None, decision=call.decision)
    return near_tee_response(outcome.text, model=str(call.body["model"])), outcome


async def run_near_tee_vertical_call(call, *, priority=None, before_contact=None) -> str:
    """One prepared slot call in the shared broker, bound to the caller's job.

    The governed-slot counterpart of ``run_preflighted_adapter`` for
    verticals that hold a durable job through
    ``bind_remote_inference_receipt``: the stable operation identity of that
    job, ``prepare_bound_remote_inference`` before dispatch, one final route
    receipt and the broker receipt adopted into the job. Returns the literal
    answer text; raises ``NearTeeError`` for a known-cost failure (settled,
    nothing adopted) and, on NEAR only, the broker's uncertain error for an
    Unknown liability. An own-server failure is never uncertain (ADR-040).
    """
    from . import execution
    from .contracts import provider_uncertain_on_error
    from .gpu_admission import GpuAdmissionRequest
    from .hooks import RouteReceiptSession
    from .remote_inference_admission import prepare_bound_remote_inference, stable_remote_inference_operation_id
    context, decision = call.context, call.decision
    profile_id = decision.selected.profile.id
    request = GpuAdmissionRequest.from_inference_context(context, priority=priority,
        operation_id=stable_remote_inference_operation_id(context, profile_id=profile_id,
            fallback=decision.attempt_id or f"{context.request_id}:{profile_id}"),
        uncertain_on_error=provider_uncertain_on_error(decision.selected.profile.provider_kind))
    await prepare_bound_remote_inference(request, profile_id=profile_id)
    hooks = RouteReceiptSession(context=context)
    error_receipt = None
    not_adopted = "own_server_output_not_adopted" if _is_own_server_call(call) else "near_tee_output_not_adopted"
    try:
        try:
            response, _outcome = await execute_near_tee_vertical_call(call, request=request,
                broker=execution.get_remote_inference_admission_broker(), hooks=hooks, before_contact=before_contact)
        except BaseException as exc:
            error_receipt = getattr(exc, "receipt", None)
            if hooks.attempt_active:
                # Transport started and raised (for example an Unknown cost).
                hooks.attempt_finished(outcome="failed", error_code=near_tee_failure_code(exc) or
                    near_tee_failure_code(exc.__cause__) or "transport_failed", decision=decision,
                    degradation_code="transport_failed")
            if hooks.has_completed_attempts:
                await hooks.finalize(outcome="failed", degradation_codes=(not_adopted,))
            raise
        receipt = await hooks.finalize(outcome="succeeded")
        if not receipt.persisted:
            raise RuntimeError("near_tee_route_receipt_persistence_failed")
        return str(response.choices[0].message.content)
    finally:
        await execution._persist_bound_admission_receipt(request.operation_id, receipt=error_receipt,
            readback=True)


def near_tee_response(text: str, *, model: str) -> SimpleNamespace:
    """A completion-shaped response holding only the literal answer text."""
    from smolagents.models import ChatMessage
    message = ChatMessage.from_dict({"role": "assistant", "content": text})
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], model=model)


def near_tee_failure_code(exc: BaseException) -> str | None:
    """The stable slot code (NEAR TEE or own server) of a denial/known-cost failure, if any."""
    from .near_tee import NearTeeDenied, NearTeeError
    from .own_server import OwnServerDenied
    from .own_server_endpoint import OwnServerError
    if isinstance(exc, (NearTeeDenied, NearTeeError, OwnServerDenied, OwnServerError)):
        return exc.code
    return None

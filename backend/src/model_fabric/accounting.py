"""Durable accounting around the existing broker's provider callback boundary."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
from decimal import Decimal
from typing import Any, Mapping

from .effective_policy import current_inference_policy
from src.workflows.inference_accounting import ACCOUNTING_LEDGER_UNINITIALIZED, InferenceAccountingError


_current_usage: ContextVar[dict[str, object] | None] = ContextVar("inference_account_usage", default=None)
_current_policy_digest: ContextVar[str | None] = ContextVar("inference_contact_policy_digest", default=None)
_profile_bindings: ContextVar[dict[str, str]] = ContextVar("inference_accounting_profiles", default={})
_current_runtime: ContextVar[str | None] = ContextVar("inference_accounting_runtime", default=None)
_current_profile: ContextVar[str | None] = ContextVar("inference_accounting_profile", default=None)
_near_billing: ContextVar[dict[str, object] | None] = ContextVar("near_billing_evidence", default=None)
_near_contact: ContextVar[object | None] = ContextVar("near_contact_authority", default=None)
_task_group: ContextVar[object | None] = ContextVar("general_task_accounting_group", default=None)
_precontact_guard: ContextVar[object | None] = ContextVar("inference_precontact_guard", default=None)


@contextmanager
def bind_precontact_guard(guard):
    """Run ``guard()`` under the contact writer before contact is recorded.

    A non-None reason code becomes a durable, sealed provider-contact denial
    (never contacted): the reservation is released and the serial lease is
    not blocked. Used for checks that must hold when bytes would leave, such
    as the deadline still leaving the NEAR billing window (ADR-035).
    """
    if not callable(guard):
        raise InferenceAccountingError("precontact_guard_invalid")
    token = _precontact_guard.set(guard)
    try:
        yield
    finally:
        _precontact_guard.reset(token)


@contextmanager
def bind_general_task_accounting(group, *, role="initial_proposal", task_id=None,
                                 task_attempt_id=None, plan_revision=0,
                                 selected_grant_digest=None, parent_owner=None, parent_fence=None,
                                 delegation_invocation_id=None, delegation_request_digest=None,
                                 preparation_binding=None):
    from src.work_board.contracts import TaskProposalGroupV1
    if not isinstance(group, TaskProposalGroupV1) or role not in {"initial_proposal", "continuation", "specialist", "communication_preparation"}:
        raise InferenceAccountingError("general_task_group_binding_invalid")
    if role != "specialist" and (delegation_invocation_id is not None or delegation_request_digest is not None):
        raise InferenceAccountingError("general_task_group_binding_invalid")
    if role != "communication_preparation" and preparation_binding is not None:
        raise InferenceAccountingError("general_task_group_binding_invalid")
    if role == "specialist":
        from src.workflows.general_task_accounting import GeneralTaskGroupReservationEvidenceV1
        from src.work_board.general_task import digest
        try:
            GeneralTaskGroupReservationEvidenceV1(group=group, group_digest=digest(group.model_dump(mode="json")),
                role=role, call_ordinal=1, original_operation_id=delegation_invocation_id,
                original_job_id=delegation_invocation_id, initial_proposal_operation_id=None,
                task_id=task_id, task_attempt_id=task_attempt_id, plan_revision=plan_revision,
                selected_grant_digest=selected_grant_digest, parent_owner=parent_owner, parent_fence=parent_fence,
                delegation_invocation_id=delegation_invocation_id, delegation_request_digest=delegation_request_digest)
        except (ValueError, TypeError):
            raise InferenceAccountingError("general_task_group_binding_invalid") from None
    elif role == "communication_preparation":
        from src.work_board.communication_contracts import CommunicationPreparationBinding
        from src.work_board.communication_preparation import preparation_admission
        if (type(preparation_binding) is not CommunicationPreparationBinding
            or preparation_binding.group != group or task_id is not None or task_attempt_id is not None
            or plan_revision != 0 or selected_grant_digest is not None or parent_owner is not None or parent_fence is not None):
            raise InferenceAccountingError("general_task_group_binding_invalid")
        try:
            preparation_admission(preparation_binding)
        except PermissionError as exc:
            raise InferenceAccountingError("general_task_group_binding_invalid") from exc
    token = _task_group.set({"group": group, "role": role, "task_id": task_id,
        "task_attempt_id": task_attempt_id, "plan_revision": plan_revision,
        "selected_grant_digest": selected_grant_digest, "parent_owner": parent_owner,
        "parent_fence": parent_fence, "preparation_binding": preparation_binding,
        **({"delegation_invocation_id": delegation_invocation_id,
            "delegation_request_digest": delegation_request_digest} if role == "specialist" else {})})
    try:
        yield
    finally:
        _task_group.reset(token)


@contextmanager
def bind_repository_iteration_accounting(witness):
    """The fixed source producer alone joins repository work to C1's group."""
    from src.workflows.repo_repair_source import assert_repository_iteration_witness
    try:
        assert_repository_iteration_witness(witness)
    except (PermissionError, TypeError, ValueError) as exc:
        raise InferenceAccountingError("repository_iteration_witness_invalid") from exc
    token = _task_group.set({"group": witness.group, "role": "repository_iteration",
        "repository_witness": witness})
    try:
        yield
    finally:
        _task_group.reset(token)


def current_repository_iteration_accounting_witness():
    binding = _task_group.get()
    return binding.get("repository_witness") if isinstance(binding, dict) and binding.get("role") == "repository_iteration" else None


@contextmanager
def bind_near_contact_authority(witness):
    from src.work_board.near_text_native import NearContactWitness
    if not isinstance(witness, NearContactWitness):
        raise InferenceAccountingError("near_contact_authority_required")
    token = _near_contact.set(witness)
    try:
        yield
    finally:
        _near_contact.reset(token)


def near_tee_profile_slot(runtime_path, profile_id):
    """The NEAR TEE slot of an accounting operation, or None (ADR-035)."""
    if runtime_path == "near_text_native":
        return None
    from .configuration import near_tee_slot_for_profile
    return near_tee_slot_for_profile(profile_id)


def is_near_operation(runtime_path, profile_id) -> bool:
    """NEAR operations settle only from NEAR billing evidence."""
    return runtime_path == "near_text_native" or near_tee_profile_slot(runtime_path, profile_id) is not None


def own_server_profile_slot(runtime_path, profile_id):
    """The own-server slot of an accounting operation, or None (ADR-040)."""
    if runtime_path == "near_text_native":
        return None
    from .configuration import own_server_slot_for_profile
    return own_server_slot_for_profile(profile_id)


def is_slot_operation(runtime_path, profile_id) -> bool:
    """An operation of an active slot provider (NEAR or the operator's own
    server); every other broker path is retired OpenRouter (ADR-035)."""
    return is_near_operation(runtime_path, profile_id) or own_server_profile_slot(runtime_path, profile_id) is not None


def _policy_for_runtime(runtime_path, profile_id=None):
    if runtime_path == "near_text_native":
        from .effective_policy import current_near_text_policy
        return current_near_text_policy()
    if (slot := near_tee_profile_slot(runtime_path, profile_id)) is not None:
        from .effective_policy import current_near_tee_policy
        return current_near_tee_policy(slot)
    if (slot := own_server_profile_slot(runtime_path, profile_id)) is not None:
        from .effective_policy import current_own_server_policy
        return current_own_server_policy(slot)
    return current_inference_policy()


def current_near_accounting_operation_id() -> str:
    collector = _near_billing.get()
    if not is_near_operation(_current_runtime.get(), _current_profile.get()) or collector is None:
        raise InferenceAccountingError("near_accounting_context_required")
    return collector["operation_id"]


def capture_near_billing_evidence(evidence) -> None:
    from .near_text_billing import validate_near_billing_evidence
    operation_id = current_near_accounting_operation_id()
    validated = validate_near_billing_evidence(evidence, original_operation_id=operation_id)
    collector = _near_billing.get()
    if collector.get("evidence") is not None and collector["evidence"] != validated:
        raise InferenceAccountingError("near_billing_evidence_conflict")
    collector["evidence"] = validated


def bind_accounting_profile(operation_id: str, profile_id: str):
    bindings = dict(_profile_bindings.get())
    bindings[operation_id] = profile_id
    _profile_bindings.set(bindings)


def capture_inference_usage(payload: object) -> None:
    """Capture only cost/operation fields; never retain prompts or responses."""
    collector = _current_usage.get()
    if collector is None or not isinstance(payload, Mapping):
        return
    if isinstance(payload.get("id"), str):
        collector["id"] = payload["id"]
    usage = payload.get("usage")
    if isinstance(usage, Mapping):
        collector["usage"] = {key: usage[key] for key in ("cost", "currency") if key in usage}
        details = usage.get("cost_details")
        if isinstance(details, Mapping) and "upstream_inference_cost" in details:
            collector["usage"]["cost_details"] = {"upstream_inference_cost": str(details["upstream_inference_cost"])[:64]}
    if "currency" in payload:
        collector["currency"] = payload["currency"]


def capture_response_usage(response: object) -> None:
    try:
        raw = getattr(response, "text", None)
        payload = json.loads(raw, parse_float=Decimal) if isinstance(raw, str) else response.json()
    except (AttributeError, TypeError, ValueError):
        return
    capture_inference_usage(payload)


def assert_current_inference_policy() -> None:
    """Final transport and late-adoption fence over the owning settings store."""
    expected = _current_policy_digest.get()
    if expected is not None:
        from src.auth.cancellation import assert_runtime_not_revoked
        assert_runtime_not_revoked()
        from .retirement import OPENROUTER_RETIRED_REASON, openrouter_retired
        # ADR-035: the retirement fence covers OpenRouter (every non-NEAR
        # broker path); NEAR text and NEAR TEE operations are not fenced.
        if not is_slot_operation(_current_runtime.get(), _current_profile.get()) and openrouter_retired():
            raise InferenceAccountingError(OPENROUTER_RETIRED_REASON)
        _configured, actual = _policy_for_runtime(_current_runtime.get(), _current_profile.get())
        if expected != actual:
            raise InferenceAccountingError("provider_policy_revision_changed")


@dataclass
class _AccountingHandle:
    request: Any
    repository: Any
    job_id: str
    owner: str
    fence: int
    policy_digest: str
    sequence: int
    ephemeral: bool
    contacted: bool = False
    committed_denial: object | None = None
    profile_id: str | None = None
    attested_write_authorizer: Callable[[], Awaitable[bool]] | None = None


@dataclass
class _SettlementContext:
    handle: _AccountingHandle
    usage: dict[str, object]
    settlement: dict[str, object] | None = None
    failed: bool = False
    # The provider callback returned normally (an answer), as opposed to
    # raising after contact. Only labels the record (#1284); no amount reads it.
    answered: bool = False


_current_settlement: ContextVar[_SettlementContext | None] = ContextVar("inference_settlement_owner", default=None)


def require_attested_near_accounting_operation(
    *, runtime_path: str, profile_id: str, data_digest: str, deadline_at: float,
    authorize_write: Callable[[], Awaitable[bool]],
) -> str:
    """Bind the attested transport to the actual durable lease and approved body."""
    from .near_attestation_policy import NearAttestationDenied

    settlement = _current_settlement.get()
    handle = settlement.handle if settlement is not None else None
    if (
        handle is None or handle.attested_write_authorizer is not authorize_write
        or handle.request.runtime_path != runtime_path or handle.profile_id != profile_id
        or handle.request.data_digest != data_digest or handle.request.deadline_at != deadline_at
    ):
        raise NearAttestationDenied("near_attestation_accounting_binding_required")
    return handle.request.operation_id


def assert_attested_near_preflight_authority(*, deadline_at: float) -> None:
    """Allow content-free evidence reads under the original active lease."""
    from .near_attestation_policy import NearAttestationDenied
    from src.utils.clock import get_clock

    settlement = _current_settlement.get()
    handle = settlement.handle if settlement is not None else None
    if (
        handle is None or handle.attested_write_authorizer is None or handle.contacted
        or handle.request.deadline_at != deadline_at
    ):
        raise NearAttestationDenied("near_attestation_accounting_binding_required")
    if deadline_at <= get_clock().time():
        raise NearAttestationDenied("near_attestation_deadline_expired")
    try:
        assert_current_inference_policy()
    except Exception as exc:
        raise NearAttestationDenied(getattr(exc, "code", None) or "provider_policy_revision_changed") from None


class DurableInferenceBrokerMixin:
    """No independent executor: delegates scheduling to the existing broker."""

    async def _before_release(self, lease):
        context = _current_settlement.get()
        if not self.durable_accounting or context is None:
            return await super()._before_release(lease)
        handle = context.handle
        with self._condition:
            operation = self._operations.get(lease.operation_id)
            if (operation is None or not self._is_active_operation_locked(lease.operation_id)
                or operation.request is not handle.request or not operation.callback_completed
                or operation.request.job_id != lease.job_id or operation.request.owner_id != lease.owner_id
                or operation.fencing_token != lease.fencing_token):
                from .gpu_admission import GpuAdmissionLeaseError
                raise GpuAdmissionLeaseError("Accounting release identity is stale",
                    receipt=self._receipt_for_lease_locked(lease, reason_code="stale_owner_or_fencing_token"))
        if context.failed:
            return False
        if context.settlement is not None:
            return True

        async def settle():
            row = await self._finish_accounting(handle, payload=context.usage, answered=context.answered)
            snapshot = await handle.repository.inference_accounting_snapshot(job_id=handle.job_id)
            matches = [item for item in snapshot.get("operations", ())
                if item.get("operation_id") == handle.request.operation_id]
            if snapshot.get("accounting_continuity_verified") is not True or len(matches) != 1:
                raise InferenceAccountingError("accounting_settlement_readback_failed")
            persisted = matches[0]
            fields = ("operation_id", "job_id", "owner_id", "policy_digest", "payload_digest",
                      "bound_microusd", "job_fencing_token", "revision", "state",
                      "actual_cost_microusd", "contact_started_at")
            if (persisted.get("job_id") != handle.job_id
                or persisted.get("owner_id") != handle.request.owner_id
                or persisted.get("policy_digest") != handle.policy_digest
                or any(persisted.get(key) != row.get(key) for key in fields)):
                raise InferenceAccountingError("accounting_settlement_readback_failed")
            known = persisted.get("state") == "settled" and type(persisted.get("actual_cost_microusd")) is int
            unknown = persisted.get("state") == "unknown" and persisted.get("contact_started_at") is not None
            no_contact = persisted.get("contact_started_at") is None and (
                persisted.get("state") == "released" or (handle.committed_denial is not None
                    and persisted.get("state") == "reserved" and persisted.get("recovery_reason") == "provider_contact_denied"))
            if not (known or unknown or no_contact):
                raise InferenceAccountingError("accounting_settlement_readback_failed")
            context.settlement = row

        # This exact owned task is always awaited to completion, including repeated
        # caller cancellation. No detached writer may outlive a released lease.
        task = asyncio.create_task(settle())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
        try:
            task.result()
        except BaseException:
            context.failed = True
            return False
        if cancelled:
            raise asyncio.CancelledError
        return True

    def _before_release_sync(self, lease):
        if not self.durable_accounting or _current_settlement.get() is None:
            return super()._before_release_sync(lease)
        from .execution import _run_awaitable_sync
        return _run_awaitable_sync(self._before_release(lease))

    async def _settlement_after_release(self, context):
        # Denial quiescence authority requires the actual failed/inactive broker
        # operation. Its original proof is recorded only after that real release.
        if context.failed:
            return None
        if context.settlement is None:
            return await self._finish_accounting(context.handle, payload=context.usage, answered=context.answered)
        if context.handle.committed_denial is not None:
            await self._record_denial_quiescence(context.handle)
        return context.settlement

    async def enqueue(self, request, **kwargs):
        receipt = await super().enqueue(request, **kwargs)
        with self._condition:
            sequence = getattr(self, "_durable_order", {}).get(request.operation_id)
            operation = self._operations.get(request.operation_id)
            if sequence is not None and operation is not None and operation.status == "queued":
                operation.sequence = sequence
        return receipt

    def _enqueue_locked(self, request, *args, **kwargs):
        receipt = super()._enqueue_locked(request, *args, **kwargs)
        sequence = getattr(self, "_durable_order", {}).get(request.operation_id)
        operation = self._operations.get(request.operation_id)
        if sequence is not None and operation is not None and operation.status == "queued":
            operation.sequence = sequence
        return receipt

    async def _prepare_accounting(self, request):
        from .remote_inference_admission import current_remote_inference_receipt_binding
        from src.workflows.job_runtime import DurableJobIdentity, DurableJobSpec, durable_job_repository

        created_job = None
        try:
            if request.runtime_path == "audio_transcription":
                # #1179 retired voice input: no audio transcription is ever
                # reserved or contacted again, whatever the configuration.
                raise InferenceAccountingError("audio_route_retired")
            if not isinstance(request.owner_id, str) or not request.owner_id.startswith(("operator:", "service:")) or len(request.owner_id) > 256:
                raise InferenceAccountingError("accounting_job_authority_invalid")
            from .retirement import OPENROUTER_RETIRED_REASON, openrouter_retired
            bound_profile = _profile_bindings.get().get(request.operation_id)
            tee_slot = near_tee_profile_slot(request.runtime_path, bound_profile)
            own_slot = own_server_profile_slot(request.runtime_path, bound_profile)
            if request.runtime_path != "near_text_native" and tee_slot is None and own_slot is None and openrouter_retired():
                # ADR-035: every non-NEAR broker path is an OpenRouter route.
                # Deny before any reservation, so no Unknown liability arises.
                raise InferenceAccountingError(OPENROUTER_RETIRED_REASON)
            from .configuration import read_model_fabric_configuration
            persisted = read_model_fabric_configuration()
            if persisted.status == "degraded":
                raise InferenceAccountingError(persisted.error_code or "provider_policy_continuity_unavailable")
            try:
                configured, policy_digest = _policy_for_runtime(request.runtime_path, bound_profile)
            except PermissionError as exc:
                if own_slot is not None:
                    raise InferenceAccountingError(str(exc) or "own_server_policy_unavailable") from None
                if tee_slot is None:
                    raise
                raise InferenceAccountingError(str(exc) or "near_tee_policy_unavailable") from None
            near = request.runtime_path == "near_text_native"
            if own_slot is not None:
                # Exact own-server slot binding (ADR-040): the canonical
                # route's slot, or the Test's exact profile.
                from .configuration import own_server_slot, route_slot_for_task_class
                from .caller_context import canonical_route_spec
                if request.runtime_path != "capability_probe":
                    try:
                        route_slot = route_slot_for_task_class(canonical_route_spec(request.runtime_path).task_class)
                    except ValueError:
                        route_slot = None
                    if route_slot != own_slot:
                        raise InferenceAccountingError("accounting_profile_binding_invalid")
                setup = configured.own_server
                if own_server_slot(configured, own_slot) is None:
                    raise InferenceAccountingError("accounting_profile_binding_invalid")
            elif tee_slot is not None:
                # Exact NEAR TEE slot binding: the canonical route's slot (or
                # the capability check's exact profile). No amount (#1284).
                from .configuration import near_tee_slot, route_slot_for_task_class
                from .caller_context import canonical_route_spec
                if request.runtime_path != "capability_probe":
                    try:
                        route_slot = route_slot_for_task_class(canonical_route_spec(request.runtime_path).task_class)
                    except ValueError:
                        route_slot = None
                    if route_slot != tee_slot:
                        raise InferenceAccountingError("accounting_profile_binding_invalid")
                setup = configured.near_tee
                if near_tee_slot(configured, tee_slot) is None:
                    raise InferenceAccountingError("accounting_profile_binding_invalid")
            else:
                setup = configured.near_text if near else configured.openrouter_setup
            from .configuration import OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION, route_slot_for_task_class
            if tee_slot is not None or own_slot is not None:
                pass
            elif near:
                if _profile_bindings.get().get(request.operation_id) != "near.text":
                    raise InferenceAccountingError("accounting_profile_binding_invalid")
            elif setup.schema_version in {OPENROUTER_SETUP_V2_SCHEMA_VERSION, OPENROUTER_SETUP_V3_SCHEMA_VERSION}:
                from .caller_context import canonical_route_spec
                profile_id = _profile_bindings.get().get(request.operation_id)
                if request.runtime_path == "capability_probe":
                    slot = next((slot for slot in ("text", "vision", "embedding") if profile_id == f"openrouter.{slot}"), None)
                    if slot is None:
                        raise InferenceAccountingError("accounting_profile_binding_invalid")
                else:
                    slot = route_slot_for_task_class(canonical_route_spec(request.runtime_path).task_class, schema_version=setup.schema_version)
                route = (setup.routes or {}).get(slot)
                if route is None or not route.enabled or profile_id != f"openrouter.{slot}" or slot != "text" and (setup.purpose_consents or {}).get(slot) != configured.egress_revision:
                    raise InferenceAccountingError("accounting_profile_binding_invalid")
            task_binding = _task_group.get()
            repository_witness = current_repository_iteration_accounting_witness()
            # #1111: repository iterations and communication sources run on
            # their own routes, no longer on strategist_agent.
            from src.work_board.communication_contracts import communication_source_route
            expected_task_route = ("repository_repair" if repository_witness is not None
                else communication_source_route(task_binding)
                if task_binding is not None and task_binding.get("role") == "communication_preparation"
                else "general_task_planner")
            if task_binding is not None and request.runtime_path != expected_task_route:
                raise InferenceAccountingError("general_task_group_runtime_invalid")
            binding = current_remote_inference_receipt_binding()
            ephemeral = binding is None or not binding.job_id
            if repository_witness is not None and (ephemeral
                or binding.repository_iteration_witness is not repository_witness
                or request.operation_id != repository_witness.operation_id):
                raise InferenceAccountingError("repository_iteration_receipt_binding_invalid")
            if not ephemeral and binding.repository_iteration_witness is not None and repository_witness is None:
                raise InferenceAccountingError("repository_iteration_receipt_binding_invalid")
            if ephemeral and task_binding is not None and task_binding.get("role") == "communication_preparation":
                raise InferenceAccountingError("communication_preparation_native_binding_required")
            if near and ephemeral:
                raise InferenceAccountingError("near_native_binding_required")
            if near and _near_contact.get() is None:
                raise InferenceAccountingError("near_contact_authority_required")
            repository = binding.repository if not ephemeral else durable_job_repository
            if not ephemeral:
                native = await repository.get_job(binding.job_id)
                if native["job_kind"] == "readonly_research_child":
                    if request.job_id != binding.job_id:
                        raise InferenceAccountingError("accounting_job_binding_invalid")
                    from src.workflows.research_accounting import rebind_funded_child
                    reservation = await rebind_funded_child(repository, request=request,
                        owner=binding.owner, fencing_token=binding.fencing_token,
                        policy_digest=policy_digest,
                        profile_id=_profile_bindings.get().get(request.operation_id, getattr(setup, "profile_id", None)))
                    return _AccountingHandle(request, repository, binding.job_id,
                        binding.owner, binding.fencing_token, policy_digest,
                        reservation["sequence"], False, profile_id=bound_profile)
            snapshot = await repository.inference_accounting_snapshot()
            if snapshot.get("reason_code") == ACCOUNTING_LEDGER_UNINITIALIZED:
                # The spend ledger is created on the first request (#1284).
                await repository.ensure_inference_ledger()
            elif snapshot["status"] != "ready":
                raise InferenceAccountingError(str(snapshot.get("reason_code") or "accounting_continuity_unavailable"))
            if ephemeral:
                if request.owner_id.startswith("operator:") and not request.session_id:
                    raise InferenceAccountingError("accounting_job_authority_invalid")
                job_id = "inference:" + hashlib.sha256(request.operation_id.encode()).hexdigest()[:40]
                owner = "model-fabric:" + hashlib.sha256(request.operation_id.encode()).hexdigest()[:24]
                owner_kind = "user" if request.owner_id.startswith("operator:") else "service"
                from src.auth.coach_phone import coach_phone_inference_authority
                spec = DurableJobSpec(
                    identity=DurableJobIdentity(job_id=job_id, owner_kind=owner_kind,
                        owner_principal_id=request.owner_id, job_kind="model_inference_ephemeral_v1",
                        capability_version="governed-inference-v1", idempotency_scope="model-inference",
                        idempotency_key=request.operation_id),
                    inputs={"payload_digest": request.data_digest, "runtime_path": request.runtime_path},
                    session_id=request.session_id or None, priority=min(100, request.priority.rank * 20),
                    operator_session_id=request.session_id if task_binding else None,
                    goal_id=task_binding["group"].goal_id if task_binding else None,
                    goal_revision=task_binding["group"].goal_revision if task_binding else None,
                    declared_authority={"principal": request.owner_id, **({"service_id": request.owner_id} if owner_kind == "service" else {}),
                                        # A phone Coach turn's pairing proof (#1478), digest-covered with the job.
                                        **(coach_phone_inference_authority(request.owner_id) if owner_kind == "user" else {})},
                    service_id=request.owner_id if owner_kind == "service" else None,
                    deadline_at=datetime.fromtimestamp(request.deadline_at, timezone.utc),
                    resource_claims=("remote_inference",), max_attempts=1,
                )
                existing = await repository.admit_job(spec)
                if existing["status"] != "accepted":
                    raise InferenceAccountingError("accounting_operation_already_reserved")
                await repository.queue_job(job_id)
                claimed = await repository.claim_job(job_id, owner=owner, lease_seconds=300)
                fence = claimed["lease"]["fencing_token"]
                created_job = (repository, job_id, owner, fence)
                request = replace(request, job_id=job_id)
            else:
                job_id, owner, fence = binding.job_id, binding.owner, binding.fencing_token
                if request.job_id != job_id:
                    raise InferenceAccountingError("accounting_job_binding_invalid")
            reservation = await repository.reserve_inference_cost(
                operation_id=request.operation_id, job_id=job_id, owner_id=request.owner_id,
                payload_digest=request.data_digest, policy_digest=policy_digest,
                runtime_path=request.runtime_path,
                profile_id=_profile_bindings.get().get(request.operation_id, getattr(setup, "profile_id", None)),
                priority=request.priority.rank, deadline_at=request.deadline_at,
                owner=owner, fencing_token=fence,
                general_task_binding=task_binding,
            )
            return _AccountingHandle(request, repository, job_id, owner, fence, policy_digest,
                reservation["sequence"], ephemeral, profile_id=bound_profile)
        except Exception as exc:
            from .remote_inference_admission import RemoteInferenceBindingError
            if created_job is not None:
                repository, job_id, owner, fence = created_job
                await repository.transition_job(job_id, "blocked", owner=owner, fencing_token=fence,
                    reason=getattr(exc, "code", "accounting_admission_blocked"),
                    result_summary="Inference admission blocked before provider contact; no_learning")
            rejected = RemoteInferenceBindingError(getattr(exc, "code", "accounting_admission_blocked"))
            if request.runtime_path == "audio_transcription":
                rejected.code = getattr(exc, "code", "accounting_admission_blocked")
            raise rejected from exc

    async def _contact_accounting(self, handle, *, denial_reason: str | None = None):
        from src.workflows.inference_accounting import InferenceProviderContactDenied
        try:
            contact_kwargs = {"near_contact_witness": _near_contact.get()} if handle.request.runtime_path == "near_text_native" else {}
            if _task_group.get() is not None:
                contact_kwargs["general_task_binding"] = _task_group.get()
            guard = _precontact_guard.get()
            if denial_reason is not None:
                contact_kwargs["precontact_denial"] = denial_reason
            elif guard is not None:
                try:
                    reason = guard()
                except Exception as exc:
                    reason = getattr(exc, "code", None) or "precontact_guard_failed"
                if reason is not None:
                    contact_kwargs["precontact_denial"] = str(reason)[:128]
            await handle.repository.contact_inference_provider(handle.request.operation_id,
                owner=handle.owner, fencing_token=handle.fence, policy_digest=handle.policy_digest, **contact_kwargs)
        except InferenceProviderContactDenied as error:
            error.bind_broker_handle(handle)
            handle.committed_denial = error
            raise
        handle.contacted = True
        # Recheck after the durable transaction's await, before invoking the
        # callback. Individual HTTP adapters check again at their final post.
        assert_current_inference_policy()

    async def _record_denial_quiescence(self, handle):
        if handle.committed_denial is not None:
            from src.workflows.inference_accounting import _completed_denial_quiescence
            proof = _completed_denial_quiescence(handle.committed_denial, handle.request, self)
            if proof is not None:
                await handle.repository.record_provider_denial_quiescence(proof)

    async def _finish_accounting(self, handle, *, payload=None, reason=None, answered=False):
        await self._record_denial_quiescence(handle)
        near = is_near_operation(handle.request.runtime_path, handle.profile_id)
        billing = (_near_billing.get() or {}).get("evidence") if near else None
        billing_kwargs = {"near_billing_evidence": billing} if near else {}
        # A contacted call that raised is recorded as failed, so an unpriced
        # record says "no answer" rather than "answered, not priced" (#1284).
        row = await handle.repository.settle_inference_cost(handle.request.operation_id,
            payload=None if near else payload, **billing_kwargs,
            reason=reason or (("provider_account_usage" if answered else "provider_call_failed")
                if handle.contacted else "blocked_before_contact"))
        adoption_allowed = True
        try:
            adoption_allowed = _policy_for_runtime(handle.request.runtime_path, handle.profile_id)[1] == handle.policy_digest
            if handle.request.owner_id.startswith("operator:"):
                from src.auth.service import authenticate_session
                root_id = handle.request.session_id
                if handle.request.operator_session_id and handle.request.runtime_path != "audio_transcription":
                    # A conversation-scoped chat principal (REST/WebSocket turn):
                    # the operator root session captured immutably at admission
                    # must still authenticate as the same owner to adopt.
                    root_id = handle.request.operator_session_id
                if handle.request.runtime_path == "audio_transcription":
                    # #1179: a retired audio route can never adopt a result.
                    raise InferenceAccountingError("audio_route_retired")
                job = await handle.repository.get_job(handle.job_id) if handle.ephemeral else None
                authority = (job or {}).get("declared_authority") or {}
                if isinstance(authority, dict) and "coach_phone" in authority:
                    # A phone Coach turn (#1478): the pairing proof sealed in the job stands in
                    # for the paired login, which may have ended.
                    from src.auth.coach_phone import current_coach_phone_authority
                    from src.db.engine import get_session
                    async with get_session() as db:
                        operator = await current_coach_phone_authority(
                            db, authority, principal_id=handle.request.owner_id, session_id=None)
                else:
                    operator = await authenticate_session(root_id, touch=False)
                adoption_allowed = adoption_allowed and operator.principal.principal_id == handle.request.owner_id
        except Exception:
            adoption_allowed = False
        if near:
            # ADR-037 (#1284): a NEAR answer is adopted whether or not NEAR has
            # priced it. A reported charge must still match the record.
            snapshot = await handle.repository.inference_accounting_snapshot(job_id=handle.job_id)
            adoption_allowed = (adoption_allowed and row["state"] in {"settled", "unknown"}
                and (billing is None or (row.get("provider_operation_id") == billing.provider_request_id
                    and row.get("actual_cost_microusd") == billing.cost_microusd))
                and snapshot.get("accounting_continuity_verified") is True)
        if handle.ephemeral:
            contacted = row["state"] in {"settled", "unknown"}
            # A call that failed after contact is never reported as succeeded.
            state = ("succeeded" if adoption_allowed and answered else "blocked") if contacted else "blocked"
            if state == "succeeded":
                # Actual persisted ledger readback, not a seeded receipt. A
                # request NEAR has not priced yet reads back as such (#1284).
                snapshot = await handle.repository.inference_accounting_snapshot(job_id=handle.job_id)
                persisted = next((item for item in snapshot.get("operations", []) if item["operation_id"] == handle.request.operation_id), None)
                if (snapshot.get("accounting_continuity_verified") is not True or persisted is None
                        or persisted["state"] != row["state"]):
                    raise InferenceAccountingError("accounting_settlement_readback_failed")
                await handle.repository.record_readback(handle.job_id,
                    target_path="inference_accounting:" + handle.request.operation_id,
                    status="succeeded", effect_type="inference_accounting",
                    target_digest=hashlib.sha256(str(persisted["actual_cost_microusd"]).encode()).hexdigest(),
                    verified_at=datetime.now(timezone.utc).isoformat(),
                    details={"verified": True, "operation_id": handle.request.operation_id, "actual_cost_microusd": persisted["actual_cost_microusd"], "memory_status": "no_learning"},
                    owner=handle.owner, fencing_token=handle.fence)
            await handle.repository.transition_job(handle.job_id, state,
                owner=handle.owner, fencing_token=handle.fence,
                reason=row.get("recovery_reason") or ("provider_call_failed" if contacted and not answered
                    else None if adoption_allowed else "inference_result_authority_changed"),
                result={"operation_id": handle.request.operation_id, "state": row["state"], "memory_status": "no_learning"},
                result_summary="Governed inference accounting receipt; no_learning")
        return {**row, "result_adoption_allowed": adoption_allowed}

    def _restore_order(self, handle):
        with self._condition:
            if not hasattr(self, "_durable_order"):
                self._durable_order = {}
            self._durable_order[handle.request.operation_id] = handle.sequence

    async def execute(self, request, operation, **kwargs):
        return await self._execute_accounted(request, operation, attested_near=False, **kwargs)

    async def execute_attested_near(self, request, operation, **kwargs):
        """Run an attested nonstreaming transport inside the existing serial lease.

        The owning transport receives the one-shot authorization callback and
        invokes it on the verified TLS connection immediately before writing
        HTTP headers. Evidence fetch and preparation happen under the same lease
        and deadline, outside the durable contact writer.
        """
        profile_id = _profile_bindings.get().get(request.operation_id)
        if not self.durable_accounting or near_tee_profile_slot(request.runtime_path, profile_id) is None:
            raise InferenceAccountingError("near_attestation_accounting_binding_required")
        return await self._execute_accounted(request, operation, attested_near=True, **kwargs)

    async def _execute_accounted(self, request, operation, *, attested_near: bool, **kwargs):
        if not self.durable_accounting:
            return await super().execute(request, operation, **kwargs)
        handle = await self._prepare_accounting(request)
        usage: dict[str, object] = {}
        usage_token = _current_usage.set(usage)
        policy_token = _current_policy_digest.set(handle.policy_digest)
        runtime_token = _current_runtime.set(handle.request.runtime_path)
        profile_token = _current_profile.set(handle.profile_id)
        billing_token = _near_billing.set({"operation_id": handle.request.operation_id}
            if is_near_operation(handle.request.runtime_path, handle.profile_id) else None)
        completed = False
        settlement_context = _SettlementContext(handle, usage)
        settlement_token = _current_settlement.set(settlement_context)

        async def callback():
            if attested_near:
                from .near_attestation_policy import NearAttestationDenied

                owner_task = asyncio.current_task()
                active = True
                attempted = False

                async def authorize_write() -> bool:
                    nonlocal attempted
                    if not active or asyncio.current_task() is not owner_task or attempted:
                        raise NearAttestationDenied("near_attestation_contact_authority_invalid")
                    attempted = True
                    await self._contact_accounting(handle)
                    return True

                handle.attested_write_authorizer = authorize_write
                try:
                    result = await operation(authorize_write)
                    if not handle.contacted:
                        raise NearAttestationDenied("near_attestation_contact_authority_unused")
                except NearAttestationDenied as error:
                    if not handle.contacted and handle.committed_denial is None:
                        await self._contact_accounting(handle, denial_reason=error.code)
                    raise
                finally:
                    active = False
                    handle.attested_write_authorizer = None
            else:
                await self._contact_accounting(handle)
                result = await operation()
            settlement_context.answered = True
            capture_inference_usage(result)
            if isinstance(result, tuple):
                for item in result:
                    capture_inference_usage(item)
            return result

        try:
            self._restore_order(handle)
            result = await super().execute(handle.request, callback, **kwargs)
            settlement = await self._settlement_after_release(settlement_context)
            completed = True
            if not settlement["result_adoption_allowed"]:
                raise InferenceAccountingError("inference_result_authority_changed")
            assert_current_inference_policy()
            return result
        finally:
            try:
                if not completed:
                    await asyncio.shield(self._settlement_after_release(settlement_context))
            finally:
                _current_settlement.reset(settlement_token)
                _current_usage.reset(usage_token)
                _current_policy_digest.reset(policy_token)
                _current_runtime.reset(runtime_token)
                _current_profile.reset(profile_token)
                _near_billing.reset(billing_token)

    def execute_sync(self, request, operation, **kwargs):
        if request.runtime_path == "audio_transcription":
            raise InferenceAccountingError("audio_async_nonstreaming_required")
        if request.runtime_path == "near_text_native":
            raise InferenceAccountingError("near_async_nonstreaming_required")
        if not self.durable_accounting:
            return super().execute_sync(request, operation, **kwargs)
        from .execution import _run_awaitable_sync

        handle = _run_awaitable_sync(self._prepare_accounting(request))
        usage: dict[str, object] = {}
        usage_token = _current_usage.set(usage)
        policy_token = _current_policy_digest.set(handle.policy_digest)
        # ADR-035: NEAR TEE settles from its own billing readback, which the
        # transport captures inside this lease.
        runtime_token = _current_runtime.set(handle.request.runtime_path)
        profile_token = _current_profile.set(handle.profile_id)
        billing_token = _near_billing.set({"operation_id": handle.request.operation_id}
            if is_near_operation(handle.request.runtime_path, handle.profile_id) else None)
        completed = False
        settlement_context = _SettlementContext(handle, usage)
        settlement_token = _current_settlement.set(settlement_context)

        def callback():
            _run_awaitable_sync(self._contact_accounting(handle))
            result = operation()
            settlement_context.answered = True
            capture_inference_usage(result)
            if isinstance(result, tuple):
                for item in result:
                    capture_inference_usage(item)
            return result

        try:
            self._restore_order(handle)
            result = super().execute_sync(handle.request, callback, **kwargs)
            settlement = _run_awaitable_sync(self._settlement_after_release(settlement_context))
            completed = True
            if not settlement["result_adoption_allowed"]:
                raise InferenceAccountingError("inference_result_authority_changed")
            assert_current_inference_policy()
            return result
        finally:
            try:
                if not completed:
                    _run_awaitable_sync(self._settlement_after_release(settlement_context))
            finally:
                _current_settlement.reset(settlement_token)
                _current_usage.reset(usage_token)
                _current_policy_digest.reset(policy_token)
                _current_runtime.reset(runtime_token)
                _current_profile.reset(profile_token)
                _near_billing.reset(billing_token)

    async def stream(self, request, operation, **kwargs):
        if request.runtime_path == "audio_transcription":
            raise InferenceAccountingError("audio_async_nonstreaming_required")
        if request.runtime_path == "near_text_native":
            raise InferenceAccountingError("near_async_nonstreaming_required")
        if not self.durable_accounting:
            # aclosing: a consumer that stops early closes the broker stream
            # now, so its lease releases before this generator's aclose()
            # returns rather than when the collector finalizes it (#1245).
            async with aclosing(super().stream(request, operation, **kwargs)) as inner:
                async for item in inner:
                    yield item
            return
        handle = await self._prepare_accounting(request)
        usage: dict[str, object] = {}
        usage_token = _current_usage.set(usage)
        policy_token = _current_policy_digest.set(handle.policy_digest)
        # ADR-035: a NEAR TEE stream settles from the billing readback its
        # transport captures after the stream ends, inside this lease.
        runtime_token = _current_runtime.set(handle.request.runtime_path)
        profile_token = _current_profile.set(handle.profile_id)
        billing_token = _near_billing.set({"operation_id": handle.request.operation_id}
            if is_near_operation(handle.request.runtime_path, handle.profile_id) else None)
        completed = False
        settlement_context = _SettlementContext(handle, usage)
        settlement_token = _current_settlement.set(settlement_context)

        async def callback():
            await self._contact_accounting(handle)
            provider_stream = operation()
            try:
                async for item in provider_stream:
                    capture_inference_usage(item)
                    assert_current_inference_policy()
                    yield item
            finally:
                # Close the provider iterator with this callback (#1245); an
                # iterator without aclose() has nothing to finalize.
                close = getattr(provider_stream, "aclose", None)
                if callable(close):
                    await close()
            settlement_context.answered = True

        try:
            self._restore_order(handle)
            # The inner broker stream closes (releasing its lease) before the
            # settlement below runs, also when the consumer stops early.
            async with aclosing(super().stream(handle.request, callback, **kwargs)) as inner:
                async for item in inner:
                    yield item
            settlement = await self._settlement_after_release(settlement_context)
            completed = True
            if not settlement["result_adoption_allowed"]:
                raise InferenceAccountingError("inference_result_authority_changed")
            assert_current_inference_policy()
        finally:
            try:
                if not completed:
                    await asyncio.shield(self._settlement_after_release(settlement_context))
            finally:
                _current_settlement.reset(settlement_token)
                _current_usage.reset(usage_token)
                _current_policy_digest.reset(policy_token)
                _current_runtime.reset(runtime_token)
                _current_profile.reset(profile_token)
                _near_billing.reset(billing_token)

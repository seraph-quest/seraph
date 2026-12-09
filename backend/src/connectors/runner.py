"""The connector read runner (#1309, slice 3; design §1.2 ``read``, §2.2, §3.1, §3.3).

A provider's ``read`` runs only inside an admitted durable read job of the
existing job runtime (``seraph.tasks.v1``, ``durable_job_repository``):

1. **Pre-checks, no writes**: the binding comes from the booted composition
   (``resolve_binding``: composed, turned on, manifest unchanged); the
   provider object's manifest must equal it; the capability must be a read;
   the requested selectors must be well formed.
2. **Admission** (``admit_job``'s ``admission_authority_check``, inside the
   admitting writer transaction): the binding again, the connection
   (owner, ``ready``, expected revision, manifest digest), the grant (active,
   expected revision, bound to this connection revision and capability) and
   the selectors (a subset of the grant's). **The last step** is the
   connectors seam, decided through ``connectors_seam`` (never the registry).
   Any refusal rolls the transaction back: no job, lease, session placeholder,
   evidence or contact. A seam refusal is recorded (``record_blocked`` under
   ``connector:<id>``, source ``capability_seam``); an admitted read clears it.
   An exact replay of an already admitted request (same ``request_key`` and
   inputs) is answered from the job ledger, before the check, with no contact.
3. **Run**: queued and claimed with a job lease. The provider receives a
   ``ReadContext`` with the grant snapshot, the selectors, the clock and a
   ``CredentialHandle``. Before each provider call the handle renews the
   job lease (``before_call``) and, in its writer transaction, re-checks the
   connection and the grant (``row_check``): after Disconnect or a grant
   revoke commits, the next page makes zero contacts.
4. **Adoption**: the items are written as evidence only inside the job
   ledger's readback writer transaction (``record_readback``'s
   ``readback_authority_check``), which re-checks the lease, the connection
   and the grant. If any changed, the result is dropped (nothing was staged)
   and the job fails with the refusal code. Then the job succeeds.

The seam is asked once, at admission. Past that commit a read runs to its end
whatever the seam says; only revocation (connection or grant) stops it,
between calls. The runner adds no timer, deadline, retry, model call or cost
check. The job lease is the job runtime's crash detection only: validity is
keyed to the owner and fencing token (``FENCED_LEASE_JOB_KINDS``,
``renew_fenced_lease``), so a slow provider never costs a result; the lease is
re-taken before every call, the adoption and the final transition while the
fence is unchanged. Another claim or boot recovery moves the fence, and then
this owner stops before its next write. Every dropped result ends the job in a
terminal state.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
from typing import Any, Awaitable, Callable, Mapping, Protocol
import uuid

from src.utils.clock import get_clock

from .credentials import CredentialHandle, refusal_for
from .evidence import EvidenceItem, items_digest, store_in, validate_items
from .grants import GrantSnapshot, canonical_selectors, grant_refusal, load_grant, snapshot, within
from .manifest import ConnectorManifest
from .sdk import ConnectorBinding, ConnectorRefused, ConnectorTransport, OAuthEndpoints, resolve_binding
from .store import ConnectorOwner, load_row

logger = logging.getLogger(__name__)

JOB_KIND = "connector_read_v1"
CAPABILITY_VERSION = "connector-read-v1"
# The job runtime requires a positive lease on a claimed job. It is crash
# detection only: the runner re-takes it (``renew_fenced_lease``) before every
# provider call and write while its fence is unchanged, so its expiry never
# drops working output. The runner adds no deadline.
JOB_LEASE_SECONDS = 300


@dataclass(frozen=True)
class ReadRequest:
    connection_id: str
    capability_id: str
    grant_id: str
    expected_connection_revision: int
    expected_grant_revision: int
    selectors: Mapping[str, Any]
    # The caller's idempotency key: the same key and inputs replay, never re-read.
    request_key: str


@dataclass(frozen=True)
class EffectProbe:
    """What an ``effect_readback`` read looks for (slice 4): one send whose effect is unknown.

    The provider's ``read`` answers ``ReadResult.effect_observed``: True when it
    sees exactly this payload's effect, False when it can tell it is not there.
    """
    job_id: str
    effect_id: str
    capability_id: str
    payload_digest: str
    payload: Mapping[str, Any] = field(repr=False)
    # The provider's own reference from the send's receipt, when it gave one.
    provider_ref: str | None = None


@dataclass(frozen=True)
class ReadContext:
    """What a provider's ``read`` gets: no vault key, token, row or session."""
    connector_id: str
    capability_id: str
    grant: GrantSnapshot
    selectors: Mapping[str, Any]
    credential: CredentialHandle = field(repr=False)
    # Only for the readback of an unknown send (slice 4).
    effect: EffectProbe | None = field(default=None, repr=False)

    def now(self) -> datetime:
        return get_clock().now(timezone.utc)


@dataclass(frozen=True)
class ReadResult:
    items: tuple[EvidenceItem, ...] = ()
    # An ``effect_readback`` read with an ``EffectProbe`` answers True or False; any other read None.
    effect_observed: bool | None = None


class ConnectorReader(Protocol):
    """The read half of a connector provider (design §1.2)."""
    connector_id: str

    def manifest(self) -> ConnectorManifest: ...

    async def read(self, ctx: ReadContext, request: ReadRequest) -> ReadResult: ...


@dataclass(frozen=True)
class ReadOutcome:
    job_id: str
    status: str
    replayed: bool = False
    # Evidence rows this read added, and items it read that were already stored.
    evidence_ids: tuple[str, ...] = ()
    deduped: int = 0
    # A capability without ``evidence`` returns its items to the caller instead of storing them.
    items: tuple[EvidenceItem, ...] = field(default=(), repr=False)
    # The answer of an effect readback (slice 4); None for any other read and for a replay.
    effect_observed: bool | None = None


class _SeamRefused(Exception):
    def __init__(self, block: Any):
        super().__init__(block.reason)
        self.block = block


def job_id_for(owner: ConnectorOwner, request: ReadRequest) -> str:
    seed = f"{owner.principal_id}|{owner.session_id}|{request.connection_id}|{request.request_key}"
    return "connector-read:" + uuid.uuid5(uuid.NAMESPACE_URL, seed).hex


def _checked_request(request: Any) -> ReadRequest:
    if (not isinstance(request, ReadRequest)
            or any(type(value) is not str or not 1 <= len(value) <= 128
                   for value in (request.connection_id, request.capability_id, request.grant_id, request.request_key))
            or any(type(value) is not int or value < 1
                   for value in (request.expected_connection_revision, request.expected_grant_revision))):
        raise ConnectorRefused("connector_read_request_invalid")
    return request


def _binding_for(connector_id: str, provider: Any) -> ConnectorBinding:
    binding = resolve_binding(connector_id)
    if getattr(provider, "connector_id", None) != connector_id:
        raise ConnectorRefused("connector_provider_not_composed")
    try:
        provided = provider.manifest()
    except Exception:  # noqa: BLE001 - a provider whose manifest cannot be produced is not the reviewed one
        raise ConnectorRefused("connector_manifest_changed") from None
    if provided != binding.manifest:
        raise ConnectorRefused("connector_manifest_changed")
    return binding


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def run_read(owner: ConnectorOwner, connector_id: str, request: ReadRequest, *, provider: ConnectorReader,
                   transport: ConnectorTransport, endpoints: OAuthEndpoints,
                   effect: EffectProbe | None = None,
                   effect_adoption: Callable[[Any, bool], Awaitable[None]] | None = None) -> ReadOutcome:
    """Admit one read job, run the provider's read and adopt its items as evidence.

    ``effect`` (slice 4, the send runner only) makes this the readback of one
    send: the capability must be marked ``effect_readback`` and the provider
    must answer ``effect_observed``. ``effect_adoption`` records that answer on
    the send's own job inside this read's adoption transaction, so the
    readback and its resolution commit together or not at all.
    """
    from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
    from src.workflows.job_runtime import (DurableJobError, DurableJobIdempotencyConflict, DurableJobIdentity,
                                           DurableJobSpec, durable_job_repository)
    from .connections import _record_seam

    request = _checked_request(request)
    binding = _binding_for(connector_id, provider)
    capability = binding.manifest.capability(request.capability_id)
    if capability is None or capability.kind != "read":
        raise ConnectorRefused("connector_capability_not_readable")
    if (effect is None) != (effect_adoption is None) or (
            effect is not None and (not isinstance(effect, EffectProbe) or not capability.effect_readback)):
        raise ConnectorRefused("connector_read_request_invalid")
    selectors = canonical_selectors(capability, request.selectors)

    job_id = job_id_for(owner, request)
    inputs = {"connector_id": connector_id, "connection_id": request.connection_id,
              "capability_id": request.capability_id, "grant_id": request.grant_id,
              "connection_revision": request.expected_connection_revision,
              "grant_revision": request.expected_grant_revision, "selectors": selectors,
              "manifest_digest": binding.digest}
    if effect is not None:
        inputs["effect"] = {"job_id": effect.job_id, "effect_id": effect.effect_id,
                            "payload_digest": effect.payload_digest}
    fingerprint = _digest(inputs)
    authority = {"capability_id": request.capability_id, "owner_kind": "user", "principal": owner.principal_id,
                 "session_id": owner.session_id, "operator_session_id": owner.session_id,
                 "connector_id": connector_id, "connection_id": request.connection_id,
                 "connection_revision": request.expected_connection_revision, "grant_id": request.grant_id,
                 "grant_revision": request.expected_grant_revision, "manifest_digest": binding.digest,
                 "selectors_digest": _digest(selectors)}
    spec = DurableJobSpec(
        identity=DurableJobIdentity(job_id=job_id, owner_kind="user", owner_principal_id=owner.principal_id,
                                    job_kind=JOB_KIND, capability_version=CAPABILITY_VERSION,
                                    idempotency_scope=f"connector-read:{request.connection_id}",
                                    idempotency_key=request.request_key),
        inputs=inputs, session_id=owner.session_id, operator_session_id=owner.session_id,
        conversation_id=owner.session_id, priority=60, declared_authority=authority, max_attempts=1,
        run_fingerprint=fingerprint)
    admitted_grant: list[GrantSnapshot] = []

    async def admission(db: Any, _run: Any) -> None:
        # Inside admit_job's writer transaction (BEGIN IMMEDIATE), after its last other await.
        current = resolve_binding(connector_id)
        if current.digest != binding.digest:
            raise ConnectorRefused("connector_manifest_changed")
        row = await load_row(db, request.connection_id)
        code = refusal_for(row, owner, binding, request.expected_connection_revision)
        grant = None
        if code is None:
            grant = await load_grant(db, request.grant_id)
            code = grant_refusal(grant, row, owner, expected_revision=request.expected_grant_revision,
                                 capability_id=request.capability_id)
        if code is None and not within(selectors, json.loads(grant.selectors_json)):
            code = "connector_selectors_outside_grant"
        if code is not None:
            raise ConnectorRefused(code)
        admitted_grant[:] = [snapshot(grant)]
        # The seam admission check: the last step before the insert commits.
        block = connectors_seam.evaluate()
        if block is not None:
            raise _SeamRefused(block)

    try:
        admitted = await durable_job_repository.admit_job(spec, admission_authority_check=admission)
    except _SeamRefused as refused:
        await _record_seam(connector_id, refused.block)
        raise ConnectorRefused(UNAVAILABLE_CODE) from None
    except DurableJobIdempotencyConflict:
        raise ConnectorRefused("connector_read_key_conflict") from None
    if admitted.get("receipt", {}).get("status") == "deduped":
        # An exact replay: answered from the ledger, never read again.
        job = await durable_job_repository.get_job(job_id) or {}
        return ReadOutcome(job_id, str(job.get("status") or admitted.get("status") or ""), replayed=True)
    await _record_seam(connector_id, None)
    grant_snapshot = admitted_grant[0]

    lease_owner = f"connector-read:{owner.principal_id}:{job_id}"
    try:
        queued = await durable_job_repository.queue_job(job_id, expected_state="accepted",
                                                        expected_revision=int(admitted["revision"]))
        claimed = await durable_job_repository.claim_job(job_id, owner=lease_owner,
                                                         lease_seconds=JOB_LEASE_SECONDS,
                                                         expected_revision=int(queued["revision"]))
        fence = claimed["lease"]["fencing_token"]
    except DurableJobError:
        # Admitted but never claimed: no contact happened; the job still ends terminal.
        try:
            await durable_job_repository.transition_job(job_id, "failed", reason="connector_read_not_started")
        except DurableJobError:
            logger.warning("Connector read job %s could not be marked failed before its claim", job_id)
        raise ConnectorRefused("connector_read_failed") from None

    async def renew_lease() -> None:
        """Validity is the owner + fencing token; an expired lease alone is re-taken (FENCED_LEASE_JOB_KINDS)."""
        try:
            await durable_job_repository.renew_fenced_lease(job_id, owner=lease_owner, fencing_token=fence,
                                                            lease_seconds=JOB_LEASE_SECONDS)
        except DurableJobError:
            # The operator cancelled it (slice 5), or another claim or boot recovery took the job (the
            # fence moved): this owner stops before its next contact or write.
            job = await durable_job_repository.get_job(job_id) or {}
            if job.get("status") == "cancelled":
                raise ConnectorRefused("connector_read_cancelled") from None
            raise ConnectorRefused("connector_read_lease_lost") from None

    async def fail(code: str) -> None:
        """End the job ``failed`` while this owner still holds its fence; a taker already settled it otherwise."""
        try:
            await renew_lease()
            await durable_job_repository.transition_job(job_id, "failed", owner=lease_owner, fencing_token=fence,
                                                        reason=code)
        except (ConnectorRefused, DurableJobError):
            logger.warning("Connector read job %s was taken over before it could be marked failed (%s)",
                           job_id, code)

    async def still_granted(db: Any) -> str | None:
        row = await load_row(db, request.connection_id)
        grant = await load_grant(db, request.grant_id)
        return grant_refusal(grant, row, owner, expected_revision=request.expected_grant_revision,
                             capability_id=request.capability_id)

    handle = CredentialHandle(owner=owner, binding=binding, connection_id=request.connection_id,
                              expected_revision=request.expected_connection_revision, transport=transport,
                              endpoints=endpoints, before_call=renew_lease, row_check=still_granted)
    context = ReadContext(connector_id, request.capability_id, grant_snapshot, selectors, handle, effect)
    try:
        result = await provider.read(context, request)
        if (not isinstance(result, ReadResult)
                or (effect is not None and type(result.effect_observed) is not bool)
                or (effect is None and result.effect_observed is not None)):
            raise ConnectorRefused("connector_read_result_invalid")
        items = validate_items(capability, result.items, selectors)
    except ConnectorRefused as refused:
        await fail(refused.code)
        raise
    except BaseException as exc:  # noqa: BLE001 - provider faults and cancellation end the job; nothing is adopted
        await fail("connector_read_cancelled" if not isinstance(exc, Exception) else "connector_read_failed")
        if not isinstance(exc, Exception):
            raise
        raise ConnectorRefused("connector_read_failed") from None

    stored: list[Any] = []

    async def adopt(db: Any, _run: Any) -> None:
        # Inside the job ledger's readback writer transaction, after its lease check.
        row = await load_row(db, request.connection_id)
        code = refusal_for(row, owner, binding, request.expected_connection_revision)
        grant = None
        if code is None:
            grant = await load_grant(db, request.grant_id)
            code = grant_refusal(grant, row, owner, expected_revision=request.expected_grant_revision,
                                 capability_id=request.capability_id)
        if code is not None:
            raise ConnectorRefused(code)
        if capability.stores_evidence:
            stored[:] = [await store_in(db, items, owner_principal_id=owner.principal_id, connector_id=connector_id,
                                        connection=row, capability=capability, grant=grant,
                                        manifest_digest=binding.digest, job_id=job_id)]
        if effect_adoption is not None:
            # Last: the send job takes the answer in this same commit (slice 4).
            await effect_adoption(db, result.effect_observed)

    try:
        # A slow provider never costs the result: the lease is re-taken while the fence is unchanged.
        await renew_lease()
        await durable_job_repository.record_readback(
            job_id, target_path=f"connector-evidence/{request.connection_id}/{job_id}", status="succeeded",
            effect_id=f"connector-read-adoption:{job_id}", effect_type="connector_read_adoption",
            content_sha256=items_digest(items), details={"verified": True, "items": len(items)},
            owner=lease_owner, fencing_token=fence, readback_authority_check=adopt)
    except ConnectorRefused as refused:
        # Changed since admission (connection, grant, or the job was taken over): nothing is stored.
        await fail(refused.code)
        raise
    except Exception:  # noqa: BLE001 - any other fault drops the result and still ends the job
        await fail("connector_read_failed")
        raise ConnectorRefused("connector_read_failed") from None
    outcome = stored[0] if stored else None
    summary = {"items": len(items), "stored": len(outcome.stored) if outcome else 0,
               "deduped": outcome.deduped if outcome else 0}
    try:
        await renew_lease()
        await durable_job_repository.transition_job(job_id, "succeeded", owner=lease_owner, fencing_token=fence,
                                                    result=summary, result_summary="connector read adopted")
    except (ConnectorRefused, DurableJobError):
        # The adoption committed under this owner's fence; only a takeover can land here, and the
        # taker (boot recovery) settles the job. The adopted evidence stays.
        logger.warning("Connector read job %s was taken over after its adoption", job_id)
        raise ConnectorRefused("connector_read_lease_lost") from None
    if outcome is None:
        return ReadOutcome(job_id, "succeeded", items=items, effect_observed=result.effect_observed)
    return ReadOutcome(job_id, "succeeded", evidence_ids=outcome.stored, deduped=outcome.deduped,
                       effect_observed=result.effect_observed)


# ------------------------------------------------------------------ operator cancel and projection

CANCEL_REASON = "connector_read_cancelled_by_operator"


def _project_read(run: Any) -> dict[str, Any]:
    try:
        inputs = json.loads(run.declared_authority_json or "{}")
    except (TypeError, ValueError):
        inputs = {}
    inputs = inputs if isinstance(inputs, dict) else {}
    return {"job_id": run.run_identity, "connection_id": inputs.get("connection_id"),
            "capability_id": inputs.get("capability_id"), "status": run.status, "revision": run.revision,
            "reason": run.failure_reason}


def _owned_read(run: Any, owner: ConnectorOwner) -> bool:
    return run is not None and run.job_kind == JOB_KIND and run.owner_principal_id == owner.principal_id


async def _load_read(db: Any, job_id: str) -> Any:
    from sqlalchemy import select
    from src.db.models import WorkflowRunState
    return (await db.execute(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id)
                             .execution_options(populate_existing=True))).scalars().first()


async def list_reads(owner: ConnectorOwner, connection_id: str) -> list[dict[str, Any]]:
    """The owner's read jobs on one connection: status only, never items."""
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import WorkflowRunState
    async with get_session() as db:
        runs = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.job_kind == JOB_KIND,
            WorkflowRunState.idempotency_scope == f"connector-read:{connection_id}",
            WorkflowRunState.owner_principal_id == owner.principal_id).order_by(
            WorkflowRunState.started_at, WorkflowRunState.run_identity))).scalars().all()
        return [_project_read(run) for run in runs]


async def cancel_read(owner: ConnectorOwner, job_id: str) -> dict[str, Any]:
    """The operator stops a read; effective at commit. Never gated by any seam.

    A read not yet claimed is cancelled outright. A running read is cancelled
    under its current lease owner and fencing token (a compare-and-set on the
    fence the runner holds), so the runner's next lease renewal, which comes
    before every provider call and before adoption, is refused: the call in
    flight finishes, no further call is made, and nothing is adopted. A read
    that already ended is returned as it is. One audit row in the same
    transaction. No timer.
    """
    from src.db.engine import get_session
    from src.workflows.job_runtime import DURABLE_JOB_TERMINAL_STATUSES, DurableJobError, durable_job_repository
    from .store import add_audit
    async with get_session() as db:
        run = await _load_read(db, job_id)
        if not _owned_read(run, owner):
            raise ConnectorRefused("connector_read_not_found")
        status, revision, lease_owner, fence = run.status, run.revision, run.lease_owner, run.fencing_token
        projected = _project_read(run)
    if status in DURABLE_JOB_TERMINAL_STATUSES or status not in {"accepted", "queued", "running"}:
        return projected

    async def check(db: Any, current: Any) -> None:
        # Inside the cancelling writer transaction.
        if not _owned_read(current, owner):
            raise ConnectorRefused("connector_read_not_found")
        add_audit(db, "connector_read_cancelled", "Connector read stopped by the operator",
                  {"job_id": job_id, "connection_id": projected["connection_id"],
                   "capability_id": projected["capability_id"], "status_before": current.status},
                  actor="operator", risk_level="low")

    try:
        if status == "running":
            await durable_job_repository.transition_job(job_id, "cancelled", owner=lease_owner, fencing_token=fence,
                                                        reason=CANCEL_REASON, cancellation_authority_check=check)
        else:
            await durable_job_repository.transition_job(job_id, "cancelled", expected_revision=revision,
                                                        reason=CANCEL_REASON, cancellation_authority_check=check)
    except DurableJobError:
        raise ConnectorRefused("connector_read_changed") from None
    async with get_session() as db:
        return _project_read(await _load_read(db, job_id))


__all__ = ["CANCEL_REASON", "CAPABILITY_VERSION", "ConnectorReader", "cancel_read", "list_reads", "EffectProbe", "JOB_KIND", "JOB_LEASE_SECONDS", "ReadContext",
           "ReadOutcome",
           "ReadRequest", "ReadResult", "job_id_for", "run_read"]

"""Read-only deployment policy projection and its exact owning revoke action."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
import threading

from fastapi import HTTPException

from .configuration import _configuration_payload, read_model_fabric_configuration, write_model_fabric_configuration


class LoopAgnosticLock:
    """Process-wide async mutex that excludes across event loops and threads.

    ``asyncio.Lock`` binds to the first loop that contends for it, but the
    sync inference path resolves accounting coroutines with ``asyncio.run`` on
    another thread. This lock wraps a ``threading.Lock`` and polls for it
    without blocking the loop, so a waiter on any loop or thread is excluded
    the same way and a cancelled waiter never leaves it held. It is not
    reentrant, like the ``asyncio.Lock`` it replaces.
    """

    _MAX_POLL_SECONDS = 0.025

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holder: int | None = None

    def locked(self) -> bool:
        return self._lock.locked()

    async def acquire(self) -> bool:
        delay = 0.001
        while not self._lock.acquire(blocking=False):
            holder = self._holder
            if holder is not None:
                from .execution import sync_bridge_blocked_callers
                if holder in sync_bridge_blocked_callers():
                    # The holder is blocked joining this bridge chain and can
                    # never release: fail instead of deadlocking.
                    raise RuntimeError("configuration_mutation_lock is held by the caller blocked on this sync bridge")
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._MAX_POLL_SECONDS)
        self._holder = threading.get_ident()
        return True

    def release(self) -> None:
        self._holder = None
        self._lock.release()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *_exc: object) -> None:
        self.release()


configuration_mutation_lock = LoopAgnosticLock()


def _openrouter_retired() -> bool:
    from .retirement import openrouter_retired
    return openrouter_retired()


def current_near_text_policy() -> tuple[object, str]:
    configured = read_model_fabric_configuration()
    setup = configured.near_text
    if configured.status != "ready" or configured.egress_revoked or setup is None or not setup.enabled:
        raise PermissionError("near_text_policy_revoked_or_unavailable")
    if setup.plaintext_egress_consent_revision != configured.egress_revision:
        raise PermissionError("near_text_plaintext_consent_required")
    payload = _configuration_payload(configured)
    payload["near_text"].pop("credential_fingerprint", None)
    if payload.get("openrouter_setup") is not None:
        payload["openrouter_setup"].pop("credential_fingerprint", None)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return configured, digest


def _policy_digest(configured) -> str:
    payload = _configuration_payload(configured)
    # Credentials stay backend-only and do not grant egress authority.
    for key in ("near_text", "openrouter_setup", "near_tee", "own_server"):
        if payload.get(key) is not None:
            payload[key].pop("credential_fingerprint", None)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def current_own_server_policy(slot: str = "text") -> tuple[object, str]:
    """Exact own-server slot authority projection (ADR-040); fails closed."""
    return own_server_policy_from_configuration(read_model_fabric_configuration(), slot)


def own_server_policy_from_configuration(configured, slot: str = "text", endpoint=None) -> tuple[object, str]:
    """Raises ``PermissionError`` with the slot's local block reason.

    The digest binds the policy and the checked endpoint (revision and the
    pinned address set), so a re-check or an address change during a request
    is a policy change for its accounting fence.
    """
    from .configuration import own_server_endpoint_for, own_server_slot_block_reason
    record = own_server_endpoint_for(configured, endpoint)
    if reason := own_server_slot_block_reason(configured, slot, record):
        raise PermissionError(reason)
    material = {"policy": _policy_digest(configured), "endpoint_revision": record.revision,
        "base_url": record.base_url, "addresses": list(record.addresses)}
    return configured, hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def current_near_tee_policy(slot: str = "text") -> tuple[object, str]:
    """Exact NEAR TEE slot authority projection (ADR-035); fails closed."""
    return near_tee_policy_from_configuration(read_model_fabric_configuration(), slot)


def near_tee_policy_from_configuration(configured, slot: str = "text") -> tuple[object, str]:
    """Pure NEAR TEE slot authority projection for one configuration (ADR-035).

    Raises ``PermissionError`` with the slot's local block reason; never reads
    credentials. The one projection both the live check and programme
    bindings use, so the two cannot drift apart.
    """
    from .configuration import near_tee_slot_block_reason
    if reason := near_tee_slot_block_reason(configured, slot):
        raise PermissionError(reason)
    return configured, _policy_digest(configured)


def current_inference_policy() -> tuple[object, str]:
    return inference_policy_from_configuration(read_model_fabric_configuration())


def inference_policy_from_configuration(configured) -> tuple[object, str]:
    """Exact pure owner projection for an already validated configuration."""
    if configured.status != "ready" or configured.openrouter_setup is None or configured.egress_revoked or not configured.openrouter_setup.cloud_egress_acknowledged:
        raise PermissionError("provider_policy_revoked_or_unavailable")
    payload = _configuration_payload(configured)
    # Credentials stay backend-only and do not grant egress authority.
    payload["openrouter_setup"].pop("credential_fingerprint", None)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return configured, digest


async def effective_policy_grants(operator) -> list[dict[str, object]]:
    configured = read_model_fabric_configuration()
    # revoke_effective_policy answers 409 unless the configuration is ready, so
    # a row offers the revoke control only when it can succeed (#1368).
    controls = ["revoke"] if configured.status == "ready" else []
    setup = configured.openrouter_setup
    if setup is None and configured.near_text is None and configured.near_tee is None and configured.own_server is None:
        return []
    from src.workflows.job_runtime import durable_job_repository

    accounting = await durable_job_repository.inference_accounting_snapshot()
    operations = accounting.get("operations", [])
    principal_id = getattr(getattr(operator, "principal", None), "principal_id", None)
    session_id = getattr(operator, "session_id", None)
    jobs = []
    owned = [row for row in operations if row.get("owner_id") == principal_id and row.get("state") in {"reserved", "contact_started", "unknown"}]
    for row in owned[:100]:
        job = await durable_job_repository.get_job(str(row["job_id"]))
        if job is None or (session_id is not None and job.get("session_id") != session_id):
            continue
        jobs.append({"job_id": row["job_id"], "state": job["status"], "kind": job.get("job_kind", "model_inference")})
    grants = []
    if setup is not None:
        grants.append({"kind": "provider_policy", "grant_id": "provider_policy:openrouter", "record_id": "openrouter",
        "boundary": "inference_egress", "purpose": "governed model inference",
        "source": "explicitly consented current-root capability inputs", "destination": "https://openrouter.ai/api/v1",
        "state": "retired" if _openrouter_retired() else "blocked_configuration" if configured.status != "ready" else "revoked" if configured.egress_revoked or not setup.cloud_egress_acknowledged else "active",
        "revision": configured.egress_revision, "expires_at": None,
        "origin": "deployment_policy", "limits": {"scope": "deployment", "request_timeout_seconds": setup.timeout_seconds,
            "accounting_status": accounting["status"]},
        "affected_jobs": jobs, "controls": list(controls), "authority_cache": False})
    near = configured.near_text
    if near is not None:
        grants.append({"kind": "provider_policy", "grant_id": "provider_policy:near_text", "record_id": "near_text",
            "boundary": "inference_egress", "purpose": "optional text inference; provider receives plaintext",
            "source": "explicitly consented current-root capability inputs", "destination": near.api_base,
            "state": "blocked_configuration" if configured.status != "ready" else "revoked" if configured.egress_revoked else "disabled" if not near.enabled else "active" if near.plaintext_egress_consent_revision == configured.egress_revision else "blocked_consent",
            "revision": configured.egress_revision, "expires_at": None, "origin": "deployment_policy",
            "limits": {"scope": "deployment", "revoke_scope": "OpenRouter and NEAR",
                "request_timeout_seconds": near.timeout_seconds,
                "accounting_status": accounting["status"]}, "affected_jobs": jobs,
            "controls": list(controls), "authority_cache": False})
    tee = configured.near_tee
    if tee is not None:
        from .configuration import NEAR_TEE_IMPLEMENTED_SLOTS, near_tee_slot_block_reason
        reasons = {slot: near_tee_slot_block_reason(configured, slot) for slot in NEAR_TEE_IMPLEMENTED_SLOTS
            if (tee.slots or {}).get(slot) is not None}
        grants.append({"kind": "provider_policy", "grant_id": "provider_policy:near_tee", "record_id": "near_tee",
            "boundary": "inference_egress",
            "purpose": "NEAR TEE-hosted slot inference; NEAR gateway receives plaintext",
            "source": "explicitly consented current-root capability inputs", "destination": tee.api_base,
            "state": "blocked_configuration" if configured.status != "ready" else "revoked" if configured.egress_revoked
                else "active" if any(reason is None for reason in reasons.values()) else "disabled",
            "revision": configured.egress_revision, "expires_at": None, "origin": "deployment_policy",
            # Limits are flat scalars: the cockpit's grants panel rejects the whole
            # inventory on a nested value, which hid every grant and its revoke
            # control once a NEAR TEE slot was configured (#1368).
            "limits": {"scope": "deployment", "revoke_scope": "OpenRouter and NEAR",
                **{f"slot_{slot}": reason or "active" for slot, reason in reasons.items()},
                "accounting_status": accounting["status"]}, "affected_jobs": jobs,
            "controls": list(controls), "authority_cache": False})
    own = configured.own_server
    if own is not None:
        from .configuration import OWN_SERVER_IMPLEMENTED_SLOTS, own_server_slot_block_reason, slot_provider
        own_reasons = {slot: own_server_slot_block_reason(configured, slot) for slot in OWN_SERVER_IMPLEMENTED_SLOTS
            if slot_provider(configured, slot) == "own_server"}
        grants.append({"kind": "provider_policy", "grant_id": "provider_policy:own_server", "record_id": "own_server",
            "boundary": "inference_egress",
            "purpose": "slot inference on the operator's own server; it receives the data as sent",
            "source": "explicitly consented current-root capability inputs", "destination": own.base_url or "",
            "state": "blocked_configuration" if configured.status != "ready" else "revoked" if configured.egress_revoked
                else "active" if any(reason is None for reason in own_reasons.values()) else "disabled",
            "revision": configured.egress_revision, "expires_at": None, "origin": "deployment_policy",
            "limits": {"scope": "deployment", "revoke_scope": "every provider",
                **{f"slot_{slot}": reason or "active" for slot, reason in own_reasons.items()},
                "accounting_status": accounting["status"]}, "affected_jobs": jobs,
            "controls": list(controls), "authority_cache": False})
    return grants


async def revoke_effective_policy(request, body):
    from src.approval.runtime import get_current_trust_principal
    from src.auth.service import authenticate_principal

    principal = getattr(getattr(request.state, "operator", None), "principal", None) or get_current_trust_principal()
    if principal is None or not principal.authenticated:
        raise HTTPException(status_code=403, detail="authenticated deployment policy owner required")
    await authenticate_principal(principal.principal_id)
    grant_id = getattr(body, "grant_id", None)
    revision = getattr(body, "expected_revision", None)
    key = str(getattr(body, "idempotency_key", "") or "")
    if grant_id not in {"provider_policy:openrouter", "provider_policy:near_text", "provider_policy:near_tee",
            "provider_policy:own_server"} or type(revision) is not int or not 1 <= len(key) <= 256:
        raise HTTPException(status_code=422, detail="exact policy identity, revision and idempotency key required")
    async with configuration_mutation_lock:
        configured = read_model_fabric_configuration()
        available = {"provider_policy:openrouter": configured.openrouter_setup,
            "provider_policy:near_text": configured.near_text,
            "provider_policy:near_tee": configured.near_tee,
            "provider_policy:own_server": configured.own_server}[grant_id] is not None
        if not available or configured.status != "ready":
            raise HTTPException(status_code=409, detail="provider policy unavailable")
        if configured.egress_revoked and configured.egress_revocation_key == key and configured.egress_revision == revision + 1:
            return {"status": "revoked", "grant_id": grant_id, "revision": configured.egress_revision, "credential_revoked": False}
        if configured.egress_revision != revision:
            raise HTTPException(status_code=409, detail="provider policy revision changed")
        write_model_fabric_configuration(replace(configured, egress_revoked=True,
            egress_revision=revision + 1, egress_revocation_key=key, updated_at=None))
    return {"status": "revoked", "grant_id": grant_id, "revision": revision + 1, "credential_revoked": False}

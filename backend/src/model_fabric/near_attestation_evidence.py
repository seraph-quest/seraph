"""Content-free evidence acquisition for the proposed NEAR route."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from hmac import compare_digest
import re
import secrets
import threading
from typing import Any

import httpx

from src.utils.clock import get_clock

from .accounting import assert_attested_near_preflight_authority
from .near_attestation_policy import (
    OUTDATED_TCB_REFUSAL_MESSAGE,
    AttestedNearRecipient,
    NearAttestationDenied,
    PayloadSensitivityAttestation,
    TcbVerificationStatus,
    VerifiedGpuVerdict,
    VerifiedTdxReport,
    check_gateway_binding,
    check_model_binding,
    combine_tcb_evaluations,
    is_non_overridable_sensitive_route,
)
from .near_attestation_transport import attestation_peer_spki, require_attestation_transport_version
from .near_client import NEAR_API_BASE, near_request_headers, read_near_response, strict_json_object


_REPORT_PATH = "/attestation/report"
_REPORT_CAP = 1024 * 1024
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


@dataclass(frozen=True)
class CachedAttestationBinding:
    """In-memory route attestation binding scoped to slot, profile, model, and TCB override posture.

    No TTL or periodic work (ADR-042): invalidated immediately on toggle/policy change
    or signer mismatch.
    """

    slot_name: str
    profile_hash: str
    model: str
    allow_outdated_tcb: bool
    recipient: AttestedNearRecipient


_MAX_ATTESTATION_CACHE_ENTRIES = 64
_ATTESTATION_CACHE_LOCK = threading.Lock()
_ATTESTATION_ROUTE_CACHE: OrderedDict[tuple[str, str, str, bool], CachedAttestationBinding] = OrderedDict()
_CACHE_EPOCH: int = 0


def current_near_attestation_cache_epoch() -> int:
    """Return the monotonic invalidation epoch guarding in-flight attestation resolutions."""
    with _ATTESTATION_CACHE_LOCK:
        return _CACHE_EPOCH


def cache_near_attestation_binding(
    *,
    slot_name: str,
    profile_hash: str,
    recipient: AttestedNearRecipient,
    allow_outdated_tcb: bool = False,
    expected_epoch: int | None = None,
) -> CachedAttestationBinding | None:
    """Store a verified route attestation binding in bounded process memory.

    Refuses caching an ``OutOfDate`` binding unless ``allow_outdated_tcb`` is True,
    and skips storing when ``expected_epoch`` is stale due to a concurrent invalidation.
    """
    if recipient.tcb_status is TcbVerificationStatus.OUT_OF_DATE and allow_outdated_tcb is not True:
        raise NearAttestationDenied(
            "near_attestation_tcb_rejected",
            operator_message=OUTDATED_TCB_REFUSAL_MESSAGE,
        )
    override_flag = bool(allow_outdated_tcb)
    binding = CachedAttestationBinding(
        slot_name=slot_name,
        profile_hash=profile_hash,
        model=recipient.model,
        allow_outdated_tcb=override_flag,
        recipient=recipient,
    )
    cache_key = (slot_name, profile_hash, recipient.model, override_flag)
    with _ATTESTATION_CACHE_LOCK:
        if expected_epoch is not None and _CACHE_EPOCH != expected_epoch:
            return None
        if cache_key in _ATTESTATION_ROUTE_CACHE:
            _ATTESTATION_ROUTE_CACHE.move_to_end(cache_key)
        _ATTESTATION_ROUTE_CACHE[cache_key] = binding
        while len(_ATTESTATION_ROUTE_CACHE) > _MAX_ATTESTATION_CACHE_ENTRIES:
            _ATTESTATION_ROUTE_CACHE.popitem(last=False)
    return binding


def get_cached_near_attestation_binding(
    *,
    slot_name: str,
    profile_hash: str,
    model: str,
    allow_outdated_tcb: bool = False,
    task_class: str | None = None,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
) -> AttestedNearRecipient | None:
    """Return a matching cached binding only when policy and route sensitivity still permit it."""
    override_flag = bool(allow_outdated_tcb)
    with _ATTESTATION_CACHE_LOCK:
        binding = _ATTESTATION_ROUTE_CACHE.get((slot_name, profile_hash, model, override_flag))
    if binding is None:
        return None
    if binding.allow_outdated_tcb != override_flag:
        return None
    if binding.recipient.tcb_status is TcbVerificationStatus.OUT_OF_DATE:
        if not override_flag or is_non_overridable_sensitive_route(
            task_class,
            payload_text=payload_text,
            payload=payload,
            secret_markers=secret_markers,
            runtime_path=runtime_path,
        ):
            return None
    return binding.recipient


def latest_near_attestation_status_for_slot(
    slot_name: str,
    *,
    profile_hash: str,
    model: str,
    allow_outdated_tcb: bool = False,
) -> CachedAttestationBinding | None:
    """Read-only status projection for the active slot/profile/model/override binding, if any."""
    override_flag = bool(allow_outdated_tcb)
    with _ATTESTATION_CACHE_LOCK:
        binding = _ATTESTATION_ROUTE_CACHE.get((slot_name, profile_hash, model, override_flag))
    if binding is None or binding.allow_outdated_tcb != override_flag:
        return None
    return binding


def invalidate_near_attestation_cache(
    *,
    slot_name: str | None = None,
    model: str | None = None,
) -> int:
    """Immediately invalidate cached route attestation bindings and advance the cache epoch."""
    global _CACHE_EPOCH
    with _ATTESTATION_CACHE_LOCK:
        _CACHE_EPOCH += 1
        if slot_name is None and model is None:
            count = len(_ATTESTATION_ROUTE_CACHE)
            _ATTESTATION_ROUTE_CACHE.clear()
            return count
        keys = [
            key
            for key in _ATTESTATION_ROUTE_CACHE
            if (slot_name is None or key[0] == slot_name)
            and (model is None or key[2] == model)
        ]
        for key in keys:
            del _ATTESTATION_ROUTE_CACHE[key]
        return len(keys)


@dataclass(frozen=True)
class VerifiedGatewayReport:
    """Fields returned by the owning Intel cryptographic verifier."""

    quote: VerifiedTdxReport
    compose: bytes
    signer: bytes
    reported_spki: bytes


@dataclass(frozen=True)
class VerifiedModelReport:
    """Fields returned by the owning Intel and NVIDIA cryptographic verifiers."""

    quote: VerifiedTdxReport
    gpu: VerifiedGpuVerdict
    compose: bytes
    model: str
    signer: bytes
    routing_key: bytes


class _ReportTransport(httpx.AsyncHTTPTransport):
    """Own one fixed request and observe its peer before any HTTP write."""

    def __init__(
        self, *, query: dict[str, str], key: str | None, expected_spki: bytes | None, deadline_at: float,
    ) -> None:
        require_attestation_transport_version()
        super().__init__(verify=True, trust_env=False, http1=True, http2=False, retries=0)
        self._target = httpx.URL(NEAR_API_BASE + _REPORT_PATH, params=query)
        self._key = key
        self._expected_spki = expected_spki
        self._deadline_at = deadline_at
        self.peer_spki: bytes | None = None
        self._used = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self._used or request.method != "GET" or request.url != self._target or request.content != b"":
            raise NearAttestationDenied("near_attestation_report_request_invalid")
        self._used = True
        peer = None
        wrote_headers = False

        async def trace(event: str, info: dict[str, Any]) -> None:
            nonlocal peer, wrote_headers
            if event == "connection.start_tls.complete":
                stream = info["return_value"]
                try:
                    if peer is not None:
                        raise NearAttestationDenied("near_attestation_connection_rebound")
                    digest = attestation_peer_spki(stream)
                    if self._expected_spki is not None and not compare_digest(self._expected_spki, digest):
                        raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
                    peer = stream
                    self.peer_spki = digest
                except BaseException:
                    await stream.aclose()
                    raise
            elif event == "http11.send_request_headers.started":
                if peer is None or wrote_headers:
                    raise NearAttestationDenied("near_attestation_connection_rebound")
                try:
                    assert_attested_near_preflight_authority(deadline_at=self._deadline_at)
                    wrote_headers = True
                except BaseException:
                    await peer.aclose()
                    raise

        outgoing = httpx.Request(
            "GET", self._target,
            headers={**near_request_headers(key=self._key, no_aliasing=True, json_body=False), "Connection": "close"},
            extensions={"timeout": dict(request.extensions.get("timeout", {})), "trace": trace},
        )
        return await super().handle_async_request(outgoing)


async def _read_report(
    *, nonce: bytes, deadline_at: float, model: str | None = None, key: str | None = None,
    gateway_spki: bytes | None = None,
) -> tuple[bytes, bytes]:
    assert_attested_near_preflight_authority(deadline_at=deadline_at)
    query = {
        "nonce": nonce.hex(), "signing_algo": "ed25519",
        "include_tls_fingerprint": "true" if model is None else "false",
    }
    if model is not None:
        query.update(provider="near", model=model)
    transport = _ReportTransport(query=query, key=key, expected_spki=gateway_spki, deadline_at=deadline_at)
    async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False) as client:
        raw, _headers = await read_near_response(
            client, _REPORT_PATH, body=None, key=None, timeout=deadline_at - get_clock().time(),
            cap=_REPORT_CAP, no_aliasing=True, error=NearAttestationDenied, prefix="near_attestation_report",
            method="GET", query=query,
        )
    try:
        decoded = strict_json_object(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise NearAttestationDenied("near_attestation_report_invalid") from None
    if not isinstance(decoded, dict) or transport.peer_spki is None:
        raise NearAttestationDenied("near_attestation_report_invalid")
    return raw, transport.peer_spki


async def resolve_attested_near_recipient(
    *, model: str, key: str, deadline_at: float,
    verify_gateway: Callable[[bytes, bytes, float], Awaitable[VerifiedGatewayReport]],
    verify_model: Callable[[bytes, bytes, float], Awaitable[VerifiedModelReport]],
    allow_outdated_tcb: bool = False,
    task_class: str | None = None,
    payload_text: str | None = None,
    payload: object | None = None,
    secret_markers: Iterable[str] | None = None,
    runtime_path: str | None = None,
    slot_name: str | None = None,
    profile_hash: str | None = None,
    use_cache: bool = False,
    payload_inspection: PayloadSensitivityAttestation | None = None,
) -> AttestedNearRecipient:
    """Fetch only attestation reports and bind verified fields to actual peer identities.

    The cryptographic adapters receive raw evidence, the fresh challenge and
    the original deadline. They own bounded collateral and signed GPU checks.
    No SDK network client is used to fetch either gateway or model evidence.
    """
    if not model or not isinstance(key, str) or _BEARER.fullmatch(key) is None:
        raise NearAttestationDenied("near_attestation_evidence_binding_invalid")
    start_epoch = current_near_attestation_cache_epoch()
    if use_cache and slot_name and profile_hash:
        cached = get_cached_near_attestation_binding(
            slot_name=slot_name,
            profile_hash=profile_hash,
            model=model,
            allow_outdated_tcb=allow_outdated_tcb,
            task_class=task_class,
            payload_text=payload_text,
            payload=payload,
            secret_markers=secret_markers,
            runtime_path=runtime_path,
        )
        if cached is not None:
            assert_attested_near_preflight_authority(deadline_at=deadline_at)
            return cached
    gateway_nonce = secrets.token_bytes(32)
    gateway_bytes, gateway_spki = await _read_report(nonce=gateway_nonce, deadline_at=deadline_at)
    gateway = await verify_gateway(gateway_bytes, gateway_nonce, deadline_at)
    gateway_tcb = check_gateway_binding(
        gateway.quote,
        nonce=gateway_nonce,
        compose=gateway.compose,
        signer=gateway.signer,
        observed_spki=gateway_spki,
        reported_spki=gateway.reported_spki,
        allow_outdated_tcb=allow_outdated_tcb,
        task_class=task_class,
        payload_text=payload_text,
        payload=payload,
        secret_markers=secret_markers,
        runtime_path=runtime_path,
        payload_inspection=payload_inspection,
    )

    model_nonce = secrets.token_bytes(32)
    model_bytes, _peer = await _read_report(
        nonce=model_nonce, deadline_at=deadline_at, model=model, key=key, gateway_spki=gateway_spki
    )
    selected = await verify_model(model_bytes, model_nonce, deadline_at)
    model_tcb = check_model_binding(
        selected.quote,
        selected.gpu,
        nonce=model_nonce,
        compose=selected.compose,
        expected_model=model,
        reported_model=selected.model,
        signer=selected.signer,
        routing_key=selected.routing_key,
        layout="signer",
        allow_outdated_tcb=allow_outdated_tcb,
        task_class=task_class,
        payload_text=payload_text,
        payload=payload,
        secret_markers=secret_markers,
        runtime_path=runtime_path,
        payload_inspection=payload_inspection,
    )
    combined_tcb = combine_tcb_evaluations(gateway_tcb, model_tcb)
    assert_attested_near_preflight_authority(deadline_at=deadline_at)
    recipient = AttestedNearRecipient(
        model=model,
        gateway_spki=gateway_spki,
        model_key=selected.routing_key,
        tcb_status=combined_tcb.tcb_status,
        tee_verified=combined_tcb.tee_verified,
        amber_disclosure=combined_tcb.amber_disclosure,
    )
    if slot_name and profile_hash:
        cache_near_attestation_binding(
            slot_name=slot_name,
            profile_hash=profile_hash,
            recipient=recipient,
            allow_outdated_tcb=allow_outdated_tcb,
            expected_epoch=start_epoch,
        )
    return recipient

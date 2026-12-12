"""Content-free evidence acquisition for the proposed NEAR route."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hmac import compare_digest
import re
import secrets
from typing import Any

import httpx

from src.utils.clock import get_clock

from .accounting import assert_attested_near_preflight_authority
from .near_attestation_policy import (
    AttestedNearRecipient,
    NearAttestationDenied,
    VerifiedGpuVerdict,
    VerifiedTdxReport,
    check_gateway_binding,
    check_model_binding,
)
from .near_attestation_transport import attestation_peer_spki, require_attestation_transport_version
from .near_client import NEAR_API_BASE, near_request_headers, read_near_response, strict_json_object


_REPORT_PATH = "/attestation/report"
_REPORT_CAP = 1024 * 1024
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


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
) -> AttestedNearRecipient:
    """Fetch only attestation reports and bind verified fields to actual peer identities.

    The cryptographic adapters receive raw evidence, the fresh challenge and
    the original deadline. They own bounded collateral and signed GPU checks.
    No SDK network client is used to fetch either gateway or model evidence.
    """
    if not model or not isinstance(key, str) or _BEARER.fullmatch(key) is None:
        raise NearAttestationDenied("near_attestation_evidence_binding_invalid")
    gateway_nonce = secrets.token_bytes(32)
    gateway_bytes, gateway_spki = await _read_report(nonce=gateway_nonce, deadline_at=deadline_at)
    gateway = await verify_gateway(gateway_bytes, gateway_nonce, deadline_at)
    check_gateway_binding(gateway.quote, nonce=gateway_nonce, compose=gateway.compose,
        signer=gateway.signer, observed_spki=gateway_spki, reported_spki=gateway.reported_spki)

    model_nonce = secrets.token_bytes(32)
    model_bytes, _peer = await _read_report(
        nonce=model_nonce, deadline_at=deadline_at, model=model, key=key, gateway_spki=gateway_spki
    )
    selected = await verify_model(model_bytes, model_nonce, deadline_at)
    check_model_binding(selected.quote, selected.gpu, nonce=model_nonce, compose=selected.compose,
        expected_model=model, reported_model=selected.model, signer=selected.signer,
        routing_key=selected.routing_key, layout="signer")
    assert_attested_near_preflight_authority(deadline_at=deadline_at)
    return AttestedNearRecipient(model=model, gateway_spki=gateway_spki, model_key=selected.routing_key)

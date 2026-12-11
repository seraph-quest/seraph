"""One-shot HTTP/1.1 proof for the proposed NEAR pre-write boundary.

The transport accepts already-prepared JSON from the future attested
model-key adapter. It does not negotiate attestation, encrypt payloads,
verify responses or grant dispatch authority. No runtime owner uses it yet.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from hashlib import sha256
from importlib.metadata import version
import re
import ssl
from threading import Lock
from typing import Any

import httpx
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .near_attestation_policy import (
    NearAttestationDenied,
    NearPreparedWrite,
    check_prepared_near_write,
)
from .near_client import NEAR_API_BASE, NO_ALIASING_HEADER, strict_json_object


_MODEL_KEY = re.compile(r"[0-9a-f]{64}")


class NearWritePlan:
    """Spend one prepared request even across different client instances.

    The operation approval callback still owns durable operation uniqueness
    and must reject a second plan for the same operation.
    """

    def __init__(self, prepared: NearPreparedWrite) -> None:
        self._prepared = prepared
        self._lock = Lock()
        self._used = False

    def claim(self) -> NearPreparedWrite:
        with self._lock:
            if self._used:
                raise NearAttestationDenied("near_attestation_write_already_used")
            self._used = True
            return self._prepared


class NearAttestedWriteTransport(httpx.AsyncHTTPTransport):
    """Validate the exact, normally trusted TLS connection before HTTP write."""

    def __init__(
        self,
        *,
        plan: NearWritePlan,
        operation_id: str,
        profile_hash: str,
        approved_body_sha256: bytes,
        authorize_write: Callable[[], Awaitable[bool]],
        verify: ssl.SSLContext | bool = True,
    ) -> None:
        # The httpcore 1.0.9 traces are awaited before the corresponding
        # HTTP/1.1 header write. Re-review the boundary on a dependency change.
        if version("httpcore") != "1.0.9":
            raise NearAttestationDenied("near_attestation_transport_version_unsupported")
        if verify is not True and (
            not isinstance(verify, ssl.SSLContext)
            or verify.verify_mode != ssl.CERT_REQUIRED
            or not verify.check_hostname
        ):
            raise NearAttestationDenied("near_attestation_tls_verification_required")
        super().__init__(verify=verify, trust_env=False, http1=True, http2=False, retries=0)
        self._plan = plan
        self._operation_id = operation_id
        self._profile_hash = profile_hash
        self._approved_body_sha256 = approved_body_sha256
        self._authorize_write = authorize_write

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        prepared = self._plan.claim()
        if prepared.path not in ("/chat/completions", "/embeddings"):
            raise NearAttestationDenied("near_attestation_write_route_invalid")
        target = httpx.URL(NEAR_API_BASE + prepared.path)
        if request.method != "POST" or request.url != target or request.url.userinfo:
            raise NearAttestationDenied("near_attestation_write_route_invalid")
        headers = httpx.Headers(request.headers)
        if (
            headers.get_list("host") != [target.netloc.decode("ascii")]
            or headers.get_list(NO_ALIASING_HEADER) != ["true"]
            or headers.get_list("x-signing-algo") != ["ed25519"]
            or headers.get_list("content-type") != ["application/json"]
            or headers.get_list("content-encoding") not in ([], ["identity"])
            or "transfer-encoding" in headers
        ):
            raise NearAttestationDenied("near_attestation_write_headers_invalid")
        routing_keys = headers.get_list("x-model-pub-key")
        if len(routing_keys) != 1 or _MODEL_KEY.fullmatch(routing_keys[0]) is None:
            raise NearAttestationDenied("near_attestation_model_key_mismatch")
        routing_key = bytes.fromhex(routing_keys[0])
        try:
            body = request.content
            payload = strict_json_object(body)
        except (httpx.RequestNotRead, ValueError, UnicodeError, RecursionError):
            raise NearAttestationDenied("near_attestation_wire_body_invalid") from None
        if headers.get_list("content-length") != [str(len(body))] or not isinstance(payload, dict):
            raise NearAttestationDenied("near_attestation_wire_body_invalid")
        model = payload.get("model")
        if not isinstance(model, str):
            raise NearAttestationDenied("near_attestation_model_mismatch")

        # Build our own request from the checked values. In particular, do
        # not inherit host overrides, tracing or arbitrary client extensions.
        peer_stream: Any = None
        headers_authorized = False

        async def trace(event: str, info: dict[str, Any]) -> None:
            nonlocal peer_stream, headers_authorized
            if event == "connection.start_tls.complete":
                stream = info["return_value"]
                try:
                    if peer_stream is not None:
                        raise NearAttestationDenied("near_attestation_connection_rebound")
                    ssl_object = stream.get_extra_info("ssl_object")
                    if ssl_object is None:
                        raise NearAttestationDenied("near_attestation_peer_certificate_missing")
                    certificate_der = ssl_object.getpeercert(binary_form=True)
                    if not certificate_der:
                        raise NearAttestationDenied("near_attestation_peer_certificate_missing")
                    certificate = x509.load_der_x509_certificate(certificate_der)
                    spki = certificate.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
                    check_prepared_near_write(
                        prepared,
                        operation_id=self._operation_id,
                        profile_hash=self._profile_hash,
                        path=prepared.path,
                        model=model,
                        no_aliasing=True,
                        approved_body_sha256=self._approved_body_sha256,
                        wire_body=body,
                        routing_key=routing_key,
                        observed_gateway_spki=sha256(spki).digest(),
                    )
                    peer_stream = stream
                except BaseException:
                    await stream.aclose()
                    raise
            elif event == "http11.send_request_headers.started":
                if peer_stream is None or headers_authorized:
                    raise NearAttestationDenied("near_attestation_connection_rebound")
                try:
                    if await self._authorize_write() is not True:
                        raise NearAttestationDenied("near_attestation_write_not_authorized")
                    headers_authorized = True
                except BaseException:
                    await peer_stream.aclose()
                    raise

        outgoing = httpx.Request(
            "POST",
            target,
            headers=headers,
            content=body,
            extensions={"timeout": dict(request.extensions.get("timeout", {})), "trace": trace},
        )
        return await super().handle_async_request(outgoing)

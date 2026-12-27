"""One-shot HTTP/1.1 proof for the proposed NEAR pre-write boundary.

The transport accepts already-prepared JSON from the future attested
model-key adapter. It does not negotiate attestation, encrypt payloads,
verify responses or grant dispatch authority. No runtime owner uses it yet.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import inspect
from importlib.metadata import PackageNotFoundError, version
import re
import ssl
from threading import Lock
from typing import Any

import httpcore
import httpx
from packaging.version import InvalidVersion, Version
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .near_attestation_policy import (
    NearAttestationDenied,
    NearPreparedWrite,
    check_prepared_near_write,
)
from .near_client import NEAR_API_BASE, NO_ALIASING_HEADER, strict_json_object


_MODEL_KEY = re.compile(r"[0-9a-f]{64}")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_WIRE_CIPHERTEXT = re.compile(r"[0-9a-fA-F]+")
_CALLER_HEADERS = frozenset({
    "host", "content-type", "content-length", "accept", "accept-encoding",
    "connection", "user-agent", NO_ALIASING_HEADER, "x-signing-algo",
    "x-model-pub-key", "x-client-pub-key", "x-encryption-version",
})


_MIN_HTTPCORE_VERSION = Version("1.0.9")
_MAX_HTTPCORE_VERSION_EXCLUSIVE = Version("1.1.0")


_START_TLS_TRACE_RE = re.compile(r'Trace\(\s*["\']start_tls["\']')
_SEND_HEADERS_TRACE_RE = re.compile(r'Trace\(\s*["\']send_request_headers["\']')


def _verify_httpcore_hooks() -> None:
    """Verify required httpcore async trace hooks exist before pre-write pinning."""
    trace_mod = getattr(httpcore, "_trace", None)
    trace_cls = getattr(trace_mod, "Trace", None)
    if trace_cls is None or not callable(getattr(trace_cls, "atrace", None)) or not callable(getattr(trace_cls, "__aexit__", None)):
        raise NearAttestationDenied("near_attestation_transport_incompatible")

    async_mod = getattr(httpcore, "_async", None)
    conn_mod = getattr(async_mod, "connection", None)
    http11_mod = getattr(async_mod, "http11", None)
    conn_cls = getattr(conn_mod, "AsyncHTTPConnection", None)
    http11_cls = getattr(http11_mod, "AsyncHTTP11Connection", None)
    connect_fn = getattr(conn_cls, "_connect", None)
    http11_handle_fn = getattr(http11_cls, "handle_async_request", None)
    send_headers_fn = getattr(http11_cls, "_send_request_headers", None)
    if (
        not callable(connect_fn)
        or not callable(http11_handle_fn)
        or not callable(send_headers_fn)
        or not hasattr(httpcore, "AsyncConnectionPool")
        or not hasattr(httpcore, "AsyncHTTP11Connection")
    ):
        raise NearAttestationDenied("near_attestation_transport_incompatible")

    # Fail closed if source cannot be inspected or required Trace("...") event names drifted.
    try:
        connect_src = inspect.getsource(connect_fn)
        http11_handle_src = inspect.getsource(http11_handle_fn)
    except (OSError, TypeError):
        raise NearAttestationDenied("near_attestation_transport_incompatible") from None
    if _START_TLS_TRACE_RE.search(connect_src) is None:
        raise NearAttestationDenied("near_attestation_transport_incompatible")
    if _SEND_HEADERS_TRACE_RE.search(http11_handle_src) is None:
        raise NearAttestationDenied("near_attestation_transport_incompatible")


def require_attestation_transport_version() -> None:
    # httpcore 1.0.9..1.0.x traces are awaited before the corresponding
    # HTTP/1.1 header write; fail closed outside that range or if hooks drift.
    try:
        installed = Version(version("httpcore"))
    except (PackageNotFoundError, InvalidVersion):
        raise NearAttestationDenied("near_attestation_transport_incompatible") from None
    if (
        installed.is_prerelease
        or installed.is_devrelease
        or not (_MIN_HTTPCORE_VERSION <= installed < _MAX_HTTPCORE_VERSION_EXCLUSIVE)
    ):
        raise NearAttestationDenied("near_attestation_transport_incompatible")
    _verify_httpcore_hooks()


def attestation_peer_spki(stream: Any) -> bytes:
    """Hash the SPKI on the exact normally verified TLS connection."""
    ssl_object = stream.get_extra_info("ssl_object")
    certificate_der = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
    if not certificate_der:
        raise NearAttestationDenied("near_attestation_peer_certificate_missing")
    certificate = x509.load_der_x509_certificate(certificate_der)
    spki = certificate.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return sha256(spki).digest()


@dataclass(frozen=True)
class NearV4WriteHeaders:
    """Security headers from the trusted E2EE adapter's prepared envelope."""

    client_key: bytes
    credential_sha256: bytes | None


class NearWritePlan:
    """Spend one prepared request even across different client instances.

    The operation approval callback still owns durable operation uniqueness
    and must reject a second plan for the same operation.
    """

    def __init__(self, prepared: NearPreparedWrite, headers: NearV4WriteHeaders) -> None:
        self._prepared = prepared
        self._headers = headers
        self._lock = Lock()
        self._used = False

    def claim(self) -> tuple[NearPreparedWrite, NearV4WriteHeaders]:
        with self._lock:
            if self._used:
                raise NearAttestationDenied("near_attestation_write_already_used")
            self._used = True
            return self._prepared, self._headers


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
        get_bearer_credential: Callable[[], str] | None = None,
        verify: ssl.SSLContext | bool = True,
        allow_outdated_tcb: bool = False,
        task_class: str | None = None,
        runtime_path: str | None = None,
        payload_text: str | None = None,
        payload: object | None = None,
        secret_markers: Iterable[str] | None = None,
    ) -> None:
        require_attestation_transport_version()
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
        self._get_bearer_credential = get_bearer_credential
        self._allow_outdated_tcb = bool(allow_outdated_tcb)
        self._task_class = task_class
        self._runtime_path = runtime_path
        self._payload_text = payload_text
        self._payload = payload
        self._secret_markers = secret_markers

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        prepared, bound_headers = self._plan.claim()
        if prepared.path not in ("/chat/completions", "/embeddings"):
            raise NearAttestationDenied("near_attestation_write_route_invalid")
        target = httpx.URL(NEAR_API_BASE + prepared.path)
        if request.method != "POST" or request.url != target or request.url.userinfo:
            raise NearAttestationDenied("near_attestation_write_route_invalid")
        headers = request.headers
        names = [name for name, _ in headers.multi_items()]
        if (
            len(names) != len(set(names))
            or not set(names) <= _CALLER_HEADERS
            or headers.get("host") != target.netloc.decode("ascii")
            or headers.get(NO_ALIASING_HEADER) != "true"
            or headers.get("x-signing-algo") != "ed25519"
            or headers.get("x-encryption-version") != "4"
            or headers.get("content-type") != "application/json"
        ):
            raise NearAttestationDenied("near_attestation_write_headers_invalid")
        if len(bound_headers.client_key) != 32 or headers.get("x-client-pub-key") != bound_headers.client_key.hex():
            raise NearAttestationDenied("near_attestation_client_key_mismatch")
        model_key = headers.get("x-model-pub-key", "")
        if _MODEL_KEY.fullmatch(model_key) is None:
            raise NearAttestationDenied("near_attestation_model_key_mismatch")
        routing_key = bytes.fromhex(model_key)
        try:
            body = request.content
            payload = strict_json_object(body)
        except (httpx.RequestNotRead, ValueError, UnicodeError, RecursionError):
            raise NearAttestationDenied("near_attestation_wire_body_invalid") from None
        if headers.get("content-length") != str(len(body)) or not isinstance(payload, dict):
            raise NearAttestationDenied("near_attestation_wire_body_invalid")
        model = payload.get("model")
        if not isinstance(model, str):
            raise NearAttestationDenied("near_attestation_model_mismatch")
        encrypted = payload.get("encrypted_request")
        outer_fields = {"model", "encrypted_request", "stream"} if prepared.path == "/chat/completions" else {
            "model", "encrypted_request"
        }
        if (
            not set(payload) <= outer_fields
            or not isinstance(encrypted, str)
            or len(encrypted) % 2 != 0
            or _WIRE_CIPHERTEXT.fullmatch(encrypted) is None
            or ("stream" in payload and not isinstance(payload["stream"], bool))
        ):
            raise NearAttestationDenied("near_attestation_wire_body_invalid")
        if payload.get("stream") is True:
            raise NearAttestationDenied("e2ee_v4_streaming_unsupported")

        # Reconstruct the outgoing header list. User-agent and other HTTPX
        # defaults are accepted only as input and never copied. Bearer auth
        # can only come from the adapter for this plan's exact credential.
        outgoing_headers = {
            "host": target.netloc.decode("ascii"),
            "content-type": "application/json",
            "content-length": str(len(body)),
            "accept": "application/json",
            "accept-encoding": "identity",
            "connection": "close",
            NO_ALIASING_HEADER: "true",
            "x-signing-algo": "ed25519",
            "x-encryption-version": "4",
            "x-client-pub-key": bound_headers.client_key.hex(),
            "x-model-pub-key": routing_key.hex(),
        }
        if bound_headers.credential_sha256 is not None or self._get_bearer_credential is not None:
            if bound_headers.credential_sha256 is None or self._get_bearer_credential is None:
                raise NearAttestationDenied("near_attestation_credential_binding_mismatch")
            try:
                credential = self._get_bearer_credential()
            except Exception:
                raise NearAttestationDenied("near_attestation_credential_unavailable") from None
            if (
                not isinstance(credential, str)
                or _BEARER.fullmatch(credential) is None
                or not compare_digest(bound_headers.credential_sha256, sha256(credential.encode("ascii")).digest())
            ):
                raise NearAttestationDenied("near_attestation_credential_binding_mismatch")
            outgoing_headers["authorization"] = "Bearer " + credential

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
                        observed_gateway_spki=attestation_peer_spki(stream),
                        allow_outdated_tcb=self._allow_outdated_tcb,
                        task_class=self._task_class,
                        runtime_path=self._runtime_path,
                        payload_text=self._payload_text,
                        payload=self._payload,
                        secret_markers=self._secret_markers,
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
            headers=outgoing_headers,
            content=body,
            extensions={"timeout": dict(request.extensions.get("timeout", {})), "trace": trace},
        )
        return await super().handle_async_request(outgoing)


class NearPinnedGatewayTransport(httpx.AsyncHTTPTransport):
    """Pin TLS peer SPKI to an attested gateway before any HTTP/1.1 header leaves."""

    def __init__(
        self,
        *,
        expected_spki: bytes,
        verify: ssl.SSLContext | bool = True,
    ) -> None:
        require_attestation_transport_version()
        if not isinstance(expected_spki, bytes) or len(expected_spki) != 32:
            raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
        if verify is not True and (
            not isinstance(verify, ssl.SSLContext)
            or verify.verify_mode != ssl.CERT_REQUIRED
            or not verify.check_hostname
        ):
            raise NearAttestationDenied("near_attestation_tls_verification_required")
        super().__init__(verify=verify, trust_env=False, http1=True, http2=False, retries=0)
        self._expected_spki = expected_spki
        self.last_observed_spki: bytes | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme != "https" or request.url.userinfo:
            raise NearAttestationDenied("near_attestation_write_route_invalid")
        try:
            body = request.content
        except httpx.RequestNotRead:
            raise NearAttestationDenied("near_attestation_wire_body_invalid") from None
        # Force Connection: close so every request establishes a fresh verified TLS
        # handshake and re-verifies the gateway SPKI before any HTTP headers are sent.
        outgoing_headers = {
            name: value
            for name, value in request.headers.multi_items()
            if name.lower() != "connection"
        }
        outgoing_headers["connection"] = "close"

        peer_stream: Any = None
        headers_started = False

        async def trace(event: str, info: dict[str, Any]) -> None:
            nonlocal peer_stream, headers_started
            if event == "connection.start_tls.complete":
                stream = info["return_value"]
                try:
                    if peer_stream is not None:
                        raise NearAttestationDenied("near_attestation_connection_rebound")
                    digest = attestation_peer_spki(stream)
                    if not compare_digest(self._expected_spki, digest):
                        raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
                    peer_stream = stream
                    self.last_observed_spki = digest
                except BaseException:
                    await stream.aclose()
                    raise
            elif event == "http11.send_request_headers.started":
                if peer_stream is None or headers_started:
                    if peer_stream is not None:
                        await peer_stream.aclose()
                    raise NearAttestationDenied("near_attestation_connection_rebound")
                headers_started = True

        outgoing = httpx.Request(
            request.method,
            request.url,
            headers=outgoing_headers,
            content=body,
            extensions={"timeout": dict(request.extensions.get("timeout", {})), "trace": trace},
        )
        return await super().handle_async_request(outgoing)

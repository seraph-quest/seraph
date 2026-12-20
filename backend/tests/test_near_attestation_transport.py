"""Verify the pre-write gate over a real local TLS connection."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from hashlib import sha256
from ipaddress import ip_address
import ssl

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.x509.oid import NameOID

from src.model_fabric import near_attestation_transport
from src.model_fabric.near_attestation_policy import (
    AttestedNearRecipient,
    NearAttestationDenied,
    NearPreparedWrite,
)


MODEL = "fixture/model"
MODEL_KEY = b"x" * 32
CLIENT_KEY = b"c" * 32
FIXTURE_BEARER = "offline-fixture-key"
APPROVED_BODY_DIGEST = sha256(b"approved local fixture").digest()
WIRE_BODY = b'{"model":"fixture/model","encrypted_request":"DEADBEEF"}'


@pytest.fixture
def tls_contexts(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    identity = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-only loopback")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(identity)
        .issuer_name(identity)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(datetime(2020, 1, 1, tzinfo=timezone.utc))
        .not_valid_after(datetime(2099, 1, 1, tzinfo=timezone.utc))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, SHA256())
    )
    certificate_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    certificate_path.write_bytes(cert_pem)
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(certificate_path, key_path)
    client_tls = ssl.create_default_context(cadata=cert_pem.decode("ascii"))
    spki = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return server_tls, client_tls, sha256(spki).digest()


@asynccontextmanager
async def local_tls_server(server_tls):
    loop = asyncio.get_running_loop()
    received = loop.create_future()

    class CaptureHttp(asyncio.Protocol):
        def connection_made(self, transport):
            self.connection = transport
            self.received = bytearray()

        def data_received(self, data):
            # Capture plaintext immediately so a later reset cannot hide
            # HTTP bytes already observed by the receiving application.
            self.received.extend(data)
            head_end = self.received.find(b"\r\n\r\n")
            if head_end >= 0 and len(self.received) >= head_end + 4 + len(WIRE_BODY):
                self.connection.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
                self.connection.close()

        def connection_lost(self, _error):
            received.set_result(bytes(self.received))

    async with await loop.create_server(CaptureHttp, "127.0.0.1", 0, ssl=server_tls) as server:
        port = server.sockets[0].getsockname()[1]
        yield f"https://127.0.0.1:{port}/v1", received


def write_plan(spki, *, credential=None):
    return near_attestation_transport.NearWritePlan(
        NearPreparedWrite(
            operation_id="attempt",
            profile_hash="profile",
            path="/chat/completions",
            recipient=AttestedNearRecipient(model=MODEL, gateway_spki=spki, model_key=MODEL_KEY),
            approved_body_sha256=APPROVED_BODY_DIGEST,
            wire_body_sha256=sha256(WIRE_BODY).digest(),
        ),
        near_attestation_transport.NearV4WriteHeaders(
            client_key=CLIENT_KEY,
            credential_sha256=None if credential is None else sha256(credential.encode("ascii")).digest(),
        ),
    )


def transport_for(plan, authorize_write, client_tls, *, get_bearer_credential=None):
    return near_attestation_transport.NearAttestedWriteTransport(
        plan=plan,
        operation_id="attempt",
        profile_hash="profile",
        approved_body_sha256=APPROVED_BODY_DIGEST,
        authorize_write=authorize_write,
        get_bearer_credential=get_bearer_credential,
        verify=client_tls,
    )


def wire_headers():
    return {
        "content-type": "application/json",
        "x-no-aliasing": "true",
        "x-signing-algo": "ed25519",
        "x-model-pub-key": MODEL_KEY.hex(),
        "x-client-pub-key": CLIENT_KEY.hex(),
        "x-encryption-version": "4",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("use_right_pin", "allow", "body", "headers", "code", "approvals"),
    [
        (False, True, WIRE_BODY, {}, "near_attestation_gateway_peer_mismatch", []),
        (True, False, WIRE_BODY, {}, "near_attestation_write_not_authorized", ["checked"]),
        (True, True, WIRE_BODY + b" ", {}, "near_attestation_wire_body_mismatch", []),
        (True, True, WIRE_BODY, {"x-model-pub-key": "ab" * 32}, "near_attestation_model_key_mismatch", []),
    ],
)
async def test_refused_connection_receives_zero_http_bytes(
    tls_contexts, monkeypatch, use_right_pin, allow, body, headers, code, approvals
):
    server_tls, client_tls, spki = tls_contexts
    approval_calls = []

    async def authorize():
        approval_calls.append("checked")
        return allow

    async with local_tls_server(server_tls) as (origin, received):
        monkeypatch.setattr(near_attestation_transport, "NEAR_API_BASE", origin)
        plan = write_plan(spki if use_right_pin else b"!" * 32)
        transport = transport_for(plan, authorize, client_tls)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            with pytest.raises(NearAttestationDenied) as exc_info:
                await client.post(origin + "/chat/completions", content=body, headers=wire_headers() | headers)
            assert exc_info.value.code == code
            with pytest.raises(NearAttestationDenied, match="near_attestation_write_already_used"):
                await client.post(origin + "/chat/completions", content=WIRE_BODY, headers=wire_headers())
        assert await asyncio.wait_for(received, timeout=5) == b""
    assert approval_calls == approvals


@pytest.mark.asyncio
async def test_approved_plan_only_sends_its_exact_request_once(tls_contexts, monkeypatch):
    server_tls, client_tls, spki = tls_contexts
    approval_calls = []

    async def authorize():
        approval_calls.append("checked")
        return True

    async with local_tls_server(server_tls) as (origin, received):
        monkeypatch.setattr(near_attestation_transport, "NEAR_API_BASE", origin)
        plan = write_plan(spki, credential=FIXTURE_BEARER)
        transport = transport_for(plan, authorize, client_tls, get_bearer_credential=lambda: FIXTURE_BEARER)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            response = await client.post(origin + "/chat/completions", content=WIRE_BODY, headers=wire_headers())
            assert response.content == b"{}"
            with pytest.raises(NearAttestationDenied, match="near_attestation_write_already_used"):
                await client.post(origin + "/chat/completions", content=WIRE_BODY, headers=wire_headers())
        async with httpx.AsyncClient(transport=transport_for(plan, authorize, client_tls)) as fresh_client:
            with pytest.raises(NearAttestationDenied, match="near_attestation_write_already_used"):
                await fresh_client.post(origin + "/chat/completions", content=WIRE_BODY, headers=wire_headers())
        raw = await asyncio.wait_for(received, timeout=5)
        assert raw.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
        assert raw.endswith(b"\r\n\r\n" + WIRE_BODY)
        headers = raw.split(b"\r\n\r\n", 1)[0].lower().split(b"\r\n")
        assert b"authorization: bearer " + FIXTURE_BEARER.encode() in headers
        assert b"accept-encoding: identity" in headers
        assert b"x-client-pub-key: " + CLIENT_KEY.hex().encode() in headers
        assert not any(header.startswith(b"user-agent:") for header in headers)
    assert approval_calls == ["checked"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "extra_headers", "code"),
    [
        ("/v1/chat/completions?unexpected=1", {}, "near_attestation_write_route_invalid"),
        ("/v1/embeddings", {}, "near_attestation_write_route_invalid"),
        ("/v1/chat/completions", {"host": "other.invalid"}, "near_attestation_write_headers_invalid"),
        ("https://127.0.0.2:1/v1/chat/completions", {}, "near_attestation_write_route_invalid"),
    ],
)
async def test_origin_endpoint_and_host_header_are_exact(tls_contexts, monkeypatch, target, extra_headers, code):
    _, client_tls, spki = tls_contexts

    async def authorize():
        raise AssertionError("Invalid request reached the operation approval hook")

    test_origin = "https://127.0.0.1:1"
    monkeypatch.setattr(near_attestation_transport, "NEAR_API_BASE", test_origin + "/v1")
    transport = transport_for(write_plan(spki), authorize, client_tls)
    async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
        with pytest.raises(NearAttestationDenied) as exc_info:
            await client.post(
                test_origin + target if target.startswith("/") else target,
                content=WIRE_BODY,
                headers=wire_headers() | extra_headers,
            )
        assert exc_info.value.code == code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replace_headers", "add_headers", "credential", "body", "code"),
    [
        ({}, [("authorization", "Bearer supplied-by-caller")], FIXTURE_BEARER, WIRE_BODY, "write_headers_invalid"),
        ({}, [("proxy-authorization", "Basic caller-value")], FIXTURE_BEARER, WIRE_BODY, "write_headers_invalid"),
        ({}, [("x-encrypt-all-fields", "true")], FIXTURE_BEARER, WIRE_BODY, "write_headers_invalid"),
        ({}, [("X-MODEL-PUB-KEY", MODEL_KEY.hex())], FIXTURE_BEARER, WIRE_BODY, "write_headers_invalid"),
        ({"x-client-pub-key": "ab" * 32}, [], FIXTURE_BEARER, WIRE_BODY, "client_key_mismatch"),
        ({"x-encryption-version": "3"}, [], FIXTURE_BEARER, WIRE_BODY, "write_headers_invalid"),
        ({}, [], "rotated-fixture-key", WIRE_BODY, "credential_binding_mismatch"),
        ({}, [], "bad\r\ncredential", WIRE_BODY, "credential_binding_mismatch"),
        ({}, [], FIXTURE_BEARER, WIRE_BODY[:-1] + b',"messages":[]}', "wire_body_invalid"),
    ],
)
async def test_unbound_headers_and_credentials_fail_before_connection(
    tls_contexts, monkeypatch, replace_headers, add_headers, credential, body, code
):
    server_tls, client_tls, spki = tls_contexts

    async def forbid_request(*_args):
        raise AssertionError("Invalid request reached the underlying transport or approval callback")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid_request)
    async with local_tls_server(server_tls) as (origin, received):
        monkeypatch.setattr(near_attestation_transport, "NEAR_API_BASE", origin)
        plan = write_plan(spki, credential=FIXTURE_BEARER)
        transport = transport_for(plan, forbid_request, client_tls, get_bearer_credential=lambda: credential)
        headers = list((wire_headers() | replace_headers).items()) + add_headers
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            with pytest.raises(NearAttestationDenied) as exc_info:
                await client.post(origin + "/chat/completions", content=body, headers=headers)
            assert exc_info.value.code == f"near_attestation_{code}"
        assert not received.done()


@pytest.mark.asyncio
async def test_pinned_gateway_transport_sends_zero_http_bytes_on_spki_mismatch(tls_contexts):
    server_tls, client_tls, spki = tls_contexts
    async with local_tls_server(server_tls) as (origin, received):
        transport = near_attestation_transport.NearPinnedGatewayTransport(
            expected_spki=b"!" * 32,
            verify=client_tls,
        )
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            with pytest.raises(NearAttestationDenied, match="near_attestation_gateway_peer_mismatch"):
                await client.post(origin + "/chat/completions", content=WIRE_BODY)
        assert await asyncio.wait_for(received, timeout=5) == b""

    async with local_tls_server(server_tls) as (origin, received):
        transport = near_attestation_transport.NearPinnedGatewayTransport(
            expected_spki=spki,
            verify=client_tls,
        )
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            response = await client.post(origin + "/chat/completions", content=WIRE_BODY)
            assert response.status_code == 200
            assert transport.last_observed_spki == spki
        assert WIRE_BODY in await asyncio.wait_for(received, timeout=5)

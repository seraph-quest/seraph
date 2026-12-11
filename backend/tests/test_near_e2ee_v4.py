"""Seraph's approval and response boundary with an injected SDK test double."""

from dataclasses import dataclass
from hashlib import sha256
import json

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.model_fabric import near_e2ee_v4
from src.model_fabric.near_attestation_policy import AttestedNearRecipient, NearAttestationDenied


MODEL = "fixture/model"
MODEL_KEY = b"m" * 32
CLIENT_KEY = b"c" * 32
PLAINTEXT = b'{"model":"fixture/model","input":"test prompt"}'
RESPONSE = b'{"encrypted_response":"abcd"}'


@dataclass
class _SdkDouble:
    wire_model: str = MODEL
    header_model_key: bytes = MODEL_KEY
    expected_model_key: bytes = MODEL_KEY
    response_model: str = MODEL
    response_id: str | None = None
    fail_authentication: bool = False

    async def prepare(self, request, model_key):
        assert model_key == self.expected_model_key
        assert request.content == PLAINTEXT
        assert "authorization" not in request.headers
        wire = httpx.Request("POST", request.url, json={
            "model": self.wire_model,
            "encrypted_request": "deadbeef",
        }, headers={
            "x-model-pub-key": self.header_model_key.hex(),
            "x-client-pub-key": CLIENT_KEY.hex(),
            "x-signing-algo": "ed25519",
            "x-encryption-version": "4",
            "x-no-aliasing": "true",
        })
        return _SdkResult(wire, self.decrypt)

    async def decrypt(self, response):
        assert response.content == RESPONSE
        if self.fail_authentication:
            raise ValueError("private details from verifier")
        payload = {"model": self.response_model, "data": [1]}
        if self.response_id is not None:
            payload["id"] = self.response_id
        return httpx.Response(200, json=payload)


@dataclass(frozen=True)
class _SdkResult:
    request: httpx.Request
    decrypt_response: object


async def prepare(sdk, **overrides):
    kwargs = {
        "plaintext": PLAINTEXT,
        "approved_sha256": sha256(PLAINTEXT).digest(),
        "operation_id": "attempt",
        "profile_hash": "profile",
        "path": "/embeddings",
        "recipient": AttestedNearRecipient(MODEL, b"s" * 32, MODEL_KEY),
        "credential_sha256": None,
        "prepare_sdk": sdk.prepare,
    }
    return await near_e2ee_v4.prepare_near_v4_write(**(kwargs | overrides))


async def open_response(prepared, response=RESPONSE, **overrides):
    kwargs = {"content_type": "application/json", "status_code": 200, "byte_limit": 1024}
    return await prepared.open_response(response, **(kwargs | overrides))


@pytest.mark.asyncio
async def test_exact_approved_plaintext_encrypted_and_response_consumed_once():
    prepared = await prepare(_SdkDouble())
    write, headers = prepared.write_plan.claim()
    assert write.approved_body_sha256 == sha256(PLAINTEXT).digest()
    assert write.wire_body_sha256 == sha256(prepared.request.content).digest()
    assert headers.client_key == CLIENT_KEY
    assert b"test prompt" not in prepared.request.content
    assert await open_response(prepared) == {"model": MODEL, "data": [1]}
    with pytest.raises(NearAttestationDenied, match="near_e2ee_response_already_used"):
        await open_response(prepared)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wire_body", "code"),
    [
        (PLAINTEXT + b" ", "near_e2ee_plaintext_encoding_mismatch"),
        (b'{"model":"other","input":"test prompt"}', "near_e2ee_request_binding_invalid"),
        (b'{"model":"fixture/model","stream":true}', "near_e2ee_request_binding_invalid"),
        (b'{"model":"other","model":"fixture/model"}', "near_e2ee_request_invalid"),
    ],
)
async def test_invalid_or_noncanonical_plaintext_is_refused_before_codec(wire_body, code):
    with pytest.raises(NearAttestationDenied, match=code):
        await prepare(_SdkDouble(), plaintext=wire_body, approved_sha256=sha256(wire_body).digest())


@pytest.mark.asyncio
async def test_mismatched_approval_digest_refused():
    with pytest.raises(NearAttestationDenied, match="near_attestation_approved_body_mismatch"):
        await prepare(_SdkDouble(), approved_sha256=sha256(b"other body").digest())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sdk", "code"),
    [
        (_SdkDouble(wire_model="other"), "near_e2ee_codec_envelope_invalid"),
        (_SdkDouble(header_model_key=b"x" * 32), "near_e2ee_codec_recipient_mismatch"),
    ],
)
async def test_invalid_envelope_or_routing_key_refused(sdk, code):
    with pytest.raises(NearAttestationDenied, match=code):
        await prepare(sdk)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sdk", "response", "overrides", "code"),
    [
        (_SdkDouble(), RESPONSE, {"status_code": 502}, "near_e2ee_response_invalid"),
        (_SdkDouble(), RESPONSE, {"content_type": "text/event-stream"}, "near_e2ee_response_invalid"),
        (_SdkDouble(), RESPONSE, {"byte_limit": 1}, "near_e2ee_response_size_invalid"),
        (_SdkDouble(), b'{"encrypted_response":"abcd","encrypted_response":"efab"}', {}, "near_e2ee_response_invalid"),
        (_SdkDouble(fail_authentication=True), RESPONSE, {}, "near_e2ee_response_authentication_failed"),
        (_SdkDouble(response_model="other"), RESPONSE, {}, "near_e2ee_response_model_mismatch"),
    ],
)
async def test_response_refusal_never_returns_output_and_spends_decoder(sdk, response, overrides, code):
    prepared = await prepare(sdk)
    with pytest.raises(NearAttestationDenied, match=code):
        await open_response(prepared, response, **overrides)
    with pytest.raises(NearAttestationDenied, match="near_e2ee_response_already_used"):
        await open_response(prepared)


@pytest.mark.parametrize(
    ("tamper", "failure"),
    [
        (None, None),
        ("request", "near_attestation_signature_body_mismatch"),
        ("response", "near_attestation_signature_body_mismatch"),
        ("signer", "near_attestation_signature_signer_mismatch"),
        ("forged", "near_attestation_signature_invalid"),
        ("gateway", "near_attestation_signature_provenance_invalid"),
        ("untyped", "near_attestation_signature_provenance_invalid"),
        ("duplicate", "near_attestation_signature_invalid"),
        ("bad-id", "near_attestation_signature_completion_id_invalid"),
    ],
)
async def test_chat_requires_the_selected_signers_exact_wire_receipt(tamper, failure):
    private = Ed25519PrivateKey.generate()
    model_key = private.public_key().public_bytes_raw()
    completion_id = "../foreign" if tamper == "bad-id" else "chat-fixture"
    sdk = _SdkDouble(header_model_key=model_key, expected_model_key=model_key, response_id=completion_id)
    prepared = await prepare(sdk, path="/chat/completions",
        recipient=AttestedNearRecipient(MODEL, b"s" * 32, model_key))
    signed_request = prepared.request.content + (b" " if tamper == "request" else b"")
    signed_response = RESPONSE + (b" " if tamper == "response" else b"")
    message = f"{MODEL}:{sha256(signed_request).hexdigest()}:{sha256(signed_response).hexdigest()}"
    receipt = {
        "text": message,
        "signature": private.sign(message.encode()).hex() if tamper != "forged" else "00" * 64,
        "signing_address": model_key.hex() if tamper != "signer" else "00" * 32,
        "signing_algo": "ed25519",
        "signature_kind": "gateway" if tamper == "gateway" else "provider_tee",
    }
    if tamper == "untyped":
        del receipt["signature_kind"]
    encoded = json.dumps(receipt).encode()
    if tamper == "duplicate":
        encoded = encoded[:-1] + b', "text": "duplicate"}'

    async def read_receipt(completion_id):
        assert completion_id == "chat-fixture"
        return encoded

    async def open_signed():
        return await prepared.open_signed_completion(RESPONSE, status_code=200,
            content_type="application/json", byte_limit=1024, read_receipt=read_receipt)

    if failure:
        with pytest.raises(NearAttestationDenied, match=failure):
            await open_signed()
    else:
        assert await open_signed() == {"model": MODEL, "data": [1], "id": "chat-fixture"}
    with pytest.raises(NearAttestationDenied, match="near_e2ee_response_already_used"):
        await open_signed()


@pytest.mark.asyncio
async def test_unsupported_sdk_version_refused_without_loading(monkeypatch):
    monkeypatch.setattr(near_e2ee_v4, "version", lambda _package: "0.2.0")

    def unexpected_import(_package):
        raise AssertionError("Unsupported SDK was loaded")

    monkeypatch.setattr(near_e2ee_v4, "import_module", unexpected_import)
    with pytest.raises(NearAttestationDenied, match="near_e2ee_sdk_version_unsupported"):
        await prepare(_SdkDouble(), prepare_sdk=near_e2ee_v4.prepare_pinned_sdk_v4)

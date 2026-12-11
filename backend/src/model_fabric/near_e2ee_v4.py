"""Seraph's offline wrapper around pinned NEAR Ed25519 v4 codec primitives.

The composition owner must supply the public codec from the reviewed SDK
revision. There is no implicit import, provider fallback or network call.
Only nonstreaming JSON has a readback contract in this checkpoint.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import aclosing
from hashlib import sha256
from hmac import compare_digest
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
import json
import re
from threading import Lock
from typing import Literal, Protocol

import httpx

from .near_attestation_policy import AttestedNearRecipient, NearAttestationDenied, NearPreparedWrite
from .near_attestation_transport import NearV4WriteHeaders, NearWritePlan
from .near_attested_signature import verify_near_completion_signature
from .near_client import NEAR_API_BASE, strict_json_object


_REPLY_KEY = re.compile(r"[0-9a-f]{64}")
_V4_CIPHERTEXT = re.compile(r"[0-9a-fA-F]+")
_COMPLETION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


class PreparedSdkV4(Protocol):
    @property
    def request(self) -> httpx.Request: ...

    @property
    def decrypt_response(self) -> Callable[[httpx.Response], Awaitable[httpx.Response]]: ...


# The adapter binds an Ed25519 E2eeModelKey from this key and invokes the
# reviewed SDK's public prepare_e2ee_v4_request API.
PrepareSdkV4 = Callable[[httpx.Request, bytes], Awaitable[PreparedSdkV4]]


async def prepare_pinned_sdk_v4(request: httpx.Request, model_key: bytes) -> PreparedSdkV4:
    """Call the approved SDK only after the composition owner selects it."""
    try:
        if version("nearai-inference-sdk") != "0.4.0":
            raise NearAttestationDenied("near_e2ee_sdk_version_unsupported")
        sdk = import_module("nearai_inference_sdk")
    except (PackageNotFoundError, ImportError):
        raise NearAttestationDenied("near_e2ee_sdk_unavailable") from None
    return await sdk.prepare_e2ee_v4_request(
        request, sdk.E2eeModelKey(signing_algo="ed25519", public_key=model_key.hex())
    )


class PreparedNearV4:
    """The encrypted request and its request-scoped response decoder."""

    def __init__(
        self,
        request: httpx.Request,
        write_plan: NearWritePlan,
        recipient: AttestedNearRecipient,
        decrypt_response: Callable[[httpx.Response], Awaitable[httpx.Response]],
    ) -> None:
        self.request = request
        self.write_plan = write_plan
        self._recipient = recipient
        self._decrypt_response = decrypt_response
        self._response_lock = Lock()
        self._response_used = False

    async def open_response(
        self, wire_body: bytes, *, status_code: int, content_type: str, byte_limit: int
    ) -> dict[str, object]:
        """Verify one bounded raw JSON response. A failed response also spends this decoder."""
        self._claim_response()
        return await self._decode_response(
            wire_body, status_code=status_code, content_type=content_type, byte_limit=byte_limit
        )

    async def open_signed_completion(
        self, wire_body: bytes, *, status_code: int, content_type: str, byte_limit: int,
        read_receipt: Callable[[str], Awaitable[bytes]],
    ) -> dict[str, object]:
        """Only release decoded Chat output after the exact model receipt and v4 response both verify."""
        self._claim_response()
        if self.request.url.path != "/v1/chat/completions":
            raise NearAttestationDenied("near_attestation_signed_completion_invalid")
        # The provider completion ID is inside the authenticated envelope.
        # Decrypt privately to obtain it, then verify the detached receipt
        # for the original wire bodies before releasing any decoded fields.
        decoded = await self._decode_response(
            wire_body, status_code=status_code, content_type=content_type, byte_limit=byte_limit
        )
        completion_id = decoded.get("id")
        if not isinstance(completion_id, str) or _COMPLETION_ID.fullmatch(completion_id) is None:
            raise NearAttestationDenied("near_attestation_signature_completion_id_invalid")
        receipt = await read_receipt(completion_id)
        verify_near_completion_signature(
            receipt=receipt, wire_request=self.request.content, wire_response=wire_body, recipient=self._recipient
        )
        return decoded

    def _claim_response(self) -> None:
        with self._response_lock:
            if self._response_used:
                raise NearAttestationDenied("near_e2ee_response_already_used")
            self._response_used = True

    async def _decode_response(
        self, wire_body: bytes, *, status_code: int, content_type: str, byte_limit: int
    ) -> dict[str, object]:
        if status_code != 200 or content_type.split(";", 1)[0].strip().lower() != "application/json":
            raise NearAttestationDenied("near_e2ee_response_invalid")
        if not 0 < len(wire_body) <= byte_limit:
            raise NearAttestationDenied("near_e2ee_response_size_invalid")
        outer = _json_object(wire_body, error="near_e2ee_response_invalid")
        encrypted = outer.get("encrypted_response")
        if not isinstance(encrypted, str) or len(encrypted) % 2 or not _V4_CIPHERTEXT.fullmatch(encrypted):
            raise NearAttestationDenied("near_e2ee_response_invalid")
        # The pinned SDK decrypts with the retained request nonce, endpoint,
        # reply key, request-derived secret and authenticated frame kind.
        # Supply the exact original bytes to its closure.
        envelope = httpx.Response(200, headers={"content-type": content_type}, content=wire_body)
        try:
            decrypted = await self._decrypt_response(envelope)
            async with aclosing(decrypted):
                inner = _json_object(await decrypted.aread(), error="near_e2ee_response_invalid")
        except Exception:
            raise NearAttestationDenied("near_e2ee_response_authentication_failed") from None
        finally:
            await envelope.aclose()
        if inner.get("model") != self._recipient.model:
            raise NearAttestationDenied("near_e2ee_response_model_mismatch")
        return inner


async def prepare_near_v4_write(
    *,
    plaintext: bytes,
    approved_sha256: bytes,
    operation_id: str,
    profile_hash: str,
    path: Literal["/chat/completions", "/embeddings"],
    recipient: AttestedNearRecipient,
    credential_sha256: bytes | None,
    prepare_sdk: PrepareSdkV4,
) -> PreparedNearV4:
    """Pass the byte-exact approved JSON through the pinned codec."""
    if (
        path not in ("/chat/completions", "/embeddings")
        or not operation_id
        or not profile_hash
        or not recipient.model
        or len(recipient.model_key) != 32
        or len(recipient.gateway_spki) != 32
    ):
        raise NearAttestationDenied("near_e2ee_request_binding_invalid")
    if not compare_digest(sha256(plaintext).digest(), approved_sha256):
        raise NearAttestationDenied("near_attestation_approved_body_mismatch")
    body = _json_object(plaintext, error="near_e2ee_request_invalid")
    if body.get("model") != recipient.model or (
        "stream" in body and (path != "/chat/completions" or body["stream"] is not False)
    ):
        raise NearAttestationDenied("near_e2ee_request_binding_invalid")
    # Upstream decodes and re-encodes this inner JSON. Do not equate approval
    # of noncanonical bytes with the compact ASCII encoding it encrypts.
    sdk_encoding = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    if sdk_encoding != plaintext:
        raise NearAttestationDenied("near_e2ee_plaintext_encoding_mismatch")
    target = httpx.URL(NEAR_API_BASE + path)
    request = httpx.Request("POST", target, headers={"content-type": "application/json"}, content=plaintext)
    try:
        sdk_result = await prepare_sdk(request, recipient.model_key)
        wire = sdk_result.request
        wire_body = wire.content
    except NearAttestationDenied:
        raise
    except Exception:
        raise NearAttestationDenied("near_e2ee_codec_preparation_failed") from None
    reply_keys = wire.headers.get_list("x-client-pub-key")
    if (
        wire.url != target or wire.method != "POST"
        or wire.headers.get_list("x-encryption-version") != ["4"]
        or wire.headers.get_list("x-signing-algo") != ["ed25519"]
        or wire.headers.get_list("x-no-aliasing") != ["true"]
        or wire.headers.get_list("x-model-pub-key") != [recipient.model_key.hex()]
        or len(reply_keys) != 1
        or not _REPLY_KEY.fullmatch(reply_keys[0])
    ):
        raise NearAttestationDenied("near_e2ee_codec_recipient_mismatch")
    envelope = _json_object(wire_body, error="near_e2ee_codec_envelope_invalid")
    ciphertext = envelope.get("encrypted_request")
    permitted = {"model", "encrypted_request", "stream"} if path == "/chat/completions" else {
        "model", "encrypted_request"
    }
    if (
        not set(envelope) <= permitted
        or envelope.get("model") != recipient.model
        or envelope.get("stream", False) is not False
        or not isinstance(ciphertext, str)
        or len(ciphertext) % 2
        or not _V4_CIPHERTEXT.fullmatch(ciphertext)
    ):
        raise NearAttestationDenied("near_e2ee_codec_envelope_invalid")
    prepared_write = NearPreparedWrite(
        operation_id=operation_id,
        profile_hash=profile_hash,
        path=path,
        recipient=recipient,
        approved_body_sha256=approved_sha256,
        wire_body_sha256=sha256(wire_body).digest(),
    )
    headers = NearV4WriteHeaders(bytes.fromhex(reply_keys[0]), credential_sha256)
    return PreparedNearV4(
        wire, NearWritePlan(prepared_write, headers), recipient, sdk_result.decrypt_response
    )


def _json_object(raw: bytes, *, error: str) -> dict[str, object]:
    try:
        value = strict_json_object(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise NearAttestationDenied(error) from None
    if not isinstance(value, dict):
        raise NearAttestationDenied(error)
    return value

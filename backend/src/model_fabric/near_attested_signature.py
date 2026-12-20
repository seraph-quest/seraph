"""Verify detached provider receipts over exact NEAR completion bytes."""

from __future__ import annotations

from hashlib import sha256
from hmac import compare_digest
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .near_attestation_policy import (
    AttestedNearRecipient,
    NearAttestationDenied,
    invalidate_near_attestation_cache,
)
from .near_client import strict_json_object


_SIGNER_HEX = re.compile(r"(?:0x)?[0-9a-fA-F]{64}")
_SIGNATURE_HEX = re.compile(r"(?:0x)?[0-9a-fA-F]{128}")
_RECEIPT_BYTE_LIMIT = 8192


def build_near_signature_message(model: str, wire_request: bytes, wire_response: bytes) -> str:
    """Canonical NEAR detached receipt message binding model and exact wire bytes."""
    return f"{model}:{sha256(wire_request).hexdigest()}:{sha256(wire_response).hexdigest()}"


def verify_near_completion_signature(
    *,
    receipt: bytes,
    wire_request: bytes,
    wire_response: bytes,
    recipient: AttestedNearRecipient,
    slot_name: str | None = None,
    model: str | None = None,
) -> None:
    """Require the selected Ed25519 model's receipt for both original wire bodies.

    NEAR's gateway signs a different message with a different trust boundary.
    Historical untyped receipts cannot establish the model signer.
    """
    if not 0 < len(receipt) <= _RECEIPT_BYTE_LIMIT:
        raise NearAttestationDenied("near_attestation_signature_invalid")
    try:
        fields = strict_json_object(receipt)
    except (ValueError, UnicodeError, RecursionError):
        raise NearAttestationDenied("near_attestation_signature_invalid") from None
    if not isinstance(fields, dict) or fields.get("signature_kind") != "provider_tee":
        raise NearAttestationDenied("near_attestation_signature_provenance_invalid")
    key = fields.get("signing_address")
    if (
        fields.get("signing_algo") != "ed25519"
        or not isinstance(key, str)
        or _SIGNER_HEX.fullmatch(key) is None
        or not compare_digest(bytes.fromhex(key.removeprefix("0x")), recipient.model_key)
    ):
        invalidate_near_attestation_cache(slot_name=slot_name, model=model)
        raise NearAttestationDenied("near_attestation_signature_signer_mismatch")
    expected = build_near_signature_message(recipient.model, wire_request, wire_response)
    if fields.get("text") != expected:
        raise NearAttestationDenied("near_attestation_signature_body_mismatch")
    signature = fields.get("signature")
    if not isinstance(signature, str) or _SIGNATURE_HEX.fullmatch(signature) is None:
        raise NearAttestationDenied("near_attestation_signature_invalid")
    try:
        verifier = Ed25519PublicKey.from_public_bytes(recipient.model_key)
        verifier.verify(bytes.fromhex(signature.removeprefix("0x")), expected.encode("utf-8"))
    except (ValueError, InvalidSignature):
        raise NearAttestationDenied("near_attestation_signature_invalid") from None

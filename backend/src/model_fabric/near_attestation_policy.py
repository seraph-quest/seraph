"""Local NEAR evidence binding for the proposed ADR-042.

The inputs come from a cryptographic verifier, never from untrusted JSON
decoded directly. These checks do not send a request or admit an inference
operation. The owning transport must prove the quoted model key is the
recipient before it can dispatch.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from typing import Literal


@dataclass(frozen=True)
class VerifiedTdxReport:
    """TDX fields returned after local Intel quote verification."""

    report_data: bytes
    mr_config_id: bytes
    tcb_status: str
    debug_enabled: bool


@dataclass(frozen=True)
class VerifiedGpuVerdict:
    """Claims from an NVIDIA verdict after signature and issuer verification."""

    nonce: bytes
    overall_passed: bool


class NearAttestationDenied(ValueError):
    """Stable content-free failure code for the eventual operator projection."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class AttestedNearRecipient:
    """Recipient identified by a successfully verified gateway and model."""

    model: str
    gateway_spki: bytes
    model_key: bytes


@dataclass(frozen=True)
class NearPreparedWrite:
    """Per-operation write prepared by the reviewed model-key transport.

    The transport adapter has to establish the mapping from the approved
    plaintext to these wire bytes. A checksum on ciphertext cannot prove the
    mapping. No raw plaintext, ciphertext or bearer credential is retained
    by this local handoff.
    """

    operation_id: str
    profile_hash: str
    path: Literal["/chat/completions", "/embeddings"]
    recipient: AttestedNearRecipient
    approved_body_sha256: bytes
    wire_body_sha256: bytes


def check_prepared_near_write(
    prepared: NearPreparedWrite,
    *,
    operation_id: str,
    profile_hash: str,
    path: str,
    model: str,
    no_aliasing: bool,
    approved_body_sha256: bytes,
    wire_body: bytes,
    routing_key: bytes,
    observed_gateway_spki: bytes,
) -> None:
    """Reject a changed operation, identity or body before any HTTP write."""
    if path not in ("/chat/completions", "/embeddings") or no_aliasing is not True:
        raise NearAttestationDenied("near_attestation_write_route_invalid")
    if (
        not operation_id
        or not profile_hash
        or not model
        or (operation_id, profile_hash, path, model)
        != (prepared.operation_id, prepared.profile_hash, prepared.path, prepared.recipient.model)
    ):
        raise NearAttestationDenied("near_attestation_write_binding_mismatch")
    if len(observed_gateway_spki) != 32 or not compare_digest(
        prepared.recipient.gateway_spki, observed_gateway_spki
    ):
        raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
    if len(routing_key) != 32 or not compare_digest(prepared.recipient.model_key, routing_key):
        raise NearAttestationDenied("near_attestation_model_key_mismatch")
    if len(approved_body_sha256) != 32 or not compare_digest(
        prepared.approved_body_sha256, approved_body_sha256
    ):
        raise NearAttestationDenied("near_attestation_approved_body_mismatch")
    if not compare_digest(prepared.wire_body_sha256, sha256(wire_body).digest()):
        raise NearAttestationDenied("near_attestation_wire_body_mismatch")


def _check_quote(
    quote: VerifiedTdxReport,
    nonce: bytes,
    compose: bytes,
    expected_signer_binding: bytes,
) -> None:
    if quote.tcb_status != "UpToDate":
        raise NearAttestationDenied("near_attestation_tcb_rejected")
    if quote.debug_enabled is not False:
        raise NearAttestationDenied("near_attestation_debug_quote")
    if len(nonce) != 32 or len(quote.report_data) != 64:
        raise NearAttestationDenied("near_attestation_report_data_invalid")
    if not compare_digest(quote.report_data[32:], nonce):
        raise NearAttestationDenied("near_attestation_nonce_mismatch")
    if not compare_digest(quote.report_data[:32], expected_signer_binding):
        raise NearAttestationDenied("near_attestation_signer_mismatch")
    if len(quote.mr_config_id) != 48 or quote.mr_config_id[0] != 1 or not compose:
        raise NearAttestationDenied("near_attestation_measurement_invalid")
    if not compare_digest(quote.mr_config_id[1:33], sha256(compose).digest()):
        raise NearAttestationDenied("near_attestation_compose_mismatch")


def check_gateway_binding(
    quote: VerifiedTdxReport,
    *,
    nonce: bytes,
    compose: bytes,
    signer: bytes,
    observed_spki: bytes,
    reported_spki: bytes,
) -> None:
    """Check the Ed25519 gateway's signed binding to the observed TLS SPKI."""
    if len(signer) != 32:
        raise NearAttestationDenied("near_attestation_signer_invalid")
    if (len(reported_spki) != 32 or len(observed_spki) != 32
            or not compare_digest(reported_spki, observed_spki)):
        raise NearAttestationDenied("near_attestation_gateway_peer_mismatch")
    _check_quote(quote, nonce, compose, sha256(signer + reported_spki).digest())


def check_model_binding(
    quote: VerifiedTdxReport,
    gpu: VerifiedGpuVerdict,
    *,
    nonce: bytes,
    compose: bytes,
    expected_model: str,
    reported_model: str,
    signer: bytes,
    routing_key: bytes,
    layout: Literal["signer", "signer_spki"],
    reported_backend_spki: bytes | None = None,
) -> None:
    """Check the Ed25519 model key, requested identity and GPU challenge.

    The request selects the report layout before fetching the evidence. A
    signed backend SPKI value does not establish that Seraph inspected a
    connection to that backend.
    """
    if not expected_model or expected_model != reported_model:
        raise NearAttestationDenied("near_attestation_model_mismatch")
    if len(signer) != 32 or len(routing_key) != 32:
        raise NearAttestationDenied("near_attestation_signer_invalid")
    if not compare_digest(routing_key, signer):
        raise NearAttestationDenied("near_attestation_model_key_mismatch")
    if layout == "signer" and reported_backend_spki is None:
        signer_binding = signer
    elif layout == "signer_spki" and reported_backend_spki is not None and len(reported_backend_spki) == 32:
        signer_binding = sha256(signer + reported_backend_spki).digest()
    else:
        raise NearAttestationDenied("near_attestation_report_layout_mismatch")
    _check_quote(quote, nonce, compose, signer_binding)
    if gpu.overall_passed is not True:
        raise NearAttestationDenied("near_attestation_gpu_rejected")
    if not compare_digest(gpu.nonce, nonce):
        raise NearAttestationDenied("near_attestation_gpu_nonce_mismatch")

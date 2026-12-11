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

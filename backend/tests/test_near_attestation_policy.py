"""Attestation policy tests exercise signed-field decisions without network.

The local quote and JWT cryptography was exercised separately by the archived
replay documented in ADR-042. These field cases deliberately mutate the typed
outputs of those verifiers, rather than representing fabricated signatures as
genuine upstream fixtures.
"""

from dataclasses import replace
from hashlib import sha256

import pytest

from src.model_fabric.near_attestation_policy import (
    AttestedNearRecipient,
    NearAttestationDenied,
    NearPreparedWrite,
    VerifiedGpuVerdict,
    VerifiedTdxReport,
    check_gateway_binding,
    check_model_binding,
    check_prepared_near_write,
)


NONCE = bytes.fromhex("2618a894b9f360218faf3e92e593212c6f41317503fdcba404a14fd9fefd2a57")
SPKI = bytes.fromhex("73862c254372091cc6895b900111503860694f8916ebf0c63b18d245ba8ba5ad")
SIGNER = b"s" * 32
COMPOSE = b'{"name":"exact compose bytes"}'
MEASUREMENT = b"\x01" + sha256(COMPOSE).digest() + b"\x00" * 15
MODEL = "deepseek-ai/DeepSeek-V4.1-Flash-1017"


@pytest.fixture
def quote():
    return VerifiedTdxReport(SIGNER + NONCE, MEASUREMENT, "UpToDate", False)


@pytest.fixture
def gpu():
    return VerifiedGpuVerdict(NONCE, True)


def _check_model(quote, gpu, **overrides):
    kwargs = {
        "nonce": NONCE, "compose": COMPOSE, "expected_model": MODEL,
        "reported_model": MODEL, "signer": SIGNER, "routing_key": SIGNER,
        "layout": "signer",
    }
    check_model_binding(quote, gpu, **(kwargs | overrides))


def test_model_requires_identical_key_and_explicit_layout(quote, gpu):
    _check_model(quote, gpu)
    combined = replace(quote, report_data=sha256(SIGNER + SPKI).digest() + NONCE)
    _check_model(combined, gpu, layout="signer_spki", reported_backend_spki=SPKI)
    with pytest.raises(NearAttestationDenied, match="near_attestation_signer_mismatch"):
        _check_model(combined, gpu)
    with pytest.raises(NearAttestationDenied, match="near_attestation_report_layout_mismatch"):
        _check_model(combined, gpu, reported_backend_spki=SPKI)


def test_gateway_requires_the_peer_spki_verified_inside_quote(quote):
    quote = replace(quote, report_data=sha256(SIGNER + SPKI).digest() + NONCE)
    kwargs = {"nonce": NONCE, "compose": COMPOSE, "signer": SIGNER, "reported_spki": SPKI}
    check_gateway_binding(quote, observed_spki=SPKI, **kwargs)
    with pytest.raises(NearAttestationDenied, match="near_attestation_gateway_peer_mismatch"):
        check_gateway_binding(quote, observed_spki=b"x" * 32, **kwargs)
    with pytest.raises(NearAttestationDenied, match="near_attestation_signer_mismatch"):
        other_spki = b"x" * 32
        check_gateway_binding(quote, observed_spki=other_spki, **(kwargs | {"reported_spki": other_spki}))


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"tcb_status": "OutOfDate"}, "tcb_rejected"),
        ({"debug_enabled": True}, "debug_quote"),
        ({"report_data": b""}, "report_data_invalid"),
        ({"report_data": SIGNER + b"x" * 32}, "nonce_mismatch"),
        ({"mr_config_id": MEASUREMENT[:33]}, "measurement_invalid"),
        ({"mr_config_id": b"\x00" + MEASUREMENT[1:]}, "measurement_invalid"),
    ],
)
def test_model_rejects_bad_verified_quote_fields(quote, gpu, fields, code):
    with pytest.raises(NearAttestationDenied, match=f"near_attestation_{code}"):
        _check_model(replace(quote, **fields), gpu)


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"reported_model": "different"}, "model_mismatch"),
        ({"routing_key": b"x" * 32}, "model_key_mismatch"),
        ({"routing_key": b""}, "signer_invalid"),
        ({"compose": COMPOSE + b" "}, "compose_mismatch"),
    ],
)
def test_model_rejects_bad_request_bindings(quote, gpu, fields, code):
    with pytest.raises(NearAttestationDenied, match=f"near_attestation_{code}"):
        _check_model(quote, gpu, **fields)


def test_model_requires_a_passed_gpu_verdict_with_the_same_challenge(quote, gpu):
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_rejected"):
        _check_model(quote, replace(gpu, overall_passed=False))
    with pytest.raises(NearAttestationDenied, match="near_attestation_gpu_nonce_mismatch"):
        _check_model(quote, replace(gpu, nonce=b"x" * 32))


@pytest.fixture
def write_kwargs():
    return {
        "operation_id": "job-attempt",
        "profile_hash": sha256(b"exact slot profile").hexdigest(),
        "path": "/chat/completions",
        "model": MODEL,
        "no_aliasing": True,
        "approved_body_sha256": sha256(b"plaintext after approval").digest(),
        "wire_body": b"encoded wire body from the verified adapter",
        "routing_key": SIGNER,
        "observed_gateway_spki": SPKI,
    }


@pytest.fixture
def prepared(write_kwargs):
    return NearPreparedWrite(
        operation_id=write_kwargs["operation_id"],
        profile_hash=write_kwargs["profile_hash"],
        path="/chat/completions",
        recipient=AttestedNearRecipient(model=MODEL, gateway_spki=SPKI, model_key=SIGNER),
        approved_body_sha256=write_kwargs["approved_body_sha256"],
        wire_body_sha256=sha256(write_kwargs["wire_body"]).digest(),
    )


def test_prepared_write_accepts_exact_chat_and_embedding_bindings(prepared, write_kwargs):
    check_prepared_near_write(prepared, **write_kwargs)
    check_prepared_near_write(
        replace(prepared, path="/embeddings"), **(write_kwargs | {"path": "/embeddings"})
    )


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        ({"operation_id": "other-attempt"}, "write_binding_mismatch"),
        ({"profile_hash": "different"}, "write_binding_mismatch"),
        ({"path": "/embeddings"}, "write_binding_mismatch"),
        ({"path": "/signature/other-attempt"}, "write_route_invalid"),
        ({"path": "https://example.test/chat/completions"}, "write_route_invalid"),
        ({"model": "alias"}, "write_binding_mismatch"),
        ({"no_aliasing": False}, "write_route_invalid"),
        ({"observed_gateway_spki": b"x" * 32}, "gateway_peer_mismatch"),
        ({"routing_key": b"x" * 32}, "model_key_mismatch"),
        ({"approved_body_sha256": b"x" * 32}, "approved_body_mismatch"),
        ({"wire_body": b"different encoding"}, "wire_body_mismatch"),
    ],
)
def test_prepared_write_rejects_identity_and_content_changes(prepared, write_kwargs, fields, code):
    with pytest.raises(NearAttestationDenied) as exc_info:
        check_prepared_near_write(prepared, **(write_kwargs | fields))
    assert exc_info.value.code == f"near_attestation_{code}"

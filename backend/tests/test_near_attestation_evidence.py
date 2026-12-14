"""Intercepted evidence acquisition through the real NEAR accounting owner."""

import ssl
from hashlib import sha256

import httpx
import pytest

from src.model_fabric import near_attestation_evidence
from src.model_fabric.accounting import bind_accounting_profile
from src.model_fabric.near_attestation_evidence import VerifiedGatewayReport, VerifiedModelReport
from src.model_fabric.near_attestation_policy import (
    AttestedNearRecipient, NearAttestationDenied, VerifiedGpuVerdict, VerifiedTdxReport,
)
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.workflows.inference_accounting import InferenceProviderContactDenied
from src.workflows.job_runtime import DurableJobRepository
from tests.near_tee_support import (
    NEAR_TEE_TEXT_MODEL, NEAR_TEE_TEXT_PROFILE_ID, write_near_tee_text_configuration,
)
from tests.support.accounting import accounting_db  # noqa: F401
from tests.test_inference_accounting import request
from tests.test_near_attestation_transport import tls_contexts  # noqa: F401


_KEY = "offline-evidence-fixture-key"
_GATEWAY_JSON = b'{"gateway_attestation":{}}'
_MODEL_JSON = b'{"all_attestations":[{}]}'
_GATEWAY_SIGNER = b"g" * 32
_MODEL_SIGNER = b"m" * 32
_COMPOSE = b"fixture compose"


def quote(binding, nonce):
    return VerifiedTdxReport(binding + nonce, b"\x01" + sha256(_COMPOSE).digest() + b"\x00" * 15,
        "UpToDate", False)


class FixtureBody(httpx.AsyncByteStream):
    def __init__(self, value):
        self.value = value

    async def __aiter__(self):
        yield self.value


@pytest.mark.parametrize(
    ("case", "denial", "writes"),
    [
        ("valid", None, ["gateway", "model"]),
        ("oversized", "near_attestation_report_response_too_large", ["gateway"]),
        ("duplicate", "near_attestation_report_invalid", ["gateway"]),
        ("wrong_gateway_quote", "near_attestation_gateway_peer_mismatch", ["gateway"]),
        ("wrong_model_peer", "near_attestation_gateway_peer_mismatch", ["gateway"]),
        ("policy_change", "provider_policy_revision_changed", ["gateway"]),
        ("failed_gpu", "near_attestation_gpu_rejected", ["gateway", "model"]),
    ],
)
async def test_report_requests_bind_fresh_nonces_and_limit_egress(
    accounting_db, tls_contexts, tmp_path, monkeypatch, case, denial, writes
):
    write_near_tee_text_configuration()
    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    operation = request("near-evidence")
    bind_accounting_profile(operation.operation_id, NEAR_TEE_TEXT_PROFILE_ID)
    observed = {}
    sent = []

    class Peer:
        def __init__(self, changed):
            self.changed = changed

        def getpeercert(self, *, binary_form):
            assert binary_form is True and not self.changed
            return peer_der

        def get_extra_info(self, name):
            assert name == "ssl_object"
            return self

        async def aclose(self):
            pass

    # Keep the real X.509 SPKI readback for the normal peer. The changed
    # connection returns a different simulated digest before header write.
    real_spki = near_attestation_evidence.attestation_peer_spki
    monkeypatch.setattr(near_attestation_evidence, "attestation_peer_spki",
        lambda peer: b"!" * 32 if peer.changed else real_spki(peer))

    async def intercepted_httpcore(_transport, outgoing):
        assert outgoing.method == "GET" and outgoing.url.host == "cloud-api.near.ai"
        assert outgoing.url.path == "/v1/attestation/report" and outgoing.content == b""
        assert outgoing.headers["x-no-aliasing"] == "true"
        kind = "model" if "model" in outgoing.url.params else "gateway"
        trace = outgoing.extensions["trace"]
        await trace("connection.start_tls.complete", {"return_value": Peer(kind == "model" and case == "wrong_model_peer")})
        if kind == "model" and case == "policy_change":
            write_near_tee_text_configuration(egress_revision=3, egress_revoked=True)
        await trace("http11.send_request_headers.started", {})
        sent.append(kind)
        parsed = dict(outgoing.url.params)
        nonce = bytes.fromhex(parsed.pop("nonce"))
        assert len(nonce) == 32
        expected = {"signing_algo": "ed25519", "include_tls_fingerprint": str(kind == "gateway").lower()}
        if kind == "model":
            expected.update(provider="near", model=NEAR_TEE_TEXT_MODEL)
            assert outgoing.headers["authorization"] == "Bearer " + _KEY
            assert nonce != observed["gateway"]
        else:
            assert "authorization" not in outgoing.headers
        assert parsed == expected
        observed[kind] = nonce
        if kind == "model":
            raw = _MODEL_JSON
        elif case == "oversized":
            raw = b"x" * (near_attestation_evidence._REPORT_CAP + 1)
        elif case == "duplicate":
            raw = b'{"gateway_attestation":{},"gateway_attestation":{}}'
        else:
            raw = _GATEWAY_JSON
        return httpx.Response(200, stream=FixtureBody(raw))

    async def verify_gateway(raw, nonce, deadline):
        assert raw == _GATEWAY_JSON and observed["gateway"] == nonce
        assert deadline == operation.deadline_at
        reported_spki = b"@" * 32 if case == "wrong_gateway_quote" else spki
        return VerifiedGatewayReport(quote(sha256(_GATEWAY_SIGNER + reported_spki).digest(), nonce),
            _COMPOSE, _GATEWAY_SIGNER, reported_spki)

    async def verify_model(raw, nonce, deadline):
        assert raw == _MODEL_JSON and observed["model"] == nonce
        assert deadline == operation.deadline_at
        return VerifiedModelReport(quote(_MODEL_SIGNER, nonce), VerifiedGpuVerdict(nonce, case != "failed_gpu"),
            _COMPOSE, NEAR_TEE_TEXT_MODEL, _MODEL_SIGNER, _MODEL_SIGNER)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_httpcore)

    async def resolve(authorize_write):
        selected = await near_attestation_evidence.resolve_attested_near_recipient(
            model=NEAR_TEE_TEXT_MODEL, key=_KEY, deadline_at=operation.deadline_at,
            verify_gateway=verify_gateway, verify_model=verify_model,
        )
        # Evidence does not in itself consume the inference reservation.
        before = (await DurableJobRepository().inference_accounting_snapshot())["operations"][0]
        assert before["contact_started_at"] is None
        assert await authorize_write() is True
        return selected

    if denial is None:
        assert await broker.execute_attested_near(operation, resolve) == AttestedNearRecipient(
            NEAR_TEE_TEXT_MODEL, spki, _MODEL_SIGNER
        )
    else:
        with pytest.raises(InferenceProviderContactDenied, match=denial):
            await broker.execute_attested_near(operation, resolve)
        row = (await DurableJobRepository().inference_accounting_snapshot())["operations"][0]
        assert row["contact_started_at"] is None and row["recovery_reason"] == "provider_contact_denied"
    assert sent == writes


async def test_report_acquisition_requires_the_attested_lease(monkeypatch):
    async def forbidden(*_args, **_kwargs):
        pytest.fail("unbound resolver reached network or verifier")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    with pytest.raises(NearAttestationDenied, match="near_attestation_accounting_binding_required"):
        await near_attestation_evidence.resolve_attested_near_recipient(
            model=NEAR_TEE_TEXT_MODEL, key=_KEY, deadline_at=request("unbound").deadline_at,
            verify_gateway=forbidden, verify_model=forbidden,
        )

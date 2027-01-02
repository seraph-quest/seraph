"""Deterministic offline tests for W1-6C (#1472) attestation wiring.

Covers:
1. Fail-closed trust-anchor config loader (settings.py + load_pinned_attestation_verifiers_from_settings):
   - unconfigured / missing / empty / malformed files fail closed with
     ``attestation_trust_anchors_unconfigured`` (zero OS trust-store fallback);
   - valid operator-configured PEM/JSON anchors build pinned offline verifiers.
2. ``direct_chat.py`` attestation forwarding & empty-stream protection:
   - forwards ``attested_recipient``, ``on_verification_event``, ``read_receipt``, ``e2ee_v4``;
   - blocks unverified fallback string when attestation is active and emits terminal
     ``RECEIPT_FAILED`` (``retract_stream=True``);
   - enforces ``is_non_overridable_sensitive_route`` / ``OutOfDate`` TCB policy before dispatch;
   - rejects ``e2ee_v4=True`` streaming with ``e2ee_v4_streaming_unsupported``.
3. ``_near_tee_completion_sync`` attestation routing:
   - routes through ``execute_attested_near`` / ``near_tee_attested_completion`` when
     ``near_attestation_enabled=True`` or ``attested_recipient`` is supplied;
   - fails closed with zero fallback on unconfigured/bad trust anchors;
   - refuses ``OutOfDate`` TCB on sensitive routes and without operator override;
   - emits terminal ``RECEIPT_VERIFIED`` with ``tee_verified=False`` and amber disclosure
     on operator-opted non-sensitive ``interactive_chat`` ``OutOfDate`` TCB.
4. ``api/voice.py`` attestation callback wiring:
   - withholds TTS synthesis and durable persistence during ``UNVERIFIED_STREAM``;
   - retracts and suppresses TTS + persistence on ``RECEIPT_FAILED`` and empty/denied streams;
   - runs TTS synthesis and durable adoption only after terminal ``RECEIPT_VERIFIED``.

Zero live calls to NEAR, Intel PCS, NVIDIA NRAS, or any model server.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import WebSocketDisconnect
import pytest

from config.settings import settings
from src.agent.direct_chat import run_direct_local_chat, stream_direct_local_chat
from src.api import voice as voice_api
from src.agent.session import session_manager
from src.model_fabric.configuration import ModelFabricConfiguration, NearTeeSetup, NearTeeSlot, near_tee_profile_for_slot
from src.model_fabric.contracts import (
    EndpointClass,
    InferenceRequestContext,
    InferenceRequirements,
    InferenceWorkload,
    ModelRouteCandidate,
    NEAR_TEE_PROVIDER_KIND,
    RouteDecision,
)
from src.security.trust_contract import AuthorityGrant, EgressClass, PrincipalType, TrustPrincipal
from src.model_fabric.near_attestation_policy import (
    OUTDATED_TCB_AMBER_DISCLOSURE,
    AttestedNearRecipient,
    NearAttestationDenied,
    StreamVerificationState,
    TcbVerificationStatus,
)
from src.model_fabric.near_attestation_verifier import (
    load_pinned_attestation_verifiers_from_settings,
    parse_tdx_collateral_json,
)
from src.model_fabric.near_tee import (
    AttestedStreamEvent,
    NearTeeCall,
    NearTeeOutcome,
    emit_attested_stream_event,
)
from src.llm_runtime import _near_tee_completion_sync
from tests.support.accounting import accounting_db  # noqa: F401


pytestmark = pytest.mark.usefixtures("db")

_FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
_MODEL = "Qwen/Qwen3.8-27B"
_SPKI = b"\x33" * 32
_MODEL_KEY = b"\x44" * 32


def _make_root_ca_pem() -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Intel Root CA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_FIXED_NOW - timedelta(days=1))
        .not_valid_after(_FIXED_NOW + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def _make_es256_jwks_bytes(kid: str = "nras-test-1") -> bytes:
    import base64

    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_numbers()
    x_b64 = base64.urlsafe_b64encode(pub.x.to_bytes(32, "big")).rstrip(b"=").decode("ascii")
    y_b64 = base64.urlsafe_b64encode(pub.y.to_bytes(32, "big")).rstrip(b"=").decode("ascii")
    return json.dumps(
        {"keys": [{"kid": kid, "kty": "EC", "crv": "P-256", "alg": "ES256", "use": "sig", "x": x_b64, "y": y_b64}]}
    ).encode("utf-8")


def _write_valid_anchor_files(tmp_path: Path) -> SimpleNamespace:
    root_path = tmp_path / "intel_root_ca.pem"
    collateral_path = tmp_path / "tdx_collateral.json"
    jwks_path = tmp_path / "nras_jwks.json"
    rtmrs_path = tmp_path / "rtmrs.json"

    root_path.write_bytes(_make_root_ca_pem())
    collateral_path.write_text(
        json.dumps(
            {
                "tcb_status_rules": [
                    {"tee_tcb_svn": "0201" + "00" * 14, "status": "UpToDate"},
                    {"tee_tcb_svn": "0100" + "00" * 14, "status": "OutOfDate"},
                ],
                "revoked_pck_serials": [],
                "expires_at_unix": (_FIXED_NOW + timedelta(days=30)).timestamp(),
            }
        ),
        encoding="utf-8",
    )
    jwks_path.write_bytes(_make_es256_jwks_bytes())
    rtmrs_path.write_text(json.dumps({"0": "51" * 48}), encoding="utf-8")

    return SimpleNamespace(
        near_attestation_intel_root_ca_path=str(root_path),
        near_attestation_tdx_collateral_path=str(collateral_path),
        near_attestation_nras_jwks_path=str(jwks_path),
        near_attestation_nras_issuer="https://nras.attestation.nvidia.com",
        near_attestation_expected_mr_td="44" * 48,
        near_attestation_expected_rtmrs_path=str(rtmrs_path),
    )


def test_trust_anchor_loader_fails_closed_when_unconfigured():
    empty_cfg = SimpleNamespace(
        near_attestation_intel_root_ca_path=None,
        near_attestation_tdx_collateral_path=None,
        near_attestation_nras_jwks_path=None,
        near_attestation_nras_issuer=None,
        near_attestation_expected_mr_td=None,
        near_attestation_expected_rtmrs_path=None,
    )
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(empty_cfg)
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"


def test_trust_anchor_loader_fails_closed_on_missing_or_malformed_files(tmp_path: Path):
    cfg = _write_valid_anchor_files(tmp_path)

    # Missing file
    missing = SimpleNamespace(**{**cfg.__dict__, "near_attestation_intel_root_ca_path": str(tmp_path / "missing.pem")})
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(missing)
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Malformed PEM
    bad_pem = tmp_path / "bad.pem"
    bad_pem.write_bytes(b"not a pem")
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_intel_root_ca_path": str(bad_pem)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Malformed collateral JSON
    bad_collateral = tmp_path / "bad_collateral.json"
    bad_collateral.write_text('{"tcb_status_rules": []}', encoding="utf-8")
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_tdx_collateral_path": str(bad_collateral)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Malformed JWKS
    bad_jwks = tmp_path / "bad_jwks.json"
    bad_jwks.write_text('{"keys": [{"kid": "x", "kty": "EC", "alg": "none"}]}', encoding="utf-8")
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_nras_jwks_path": str(bad_jwks)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Invalid expected MR_TD hex length
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_expected_mr_td": "abcd"})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"


def test_trust_anchor_loader_builds_pinned_verifiers_from_valid_settings(tmp_path: Path):
    cfg = _write_valid_anchor_files(tmp_path)
    verifiers = load_pinned_attestation_verifiers_from_settings(cfg, clock_fn=lambda: _FIXED_NOW.timestamp())
    assert callable(verifiers.verify_gateway)
    assert callable(verifiers.verify_model)

    collateral = parse_tdx_collateral_json(Path(cfg.near_attestation_tdx_collateral_path).read_bytes())
    assert len(collateral.tcb_status_rules) == 2


def test_settings_declares_optional_empty_attestation_anchor_fields():
    assert settings.near_attestation_enabled is False
    assert settings.near_attestation_intel_root_ca_path is None
    assert settings.near_attestation_tdx_collateral_path is None
    assert settings.near_attestation_nras_jwks_path is None
    assert settings.near_attestation_nras_issuer is None
    assert settings.near_attestation_expected_mr_td is None
    assert settings.near_attestation_expected_rtmrs_path is None


@pytest.mark.asyncio
async def test_direct_chat_forwards_attestation_params_and_blocks_empty_fallback(
    mocked_canonical_inference_context,
):
    recipient = AttestedNearRecipient(model=_MODEL, gateway_spki=_SPKI, model_key=_MODEL_KEY)
    events_seen: list[AttestedStreamEvent] = []

    async def fake_read_receipt(_cid: str) -> bytes:
        return b"{}"

    captured_sync_kwargs: dict[str, object] = {}

    def fake_sync(**kwargs):
        captured_sync_kwargs.update(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=""))])

    with (
        patch.object(settings, "runtime_profile_preferences", "chat_agent=near_tee.text"),
        patch("src.agent.direct_chat.completion_with_fallback_sync", side_effect=fake_sync),
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            await run_direct_local_chat(
                "Hello",
                runtime_path="chat_agent",
                is_onboarding=False,
                attested_recipient=recipient,
                on_verification_event=events_seen.append,
                read_receipt=fake_read_receipt,
                e2ee_v4=True,
            )
    assert exc_info.value.code == "near_tee_empty_unverified_output"
    assert captured_sync_kwargs["attested_recipient"] is recipient
    assert callable(captured_sync_kwargs["on_verification_event"])
    assert captured_sync_kwargs["read_receipt"] is fake_read_receipt
    assert captured_sync_kwargs["e2ee_v4"] is True
    assert events_seen and events_seen[-1].verification_state is StreamVerificationState.RECEIPT_FAILED
    assert events_seen[-1].retract_stream is True

    # Streaming: forwards params and blocks fabricated fallback string on empty stream
    stream_events: list[AttestedStreamEvent] = []
    captured_stream_kwargs: dict[str, object] = {}

    async def empty_stream(**kwargs):
        captured_stream_kwargs.update(kwargs)
        if False:
            yield ""

    with (
        patch.object(settings, "runtime_profile_preferences", "chat_agent=near_tee.text"),
        patch("src.agent.direct_chat.stream_completion_with_fallback", side_effect=empty_stream),
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            async for _delta in stream_direct_local_chat(
                "Hello",
                runtime_path="chat_agent",
                is_onboarding=False,
                attested_recipient=recipient,
                on_verification_event=stream_events.append,
                read_receipt=fake_read_receipt,
                e2ee_v4=False,
            ):
                pytest.fail("must not yield fabricated fallback when attestation is active")
    assert exc_info.value.code == "near_tee_empty_unverified_output"
    assert captured_stream_kwargs["attested_recipient"] is recipient
    assert callable(captured_stream_kwargs["on_verification_event"])
    assert captured_stream_kwargs["read_receipt"] is fake_read_receipt
    assert stream_events and stream_events[-1].verification_state is StreamVerificationState.RECEIPT_FAILED
    assert stream_events[-1].retract_stream is True

    # Streaming with e2ee_v4=True fails closed immediately before dispatch
    with (
        patch.object(settings, "runtime_profile_preferences", "chat_agent=near_tee.text"),
        patch("src.agent.direct_chat.stream_completion_with_fallback") as mock_stream,
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            async for _delta in stream_direct_local_chat(
                "Hello",
                runtime_path="chat_agent",
                is_onboarding=False,
                e2ee_v4=True,
            ):
                pass
    assert exc_info.value.code == "e2ee_v4_streaming_unsupported"
    mock_stream.assert_not_called()


@pytest.mark.asyncio
async def test_direct_chat_rejects_outdated_tcb_on_sensitive_payload_before_dispatch(
    mocked_canonical_inference_context,
):
    outdated = AttestedNearRecipient(
        model=_MODEL,
        gateway_spki=_SPKI,
        model_key=_MODEL_KEY,
        tcb_status=TcbVerificationStatus.OUT_OF_DATE,
        tee_verified=False,
        amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
    )
    cfg = ModelFabricConfiguration(
        near_tee=NearTeeSetup(
            slots={
                "text": NearTeeSlot(
                    model_id=_MODEL,
                    max_input_tokens=4096,
                    max_output_tokens=1024,
                    enabled=True,
                    allow_outdated_tcb=True,
                ),
            }
        )
    )
    with (
        patch.object(settings, "runtime_profile_preferences", "chat_agent=near_tee.text"),
        patch("src.model_fabric.configuration.read_model_fabric_configuration", return_value=cfg),
        patch("src.agent.direct_chat.stream_completion_with_fallback") as mock_stream,
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            async for _delta in stream_direct_local_chat(
                "Use vault://prod/api_key",
                runtime_path="chat_agent",
                is_onboarding=False,
                attested_recipient=outdated,
            ):
                pass
    assert exc_info.value.code == "near_attestation_tcb_sensitive_route_denied"
    mock_stream.assert_not_called()


def _make_fake_near_call(*, task_class: str = "interactive_chat", allow_outdated_body_secret: bool = False):
    slot = NearTeeSlot(
        model_id=_MODEL,
        max_input_tokens=4096,
        max_output_tokens=1024,
        enabled=True,
        allow_outdated_tcb=True,
    )
    profile = near_tee_profile_for_slot("text", slot)
    principal = TrustPrincipal(
        principal_id="op-1",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        session_id="sess-1",
        job_id="job-1",
    )
    candidate = ModelRouteCandidate(
        profile=profile,
        endpoint="https://cloud-api.near.ai/v1/chat/completions",
        endpoint_class=EndpointClass.REMOTE,
        adapter="openai_compatible_chat",
        source="primary",
    )
    context = InferenceRequestContext(
        principal=principal,
        session_id="sess-1",
        job_id="job-1",
        provenance=(),
        data_digest="a" * 64,
        egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        transformation_digest="b" * 64,
        request_id="req-sync-1",
        runtime_path="chat_agent",
        workload=InferenceWorkload.INTERACTIVE,
        requirements=InferenceRequirements(
            capabilities=(),
            context_tokens=100,
            output_tokens=64,
            max_cost_microusd=None,
            max_local_resource_ms=None,
            max_latency_ms=30000,
            task_class=task_class,
        ),
        deadline_at=_FIXED_NOW.timestamp() + 60.0,
        fallback_allowed=False,
        allowed_provider_kinds=(NEAR_TEE_PROVIDER_KIND,),
        allowed_profile_ids=(profile.id,),
    )
    decision = RouteDecision(
        selected=candidate,
        trust_request_digest="c" * 64,
        trust_decision_id="td-1",
        rejections=(),
        attempt_id="att-1",
        proof_hashes=("p" * 64,),
    )
    content = "Authorization: Bearer super-secret" if allow_outdated_body_secret else "Hello"
    body = {"model": _MODEL, "messages": [{"role": "user", "content": content}], "stream": False}
    return NearTeeCall(
        context=context,
        decision=decision,
        proof_hashes=("p" * 64,),
        body=body,
        key="sk-fake-test-key",
        slot_name="text",
        inference_timeout_seconds=30.0,
        headers={"x-no-aliasing": "true"},
    )


def test_near_tee_completion_sync_fails_closed_without_trust_anchors(monkeypatch):
    call = _make_fake_near_call()
    monkeypatch.setattr(settings, "near_attestation_enabled", True)
    monkeypatch.setattr(settings, "near_attestation_intel_root_ca_path", None)
    monkeypatch.setattr(settings, "near_attestation_tdx_collateral_path", None)
    monkeypatch.setattr(settings, "near_attestation_nras_jwks_path", None)
    monkeypatch.setattr(settings, "near_attestation_nras_issuer", None)

    async def fake_prepare(**_kwargs):
        return call

    with (
        patch("src.model_fabric.near_tee.prepare_near_tee_call", side_effect=fake_prepare),
        patch("src.llm_runtime._persist_denied_route_sync"),
        patch("src.llm_runtime._log_llm_runtime_event_sync"),
        patch("src.model_fabric.near_tee.near_tee_transport") as mock_plain,
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            _near_tee_completion_sync(
                messages=[{"role": "user", "content": "Hello"}],
                temperature=0.0,
                max_tokens=64,
                request_context=call.context,
                request_id=call.context.request_id,
                runtime_path="chat_agent",
            )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"
    mock_plain.assert_not_called()


def test_near_tee_completion_sync_routes_through_execute_attested_near_and_preserves_amber(monkeypatch):
    call = _make_fake_near_call()
    cfg = ModelFabricConfiguration(
        near_tee=NearTeeSetup(
            slots={
                "text": NearTeeSlot(
                    model_id=_MODEL,
                    max_input_tokens=4096,
                    max_output_tokens=1024,
                    enabled=True,
                    allow_outdated_tcb=True,
                ),
            }
        )
    )
    events: list[AttestedStreamEvent] = []
    broker_called = False
    attested_called = False
    captured_allow_outdated: list[bool] = []

    async def fake_prepare(**_kwargs):
        return call

    captured_read_receipts: list[object] = []

    async def fake_read_receipt(_cid: str) -> bytes:
        return b"{}"

    async def fake_attested(
        c,
        *,
        authorize_write,
        verify_gateway,
        verify_model,
        prepare_sdk,
        allow_outdated_tcb=False,
        read_receipt=None,
        expected_recipient=None,
    ):
        nonlocal attested_called
        attested_called = True
        captured_allow_outdated.append(allow_outdated_tcb)
        captured_read_receipts.append(read_receipt)
        assert c is call
        assert expected_recipient is None
        await authorize_write()
        return NearTeeOutcome(
            text="attested reply",
            failure_code=None,
            provider_request_id="inf-123",
            cost_microusd=100,
            tcb_status=TcbVerificationStatus.OUT_OF_DATE,
            tee_verified=False,
            amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
            verification_state=StreamVerificationState.RECEIPT_VERIFIED,
        )

    class _FakeBroker:
        async def execute_attested_near(self, _request, operation):
            nonlocal broker_called
            broker_called = True

            async def _auth():
                return True

            return await operation(_auth)

    async def _noop_async(*_args, **_kwargs):
        return None

    async def fake_verify(_raw, _nonce, _deadline):
        raise AssertionError("not called in mocked attested completion")

    class _FakeReceiptSession:
        def attempt_started(self, *_args, **_kwargs):
            pass

        def attempt_finished(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(settings, "near_attestation_enabled", True)
    with (
        patch("src.model_fabric.near_tee.prepare_near_tee_call", side_effect=fake_prepare),
        patch("src.model_fabric.configuration.read_model_fabric_configuration", return_value=cfg),
        patch("src.model_fabric.near_tee.near_tee_attested_completion", side_effect=fake_attested),
        patch("src.model_fabric.near_tee.near_tee_transport") as mock_plain,
        patch("src.llm_runtime._new_route_receipt_session", return_value=_FakeReceiptSession()),
        patch("src.llm_runtime.get_remote_inference_admission_broker", return_value=_FakeBroker()),
        patch("src.llm_runtime.prepare_bound_remote_inference", side_effect=_noop_async),
        patch("src.llm_runtime.bind_accounting_profile"),
        patch("src.llm_runtime._persist_bound_sync_admission_receipt"),
        patch("src.llm_runtime._log_llm_runtime_event_sync"),
        patch("src.llm_runtime._finalize_route_receipt_sync"),
    ):
        response = _near_tee_completion_sync(
            messages=[{"role": "user", "content": "Hello"}],
            temperature=0.0,
            max_tokens=64,
            request_context=call.context,
            request_id=call.context.request_id,
            runtime_path="chat_agent",
            on_verification_event=events.append,
            read_receipt=fake_read_receipt,
            verify_gateway=fake_verify,
            verify_model=fake_verify,
        )

    assert broker_called is True
    assert attested_called is True
    assert captured_allow_outdated == [True]
    assert captured_read_receipts == [fake_read_receipt]
    mock_plain.assert_not_called()
    assert response.choices[0].message.content == "attested reply"
    assert len(events) == 1
    assert events[0].verification_state is StreamVerificationState.RECEIPT_VERIFIED
    assert events[0].tcb_status is TcbVerificationStatus.OUT_OF_DATE
    assert events[0].tee_verified is False
    assert events[0].amber_disclosure == OUTDATED_TCB_AMBER_DISCLOSURE


def test_near_tee_completion_sync_refuses_outdated_tcb_on_sensitive_route(monkeypatch):
    call = _make_fake_near_call(allow_outdated_body_secret=True)
    outdated = AttestedNearRecipient(
        model=_MODEL,
        gateway_spki=_SPKI,
        model_key=_MODEL_KEY,
        tcb_status=TcbVerificationStatus.OUT_OF_DATE,
        tee_verified=False,
        amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
    )
    cfg = ModelFabricConfiguration(
        near_tee=NearTeeSetup(
            slots={
                "text": NearTeeSlot(
                    model_id=_MODEL,
                    max_input_tokens=4096,
                    max_output_tokens=1024,
                    enabled=True,
                    allow_outdated_tcb=True,
                ),
            }
        )
    )

    async def fake_prepare(**_kwargs):
        return call

    with (
        patch("src.model_fabric.near_tee.prepare_near_tee_call", side_effect=fake_prepare),
        patch("src.model_fabric.configuration.read_model_fabric_configuration", return_value=cfg),
        patch("src.llm_runtime._persist_denied_route_sync"),
        patch("src.llm_runtime._log_llm_runtime_event_sync"),
        patch("src.model_fabric.near_tee.near_tee_attested_completion") as mock_attested,
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            _near_tee_completion_sync(
                messages=[{"role": "user", "content": "Authorization: Bearer super-secret"}],
                temperature=0.0,
                max_tokens=64,
                request_context=call.context,
                request_id=call.context.request_id,
                runtime_path="chat_agent",
                attested_recipient=outdated,
            )
    assert exc_info.value.code == "near_attestation_tcb_sensitive_route_denied"
    mock_attested.assert_not_called()


class _FakeVoiceWebSocket:
    def __init__(self, incoming: list[str]) -> None:
        self._incoming = list(incoming)
        self._done = asyncio.Event()
        self.sent: list[dict[str, object]] = []
        self.headers: dict[str, str] = {"origin": "http://localhost:3001"}
        self.cookies: dict[str, str] = {}
        self.query_params: dict[str, str] = {}
        self.state = SimpleNamespace()
        self.client = SimpleNamespace(host="127.0.0.1", port=12345)

    async def accept(self) -> None:
        pass

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self._done.set()

    async def receive_text(self) -> str:
        if self._incoming:
            return self._incoming.pop(0)
        await self._done.wait()
        raise WebSocketDisconnect(code=1000)

    async def send_text(self, text: str) -> None:
        frame = json.loads(text)
        self.sent.append(frame)
        if frame.get("type") == "voice.status" and frame.get("state") == "idle":
            self._done.set()


async def _async_val(value):
    return value


@pytest.mark.asyncio
async def test_voice_ws_withholds_tts_and_persistence_until_receipt_verified(monkeypatch):
    from src.auth.service import AuthenticatedOperator
    from src.voice import client as voice_client_mod

    operator = AuthenticatedOperator(
        session_id="sess-voice-op-1",
        principal=TrustPrincipal(
            principal_id="op-voice-1",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
        ),
        idle_expires_at=_FIXED_NOW + timedelta(hours=1),
        absolute_expires_at=_FIXED_NOW + timedelta(hours=24),
    )

    monkeypatch.setattr(voice_api, "auth_enabled", lambda: False)
    monkeypatch.setattr(voice_api, "local_no_login_active", lambda: True)
    monkeypatch.setattr(voice_api, "authenticate_websocket", lambda _ws: _async_val(operator))
    monkeypatch.setattr(voice_api, "_refresh_voice_operator", lambda op, _sid: _async_val(op))
    monkeypatch.setattr(voice_api, "direct_local_chat_route_error", lambda **_kw: _async_val(None))
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_kw: True)
    monkeypatch.setattr(voice_api, "enter_chat_route", lambda *_a, **_kw: _async_val(({"mode": "legacy"}, "legacy", False)))
    monkeypatch.setattr(voice_api, "get_or_create_profile", lambda: _async_val(SimpleNamespace(onboarding_completed=True)))
    monkeypatch.setattr(
        voice_api,
        "redact_secrets_for_streaming_snapshot",
        lambda full, prev: _async_val((full[prev:], len(full))),
    )
    monkeypatch.setattr(voice_api, "redact_secrets_in_text", lambda text, **_kw: _async_val(text))

    synthesized: list[str] = []

    async def fake_synthesize(text: str, **_kw) -> bytes:
        synthesized.append(text)
        return b"RIFFfakewav:" + text.encode("utf-8")

    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", fake_synthesize)

    session = await session_manager.get_or_create(owner_principal_id=operator.principal.principal_id)

    # Case 1: RECEIPT_FAILED retracts stream, suppresses TTS completely, persists zero assistant messages
    async def stream_fail(*_args, **_kwargs):
        emit_attested_stream_event(
            AttestedStreamEvent(verification_state=StreamVerificationState.UNVERIFIED_STREAM, delta="Hello world. ")
        )
        yield "Hello world. "
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_FAILED,
                is_terminal=True,
                retract_stream=True,
                reason_code="near_attestation_signature_invalid",
            )
        )
        yield "Should be suppressed."

    monkeypatch.setattr(voice_api, "stream_direct_local_chat", stream_fail)
    ws_fail = _FakeVoiceWebSocket(
        [json.dumps({"type": "voice.turn", "text": "Hello", "session_id": session.id, "speak": True})]
    )
    await voice_api.websocket_voice(ws_fail)

    assert synthesized == []
    deltas = [f for f in ws_fail.sent if f.get("type") == "voice.delta"]
    assert len(deltas) == 1
    assert deltas[0]["verification_state"] == "unverified_stream"
    errors = [f for f in ws_fail.sent if f.get("type") == "voice.error"]
    assert errors and errors[-1]["verification_state"] == "receipt_failed"
    assert errors[-1]["retract_stream"] is True
    assert not any(f.get("type") == "voice.final" for f in ws_fail.sent)
    assert not any(m["role"] == "assistant" for m in await session_manager.get_messages(session.id))

    # Case 2: RECEIPT_VERIFIED withholds TTS until terminal event, then synthesizes & persists
    async def stream_verified(*_args, **_kwargs):
        emit_attested_stream_event(
            AttestedStreamEvent(verification_state=StreamVerificationState.UNVERIFIED_STREAM, delta="Verified reply.")
        )
        yield "Verified reply."
        assert synthesized == [], "TTS must not run before terminal RECEIPT_VERIFIED"
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_VERIFIED,
                is_terminal=True,
                retract_stream=False,
                tcb_status=TcbVerificationStatus.UP_TO_DATE,
                tee_verified=True,
                tts_eligible=True,
                cache_eligible=True,
                context_eligible=True,
                durable_output_adopted=True,
                verified_text="Verified reply.",
            )
        )

    session_ok = await session_manager.get_or_create(owner_principal_id=operator.principal.principal_id)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", stream_verified)
    ws_ok = _FakeVoiceWebSocket(
        [json.dumps({"type": "voice.turn", "text": "Hi there", "session_id": session_ok.id, "speak": True})]
    )
    await voice_api.websocket_voice(ws_ok)

    assert synthesized == ["Verified reply."]
    finals = [f for f in ws_ok.sent if f.get("type") == "voice.final"]
    assert len(finals) == 1
    assert finals[0]["verification_state"] == "receipt_verified"
    assert finals[0]["tee_verified"] is True
    assert any(m["role"] == "assistant" and m["content"] == "Verified reply." for m in await session_manager.get_messages(session_ok.id))


def test_trust_anchor_loader_rejects_symlink_empty_oversized_crl_and_blank_optional_fields(tmp_path: Path):
    from src.model_fabric.near_attestation_verifier import MAX_ANCHOR_FILE_BYTES

    cfg = _write_valid_anchor_files(tmp_path)

    # Symlink target must be rejected via O_NOFOLLOW
    link_path = tmp_path / "root_link.pem"
    link_path.symlink_to(Path(cfg.near_attestation_intel_root_ca_path))
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_intel_root_ca_path": str(link_path)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Empty file
    empty_path = tmp_path / "empty.pem"
    empty_path.write_bytes(b"")
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_intel_root_ca_path": str(empty_path)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Oversized file (> MAX_ANCHOR_FILE_BYTES)
    big_path = tmp_path / "big.pem"
    big_path.write_bytes(b"A" * (MAX_ANCHOR_FILE_BYTES + 1))
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_intel_root_ca_path": str(big_path)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Malformed CRL PEM syntax inside collateral
    bad_crl = tmp_path / "bad_crl.json"
    bad_crl.write_text(
        json.dumps(
            {
                "tcb_status_rules": [{"tee_tcb_svn": "0201" + "00" * 14, "status": "UpToDate"}],
                "crl_pems": ["-----BEGIN X509 CRL-----\nnot-valid\n-----END X509 CRL-----"],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_tdx_collateral_path": str(bad_crl)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Whitespace-only expected_mr_td and expected_rtmrs_path
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_expected_mr_td": "   "})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_expected_rtmrs_path": "   "})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"

    # Malformed RTMRs file (invalid index key)
    bad_rtmrs = tmp_path / "bad_rtmrs.json"
    bad_rtmrs.write_text(json.dumps({"9": "51" * 48}), encoding="utf-8")
    with pytest.raises(NearAttestationDenied) as exc_info:
        load_pinned_attestation_verifiers_from_settings(
            SimpleNamespace(**{**cfg.__dict__, "near_attestation_expected_rtmrs_path": str(bad_rtmrs)})
        )
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"


def test_forged_payload_sensitivity_attestation_and_non_outdated_status_not_remapped():
    from src.model_fabric.near_attestation_policy import (
        PayloadSensitivityAttestation,
        evaluate_tcb_policy,
    )

    for forged in (
        PayloadSensitivityAttestation(
            task_class="interactive_chat",
            runtime_path="chat_agent",
            is_sensitive=False,
        ),
        PayloadSensitivityAttestation(
            task_class="interactive_chat",
            runtime_path="chat_agent",
            is_sensitive=False,
            _token=object(),
        ),
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            evaluate_tcb_policy(
                TcbVerificationStatus.OUT_OF_DATE,
                debug_enabled=False,
                allow_outdated_tcb=True,
                task_class="interactive_chat",
                runtime_path="chat_agent",
                payload_inspection=forged,
            )
        assert exc_info.value.code == "near_attestation_tcb_sensitive_route_denied"

    with pytest.raises(NearAttestationDenied) as exc_info:
        evaluate_tcb_policy(
            TcbVerificationStatus.INVALID,
            debug_enabled=False,
            allow_outdated_tcb=True,
            task_class="interactive_chat",
            runtime_path="chat_agent",
            payload={"messages": [{"role": "user", "content": "vault://secret"}]},
        )
    assert exc_info.value.code == "near_attestation_tcb_rejected"


def test_completion_with_fallback_sync_rejects_attestation_args_on_non_near_routes():
    from src.llm_runtime import completion_with_fallback_sync

    principal = TrustPrincipal(
        principal_id="op-own",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        session_id="sess-own",
        job_id="job-own",
    )
    own_ctx = InferenceRequestContext(
        principal=principal,
        session_id="sess-own",
        job_id="job-own",
        provenance=(),
        data_digest="a" * 64,
        egress_class=EgressClass.LOCAL_ONLY,
        transformation_digest="b" * 64,
        request_id="req-own-1",
        runtime_path="chat_agent",
        workload=InferenceWorkload.INTERACTIVE,
        requirements=InferenceRequirements(
            capabilities=(),
            context_tokens=100,
            output_tokens=64,
            max_cost_microusd=None,
            max_local_resource_ms=None,
            max_latency_ms=30000,
            task_class="interactive_chat",
        ),
        deadline_at=_FIXED_NOW.timestamp() + 60.0,
        fallback_allowed=False,
        allowed_provider_kinds=("own_server",),
        allowed_profile_ids=("own_server.text",),
    )

    async def fake_read_receipt(_cid: str) -> bytes:
        return b"{}"

    for extra_kwargs in ({"e2ee_v4": True}, {"read_receipt": fake_read_receipt}):
        with pytest.raises(NearAttestationDenied) as exc_info:
            completion_with_fallback_sync(
                messages=[{"role": "user", "content": "Hello"}],
                temperature=0.0,
                max_tokens=64,
                runtime_path="chat_agent",
                request_context=own_ctx,
                **extra_kwargs,
            )
        assert exc_info.value.code == "near_attestation_route_mismatch"


@pytest.mark.asyncio
async def test_near_tee_stream_fails_closed_when_attestation_enabled_without_recipient(monkeypatch):
    from src.llm_runtime import _near_tee_stream

    call = _make_fake_near_call()
    monkeypatch.setattr(settings, "near_attestation_enabled", True)
    monkeypatch.setattr(settings, "near_attestation_intel_root_ca_path", None)
    monkeypatch.setattr(settings, "near_attestation_tdx_collateral_path", None)
    monkeypatch.setattr(settings, "near_attestation_nras_jwks_path", None)
    monkeypatch.setattr(settings, "near_attestation_nras_issuer", None)

    async def fake_prepare(**_kwargs):
        return call

    async def _noop_async(*_args, **_kwargs):
        return None

    with (
        patch("src.model_fabric.near_tee.prepare_near_tee_call", side_effect=fake_prepare),
        patch("src.model_fabric.persist_denied_route", side_effect=_noop_async),
        patch("src.llm_runtime._log_llm_runtime_event", side_effect=_noop_async),
        patch("src.model_fabric.near_tee.near_tee_stream_transport") as mock_plain,
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            async for _delta in _near_tee_stream(
                messages=[{"role": "user", "content": "Hello"}],
                temperature=0.0,
                max_tokens=64,
                request_context=call.context,
                request_id=call.context.request_id,
                runtime_path="chat_agent",
            ):
                pass
    assert exc_info.value.code == "attestation_trust_anchors_unconfigured"
    mock_plain.assert_not_called()

    # With valid anchors configured, still fails closed if no attested_recipient was provided
    with (
        patch("src.model_fabric.near_tee.prepare_near_tee_call", side_effect=fake_prepare),
        patch("src.model_fabric.near_attestation_verifier.load_pinned_attestation_verifiers_from_settings", return_value=object()),
        patch("src.model_fabric.persist_denied_route", side_effect=_noop_async),
        patch("src.llm_runtime._log_llm_runtime_event", side_effect=_noop_async),
        patch("src.model_fabric.near_tee.near_tee_stream_transport") as mock_plain,
    ):
        with pytest.raises(NearAttestationDenied) as exc_info:
            async for _delta in _near_tee_stream(
                messages=[{"role": "user", "content": "Hello"}],
                temperature=0.0,
                max_tokens=64,
                request_context=call.context,
                request_id=call.context.request_id,
                runtime_path="chat_agent",
            ):
                pass
    assert exc_info.value.code == "near_attestation_recipient_required"
    mock_plain.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("outdated_allowed", None),
        ("outdated_sensitive", "near_attestation_tcb_sensitive_route_denied"),
        ("invalid_tcb_not_remapped", "near_attestation_tcb_rejected"),
        ("expected_pin_mismatch", "near_attestation_gateway_peer_mismatch"),
    ],
)
async def test_unmocked_near_tee_attested_completion_end_to_end_tcb_and_receipt(
    accounting_db,
    monkeypatch,
    tmp_path: Path,
    case: str,
    expected_code: str | None,
):
    from dataclasses import replace
    from hashlib import sha256
    import ssl
    import httpx
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from src.model_fabric import near_attestation_evidence
    from src.model_fabric.accounting import bind_accounting_profile, bind_precontact_guard
    from src.model_fabric.near_attestation_policy import VerifiedGpuVerdict, VerifiedTdxReport
    from src.model_fabric.near_tee import near_tee_attested_completion, near_tee_precontact_reason
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.security.trust_contract import canonical_digest
    from tests.near_tee_support import NEAR_TEE_TEXT_PROFILE_ID, write_near_tee_text_configuration
    from tests.test_near_attestation_transport import tls_contexts, wire_headers

    # Reuse accounting_db setup via fixture-free direct call? No — use real tmp_path DB helper via test_inference_accounting.
    from src.db import engine as db_engine
    from src.workflows.job_runtime import DurableJobRepository

    # Test uses the already-active `db` fixture from module pytestmark!
    write_near_tee_text_configuration()
    # Generate synthetic TLS cert + SPKI via cryptography directly
    from cryptography import x509 as _x509
    from cryptography.hazmat.primitives.asymmetric import ec as _ec
    from cryptography.x509.oid import NameOID as _NameOID

    tls_key = _ec.generate_private_key(_ec.SECP256R1())
    subj = _x509.Name([_x509.NameAttribute(_NameOID.COMMON_NAME, "cloud-api.near.ai")])
    tls_cert = (
        _x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(subj)
        .public_key(tls_key.public_key())
        .serial_number(_x509.random_serial_number())
        .not_valid_before(_FIXED_NOW - timedelta(days=1))
        .not_valid_after(_FIXED_NOW + timedelta(days=30))
        .add_extension(_x509.SubjectAlternativeName([_x509.DNSName("cloud-api.near.ai")]), critical=False)
        .sign(tls_key, hashes.SHA256())
    )
    peer_der = tls_cert.public_bytes(serialization.Encoding.DER)
    spki = sha256(
        tls_cert.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    ).digest()

    signer = Ed25519PrivateKey.generate()
    model_pub = signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    compose = b'{"compose":"w1-6c-unmocked"}'
    mr_config_id = b"\x01" + sha256(compose).digest() + b"\x00" * 15
    completion_id = "chatcmpl-w1-6c"
    billing_id = "inf-w1-6c"
    encrypted_response = b'{"encrypted_response":"abcd"}'

    base_call = _make_fake_near_call(allow_outdated_body_secret=(case == "outdated_sensitive"))
    fixed_ctx = replace(
        base_call.context,
        profile_id=NEAR_TEE_TEXT_PROFILE_ID,
    ) if hasattr(base_call.context, "profile_id") else base_call.context
    # Align context data_digest with canonical_digest(body) and durable job authority via request()
    from uuid import NAMESPACE_DNS, uuid5
    from src.model_fabric.configuration import near_tee_profile_for_slot
    from tests.test_inference_accounting import request as make_accounting_request

    billing_id = str(uuid5(NAMESPACE_DNS, completion_id))
    slot = NearTeeSlot(
        model_id=_MODEL,
        max_input_tokens=4096,
        max_output_tokens=1024,
        enabled=True,
        allow_outdated_tcb=True,
    )
    profile = near_tee_profile_for_slot("text", slot)
    candidate = base_call.decision.selected
    fixed_body = dict(base_call.body)
    operation = replace(
        make_accounting_request(f"op-unmocked-{case}"),
        data_digest=canonical_digest(fixed_body),
    )
    fixed_ctx = replace(
        fixed_ctx,
        data_digest=canonical_digest(fixed_body),
        deadline_at=operation.deadline_at,
        allowed_profile_ids=(profile.id,),
    )
    fixed_decision = replace(
        base_call.decision,
        selected=replace(candidate, profile=profile),
    )
    call = replace(
        base_call,
        context=fixed_ctx,
        decision=fixed_decision,
        body=fixed_body,
        key="offline-fixture-key",
    )

    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    bind_accounting_profile(operation.operation_id, profile.id)

    tcb_status_str = "Invalid" if case == "invalid_tcb_not_remapped" else "OutOfDate"
    seen_verify_payload = {"called": False}

    class _Peer:
        def getpeercert(self, *, binary_form):
            assert binary_form is True
            return peer_der

        def get_extra_info(self, name):
            assert name == "ssl_object"
            return self

        async def aclose(self):
            pass

    class _Body(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def __aiter__(self):
            yield self._data

    exact_request: list[bytes] = []
    receipt_fetcher_calls: list[str] = []

    async def intercepted_httpcore(_transport, outgoing):
        if outgoing.url.path == "/v1/attestation/report":
            trace = outgoing.extensions["trace"]
            await trace("connection.start_tls.complete", {"return_value": _Peer()})
            return httpx.Response(200, stream=_Body(b"{}"))
        if outgoing.url.path == "/v1/chat/completions":
            trace = outgoing.extensions["trace"]
            await trace("connection.start_tls.complete", {"return_value": _Peer()})
            await trace("http11.send_request_headers.started", {})
            exact_request.append(outgoing.content)
            return httpx.Response(
                200,
                stream=_Body(encrypted_response),
                headers={"content-type": "application/json", "inference-id": billing_id},
            )
        if outgoing.url.path == "/v1/billing/costs":
            return httpx.Response(
                200,
                stream=_Body(json.dumps({"requests": [{"requestId": billing_id, "costNanoUsd": 500}]}).encode()),
            )
        raise AssertionError(f"unexpected path: {outgoing.url.path}")

    async def verify_gateway(_raw: bytes, nonce: bytes, _deadline: float):
        seen_verify_payload["called"] = True
        return SimpleNamespace(
            quote=VerifiedTdxReport(
                report_data=sha256(model_pub + spki).digest() + nonce,
                mr_config_id=mr_config_id,
                tcb_status=tcb_status_str,
                debug_enabled=False,
            ),
            compose=compose,
            signer=model_pub,
            reported_spki=spki,
        )

    async def verify_model(_raw: bytes, nonce: bytes, _deadline: float):
        return SimpleNamespace(
            quote=VerifiedTdxReport(
                report_data=model_pub + b"\x00" * 0 + nonce,
                mr_config_id=mr_config_id,
                tcb_status=tcb_status_str,
                debug_enabled=False,
            ),
            gpu=VerifiedGpuVerdict(nonce=nonce, overall_passed=True),
            compose=compose,
            model=_MODEL,
            signer=model_pub,
            routing_key=model_pub,
        )

    async def prepare_sdk(plaintext, model_key):
        async def decrypt(response):
            assert response.content == encrypted_response
            return httpx.Response(
                200,
                json={
                    "id": completion_id,
                    "model": _MODEL,
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok-outdated"}}],
                },
            )

        prepared = httpx.Request(
            "POST",
            plaintext.url,
            json={"model": _MODEL, "encrypted_request": "deadbeef"},
            headers={**wire_headers(), "x-model-pub-key": model_key.hex()},
        )
        return SimpleNamespace(request=prepared, decrypt_response=decrypt)

    async def custom_read_receipt(cid: str) -> bytes:
        receipt_fetcher_calls.append(cid)
        message = f"{_MODEL}:{sha256(exact_request[0]).hexdigest()}:{sha256(encrypted_response).hexdigest()}"
        receipt = {
            "text": message,
            "signature": signer.sign(message.encode()).hex(),
            "signing_address": model_pub.hex(),
            "signature_kind": "provider_tee",
            "signing_algo": "ed25519",
        }
        return json.dumps(receipt).encode("utf-8")

    expected_pin = (
        AttestedNearRecipient(model=_MODEL, gateway_spki=b"\x99" * 32, model_key=model_pub)
        if case == "expected_pin_mismatch"
        else None
    )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_httpcore)

    async def admitted(authorize_write):
        return await near_tee_attested_completion(
            call,
            authorize_write=authorize_write,
            verify_gateway=verify_gateway,
            verify_model=verify_model,
            prepare_sdk=prepare_sdk,
            allow_outdated_tcb=True,
            read_receipt=custom_read_receipt,
            expected_recipient=expected_pin,
        )

    with bind_precontact_guard(lambda: near_tee_precontact_reason(call)):
        if expected_code is None:
            outcome = await broker.execute_attested_near(operation, admitted)
            assert outcome.text == "ok-outdated"
            assert outcome.tcb_status is TcbVerificationStatus.OUT_OF_DATE
            assert outcome.tee_verified is False
            assert outcome.amber_disclosure == OUTDATED_TCB_AMBER_DISCLOSURE
            assert outcome.verification_state is StreamVerificationState.RECEIPT_VERIFIED
            assert receipt_fetcher_calls == [completion_id]
        else:
            from src.workflows.inference_accounting import InferenceProviderContactDenied

            with pytest.raises(InferenceProviderContactDenied) as exc_info:
                await broker.execute_attested_near(operation, admitted)
            assert str(exc_info.value) == expected_code
            assert exact_request == []
            assert receipt_fetcher_calls == []


@pytest.mark.asyncio
async def test_voice_ws_retracts_on_timeout_denial_unverified_only_clarification_and_late_events(monkeypatch):
    from src.agent.exceptions import ClarificationRequired
    from src.auth.service import AuthenticatedOperator
    from src.voice import client as voice_client_mod

    operator = AuthenticatedOperator(
        session_id="sess-voice-op-edge",
        principal=TrustPrincipal(
            principal_id="op-voice-edge",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
        ),
        idle_expires_at=_FIXED_NOW + timedelta(hours=1),
        absolute_expires_at=_FIXED_NOW + timedelta(hours=24),
    )

    monkeypatch.setattr(voice_api, "auth_enabled", lambda: False)
    monkeypatch.setattr(voice_api, "local_no_login_active", lambda: True)
    monkeypatch.setattr(voice_api, "authenticate_websocket", lambda _ws: _async_val(operator))
    monkeypatch.setattr(voice_api, "_refresh_voice_operator", lambda op, _sid: _async_val(op))
    monkeypatch.setattr(voice_api, "direct_local_chat_route_error", lambda **_kw: _async_val(None))
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_kw: True)
    monkeypatch.setattr(voice_api, "enter_chat_route", lambda *_a, **_kw: _async_val(({"mode": "legacy"}, "legacy", False)))
    monkeypatch.setattr(voice_api, "get_or_create_profile", lambda: _async_val(SimpleNamespace(onboarding_completed=True)))
    monkeypatch.setattr(
        voice_api,
        "redact_secrets_for_streaming_snapshot",
        lambda full, prev: _async_val((full[prev:], len(full))),
    )
    monkeypatch.setattr(voice_api, "redact_secrets_in_text", lambda text, **_kw: _async_val(text))

    synthesized: list[str] = []

    async def fake_synthesize(text: str, **_kw) -> bytes:
        synthesized.append(text)
        return b"RIFFfakewav:" + text.encode("utf-8")

    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", fake_synthesize)

    # 1. TimeoutError after UNVERIFIED_STREAM retracts and suppresses TTS
    async def stream_timeout(*_a, **_kw):
        emit_attested_stream_event(
            AttestedStreamEvent(verification_state=StreamVerificationState.UNVERIFIED_STREAM, delta="partial timeout")
        )
        yield "partial timeout"
        raise asyncio.TimeoutError()

    s1 = await session_manager.get_or_create(owner_principal_id=operator.principal.principal_id)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", stream_timeout)
    ws1 = _FakeVoiceWebSocket([json.dumps({"type": "voice.turn", "text": "Hi", "session_id": s1.id, "speak": True})])
    await voice_api.websocket_voice(ws1)
    assert synthesized == []
    err1 = [f for f in ws1.sent if f.get("type") == "voice.error"][-1]
    assert err1["retract_stream"] is True and err1["verification_state"] == "receipt_failed"
    assert "retracted" in str(err1["message"])

    # 2. Pre-event NearAttestationDenied says "no output was sent" (not "retracted")
    async def stream_pre_denied(*_a, **_kw):
        if False:
            yield ""
        raise NearAttestationDenied("attestation_trust_anchors_unconfigured")

    s2 = await session_manager.get_or_create(owner_principal_id=operator.principal.principal_id)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", stream_pre_denied)
    ws2 = _FakeVoiceWebSocket([json.dumps({"type": "voice.turn", "text": "Hi", "session_id": s2.id, "speak": True})])
    await voice_api.websocket_voice(ws2)
    assert synthesized == []
    err2 = [f for f in ws2.sent if f.get("type") == "voice.error"][-1]
    assert err2["code"] == "attestation_trust_anchors_unconfigured"
    assert err2["message"] == "NEAR attestation denied; no output was sent."

    # 3. UNVERIFIED_STREAM only (no terminal event) retracts and suppresses TTS + persistence
    async def stream_unverified_only(*_a, **_kw):
        emit_attested_stream_event(
            AttestedStreamEvent(verification_state=StreamVerificationState.UNVERIFIED_STREAM, delta="unverified text")
        )
        yield "unverified text"

    s3 = await session_manager.get_or_create(owner_principal_id=operator.principal.principal_id)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", stream_unverified_only)
    ws3 = _FakeVoiceWebSocket([json.dumps({"type": "voice.turn", "text": "Hi", "session_id": s3.id, "speak": True})])
    await voice_api.websocket_voice(ws3)
    assert synthesized == []
    err3 = [f for f in ws3.sent if f.get("type") == "voice.error"][-1]
    assert err3["retract_stream"] is True and err3["verification_state"] == "receipt_failed"
    assert not any(m["role"] == "assistant" for m in await session_manager.get_messages(s3.id))

    # 4. ClarificationRequired after UNVERIFIED_STREAM retracts instead of persisting clarification
    async def stream_clarification(*_a, **_kw):
        emit_attested_stream_event(
            AttestedStreamEvent(verification_state=StreamVerificationState.UNVERIFIED_STREAM, delta="hmm")
        )
        yield "hmm"
        raise ClarificationRequired(question="Which one?", session_id=s4.id)

    s4 = await session_manager.get_or_create(owner_principal_id=operator.principal.principal_id)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", stream_clarification)
    ws4 = _FakeVoiceWebSocket([json.dumps({"type": "voice.turn", "text": "Hi", "session_id": s4.id, "speak": True})])
    await voice_api.websocket_voice(ws4)
    assert synthesized == []
    assert not any(f.get("type") == "voice.clarification_requested" for f in ws4.sent)
    err4 = [f for f in ws4.sent if f.get("type") == "voice.error"][-1]
    assert err4["retract_stream"] is True and err4["verification_state"] == "receipt_failed"

    # 5. Late UNVERIFIED_STREAM after RECEIPT_VERIFIED must NOT corrupt verified state or block TTS
    async def stream_late_unverified(*_a, **_kw):
        emit_attested_stream_event(
            AttestedStreamEvent(verification_state=StreamVerificationState.UNVERIFIED_STREAM, delta="Clean reply.")
        )
        yield "Clean reply."
        emit_attested_stream_event(
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_VERIFIED,
                is_terminal=True,
                retract_stream=False,
                tcb_status=TcbVerificationStatus.UP_TO_DATE,
                tee_verified=True,
                tts_eligible=True,
                cache_eligible=True,
                context_eligible=True,
                durable_output_adopted=True,
                verified_text="Clean reply.",
            )
        )
        emit_attested_stream_event(
            AttestedStreamEvent(verification_state=StreamVerificationState.UNVERIFIED_STREAM, delta="late noise")
        )

    s5 = await session_manager.get_or_create(owner_principal_id=operator.principal.principal_id)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", stream_late_unverified)
    ws5 = _FakeVoiceWebSocket([json.dumps({"type": "voice.turn", "text": "Hi", "session_id": s5.id, "speak": True})])
    await voice_api.websocket_voice(ws5)
    assert synthesized == ["Clean reply."]
    finals5 = [f for f in ws5.sent if f.get("type") == "voice.final"]
    assert len(finals5) == 1
    assert finals5[0]["verification_state"] == "receipt_verified"
    assert finals5[0]["tee_verified"] is True

"""Release 3 D4 (#1472) NEAR tiered attestation and plaintext SSE receipt-gate tests.

Strictly provider-free and deterministic: zero live NEAR/Intel/NVIDIA network calls,
intercepted transports, and offline local Ed25519 fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from hashlib import sha256
import json
import ssl
from types import SimpleNamespace
from uuid import NAMESPACE_DNS, uuid5

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from config.settings import settings
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.model_fabric import near_attestation_evidence, near_attestation_transport
from src.model_fabric.accounting import bind_accounting_profile
from src.model_fabric.caller_context import build_canonical_inference_context
from src.model_fabric.configuration import (
    ModelFabricConfiguration,
    NearTeeSetup,
    NearTeeSlot,
    _configuration_from_payload,
    _configuration_payload,
    near_tee_profile_for_slot,
    read_model_fabric_configuration,
    validate_near_tee_slot,
)
from src.model_fabric.effective_policy import _policy_digest
from src.model_fabric.near_attestation_evidence import (
    _ATTESTATION_ROUTE_CACHE,
    _MAX_ATTESTATION_CACHE_ENTRIES,
    VerifiedGatewayReport,
    VerifiedModelReport,
    cache_near_attestation_binding,
    current_near_attestation_cache_epoch,
    get_cached_near_attestation_binding,
    invalidate_near_attestation_cache,
    latest_near_attestation_status_for_slot,
    resolve_attested_near_recipient,
)
from src.model_fabric.near_attestation_policy import (
    OUTDATED_TCB_AMBER_DISCLOSURE,
    OUTDATED_TCB_REFUSAL_MESSAGE,
    AttestedNearRecipient,
    NearAttestationDenied,
    NearPreparedWrite,
    StreamVerificationState,
    TcbVerificationStatus,
    VerifiedGpuVerdict,
    VerifiedTdxReport,
    check_gateway_binding,
    check_model_binding,
    check_prepared_near_write,
    contains_secret_markers,
    is_non_overridable_sensitive_route,
    payload_contains_secret_markers,
)
from src.model_fabric.near_attested_signature import (
    build_near_signature_message,
    verify_near_completion_signature,
)
from src.model_fabric.near_client import stream_near_events
from src.model_fabric.near_tee import (
    AttestedStreamController,
    AttestedStreamEvent,
    NearTeeCall,
    NearTeeError,
    NearTeeStreamState,
    assert_near_streaming_mode_supported,
    near_tee_attested_completion,
    near_tee_attested_plaintext_stream_transport,
)
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.workflows.inference_accounting import InferenceProviderContactDenied
from src.workflows.job_runtime import DurableJobRepository
from src.workspace.accounting_witness import configuration_digest
from tests.model_fabric_support import keyless_openrouter, model_fabric_workspace  # noqa: F401
from tests.near_tee_support import (
    NEAR_TEE_TEXT_MODEL,
    NEAR_TEE_TEXT_PROFILE_ID,
    write_near_tee_text_configuration,
)
from tests.support.accounting import accounting_db  # noqa: F401
from tests.test_inference_accounting import request as make_admission_request
from tests.test_near_attestation_transport import (
    APPROVED_BODY_DIGEST,
    CLIENT_KEY,
    MODEL_KEY,
    tls_contexts,  # noqa: F401
    wire_headers,
)
from tests.test_near_tee_streaming_tools import (
    MESSAGES as STREAM_MESSAGES,
    StreamingNear,
    _ready as prepare_ready_streaming_slot,
)
from tests.test_near_tee_text_slot import (  # noqa: F401
    PROVIDER_KEY,
    TEXT_MODEL,
    NearFixture,
    _configure as configure_near_tee_via_api,
    _login as login_operator,
    isolated_broker,
    slot_payload,
)


NONCE = bytes.fromhex("2618a894b9f360218faf3e92e593212c6f41317503fdcba404a14fd9fefd2a57")
SPKI = bytes.fromhex("73862c254372091cc6895b900111503860694f8916ebf0c63b18d245ba8ba5ad")
GATEWAY_SIGNER = b"g" * 32
MODEL_SIGNER = b"m" * 32
COMPOSE = b'{"name":"d4-fixture-compose"}'
MEASUREMENT = b"\x01" + sha256(COMPOSE).digest() + b"\x00" * 15
FIXTURE_KEY = "offline-d4-fixture-key"
GATEWAY_JSON = b'{"gateway_attestation":{}}'
MODEL_JSON = b'{"all_attestations":[{}]}'


def _make_quote(
    binding: bytes,
    nonce: bytes = NONCE,
    *,
    tcb_status: str = TcbVerificationStatus.UP_TO_DATE.value,
    debug_enabled: bool = False,
    mr_config_id: bytes = MEASUREMENT,
) -> VerifiedTdxReport:
    return VerifiedTdxReport(
        report_data=binding + nonce,
        mr_config_id=mr_config_id,
        tcb_status=tcb_status,
        debug_enabled=debug_enabled,
    )


def _sign_receipt(
    private_key: Ed25519PrivateKey,
    *,
    model: str,
    wire_request: bytes,
    wire_response: bytes,
    signature_kind: str = "provider_tee",
    signing_address: str | None = None,
    tamper_signature: bool = False,
) -> bytes:
    message = build_near_signature_message(model, wire_request, wire_response)
    sig_hex = "00" * 64 if tamper_signature else private_key.sign(message.encode("utf-8")).hex()
    pub_hex = signing_address if signing_address is not None else private_key.public_key().public_bytes_raw().hex()
    payload = {
        "text": message,
        "signature": sig_hex,
        "signing_address": pub_hex,
        "signing_algo": "ed25519",
        "signature_kind": signature_kind,
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


class _FixtureByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class _FixtureTlsPeer:
    def __init__(self, peer_der: bytes) -> None:
        self._peer_der = peer_der
        self.closed = False

    def getpeercert(self, *, binary_form: bool):
        assert binary_form is True
        return self._peer_der

    def get_extra_info(self, name: str):
        assert name == "ssl_object"
        return self

    async def aclose(self) -> None:
        self.closed = True


def _install_pinned_near_transport(monkeypatch, near, *, peer_der: bytes):
    """Drive NearPinnedGatewayTransport's real trace hook offline and delegate to ``near.handler``."""
    peers: list[_FixtureTlsPeer] = []

    async def intercepted_pinned(_transport, outgoing: httpx.Request) -> httpx.Response:
        trace = outgoing.extensions["trace"]
        peer = _FixtureTlsPeer(peer_der)
        peers.append(peer)
        await trace("connection.start_tls.complete", {"return_value": peer})
        await trace("http11.send_request_headers.started", {})
        return near.handler(outgoing)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_pinned)
    return peers


# ── 1. Default UpToDate fail-closed & zero bytes sent on preflight refusal ──────


@pytest.mark.parametrize(
    ("tcb_status", "debug_enabled", "nonce", "compose", "spki", "gpu_passed", "expected_code"),
    [
        (TcbVerificationStatus.OUT_OF_DATE.value, False, NONCE, COMPOSE, SPKI, True, "near_attestation_tcb_rejected"),
        (TcbVerificationStatus.REVOKED.value, False, NONCE, COMPOSE, SPKI, True, "near_attestation_tcb_revoked"),
        (TcbVerificationStatus.DEBUG_ENABLED.value, False, NONCE, COMPOSE, SPKI, True, "near_attestation_debug_quote"),
        (TcbVerificationStatus.UP_TO_DATE.value, True, NONCE, COMPOSE, SPKI, True, "near_attestation_debug_quote"),
        (TcbVerificationStatus.INVALID.value, False, NONCE, COMPOSE, SPKI, True, "near_attestation_tcb_rejected"),
        (TcbVerificationStatus.UNVERIFIED.value, False, NONCE, COMPOSE, SPKI, True, "near_attestation_tcb_rejected"),
        (TcbVerificationStatus.UP_TO_DATE.value, False, b"n" * 32, COMPOSE, SPKI, True, "near_attestation_nonce_mismatch"),
        (TcbVerificationStatus.UP_TO_DATE.value, False, NONCE, COMPOSE + b"!", SPKI, True, "near_attestation_compose_mismatch"),
        (TcbVerificationStatus.UP_TO_DATE.value, False, NONCE, COMPOSE, b"s" * 32, True, "near_attestation_gateway_peer_mismatch"),
        (TcbVerificationStatus.UP_TO_DATE.value, False, NONCE, COMPOSE, SPKI, False, "near_attestation_gpu_rejected"),
    ],
)
def test_default_uptodate_fail_closed_rejects_bad_evidence(
    tcb_status, debug_enabled, nonce, compose, spki, gpu_passed, expected_code
):
    gw_quote = _make_quote(
        sha256(GATEWAY_SIGNER + SPKI).digest(),
        nonce=NONCE,
        tcb_status=tcb_status,
        debug_enabled=debug_enabled,
    )
    if not gpu_passed:
        # GPU verdict belongs to the model check; gateway passes, model fails.
        gw_eval = check_gateway_binding(
            _make_quote(sha256(GATEWAY_SIGNER + SPKI).digest()),
            nonce=NONCE,
            compose=COMPOSE,
            signer=GATEWAY_SIGNER,
            observed_spki=SPKI,
            reported_spki=SPKI,
        )
        assert gw_eval.tcb_status is TcbVerificationStatus.UP_TO_DATE and gw_eval.tee_verified is True
        with pytest.raises(NearAttestationDenied) as exc_info:
            check_model_binding(
                _make_quote(MODEL_SIGNER),
                VerifiedGpuVerdict(nonce=NONCE, overall_passed=False),
                nonce=NONCE,
                compose=COMPOSE,
                expected_model=NEAR_TEE_TEXT_MODEL,
                reported_model=NEAR_TEE_TEXT_MODEL,
                signer=MODEL_SIGNER,
                routing_key=MODEL_SIGNER,
                layout="signer",
            )
        assert exc_info.value.code == expected_code
        return

    with pytest.raises(NearAttestationDenied) as exc_info:
        check_gateway_binding(
            gw_quote,
            nonce=nonce,
            compose=compose,
            signer=GATEWAY_SIGNER,
            observed_spki=spki,
            reported_spki=SPKI,
        )
    assert exc_info.value.code == expected_code
    if tcb_status == TcbVerificationStatus.OUT_OF_DATE.value:
        assert exc_info.value.operator_message == OUTDATED_TCB_REFUSAL_MESSAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_case", "expected_code"),
    [
        ("out_of_date", "near_attestation_tcb_rejected"),
        ("revoked", "near_attestation_tcb_revoked"),
        ("debug_enabled", "near_attestation_debug_quote"),
        ("wrong_nonce", "near_attestation_nonce_mismatch"),
        ("wrong_compose", "near_attestation_compose_mismatch"),
        ("wrong_spki", "near_attestation_gateway_peer_mismatch"),
        ("invalid_gpu", "near_attestation_gpu_rejected"),
    ],
)
async def test_default_preflight_refusal_sends_zero_inference_bytes(
    accounting_db, tls_contexts, tmp_path, monkeypatch, failure_case, expected_code
):
    write_near_tee_text_configuration()
    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    operation = make_admission_request(f"d4-refuse-{failure_case}")
    bind_accounting_profile(operation.operation_id, NEAR_TEE_TEXT_PROFILE_ID)
    inference_writes: list[bytes] = []

    class _Peer:
        def getpeercert(self, *, binary_form):
            assert binary_form is True
            return peer_der

        def get_extra_info(self, name):
            assert name == "ssl_object"
            return self

        async def aclose(self):
            pass

    async def intercepted_httpcore(_transport, outgoing):
        if outgoing.url.path == "/v1/chat/completions":
            inference_writes.append(outgoing.content)
            raise AssertionError("Refused preflight must never write inference bytes")
        assert outgoing.url.path == "/v1/attestation/report"
        trace = outgoing.extensions["trace"]
        await trace("connection.start_tls.complete", {"return_value": _Peer()})
        await trace("http11.send_request_headers.started", {})
        raw = MODEL_JSON if "model" in outgoing.url.params else GATEWAY_JSON
        return httpx.Response(200, stream=_FixtureByteStream([raw]))

    async def verify_gateway(_raw, nonce, _deadline):
        reported_spki = b"@" * 32 if failure_case == "wrong_spki" else spki
        gw_tcb = TcbVerificationStatus.OUT_OF_DATE.value if failure_case == "out_of_date" else TcbVerificationStatus.UP_TO_DATE.value
        gw_tcb = TcbVerificationStatus.REVOKED.value if failure_case == "revoked" else gw_tcb
        gw_debug = failure_case == "debug_enabled"
        gw_nonce = b"z" * 32 if failure_case == "wrong_nonce" else nonce
        gw_compose = COMPOSE + b"tampered" if failure_case == "wrong_compose" else COMPOSE
        return VerifiedGatewayReport(
            _make_quote(
                sha256(GATEWAY_SIGNER + reported_spki).digest(),
                nonce=gw_nonce,
                tcb_status=gw_tcb,
                debug_enabled=gw_debug,
            ),
            gw_compose,
            GATEWAY_SIGNER,
            reported_spki,
        )

    async def verify_model(_raw, nonce, _deadline):
        return VerifiedModelReport(
            _make_quote(MODEL_SIGNER, nonce=nonce),
            VerifiedGpuVerdict(nonce=nonce, overall_passed=(failure_case != "invalid_gpu")),
            COMPOSE,
            NEAR_TEE_TEXT_MODEL,
            MODEL_SIGNER,
            MODEL_SIGNER,
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_httpcore)

    async def send(authorize_write):
        await resolve_attested_near_recipient(
            model=NEAR_TEE_TEXT_MODEL,
            key=FIXTURE_KEY,
            deadline_at=operation.deadline_at,
            verify_gateway=verify_gateway,
            verify_model=verify_model,
            allow_outdated_tcb=False,
            task_class="interactive_chat",
            runtime_path="chat_agent",
        )
        assert await authorize_write() is True
        return {}

    with pytest.raises(InferenceProviderContactDenied, match=expected_code):
        await broker.execute_attested_near(operation, send)
    assert inference_writes == []
    row = (await DurableJobRepository().inference_accounting_snapshot())["operations"][0]
    assert row["contact_started_at"] is None
    assert row["recovery_reason"] == "provider_contact_denied"


# ── 2. Closed default-deny sensitive route classifier & allow_outdated_tcb=True ─


@pytest.mark.parametrize(
    ("task_class", "payload_text", "secret_markers", "runtime_path"),
    [
        # Secret / credential markers in payload_text on otherwise eligible chat
        ("interactive_chat", "Read vault:near_api_key please", None, "chat_agent"),
        ("interactive_chat", "Load vault://secrets/github", None, "chat_agent"),
        ("interactive_chat", "Use secret-ref:mail_oauth", None, "chat_agent"),
        ("interactive_chat", "Fetch secret://slack/bot", None, "chat_agent"),
        ("interactive_chat", "Authorization: Bearer eyJhbGciOi...", None, "chat_agent"),
        ("interactive_chat", "Header Bearer ", None, "chat_agent"),
        ("interactive_chat", "-----BEGIN PRIVATE KEY-----\nMIIE", None, "chat_agent"),
        ("interactive_chat", "-----BEGIN RSA PRIVATE KEY-----\nMIIE", None, "chat_agent"),
        ("interactive_chat", "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Bl", None, "chat_agent"),
        # Caller-supplied explicit secret_markers
        ("interactive_chat", "Benign prompt", ("vault:openai",), "chat_agent"),
        ("interactive_chat", "Benign prompt", ["secret-ref:pat"], "chat_agent"),
        # Sensitive task classes: vision, embeddings, connectors, doc compare, repo work, unknown
        ("vision_analysis", "Describe screenshot", None, None),
        ("screenshot_vision", "Describe screenshot", None, None),
        ("memory_embedding", "Embed memory fact", None, None),
        ("embeddings", "Embed memory fact", None, None),
        ("mail_reply_draft", "Draft reply", None, None),
        ("mail", "Mail payload", None, None),
        ("calendar", "Calendar payload", None, None),
        ("meeting_prep", "Calendar meeting notes", None, None),
        ("github", "GitHub private issue", None, None),
        ("m365", "M365 private mail", None, None),
        ("slack", "Slack DM payload", None, None),
        ("document_compare", "Compare contracts", None, None),
        ("private_document_comparison", "Compare contracts", None, None),
        ("repository_repair", "Patch repo bug", None, None),
        ("repository_work", "Edit source file", None, None),
        ("agent_reasoning", "Background repo task", None, None),
        ("report_synthesis", "Mail/calendar synthesis", None, None),
        ("memory_synthesis", "Canonical memory summary", None, None),
        ("unknown_task_class", "Hello", None, None),
        ("", "Hello", None, None),
        (None, "Hello", None, None),
        # Sensitive runtime paths even under interactive_chat task_class
        ("interactive_chat", "Hello", None, "vault_keeper"),
        ("interactive_chat", "Hello", None, "memory_keeper"),
        ("interactive_chat", "Hello", None, "file_worker"),
        ("interactive_chat", "Hello", None, "mcp_gmail"),
        ("interactive_chat", "Hello", None, "mcp_calendar"),
        ("interactive_chat", "Hello", None, "mcp_github"),
        ("interactive_chat", "Hello", None, "mcp_m365"),
        ("interactive_chat", "Hello", None, "mcp_slack"),
        ("interactive_chat", "Hello", None, "repository_repair"),
        ("interactive_chat", "Hello", None, "screenshot_image_analysis"),
        ("interactive_chat", "Hello", None, "memory_embedding"),
        ("interactive_chat", "Hello", None, "unclassified_runtime_path"),
    ],
)
def test_allow_outdated_tcb_still_fails_closed_on_every_sensitive_route_and_marker(
    task_class, payload_text, secret_markers, runtime_path
):
    assert is_non_overridable_sensitive_route(
        task_class,
        payload_text=payload_text,
        secret_markers=secret_markers,
        runtime_path=runtime_path,
    ) is True
    outdated_gw = _make_quote(
        sha256(GATEWAY_SIGNER + SPKI).digest(),
        tcb_status=TcbVerificationStatus.OUT_OF_DATE.value,
    )
    with pytest.raises(NearAttestationDenied) as gw_exc:
        check_gateway_binding(
            outdated_gw,
            nonce=NONCE,
            compose=COMPOSE,
            signer=GATEWAY_SIGNER,
            observed_spki=SPKI,
            reported_spki=SPKI,
            allow_outdated_tcb=True,
            task_class=task_class,
            payload_text=payload_text,
            secret_markers=secret_markers,
            runtime_path=runtime_path,
        )
    assert gw_exc.value.code == "near_attestation_tcb_sensitive_route_denied"

    outdated_model = _make_quote(
        MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.OUT_OF_DATE.value,
    )
    with pytest.raises(NearAttestationDenied) as model_exc:
        check_model_binding(
            outdated_model,
            VerifiedGpuVerdict(nonce=NONCE, overall_passed=True),
            nonce=NONCE,
            compose=COMPOSE,
            expected_model=NEAR_TEE_TEXT_MODEL,
            reported_model=NEAR_TEE_TEXT_MODEL,
            signer=MODEL_SIGNER,
            routing_key=MODEL_SIGNER,
            layout="signer",
            allow_outdated_tcb=True,
            task_class=task_class,
            payload_text=payload_text,
            secret_markers=secret_markers,
            runtime_path=runtime_path,
        )
    assert model_exc.value.code == "near_attestation_tcb_sensitive_route_denied"


def test_non_text_slots_and_embeddings_reject_outdated_tcb_at_config_and_write_boundaries():
    vision_slot = NearTeeSlot(
        model_id="Qwen/Qwen3.8-27B",
        max_input_tokens=8192,
        max_output_tokens=1024,
        allow_outdated_tcb=True,
    )
    with pytest.raises(ValueError, match="near_tee_allow_outdated_tcb_text_slot_only"):
        validate_near_tee_slot("vision", vision_slot)

    embedding_slot = NearTeeSlot(
        model_id="Qwen/Qwen3-Embedding-0.6B",
        max_input_tokens=8192,
        max_output_tokens=1,
        max_batch_size=8,
        allow_outdated_tcb=True,
    )
    with pytest.raises(ValueError, match="near_tee_allow_outdated_tcb_text_slot_only"):
        validate_near_tee_slot("embedding", embedding_slot)

    outdated_recipient = AttestedNearRecipient(
        model=NEAR_TEE_TEXT_MODEL,
        gateway_spki=SPKI,
        model_key=MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.OUT_OF_DATE,
        tee_verified=False,
        amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
    )
    wire_body = b'{"model":"Qwen/Qwen3.8-27B","encrypted_request":"abcd"}'
    prepared = NearPreparedWrite(
        operation_id="op-emb",
        profile_hash="h" * 64,
        path="/embeddings",
        recipient=outdated_recipient,
        approved_body_sha256=APPROVED_BODY_DIGEST,
        wire_body_sha256=sha256(wire_body).digest(),
    )
    with pytest.raises(NearAttestationDenied, match="near_attestation_tcb_sensitive_route_denied"):
        check_prepared_near_write(
            prepared,
            operation_id="op-emb",
            profile_hash="h" * 64,
            path="/embeddings",
            model=NEAR_TEE_TEXT_MODEL,
            no_aliasing=True,
            approved_body_sha256=APPROVED_BODY_DIGEST,
            wire_body=wire_body,
            routing_key=MODEL_SIGNER,
            observed_gateway_spki=SPKI,
        )

    # Structural invariant: OutOfDate can never carry tee_verified=True.
    with pytest.raises(NearAttestationDenied, match="near_attestation_tcb_state_invalid"):
        AttestedNearRecipient(
            model=NEAR_TEE_TEXT_MODEL,
            gateway_spki=SPKI,
            model_key=MODEL_SIGNER,
            tcb_status=TcbVerificationStatus.OUT_OF_DATE,
            tee_verified=True,
            amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
        )


# ── 3. Eligible non-sensitive chat override, operator-only toggle, cache invalidation ─


@pytest.mark.asyncio
async def test_allow_outdated_tcb_admits_eligible_chat_with_amber_disclosure_and_refuses_revoked_debug(
    accounting_db, tls_contexts, tmp_path, monkeypatch
):
    settings_cfg = write_near_tee_text_configuration()
    profile = near_tee_profile_for_slot("text", settings_cfg.near_tee.slots["text"])
    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    report_fetches = 0

    class _Peer:
        def getpeercert(self, *, binary_form):
            assert binary_form is True
            return peer_der

        def get_extra_info(self, name):
            assert name == "ssl_object"
            return self

        async def aclose(self):
            pass

    async def intercepted_httpcore(_transport, outgoing):
        nonlocal report_fetches
        report_fetches += 1
        trace = outgoing.extensions["trace"]
        await trace("connection.start_tls.complete", {"return_value": _Peer()})
        await trace("http11.send_request_headers.started", {})
        raw = MODEL_JSON if "model" in outgoing.url.params else GATEWAY_JSON
        return httpx.Response(200, stream=_FixtureByteStream([raw]))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_httpcore)

    async def verify_gateway_outdated(_raw, nonce, _deadline):
        return VerifiedGatewayReport(
            _make_quote(
                sha256(GATEWAY_SIGNER + spki).digest(),
                nonce=nonce,
                tcb_status=TcbVerificationStatus.OUT_OF_DATE.value,
            ),
            COMPOSE,
            GATEWAY_SIGNER,
            spki,
        )

    async def verify_model_uptodate(_raw, nonce, _deadline):
        return VerifiedModelReport(
            _make_quote(MODEL_SIGNER, nonce=nonce, tcb_status=TcbVerificationStatus.UP_TO_DATE.value),
            VerifiedGpuVerdict(nonce=nonce, overall_passed=True),
            COMPOSE,
            NEAR_TEE_TEXT_MODEL,
            MODEL_SIGNER,
            MODEL_SIGNER,
        )

    assert is_non_overridable_sensitive_route(
        "interactive_chat",
        payload_text="Explain how HTTP caching works.",
        runtime_path="chat_agent",
    ) is False

    op1 = make_admission_request("d4-outdated-ok-1")
    bind_accounting_profile(op1.operation_id, NEAR_TEE_TEXT_PROFILE_ID)

    async def resolve_once(authorize_write):
        recipient = await resolve_attested_near_recipient(
            model=NEAR_TEE_TEXT_MODEL,
            key=FIXTURE_KEY,
            deadline_at=op1.deadline_at,
            verify_gateway=verify_gateway_outdated,
            verify_model=verify_model_uptodate,
            allow_outdated_tcb=True,
            task_class="interactive_chat",
            payload_text="Explain how HTTP caching works.",
            runtime_path="chat_agent",
            slot_name="text",
            profile_hash=profile.contract_hash,
            use_cache=True,
        )
        assert await authorize_write() is True
        return recipient

    recipient = await broker.execute_attested_near(op1, resolve_once)
    assert recipient.tcb_status is TcbVerificationStatus.OUT_OF_DATE
    assert recipient.tee_verified is False
    assert recipient.amber_disclosure == OUTDATED_TCB_AMBER_DISCLOSURE
    assert report_fetches == 2

    # Cached OutOfDate binding is reusable for another non-sensitive chat call...
    cached_ok = get_cached_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        model=NEAR_TEE_TEXT_MODEL,
        allow_outdated_tcb=True,
        task_class="interactive_chat",
        payload_text="Another normal chat question.",
        runtime_path="chat_agent",
    )
    assert cached_ok == recipient
    # ...but NEVER returned for a sensitive route or vault-bearing payload!
    assert get_cached_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        model=NEAR_TEE_TEXT_MODEL,
        allow_outdated_tcb=True,
        task_class="interactive_chat",
        payload_text="Use vault:secret_token",
        runtime_path="chat_agent",
    ) is None
    assert get_cached_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        model=NEAR_TEE_TEXT_MODEL,
        allow_outdated_tcb=False,
        task_class="interactive_chat",
        runtime_path="chat_agent",
    ) is None

    # Revoked and DebugEnabled STILL fail closed even with allow_outdated_tcb=True on chat_agent.
    for bad_tcb, bad_debug, expected_err in (
        (TcbVerificationStatus.REVOKED.value, False, "near_attestation_tcb_revoked"),
        (TcbVerificationStatus.DEBUG_ENABLED.value, False, "near_attestation_debug_quote"),
        (TcbVerificationStatus.OUT_OF_DATE.value, True, "near_attestation_debug_quote"),
    ):
        with pytest.raises(NearAttestationDenied) as refused:
            check_model_binding(
                _make_quote(MODEL_SIGNER, tcb_status=bad_tcb, debug_enabled=bad_debug),
                VerifiedGpuVerdict(nonce=NONCE, overall_passed=True),
                nonce=NONCE,
                compose=COMPOSE,
                expected_model=NEAR_TEE_TEXT_MODEL,
                reported_model=NEAR_TEE_TEXT_MODEL,
                signer=MODEL_SIGNER,
                routing_key=MODEL_SIGNER,
                layout="signer",
                allow_outdated_tcb=True,
                task_class="interactive_chat",
                payload_text="Benign question",
                runtime_path="chat_agent",
            )
        assert refused.value.code == expected_err


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_operator_only_toggle_projects_amber_disclosure_and_invalidates_cache(
    client, model_fabric_workspace, keyless_openrouter, monkeypatch
):
    from src.api.model_fabric_settings import model_fabric_runtime_status

    NearFixture().install(monkeypatch)
    await login_operator(client, monkeypatch)
    await configure_near_tee_via_api(client)

    configured = read_model_fabric_configuration()
    text_slot = configured.near_tee.slots["text"]
    profile = near_tee_profile_for_slot("text", text_slot)

    # Seed an UpToDate binding in cache before toggling allow_outdated_tcb.
    uptodate_recipient = AttestedNearRecipient(
        model=text_slot.model_id,
        gateway_spki=SPKI,
        model_key=MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.UP_TO_DATE,
        tee_verified=True,
        amber_disclosure=None,
    )
    cache_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        recipient=uptodate_recipient,
        allow_outdated_tcb=False,
    )
    assert latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=text_slot.model_id
    ) is not None

    # Agent / runtime principal, service principal, SESSION_LOW_RISK grant, and tool headers are REFUSED.
    for forbidden_principal, extra_headers in (
        (
            TrustPrincipal(
                principal_id="agent:runtime",
                principal_type=PrincipalType.SERAPH_RUNTIME,
                authenticated=True,
                grants=(AuthorityGrant.MODEL_INFERENCE,),
                session_id="sess-agent",
            ),
            {},
        ),
        (
            TrustPrincipal(
                principal_id="service:worker",
                principal_type=PrincipalType.SERVICE,
                authenticated=True,
                grants=(AuthorityGrant.MODEL_INFERENCE,),
                job_id="job-1",
            ),
            {},
        ),
        (
            TrustPrincipal(
                principal_id="operator:low-risk",
                principal_type=PrincipalType.OPERATOR,
                authenticated=True,
                grants=("SESSION_LOW_RISK",),
                session_id="sess-low",
            ),
            {},
        ),
        (None, {"x-seraph-grant-scope": "SESSION_LOW_RISK"}),
        (None, {"x-seraph-agent-tool": "true"}),
    ):
        tokens = (
            set_runtime_context("sess-guard", "high_risk", trust_principal=forbidden_principal)
            if forbidden_principal is not None
            else None
        )
        try:
            denied = await client.put(
                "/api/settings/model-fabric",
                json={
                    "expected_policy_revision": 5,
                    "near_tee": {
                        "slots": {
                            "text": slot_payload(allow_outdated_tcb=True),
                        }
                    },
                },
                headers=extra_headers,
            )
            assert denied.status_code == 403, denied.text
            assert denied.json()["detail"] == "near_tee_allow_outdated_tcb_operator_only"
        finally:
            if tokens is not None:
                reset_runtime_context(tokens)

    # Non-text slot toggle is rejected with 422.
    vision_rejected = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": 5,
            "near_tee": {
                "slots": {
                    "vision": {
                        "model_id": TEXT_MODEL,
                        "enabled": False,
                        "max_input_tokens": 8192,
                        "max_output_tokens": 1024,
                        "timeout_seconds": 20,
                        "allow_outdated_tcb": True,
                    }
                }
            },
        },
    )
    assert vision_rejected.status_code == 422
    assert vision_rejected.json()["detail"] == "near_tee_allow_outdated_tcb_text_slot_only"

    # Direct authenticated operator toggles allow_outdated_tcb=True -> succeeds & invalidates cache!
    enabled_resp = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": 5,
            "near_tee": {
                "slots": {
                    "text": slot_payload(allow_outdated_tcb=True),
                }
            },
        },
    )
    assert enabled_resp.status_code == 200, enabled_resp.text
    assert latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=text_slot.model_id
    ) is None
    assert enabled_resp.json()["near_tee"]["slots"]["text"]["allow_outdated_tcb"] is True

    # Simulate an admitted OutOfDate binding under allow_outdated_tcb=True.
    outdated_recipient = AttestedNearRecipient(
        model=text_slot.model_id,
        gateway_spki=SPKI,
        model_key=MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.OUT_OF_DATE,
        tee_verified=False,
        amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
    )
    cache_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        recipient=outdated_recipient,
        allow_outdated_tcb=True,
    )

    # Settings & effective-route runtime status projections MUST keep tee_verified=False
    # and emit explicit tcb_status="OutOfDate" + amber_disclosure.
    settings_body = (await client.get("/api/settings/model-fabric")).json()
    assert settings_body["near_tee"]["tee_verified"] is False
    assert settings_body["near_tee"]["tcb_status"] == "OutOfDate"
    assert settings_body["near_tee"]["amber_disclosure"] == OUTDATED_TCB_AMBER_DISCLOSURE
    text_proj = settings_body["near_tee"]["slots"]["text"]
    assert text_proj["tee_verified"] is False
    assert text_proj["tcb_status"] == "OutOfDate"
    assert text_proj["amber_disclosure"] == OUTDATED_TCB_AMBER_DISCLOSURE
    assert text_proj["allow_outdated_tcb"] is True

    runtime_status = await model_fabric_runtime_status("near_tee.text")
    readiness = runtime_status["inference_readiness"]
    assert readiness["tee_verified"] is False
    assert readiness["tcb_status"] == "OutOfDate"
    assert readiness["amber_disclosure"] == OUTDATED_TCB_AMBER_DISCLOSURE

    # Toggling allow_outdated_tcb back to False immediately invalidates cached binding!
    disabled_resp = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": 7,
            "near_tee": {
                "slots": {
                    "text": slot_payload(allow_outdated_tcb=False),
                }
            },
        },
    )
    assert disabled_resp.status_code == 200, disabled_resp.text
    assert latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=text_slot.model_id, allow_outdated_tcb=False
    ) is None
    assert latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=text_slot.model_id, allow_outdated_tcb=True
    ) is None
    after = disabled_resp.json()["near_tee"]["slots"]["text"]
    assert after["allow_outdated_tcb"] is False
    assert after["tcb_status"] == "Unverified"
    assert after["tee_verified"] is False
    assert after["amber_disclosure"] is None


# ── 4. Plaintext SSE incremental streaming + terminal Ed25519 receipt gate ──────


def _build_sse_chunks(
    *,
    completion_id: str,
    model: str,
    deltas: list[dict[str, object]],
    finish_reason: str = "stop",
) -> tuple[list[dict[str, object]], bytes]:
    events: list[dict[str, object]] = []
    for index, delta in enumerate(deltas):
        payload: dict[str, object] = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": delta}],
        }
        events.append(payload)
    events.append(
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
        }
    )
    raw = b"".join(
        ("data: " + json.dumps(event, separators=(",", ":")) + "\n\n").encode("utf-8")
        for event in events
    ) + b"data: [DONE]\n\n"
    return events, raw


@pytest.mark.parametrize(
    ("tcb_status", "expected_tee_verified", "expected_disclosure"),
    [
        (TcbVerificationStatus.UP_TO_DATE, True, None),
        (TcbVerificationStatus.OUT_OF_DATE, False, OUTDATED_TCB_AMBER_DISCLOSURE),
    ],
)
def test_plaintext_sse_controller_streams_unverified_withholds_tools_and_promotes_on_valid_receipt(
    tcb_status, expected_tee_verified, expected_disclosure
):
    private_key = Ed25519PrivateKey.generate()
    model_key = private_key.public_key().public_bytes_raw()
    recipient = AttestedNearRecipient(
        model=NEAR_TEE_TEXT_MODEL,
        gateway_spki=SPKI,
        model_key=model_key,
        tcb_status=tcb_status,
        tee_verified=expected_tee_verified,
        amber_disclosure=expected_disclosure,
    )
    wire_request = json.dumps(
        {"model": NEAR_TEE_TEXT_MODEL, "messages": [{"role": "user", "content": "Check weather"}], "stream": True},
        separators=(",", ":"),
    ).encode("utf-8")
    controller = AttestedStreamController(
        recipient=recipient,
        wire_request=wire_request,
        tool_names=("get_weather",),
        tool_choice="auto",
    )

    events, wire_response = _build_sse_chunks(
        completion_id="chatcmpl-d4-tool-1",
        model=NEAR_TEE_TEXT_MODEL,
        deltas=[
            {"role": "assistant", "content": "Checking ", "reasoning_content": "HIDDEN_COT"},
            {"content": "weather..."},
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_weather_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":'},
                    }
                ]
            },
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "function": {"arguments": '"Paris"}'},
                    }
                ]
            },
        ],
        finish_reason="tool_calls",
    )
    controller.record_wire_chunk(wire_response)

    emitted: list[AttestedStreamEvent] = []
    for sse_event in events:
        chunk = controller.consume_sse_event(sse_event)
        if chunk is not None:
            emitted.append(chunk)
        # During the unverified stream, NOTHING is eligible for TTS, cache, context, tools, or adoption!
        assert controller.tts_output() is None
        assert controller.cache_output() is None
        assert controller.followup_context_output() is None
        assert controller.released_tool_calls() == ()
        assert controller.durable_adoption_payload() is None

    assert [item.delta for item in emitted] == ["Checking ", "weather..."]
    for item in emitted:
        assert item.verification_state is StreamVerificationState.UNVERIFIED_STREAM
        assert item.is_terminal is False
        assert item.retract_stream is False
        assert item.tts_eligible is False
        assert item.cache_eligible is False
        assert item.context_eligible is False
        assert item.durable_output_adopted is False
        assert item.tee_verified is False
        assert item.tool_calls == ()

    receipt = _sign_receipt(
        private_key,
        model=NEAR_TEE_TEXT_MODEL,
        wire_request=wire_request,
        wire_response=wire_response,
    )
    terminal = controller.finalize_with_receipt(receipt)
    assert terminal.verification_state is StreamVerificationState.RECEIPT_VERIFIED
    assert terminal.is_terminal is True
    assert terminal.retract_stream is False
    assert terminal.tcb_status is tcb_status
    assert terminal.tee_verified is expected_tee_verified
    assert terminal.amber_disclosure == expected_disclosure
    assert terminal.tts_eligible is True
    assert terminal.cache_eligible is True
    assert terminal.context_eligible is True
    assert terminal.durable_output_adopted is True
    assert terminal.verified_text == "Checking weather..."
    assert len(terminal.tool_calls) == 1
    assert terminal.tool_calls[0]["function"] == {"name": "get_weather", "arguments": {"city": "Paris"}}
    assert controller.tts_output() == "Checking weather..."
    assert controller.cache_output() == "Checking weather..."
    assert controller.followup_context_output() == "Checking weather..."
    assert controller.released_tool_calls() == terminal.tool_calls
    adoption = controller.durable_adoption_payload()
    assert adoption is not None
    assert adoption["tee_verified"] is expected_tee_verified
    assert adoption["tcb_status"] == tcb_status.value


@pytest.mark.parametrize(
    ("failure_mode", "expected_reason"),
    [
        ("tampered_response", "near_attestation_signature_body_mismatch"),
        ("tampered_request", "near_attestation_signature_body_mismatch"),
        ("gateway_only_signature", "near_attestation_signature_provenance_invalid"),
        ("wrong_signer", "near_attestation_signature_signer_mismatch"),
        ("forged_signature", "near_attestation_signature_invalid"),
        ("missing_receipt", "near_attestation_signature_missing"),
    ],
)
def test_plaintext_sse_controller_retracts_and_quarantines_on_receipt_failure(
    failure_mode, expected_reason
):
    private_key = Ed25519PrivateKey.generate()
    wrong_key = Ed25519PrivateKey.generate()
    model_key = private_key.public_key().public_bytes_raw()
    recipient = AttestedNearRecipient(
        model=NEAR_TEE_TEXT_MODEL,
        gateway_spki=SPKI,
        model_key=model_key,
    )
    cache_near_attestation_binding(
        slot_name="text",
        profile_hash="p" * 64,
        recipient=recipient,
        allow_outdated_tcb=False,
    )
    wire_request = json.dumps(
        {"model": NEAR_TEE_TEXT_MODEL, "messages": [{"role": "user", "content": "Run tool"}], "stream": True},
        separators=(",", ":"),
    ).encode("utf-8")
    controller = AttestedStreamController(
        recipient=recipient,
        wire_request=wire_request,
        tool_names=("get_weather",),
        tool_choice="auto",
    )
    events, wire_response = _build_sse_chunks(
        completion_id="chatcmpl-d4-fail-1",
        model=NEAR_TEE_TEXT_MODEL,
        deltas=[
            {"role": "assistant", "content": "Untrusted partial "},
            {"content": "answer"},
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":"Rome"}'},
                    }
                ]
            },
        ],
        finish_reason="tool_calls",
    )
    controller.record_wire_chunk(wire_response)
    for sse_event in events:
        controller.consume_sse_event(sse_event)

    if failure_mode == "missing_receipt":
        receipt: bytes | None = None
    elif failure_mode == "tampered_response":
        receipt = _sign_receipt(
            private_key,
            model=NEAR_TEE_TEXT_MODEL,
            wire_request=wire_request,
            wire_response=wire_response + b" ",
        )
    elif failure_mode == "tampered_request":
        receipt = _sign_receipt(
            private_key,
            model=NEAR_TEE_TEXT_MODEL,
            wire_request=wire_request + b" ",
            wire_response=wire_response,
        )
    elif failure_mode == "gateway_only_signature":
        receipt = _sign_receipt(
            private_key,
            model=NEAR_TEE_TEXT_MODEL,
            wire_request=wire_request,
            wire_response=wire_response,
            signature_kind="gateway",
        )
    elif failure_mode == "wrong_signer":
        receipt = _sign_receipt(
            wrong_key,
            model=NEAR_TEE_TEXT_MODEL,
            wire_request=wire_request,
            wire_response=wire_response,
        )
    else:
        receipt = _sign_receipt(
            private_key,
            model=NEAR_TEE_TEXT_MODEL,
            wire_request=wire_request,
            wire_response=wire_response,
            tamper_signature=True,
        )

    terminal = controller.finalize_with_receipt(receipt)
    assert terminal.verification_state is StreamVerificationState.RECEIPT_FAILED
    assert terminal.is_terminal is True
    assert terminal.retract_stream is True
    assert terminal.reason_code == expected_reason
    assert terminal.tee_verified is False
    assert terminal.tts_eligible is False
    assert terminal.cache_eligible is False
    assert terminal.context_eligible is False
    assert terminal.durable_output_adopted is False
    assert terminal.verified_text is None
    assert terminal.tool_calls == ()

    # Quarantined: zero leakage to TTS, caches, follow-up turn context, tools, or durable adoption.
    assert controller.is_retracted is True
    assert controller.durable_output_adopted is False
    assert controller.tts_output() is None
    assert controller.cache_output() is None
    assert controller.followup_context_output() is None
    assert controller.released_tool_calls() == ()
    assert controller.durable_adoption_payload() is None

    # Wrong signer immediately invalidates the cached route attestation binding (ADR-042).
    if failure_mode == "wrong_signer":
        assert latest_near_attestation_status_for_slot(
            "text", profile_hash="p" * 64, model=NEAR_TEE_TEXT_MODEL
        ) is None


@pytest.mark.asyncio
async def test_e2ee_v4_streaming_fails_closed_at_every_entry_point(tls_contexts, monkeypatch):
    _, client_tls, spki = tls_contexts
    recipient = AttestedNearRecipient(model=NEAR_TEE_TEXT_MODEL, gateway_spki=spki, model_key=MODEL_KEY)

    with pytest.raises(NearAttestationDenied, match="e2ee_v4_streaming_unsupported"):
        assert_near_streaming_mode_supported(e2ee_v4=True)

    with pytest.raises(NearAttestationDenied, match="e2ee_v4_streaming_unsupported"):
        AttestedStreamController(
            recipient=recipient,
            wire_request=b'{"model":"Qwen/Qwen3.8-27B","stream":true}',
            e2ee_v4=True,
        )

    # Transport layer refuses E2EE v4 stream=True before any socket or approval hook runs.
    stream_v4_body = json.dumps(
        {"model": NEAR_TEE_TEXT_MODEL, "encrypted_request": "deadbeef", "stream": True},
        separators=(",", ":"),
    ).encode("ascii")
    plan = near_attestation_transport.NearWritePlan(
        NearPreparedWrite(
            operation_id="op-v4-stream",
            profile_hash="profile",
            path="/chat/completions",
            recipient=recipient,
            approved_body_sha256=APPROVED_BODY_DIGEST,
            wire_body_sha256=sha256(stream_v4_body).digest(),
        ),
        near_attestation_transport.NearV4WriteHeaders(client_key=CLIENT_KEY, credential_sha256=None),
    )

    async def forbid_authorize():
        raise AssertionError("E2EE v4 streaming must fail closed before authorization")

    transport = near_attestation_transport.NearAttestedWriteTransport(
        plan=plan,
        operation_id="op-v4-stream",
        profile_hash="profile",
        approved_body_sha256=APPROVED_BODY_DIGEST,
        authorize_write=forbid_authorize,
        verify=client_tls,
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http_client:
        with pytest.raises(NearAttestationDenied, match="e2ee_v4_streaming_unsupported"):
            await http_client.post(
                near_attestation_transport.NEAR_API_BASE + "/chat/completions",
                content=stream_v4_body,
                headers=wire_headers(),
            )

    # near_tee_attested_completion refuses stream=True with e2ee_v4_streaming_unsupported.
    dummy_call = NearTeeCall(
        context=SimpleNamespace(data_digest="a" * 64, deadline_at=9999999999.0, runtime_path="chat_agent"),
        decision=SimpleNamespace(selected=None),
        proof_hashes=(),
        body={"model": NEAR_TEE_TEXT_MODEL, "stream": True},
        key=FIXTURE_KEY,
        stream=True,
    )
    with pytest.raises(NearAttestationDenied, match="e2ee_v4_streaming_unsupported"):
        await near_tee_attested_completion(
            dummy_call,
            authorize_write=forbid_authorize,
            verify_gateway=forbid_authorize,
            verify_model=forbid_authorize,
            prepare_sdk=forbid_authorize,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
@pytest.mark.parametrize("receipt_case", ["valid", "tampered", "gateway_only"])
async def test_llm_runtime_near_tee_stream_verifies_terminal_receipt_end_to_end(
    client,
    model_fabric_workspace,
    keyless_openrouter,
    monkeypatch,
    isolated_broker,
    tls_contexts,
    tmp_path,
    receipt_case,
):
    from src.llm_runtime import _near_tee_stream

    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    private_key = Ed25519PrivateKey.generate()
    model_key = private_key.public_key().public_bytes_raw()
    recipient = AttestedNearRecipient(
        model=TEXT_MODEL,
        gateway_spki=spki,
        model_key=model_key,
        tcb_status=TcbVerificationStatus.UP_TO_DATE,
        tee_verified=True,
        amber_disclosure=None,
    )

    near, operator = await prepare_ready_streaming_slot(client, monkeypatch, prove=("streaming",))
    captured_wire: dict[str, bytes] = {}
    original_handler = near.handler

    def signed_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        if request.method == "POST" and path == "/v1/chat/completions":
            body = json.loads(request.content)
            if body.get("stream"):
                near.requests.append(request)
                captured_wire["request"] = request.content
                _events, raw_sse = _build_sse_chunks(
                    completion_id=near.body_id,
                    model=body["model"],
                    deltas=[
                        {"role": "assistant", "content": "Hello "},
                        {"content": "verified NEAR"},
                    ],
                )
                captured_wire["response"] = raw_sse
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_FixtureByteStream([raw_sse[:40], raw_sse[40:]]),
                )
        if request.method == "GET" and path.startswith("/v1/signature/"):
            near.requests.append(request)
            wire_resp = captured_wire["response"] + (b"X" if receipt_case == "tampered" else b"")
            kind = "gateway" if receipt_case == "gateway_only" else "provider_tee"
            receipt_bytes = _sign_receipt(
                private_key,
                model=TEXT_MODEL,
                wire_request=captured_wire["request"],
                wire_response=wire_resp,
                signature_kind=kind,
            )
            return httpx.Response(200, stream=_FixtureByteStream([receipt_bytes]))
        return original_handler(request)

    near.handler = signed_handler
    _install_pinned_near_transport(monkeypatch, near, peer_der=peer_der)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    verification_events: list[AttestedStreamEvent] = []
    deltas: list[str] = []
    try:
        context = build_canonical_inference_context(
            "chat_agent",
            payload=STREAM_MESSAGES,
            output_tokens=64,
            timeout_seconds=60,
            principal=operator.principal,
            session_id=operator.session_id,
            streaming=True,
        )
        # E2EE v4 streaming fails closed immediately before contact.
        with pytest.raises(NearAttestationDenied, match="e2ee_v4_streaming_unsupported"):
            async for _delta in _near_tee_stream(
                messages=STREAM_MESSAGES,
                temperature=0.3,
                max_tokens=64,
                request_context=context,
                request_id="req-e2ee-v4-refuse",
                runtime_path="chat_agent",
                attested_recipient=recipient,
                e2ee_v4=True,
            ):
                pass

        stream = _near_tee_stream(
            messages=STREAM_MESSAGES,
            temperature=0.3,
            max_tokens=64,
            request_context=context,
            request_id=f"req-d4-{receipt_case}",
            runtime_path="chat_agent",
            on_verification_event=verification_events.append,
            attested_recipient=recipient,
        )
        if receipt_case == "valid":
            async for delta in stream:
                deltas.append(delta)
            assert deltas == ["Hello ", "verified NEAR"]
            assert [ev.verification_state for ev in verification_events] == [
                StreamVerificationState.UNVERIFIED_STREAM,
                StreamVerificationState.UNVERIFIED_STREAM,
                StreamVerificationState.RECEIPT_VERIFIED,
            ]
            assert all(
                not ev.tts_eligible and not ev.cache_eligible and not ev.context_eligible
                for ev in verification_events[:-1]
            )
            terminal = verification_events[-1]
            assert terminal.tee_verified is True
            assert terminal.retract_stream is False
            assert terminal.durable_output_adopted is True
        else:
            expected_err = expected_reason_for(receipt_case)
            with pytest.raises(NearAttestationDenied) as refused:
                async for delta in stream:
                    deltas.append(delta)
            assert refused.value.code == expected_err
            assert deltas == ["Hello ", "verified NEAR"]
            assert [ev.verification_state for ev in verification_events] == [
                StreamVerificationState.UNVERIFIED_STREAM,
                StreamVerificationState.UNVERIFIED_STREAM,
                StreamVerificationState.RECEIPT_FAILED,
            ]
            terminal = verification_events[-1]
            assert terminal.retract_stream is True
            assert terminal.reason_code == expected_err
            assert terminal.durable_output_adopted is False
            assert terminal.tee_verified is False
    finally:
        reset_runtime_context(tokens)


def expected_reason_for(receipt_case: str) -> str:
    return (
        "near_attestation_signature_body_mismatch"
        if receipt_case == "tampered"
        else "near_attestation_signature_provenance_invalid"
    )


# ── 5. Legacy config serialization digest stability when allow_outdated_tcb=False ─


def test_legacy_config_serialization_digest_is_byte_identical_when_allow_outdated_tcb_false():
    fixed_updated_at = "2026-12-20T00:00:00+00:00"
    slot_default = NearTeeSlot(
        model_id="Qwen/Qwen3.8-27B",
        max_input_tokens=8192,
        max_output_tokens=1024,
        enabled=True,
        purpose_consent_revision=4,
    )
    assert slot_default.allow_outdated_tcb is False
    assert "allow_outdated_tcb" not in slot_default.to_dict()

    config_default = ModelFabricConfiguration(
        status="ready",
        egress_revision=4,
        updated_at=fixed_updated_at,
        near_tee=NearTeeSetup(
            credential_fingerprint="0123456789ab",
            slots={"text": slot_default},
        ),
    )
    serialized = _configuration_payload(config_default)
    assert "allow_outdated_tcb" not in serialized["near_tee"]["slots"]["text"]

    # Exact pre-D4 canonical slot dict (zero allow_outdated_tcb key).
    pre_d4_payload = json.loads(json.dumps(serialized))
    assert "allow_outdated_tcb" not in pre_d4_payload["near_tee"]["slots"]["text"]
    reloaded = _configuration_from_payload(pre_d4_payload)
    assert reloaded.near_tee.slots["text"].allow_outdated_tcb is False
    assert configuration_digest(_configuration_payload(reloaded)) == configuration_digest(pre_d4_payload)
    assert (
        json.dumps(_configuration_payload(reloaded), sort_keys=True, separators=(",", ":"))
        == json.dumps(pre_d4_payload, sort_keys=True, separators=(",", ":"))
    )

    # Legacy slot carrying request_cost_bound_microusd keeps exact digest too.
    legacy_slot = replace(slot_default, request_cost_bound_microusd=20_000)
    assert "allow_outdated_tcb" not in legacy_slot.to_dict()
    assert legacy_slot.to_dict()["request_cost_bound_microusd"] == 20_000

    # Enabling allow_outdated_tcb=True persists explicitly and changes policy digest.
    slot_enabled = replace(slot_default, allow_outdated_tcb=True)
    assert slot_enabled.to_dict()["allow_outdated_tcb"] is True
    config_enabled = replace(
        config_default,
        near_tee=NearTeeSetup(
            credential_fingerprint="0123456789ab",
            slots={"text": slot_enabled},
        ),
    )
    enabled_payload = _configuration_payload(config_enabled)
    assert enabled_payload["near_tee"]["slots"]["text"]["allow_outdated_tcb"] is True
    assert _policy_digest(config_enabled) != _policy_digest(config_default)
    reloaded_enabled = _configuration_from_payload(json.loads(json.dumps(enabled_payload)))
    assert reloaded_enabled.near_tee.slots["text"].allow_outdated_tcb is True


# ── 6. Round 2 security hardening & edge-case regressions (#1472) ───────────────


def test_sensitive_route_classifier_closes_runtime_path_payload_and_marker_gaps():
    # Missing or blank runtime_path MUST fail closed even on interactive_chat.
    assert is_non_overridable_sensitive_route(
        "interactive_chat", payload_text="Hello", runtime_path=None
    ) is True
    assert is_non_overridable_sensitive_route(
        "interactive_chat", payload_text="Hello", runtime_path=""
    ) is True
    assert is_non_overridable_sensitive_route(
        "interactive_chat", payload_text="Hello", runtime_path="   "
    ) is True

    # Missing BOTH payload_text and payload MUST fail closed.
    assert is_non_overridable_sensitive_route(
        "interactive_chat", payload_text=None, payload=None, runtime_path="chat_agent"
    ) is True
    # Explicit empty string or clean structured payload IS inspected and eligible.
    assert is_non_overridable_sensitive_route(
        "interactive_chat", payload_text="", runtime_path="chat_agent"
    ) is False
    assert is_non_overridable_sensitive_route(
        "interactive_chat",
        payload={"messages": [{"role": "user", "content": "Explain HTTP/2 multiplexing"}]},
        runtime_path="chat_agent",
    ) is False

    # Structured payload carrying secret marker fails closed even when payload_text is None.
    assert is_non_overridable_sensitive_route(
        "interactive_chat",
        payload={"messages": [{"role": "user", "content": "Load vault:near_api_key"}]},
        runtime_path="chat_agent",
    ) is True

    # Extended secret markers: Basic auth, bare Authorization: Bearer, JSON Unicode escapes.
    for sneaky in (
        "Basic dXNlcjpwYXNz",
        "Authorization: Basic dXNlcjpwYXNz",
        "Authorization: Bearer",
        r'{"prompt":"\u0076ault:secret_key"}',
        r'{"prompt":"\U00000076ault:secret_key"}',
        r'{"prompt":"\x76ault:secret_key"}',
        r'{"prompt":"vault:\/\/nested\/secret"}',
        r'{"prompt":"\u0042earer\ttok"}',
    ):
        assert contains_secret_markers(sneaky) is True, sneaky
        assert is_non_overridable_sensitive_route(
            "interactive_chat", payload_text=sneaky, runtime_path="chat_agent"
        ) is True, sneaky

    # Cycle guard terminates cleanly on cyclic dicts and lists.
    cyclic_clean: dict[str, object] = {"text": "safe prompt"}
    cyclic_clean["self"] = cyclic_clean
    assert payload_contains_secret_markers(cyclic_clean) is False

    cyclic_list: list[object] = ["normal", {"nested": r"\u0076ault:token"}]
    cyclic_list.append(cyclic_list)
    assert payload_contains_secret_markers(cyclic_list) is True

    # Unknown/uninspectable non-primitive objects MUST fail closed.
    @dataclass
    class _Opaque:
        secret: str

    assert payload_contains_secret_markers(_Opaque("harmless")) is True
    assert payload_contains_secret_markers(SimpleNamespace(x=1)) is True
    assert payload_contains_secret_markers(iter(["hello"])) is True
    assert is_non_overridable_sensitive_route(
        "interactive_chat", payload={"obj": _Opaque("x")}, runtime_path="chat_agent"
    ) is True


def test_check_prepared_near_write_enforces_outdated_tcb_route_and_payload_eligibility():
    outdated_recipient = AttestedNearRecipient(
        model=NEAR_TEE_TEXT_MODEL,
        gateway_spki=SPKI,
        model_key=MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.OUT_OF_DATE,
        tee_verified=False,
        amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
    )
    wire_body = b'{"model":"Qwen/Qwen3.8-27B","encrypted_request":"abcd"}'
    prepared = NearPreparedWrite(
        operation_id="op-chat",
        profile_hash="h" * 64,
        path="/chat/completions",
        recipient=outdated_recipient,
        approved_body_sha256=APPROVED_BODY_DIGEST,
        wire_body_sha256=sha256(wire_body).digest(),
    )
    base_kwargs = {
        "operation_id": "op-chat",
        "profile_hash": "h" * 64,
        "path": "/chat/completions",
        "model": NEAR_TEE_TEXT_MODEL,
        "no_aliasing": True,
        "approved_body_sha256": APPROVED_BODY_DIGEST,
        "wire_body": wire_body,
        "routing_key": MODEL_SIGNER,
        "observed_gateway_spki": SPKI,
    }
    # Without allow_outdated_tcb=True, /chat/completions fails closed.
    with pytest.raises(NearAttestationDenied, match="near_attestation_tcb_rejected"):
        check_prepared_near_write(prepared, **base_kwargs)
    # With allow_outdated_tcb=True on vision, missing runtime_path, missing payload, or secret marker -> denied.
    for bad_route in (
        {"task_class": "vision_analysis", "runtime_path": "screenshot_image_analysis", "payload_text": "hi"},
        {"task_class": "interactive_chat", "runtime_path": None, "payload_text": "hi"},
        {"task_class": "interactive_chat", "runtime_path": "chat_agent", "payload_text": None},
        {"task_class": "interactive_chat", "runtime_path": "chat_agent", "payload_text": "Use vault:key"},
    ):
        with pytest.raises(NearAttestationDenied, match="near_attestation_tcb_sensitive_route_denied"):
            check_prepared_near_write(prepared, allow_outdated_tcb=True, **base_kwargs, **bad_route)
    # Eligible non-sensitive chat with inspected payload succeeds.
    check_prepared_near_write(
        prepared,
        allow_outdated_tcb=True,
        task_class="interactive_chat",
        runtime_path="chat_agent",
        payload_text="Hello world",
        **base_kwargs,
    )


@pytest.mark.asyncio
async def test_attestation_cache_epoch_fencing_bounded_eviction_and_override_isolation(
    accounting_db, tls_contexts, tmp_path, monkeypatch
):
    settings_cfg = write_near_tee_text_configuration()
    profile = near_tee_profile_for_slot("text", settings_cfg.near_tee.slots["text"])
    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)

    # 1. Refuses caching OutOfDate binding when allow_outdated_tcb=False.
    outdated_recipient = AttestedNearRecipient(
        model=NEAR_TEE_TEXT_MODEL,
        gateway_spki=spki,
        model_key=MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.OUT_OF_DATE,
        tee_verified=False,
        amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
    )
    with pytest.raises(NearAttestationDenied, match="near_attestation_tcb_rejected"):
        cache_near_attestation_binding(
            slot_name="text",
            profile_hash=profile.contract_hash,
            recipient=outdated_recipient,
            allow_outdated_tcb=False,
        )

    # 2. Key isolation between allow_outdated_tcb=False (UpToDate) and allow_outdated_tcb=True (OutOfDate).
    uptodate_recipient = AttestedNearRecipient(
        model=NEAR_TEE_TEXT_MODEL,
        gateway_spki=spki,
        model_key=MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.UP_TO_DATE,
        tee_verified=True,
        amber_disclosure=None,
    )
    cache_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        recipient=uptodate_recipient,
        allow_outdated_tcb=False,
    )
    cache_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        recipient=outdated_recipient,
        allow_outdated_tcb=True,
    )
    b_strict = latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=NEAR_TEE_TEXT_MODEL, allow_outdated_tcb=False
    )
    b_override = latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=NEAR_TEE_TEXT_MODEL, allow_outdated_tcb=True
    )
    assert b_strict is not None and b_strict.recipient.tcb_status is TcbVerificationStatus.UP_TO_DATE
    assert b_override is not None and b_override.recipient.tcb_status is TcbVerificationStatus.OUT_OF_DATE

    # 3. Bounded FIFO eviction cap (_MAX_ATTESTATION_CACHE_ENTRIES = 64).
    invalidate_near_attestation_cache()
    total_inserted = _MAX_ATTESTATION_CACHE_ENTRIES + 6
    for idx in range(total_inserted):
        cache_near_attestation_binding(
            slot_name="text",
            profile_hash=f"prof-{idx:04d}",
            recipient=uptodate_recipient,
            allow_outdated_tcb=False,
        )
    assert len(_ATTESTATION_ROUTE_CACHE) == _MAX_ATTESTATION_CACHE_ENTRIES
    assert latest_near_attestation_status_for_slot(
        "text", profile_hash="prof-0000", model=NEAR_TEE_TEXT_MODEL, allow_outdated_tcb=False
    ) is None
    assert latest_near_attestation_status_for_slot(
        "text",
        profile_hash=f"prof-{total_inserted - 1:04d}",
        model=NEAR_TEE_TEXT_MODEL,
        allow_outdated_tcb=False,
    ) is not None

    # 4. TOCTOU epoch fence: mid-flight invalidation prevents repopulating stale OutOfDate binding.
    invalidate_near_attestation_cache()
    epoch_before = current_near_attestation_cache_epoch()

    async def intercepted_httpcore(_transport, outgoing):
        trace = outgoing.extensions["trace"]
        await trace("connection.start_tls.complete", {"return_value": _FixtureTlsPeer(peer_der)})
        await trace("http11.send_request_headers.started", {})
        raw = MODEL_JSON if "model" in outgoing.url.params else GATEWAY_JSON
        return httpx.Response(200, stream=_FixtureByteStream([raw]))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_httpcore)

    async def verify_gateway_outdated(_raw, nonce, _deadline):
        return VerifiedGatewayReport(
            _make_quote(
                sha256(GATEWAY_SIGNER + spki).digest(),
                nonce=nonce,
                tcb_status=TcbVerificationStatus.OUT_OF_DATE.value,
            ),
            COMPOSE,
            GATEWAY_SIGNER,
            spki,
        )

    async def verify_model_and_invalidate_midflight(_raw, nonce, _deadline):
        # Simulate operator toggling allow_outdated_tcb OFF while evidence verification is in flight.
        invalidate_near_attestation_cache()
        return VerifiedModelReport(
            _make_quote(MODEL_SIGNER, nonce=nonce, tcb_status=TcbVerificationStatus.UP_TO_DATE.value),
            VerifiedGpuVerdict(nonce=nonce, overall_passed=True),
            COMPOSE,
            NEAR_TEE_TEXT_MODEL,
            MODEL_SIGNER,
            MODEL_SIGNER,
        )

    op = make_admission_request("d4-epoch-toctou")
    bind_accounting_profile(op.operation_id, NEAR_TEE_TEXT_PROFILE_ID)

    async def run_resolve(authorize_write):
        rec = await resolve_attested_near_recipient(
            model=NEAR_TEE_TEXT_MODEL,
            key=FIXTURE_KEY,
            deadline_at=op.deadline_at,
            verify_gateway=verify_gateway_outdated,
            verify_model=verify_model_and_invalidate_midflight,
            allow_outdated_tcb=True,
            task_class="interactive_chat",
            payload_text="Normal chat",
            runtime_path="chat_agent",
            slot_name="text",
            profile_hash=profile.contract_hash,
            use_cache=True,
        )
        assert await authorize_write() is True
        return rec

    resolved = await broker.execute_attested_near(op, run_resolve)
    assert resolved.tcb_status is TcbVerificationStatus.OUT_OF_DATE
    assert current_near_attestation_cache_epoch() > epoch_before
    # Stale OutOfDate binding MUST NOT have been stored after epoch advanced!
    assert latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=NEAR_TEE_TEXT_MODEL, allow_outdated_tcb=True
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_partial_settings_publication_invalidates_cache_disabled_slot_unverified_and_enum_scope_denied(
    client, model_fabric_workspace, keyless_openrouter, monkeypatch
):
    from src.api import model_fabric_settings as mfs

    NearFixture().install(monkeypatch)
    await login_operator(client, monkeypatch)
    await configure_near_tee_via_api(client)

    configured = read_model_fabric_configuration()
    text_slot = configured.near_tee.slots["text"]
    profile = near_tee_profile_for_slot("text", text_slot)

    # 1. Enum grant_scope on request.state (SESSION_LOW_RISK) is rejected with 403.
    class _ScopeEnum(str, Enum):
        SESSION_LOW_RISK = "SESSION_LOW_RISK"

    fake_request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        state=SimpleNamespace(
            operator=SimpleNamespace(
                principal=TrustPrincipal(
                    principal_id="operator:direct",
                    principal_type=PrincipalType.OPERATOR,
                    authenticated=True,
                    grants=(AuthorityGrant.MODEL_INFERENCE,),
                    session_id="sess-direct",
                )
            ),
            grant_scope=_ScopeEnum.SESSION_LOW_RISK,
            agent_invoked=False,
            tool_invoked=False,
        ),
        headers={},
    )
    with pytest.raises(mfs.HTTPException) as scope_exc:
        mfs._require_operator_for_outdated_tcb_toggle(fake_request)
    assert scope_exc.value.status_code == 403
    assert scope_exc.value.detail == "near_tee_allow_outdated_tcb_operator_only"

    # 2. Partial publication failure on step 2 MUST still invalidate cached attestation bindings via finally:.
    uptodate_recipient = AttestedNearRecipient(
        model=text_slot.model_id,
        gateway_spki=SPKI,
        model_key=MODEL_SIGNER,
        tcb_status=TcbVerificationStatus.UP_TO_DATE,
        tee_verified=True,
        amber_disclosure=None,
    )
    cache_near_attestation_binding(
        slot_name="text",
        profile_hash=profile.contract_hash,
        recipient=uptodate_recipient,
        allow_outdated_tcb=False,
    )
    real_write = mfs.write_model_fabric_configuration
    write_calls = 0

    def fail_on_second_write(*args, **kwargs):
        nonlocal write_calls
        write_calls += 1
        if write_calls == 2:
            raise RuntimeError("simulated_second_write_failure")
        return real_write(*args, **kwargs)

    monkeypatch.setattr(mfs, "write_model_fabric_configuration", fail_on_second_write)
    failed_resp = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": 5,
            "near_tee": {"slots": {"text": slot_payload(allow_outdated_tcb=True)}},
        },
    )
    assert failed_resp.status_code == 503
    assert write_calls == 2
    # Cache MUST be cleared even though step 2 raised!
    assert latest_near_attestation_status_for_slot(
        "text", profile_hash=profile.contract_hash, model=text_slot.model_id, allow_outdated_tcb=False
    ) is None

    # Restore write_model_fabric_configuration and recover cleanly with disabled text slot.
    monkeypatch.setattr(mfs, "write_model_fabric_configuration", real_write)
    rev_after_fail = read_model_fabric_configuration().egress_revision
    disabled_resp = await client.put(
        "/api/settings/model-fabric",
        json={
            "expected_policy_revision": rev_after_fail,
            "near_tee": {"slots": {"text": slot_payload(enabled=False, allow_outdated_tcb=False)}},
        },
    )
    assert disabled_resp.status_code == 200, disabled_resp.text

    # 3. Disabled slot with cached UpToDate binding MUST NEVER project overall tee_verified=True.
    disabled_cfg = read_model_fabric_configuration()
    disabled_slot = disabled_cfg.near_tee.slots["text"]
    disabled_profile = near_tee_profile_for_slot("text", disabled_slot)
    cache_near_attestation_binding(
        slot_name="text",
        profile_hash=disabled_profile.contract_hash,
        recipient=uptodate_recipient,
        allow_outdated_tcb=False,
    )
    body = (await client.get("/api/settings/model-fabric")).json()
    assert body["near_tee"]["slots"]["text"]["enabled"] is False
    assert body["near_tee"]["tee_verified"] is False
    assert body["near_tee"]["tcb_status"] == TcbVerificationStatus.UNVERIFIED.value


def test_scoped_signature_invalidation_and_stream_controller_nits():
    private_key = Ed25519PrivateKey.generate()
    wrong_key = Ed25519PrivateKey.generate()
    model_key = private_key.public_key().public_bytes_raw()
    model_a = NEAR_TEE_TEXT_MODEL
    model_b = "deepseek-ai/DeepSeek-V4.1-Flash-1017"
    rec_a = AttestedNearRecipient(model=model_a, gateway_spki=SPKI, model_key=model_key)
    rec_b = AttestedNearRecipient(model=model_b, gateway_spki=SPKI, model_key=model_key)

    invalidate_near_attestation_cache()
    cache_near_attestation_binding(slot_name="text", profile_hash="pa", recipient=rec_a, allow_outdated_tcb=False)
    cache_near_attestation_binding(slot_name="vision", profile_hash="pb", recipient=rec_b, allow_outdated_tcb=False)

    bad_receipt = _sign_receipt(wrong_key, model=model_a, wire_request=b"req", wire_response=b"resp")
    with pytest.raises(NearAttestationDenied, match="near_attestation_signature_signer_mismatch"):
        verify_near_completion_signature(
            receipt=bad_receipt,
            wire_request=b"req",
            wire_response=b"resp",
            recipient=rec_a,
            slot_name="text",
            model=model_a,
        )
    # Scoped invalidation evicted ONLY (text, model_a) and preserved (vision, model_b).
    assert latest_near_attestation_status_for_slot("text", profile_hash="pa", model=model_a) is None
    assert latest_near_attestation_status_for_slot("vision", profile_hash="pb", model=model_b) is not None

    # Omitting slot_name and model falls back to global invalidation.
    with pytest.raises(NearAttestationDenied, match="near_attestation_signature_signer_mismatch"):
        verify_near_completion_signature(
            receipt=bad_receipt,
            wire_request=b"req",
            wire_response=b"resp",
            recipient=rec_a,
        )
    assert latest_near_attestation_status_for_slot("vision", profile_hash="pb", model=model_b) is None

    # AttestedStreamEvent rejects non-{UpToDate, OutOfDate} statuses under RECEIPT_VERIFIED.
    for invalid_status in (
        TcbVerificationStatus.REVOKED,
        TcbVerificationStatus.DEBUG_ENABLED,
        TcbVerificationStatus.INVALID,
        TcbVerificationStatus.UNVERIFIED,
    ):
        with pytest.raises(NearAttestationDenied, match="near_attestation_stream_state_invalid"):
            AttestedStreamEvent(
                verification_state=StreamVerificationState.RECEIPT_VERIFIED,
                is_terminal=True,
                retract_stream=False,
                tcb_status=invalid_status,
                tee_verified=False,
                amber_disclosure=None,
                durable_output_adopted=True,
            )

    # _buffer_tool_call_deltas rejects overlong id/name and contradictory non-empty reassignments.
    wire_req = b'{"model":"Qwen/Qwen3.8-27B","stream":true}'
    for bad_deltas in (
        [{"tool_calls": [{"index": 0, "id": "x" * 129, "function": {"name": "get_weather"}}]}],
        [{"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "n" * 65}}]}],
        [
            {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "get_weather"}}]},
            {"tool_calls": [{"index": 0, "id": "call_2", "function": {"arguments": "{}"}}]},
        ],
        [
            {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "get_weather"}}]},
            {"tool_calls": [{"index": 0, "function": {"name": "other_tool"}}]},
        ],
    ):
        ctrl = AttestedStreamController(recipient=rec_a, wire_request=wire_req, tool_names=("get_weather",))
        with pytest.raises(NearTeeError, match="near_tee_tool_call_invalid"):
            for delta in bad_deltas:
                ctrl.consume_sse_event(
                    {
                        "id": "chatcmpl-tool-nit",
                        "model": model_a,
                        "choices": [{"index": 0, "delta": delta}],
                    }
                )

    # fail() clears _wire_response completely.
    ctrl_fail = AttestedStreamController(recipient=rec_a, wire_request=wire_req)
    ctrl_fail.record_wire_chunk(b"data: sensitive-unverified\n\n")
    assert ctrl_fail.wire_response_bytes != b""
    ctrl_fail.fail("near_attestation_signature_invalid")
    assert ctrl_fail.wire_response_bytes == b""

    # finalize_with_receipt disallows overriding already-captured non-empty _wire_response.
    ctrl_override = AttestedStreamController(recipient=rec_a, wire_request=wire_req)
    events, raw_wire = _build_sse_chunks(
        completion_id="chatcmpl-override",
        model=model_a,
        deltas=[{"role": "assistant", "content": "ok"}],
    )
    ctrl_override.record_wire_chunk(raw_wire)
    for ev in events:
        ctrl_override.consume_sse_event(ev)
    forged_wire = b"data: forged\n\n"
    forged_receipt = _sign_receipt(
        private_key, model=model_a, wire_request=wire_req, wire_response=forged_wire
    )
    term = ctrl_override.finalize_with_receipt(forged_receipt, wire_response=forged_wire)
    assert term.verification_state is StreamVerificationState.RECEIPT_FAILED
    assert term.reason_code == "near_attestation_signature_body_mismatch"
    assert ctrl_override.wire_response_bytes == b""


@pytest.mark.asyncio
async def test_stream_near_events_counts_preexisting_wire_sink_against_cap():
    sink = bytearray(b"x" * 100)
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_FixtureByteStream([b"data: [DONE]\n\n"]),
        )
    )
    async with httpx.AsyncClient(transport=transport, trust_env=False) as http_client:
        with pytest.raises(NearTeeError, match="near_tee_response_too_large"):
            async for _event in stream_near_events(
                http_client,
                "/chat/completions",
                body=b'{"stream":true}',
                key=FIXTURE_KEY,
                stream_deadline=9999999999.0,
                cap=105,
                error=NearTeeError,
                prefix="near_tee",
                on_open=lambda _h: None,
                wire_sink=sink,
            ):
                pass


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
@pytest.mark.parametrize("case", ["valid", "tampered", "gateway_only", "missing_id"])
async def test_public_stream_completion_with_fallback_and_consume_attested_stream_end_to_end(
    client,
    model_fabric_workspace,
    keyless_openrouter,
    monkeypatch,
    isolated_broker,
    tls_contexts,
    tmp_path,
    case,
):
    from src.llm_runtime import consume_attested_stream, stream_completion_with_fallback

    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    private_key = Ed25519PrivateKey.generate()
    model_key = private_key.public_key().public_bytes_raw()
    recipient = AttestedNearRecipient(
        model=TEXT_MODEL,
        gateway_spki=spki,
        model_key=model_key,
        tcb_status=TcbVerificationStatus.UP_TO_DATE,
        tee_verified=True,
        amber_disclosure=None,
    )

    near, operator = await prepare_ready_streaming_slot(client, monkeypatch, prove=("streaming",))
    captured_wire: dict[str, bytes] = {}
    original_handler = near.handler

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        if request.method == "POST" and path == "/v1/chat/completions":
            body = json.loads(request.content)
            if body.get("stream"):
                near.requests.append(request)
                captured_wire["request"] = request.content
                if case == "missing_id":
                    # SSE response with NO id field and NO inference-id header triggers post-open error!
                    raw_events = [
                        {
                            "object": "chat.completion.chunk",
                            "model": body["model"],
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Unverified"}}],
                        },
                        {
                            "object": "chat.completion.chunk",
                            "model": body["model"],
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        },
                    ]
                    raw_sse = (
                        b"".join(
                            ("data: " + json.dumps(ev, separators=(",", ":")) + "\n\n").encode("utf-8")
                            for ev in raw_events
                        )
                        + b"data: [DONE]\n\n"
                    )
                else:
                    _events, raw_sse = _build_sse_chunks(
                        completion_id=near.body_id,
                        model=body["model"],
                        deltas=[
                            {"role": "assistant", "content": "Public "},
                            {"content": "verified stream"},
                        ],
                    )
                captured_wire["response"] = raw_sse
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_FixtureByteStream([raw_sse]),
                )
        if request.method == "GET" and path.startswith("/v1/signature/"):
            near.requests.append(request)
            wire_resp = captured_wire["response"] + (b"!" if case == "tampered" else b"")
            kind = "gateway" if case == "gateway_only" else "provider_tee"
            receipt_bytes = _sign_receipt(
                private_key,
                model=TEXT_MODEL,
                wire_request=captured_wire["request"],
                wire_response=wire_resp,
                signature_kind=kind,
            )
            return httpx.Response(200, stream=_FixtureByteStream([receipt_bytes]))
        return original_handler(request)

    near.handler = handler
    _install_pinned_near_transport(monkeypatch, near, peer_der=peer_der)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    try:
        context = build_canonical_inference_context(
            "chat_agent",
            payload=STREAM_MESSAGES,
            output_tokens=64,
            timeout_seconds=60,
            principal=operator.principal,
            session_id=operator.session_id,
            streaming=True,
        )
        # Public stream_completion_with_fallback fails closed on e2ee_v4=True before contact.
        with pytest.raises(NearAttestationDenied, match="e2ee_v4_streaming_unsupported"):
            async for _delta in stream_completion_with_fallback(
                messages=STREAM_MESSAGES,
                temperature=0.3,
                max_tokens=64,
                runtime_path="chat_agent",
                request_context=context,
                request_id=context.request_id,
                attested_recipient=recipient,
                e2ee_v4=True,
            ):
                pass

        deltas_seen: list[AttestedStreamEvent] = []
        result = await consume_attested_stream(
            messages=STREAM_MESSAGES,
            temperature=0.3,
            max_tokens=64,
            runtime_path="chat_agent",
            request_context=context,
            request_id=context.request_id,
            attested_recipient=recipient,
            on_delta=deltas_seen.append,
        )
        assert len(deltas_seen) >= 1
        assert all(
            ev.verification_state is StreamVerificationState.UNVERIFIED_STREAM
            and not ev.tts_eligible
            and not ev.cache_eligible
            and not ev.context_eligible
            and not ev.durable_output_adopted
            for ev in deltas_seen
        )
        if case == "valid":
            assert result.verification_state is StreamVerificationState.RECEIPT_VERIFIED
            assert result.retract_stream is False
            assert result.durable_output_adopted is True
            assert result.tee_verified is True
            assert result.tts_output == "Public verified stream"
            assert result.cache_output == "Public verified stream"
            assert result.followup_context_output == "Public verified stream"
        else:
            assert result.verification_state is StreamVerificationState.RECEIPT_FAILED
            assert result.retract_stream is True
            assert result.durable_output_adopted is False
            assert result.tee_verified is False
            assert result.tts_output is None
            assert result.cache_output is None
            assert result.followup_context_output is None
            assert result.released_tool_calls == ()
            assert result.emitted_events[-1].verification_state is StreamVerificationState.RECEIPT_FAILED
            assert result.emitted_events[-1].retract_stream is True
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_plaintext_sse_transport_pins_spki_and_rechecks_outdated_tcb_before_write(
    client,
    model_fabric_workspace,
    keyless_openrouter,
    monkeypatch,
    isolated_broker,
    tls_contexts,
    tmp_path,
):
    from src.llm_runtime import stream_completion_with_fallback
    from src.model_fabric.gpu_admission import GpuAdmissionUncertainError

    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    private_key = Ed25519PrivateKey.generate()
    model_key = private_key.public_key().public_bytes_raw()

    near, operator = await prepare_ready_streaming_slot(client, monkeypatch, prove=("streaming",))
    writes_after_setup = len(near.requests)
    peers = _install_pinned_near_transport(monkeypatch, near, peer_der=peer_der)

    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    try:
        context = build_canonical_inference_context(
            "chat_agent",
            payload=STREAM_MESSAGES,
            output_tokens=64,
            timeout_seconds=60,
            principal=operator.principal,
            session_id=operator.session_id,
            streaming=True,
        )
        # 1. OutOfDate recipient when slot allow_outdated_tcb is False on disk -> refused pre-contact!
        outdated_recipient = AttestedNearRecipient(
            model=TEXT_MODEL,
            gateway_spki=spki,
            model_key=model_key,
            tcb_status=TcbVerificationStatus.OUT_OF_DATE,
            tee_verified=False,
            amber_disclosure=OUTDATED_TCB_AMBER_DISCLOSURE,
        )
        with pytest.raises(NearAttestationDenied, match="near_attestation_tcb_rejected"):
            async for _delta in stream_completion_with_fallback(
                messages=STREAM_MESSAGES,
                temperature=0.3,
                max_tokens=64,
                runtime_path="chat_agent",
                request_context=context,
                request_id=context.request_id,
                attested_recipient=outdated_recipient,
            ):
                pass
        assert len(near.requests) == writes_after_setup
        assert peers == []

        # 2. Enable allow_outdated_tcb=True on text slot, refresh catalog for new revision,
        # then send a vault-bearing message -> refused pre-contact!
        rev = read_model_fabric_configuration().egress_revision
        toggle_resp = await client.put(
            "/api/settings/model-fabric",
            json={
                "expected_policy_revision": rev,
                "near_tee": {"slots": {"text": slot_payload(allow_outdated_tcb=True)}},
            },
        )
        assert toggle_resp.status_code == 200, toggle_resp.text
        new_rev = read_model_fabric_configuration().egress_revision
        catalog_resp = await client.post(
            "/api/settings/model-fabric/near-tee/catalog-check",
            json={"expected_policy_revision": new_rev},
        )
        assert catalog_resp.status_code == 200, catalog_resp.text
        secret_messages = [{"role": "user", "content": r"Read \u0076ault:api_key now"}]
        secret_context = build_canonical_inference_context(
            "chat_agent",
            payload=secret_messages,
            output_tokens=64,
            timeout_seconds=60,
            principal=operator.principal,
            session_id=operator.session_id,
            streaming=True,
        )
        writes_before_secret = len(near.requests)
        with pytest.raises(NearAttestationDenied, match="near_attestation_tcb_sensitive_route_denied"):
            async for _delta in stream_completion_with_fallback(
                messages=secret_messages,
                temperature=0.3,
                max_tokens=64,
                runtime_path="chat_agent",
                request_context=secret_context,
                request_id=secret_context.request_id,
                attested_recipient=outdated_recipient,
            ):
                pass
        assert len(near.requests) == writes_before_secret
        assert peers == []

        # 3. Wrong gateway SPKI closes TLS peer stream pre-write with ZERO HTTP requests sent!
        wrong_spki_recipient = AttestedNearRecipient(
            model=TEXT_MODEL,
            gateway_spki=b"!" * 32,
            model_key=model_key,
            tcb_status=TcbVerificationStatus.UP_TO_DATE,
            tee_verified=True,
            amber_disclosure=None,
        )
        with pytest.raises(GpuAdmissionUncertainError) as spki_exc:
            async for _delta in stream_completion_with_fallback(
                messages=STREAM_MESSAGES,
                temperature=0.3,
                max_tokens=64,
                runtime_path="chat_agent",
                request_context=context,
                request_id=context.request_id,
                attested_recipient=wrong_spki_recipient,
            ):
                pass
        assert isinstance(spki_exc.value.__cause__, NearAttestationDenied)
        assert spki_exc.value.__cause__.code == "near_attestation_gateway_peer_mismatch"
        assert len(near.requests) == writes_before_secret
        assert len(peers) == 1 and peers[0].closed is True
    finally:
        reset_runtime_context(tokens)


def test_pinned_gateway_transport_validation_and_sync_receipt_failure_fallback(monkeypatch):
    from src import llm_runtime
    from src.model_fabric import near_tee as near_tee_mod
    from src.model_fabric.near_tee import NearTeeOutcome
    from src.workflows import repo_repair_source

    # NearPinnedGatewayTransport rejects wrong-length SPKI and unverified TLS context.
    with pytest.raises(NearAttestationDenied, match="near_attestation_gateway_peer_mismatch"):
        near_attestation_transport.NearPinnedGatewayTransport(expected_spki=b"short")
    unverified_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    unverified_ctx.check_hostname = False
    unverified_ctx.verify_mode = ssl.CERT_NONE
    with pytest.raises(NearAttestationDenied, match="near_attestation_tls_verification_required"):
        near_attestation_transport.NearPinnedGatewayTransport(expected_spki=SPKI, verify=unverified_ctx)

    # _near_tee_completion_sync falls back to near_tee_receipt_verification_failed when
    # verification_state is StreamVerificationState.RECEIPT_FAILED and failure_code is None.
    fake_call = NearTeeCall(
        context=SimpleNamespace(request_id="req-sync-fail"),
        decision=SimpleNamespace(attempt_id="att-1", selected=SimpleNamespace(profile=SimpleNamespace(id="near_tee.text"))),
        proof_hashes=(),
        body={"model": NEAR_TEE_TEXT_MODEL},
        key=FIXTURE_KEY,
    )
    recorded_failures: list[tuple[str, str | None]] = []

    class _FakeSession:
        def attempt_started(self, *_args, **_kwargs):
            pass

        def attempt_finished(self, *, outcome, error_code, **_kwargs):
            recorded_failures.append((outcome, error_code))

    monkeypatch.setattr(llm_runtime, "assert_runtime_not_revoked", lambda: None)
    monkeypatch.setattr(llm_runtime, "_new_route_receipt_session", lambda _ctx: _FakeSession())
    monkeypatch.setattr(llm_runtime, "_run_receipt_hook_sync", lambda coro: (coro.close(), fake_call)[1])
    monkeypatch.setattr(repo_repair_source, "verify_repository_iteration_near_call", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        llm_runtime,
        "_execute_sync_with_gpu_admission",
        lambda **_kw: NearTeeOutcome(
            text="should-not-adopt",
            failure_code=None,
            provider_request_id="req-1",
            cost_microusd=100,
            verification_state=StreamVerificationState.RECEIPT_FAILED,
        ),
    )
    monkeypatch.setattr(llm_runtime, "_finalize_route_receipt_sync", lambda *_a, **_kw: None)
    monkeypatch.setattr(near_tee_mod, "near_tee_precontact_reason", lambda _call: None)

    with pytest.raises(NearTeeError) as exc_info:
        llm_runtime._near_tee_completion_sync(
            messages=STREAM_MESSAGES,
            temperature=0.2,
            max_tokens=32,
            request_context=fake_call.context,
            request_id="req-sync-fail",
            runtime_path="chat_agent",
        )
    assert exc_info.value.code == "near_tee_receipt_verification_failed"
    assert recorded_failures == [("failed", "near_tee_receipt_verification_failed")]

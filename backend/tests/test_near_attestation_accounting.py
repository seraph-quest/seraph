"""The verified NEAR write borrows authority from the ordinary serial broker."""

import asyncio
from dataclasses import replace
from hashlib import sha256
import json
import ssl
from types import SimpleNamespace
from uuid import NAMESPACE_DNS, uuid5

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src.model_fabric import near_attestation_evidence, near_attestation_transport
from src.model_fabric import candidate_from_profile
from src.model_fabric.accounting import bind_accounting_profile, bind_precontact_guard
from src.model_fabric.configuration import near_tee_profile_for_slot
from src.model_fabric.contracts import RouteDecision
from src.model_fabric.gpu_admission import GpuAdmissionUncertainError
from src.model_fabric.near_attestation_policy import AttestedNearRecipient, NearAttestationDenied
from src.model_fabric.near_tee import NearTeeCall, near_tee_attested_completion, near_tee_precontact_reason
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.security.trust_contract import canonical_digest
from src.workflows.inference_accounting import InferenceAccountingError, InferenceProviderContactDenied
from src.workflows.job_runtime import DurableJobRepository
from tests.near_tee_support import NEAR_TEE_TEXT_PROFILE_ID, write_near_tee_text_configuration
from tests.support.accounting import accounting_db  # noqa: F401
from tests.test_inference_accounting import request
from tests.test_near_attestation_transport import (
    WIRE_BODY,
    tls_contexts,  # noqa: F401
    transport_for,
    wire_headers,
    write_plan,
)


@pytest.mark.parametrize(
    ("use_right_pin", "policy_changes", "denial"),
    [
        (True, False, None),
        (False, False, "near_attestation_gateway_peer_mismatch"),
        (True, True, "provider_policy_revision_changed"),
    ],
)
async def test_exact_tls_write_and_durable_contact_agree(
    accounting_db, tls_contexts, tmp_path, monkeypatch, use_right_pin, policy_changes, denial
):
    write_near_tee_text_configuration()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    jobs = DurableJobRepository()
    operation = request("attempt")
    bind_accounting_profile(operation.operation_id, NEAR_TEE_TEXT_PROFILE_ID)
    _, client_tls, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    writes = []

    class Peer:
        def getpeercert(self, *, binary_form):
            assert binary_form is True
            return peer_der

        def get_extra_info(self, name):
            assert name == "ssl_object"
            return self

        async def aclose(self):
            pass

    async def intercepted_httpcore(_transport, outgoing):
        trace = outgoing.extensions["trace"]
        await trace("connection.start_tls.complete", {"return_value": Peer()})
        await trace("http11.send_request_headers.started", {})
        writes.append(outgoing.content)
        return httpx.Response(200, json={})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_httpcore)

    async def row():
        return (await jobs.inference_accounting_snapshot())["operations"][0]

    async def send(authorize_write):
        before = await row()
        assert before["state"] == "reserved" and before["contact_started_at"] is None
        if policy_changes:
            # The policy changes after admission but before the pin check.
            write_near_tee_text_configuration(egress_revision=3, egress_revoked=True)

        async def check_authority():
            assert await authorize_write() is True
            contacted = await row()
            assert contacted["state"] == "contact_started"
            assert contacted["contact_started_at"] is not None
            assert writes == []
            return True

        plan = write_plan(spki if use_right_pin else b"!" * 32)
        transport = transport_for(plan, check_authority, client_tls)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            response = await client.post(
                near_attestation_transport.NEAR_API_BASE + "/chat/completions", content=WIRE_BODY, headers=wire_headers()
            )
            return response.json()

    if denial:
        with pytest.raises(InferenceProviderContactDenied, match=denial):
            await broker.execute_attested_near(operation, send)
        assert writes == []
        final = await row()
        assert final["state"] == "reserved" and final["contact_started_at"] is None
        assert final["recovery_reason"] == "provider_contact_denied"
        assert broker._active_operation_id is None
    else:
        assert await broker.execute_attested_near(operation, send) == {}
        assert writes == [WIRE_BODY]
        final = await row()
        assert final["state"] == "unknown" and final["contact_started_at"] is not None


async def test_deferred_contact_is_bound_to_the_callback_task_and_expires(accounting_db):
    write_near_tee_text_configuration()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    operation = request("one-shot")
    bind_accounting_profile(operation.operation_id, NEAR_TEE_TEXT_PROFILE_ID)
    saved = []

    async def send(authorize_write):
        saved.append(authorize_write)
        async with asyncio.TaskGroup() as group:
            async def copied_context_cannot_write():
                with pytest.raises(NearAttestationDenied, match="near_attestation_contact_authority_invalid"):
                    await authorize_write()
            group.create_task(copied_context_cannot_write())
        assert await authorize_write() is True
        with pytest.raises(NearAttestationDenied, match="near_attestation_contact_authority_invalid"):
            await authorize_write()
        return {}

    assert await broker.execute_attested_near(operation, send) == {}
    with pytest.raises(NearAttestationDenied, match="near_attestation_contact_authority_invalid"):
        await saved[0]()


async def test_uncontacted_transport_cannot_adopt_a_result(accounting_db):
    write_near_tee_text_configuration()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    operation = request("unused-authority")
    bind_accounting_profile(operation.operation_id, NEAR_TEE_TEXT_PROFILE_ID)

    async def send(_authorize_write):
        return {}

    with pytest.raises(InferenceProviderContactDenied, match="near_attestation_contact_authority_unused"):
        await broker.execute_attested_near(operation, send)
    row = (await DurableJobRepository().inference_accounting_snapshot())["operations"][0]
    assert row["state"] == "reserved" and row["contact_started_at"] is None
    assert row["recovery_reason"] == "provider_contact_denied"
    assert broker._active_operation_id is None


async def test_deferred_contact_requires_the_durable_near_slot():
    async def send(_authorize_write):
        pytest.fail("invalid operation reached the transport")

    operation = request("wrong-profile")
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    with pytest.raises(InferenceAccountingError, match="near_attestation_accounting_binding_required"):
        await broker.execute_attested_near(operation, send)
    bind_accounting_profile(operation.operation_id, NEAR_TEE_TEXT_PROFILE_ID)
    broker = RemoteInferenceAdmissionBroker()
    with pytest.raises(InferenceAccountingError, match="near_attestation_accounting_binding_required"):
        await broker.execute_attested_near(operation, send)


@pytest.mark.parametrize("case", ["valid", "forged_signature", "wrong_reservation"])
async def test_attested_completion_adopts_only_after_detached_model_receipt(
    accounting_db, tls_contexts, tmp_path, monkeypatch, case
):
    settings = write_near_tee_text_configuration()
    profile = near_tee_profile_for_slot("text", settings.near_tee.slots["text"])
    model = profile.model
    _, _, spki = tls_contexts
    peer_der = ssl.PEM_cert_to_DER_cert((tmp_path / "cert.pem").read_text())
    signer = Ed25519PrivateKey.generate()
    recipient = AttestedNearRecipient(model, spki, signer.public_key().public_bytes_raw())
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    completion_id = "chat-fixture"
    billing_id = str(uuid5(NAMESPACE_DNS, completion_id))
    body = {"model": model, "messages": [{"role": "user", "content": "private fixture"}], "stream": False}
    operation = request("signed-completion")
    if case != "wrong_reservation":
        operation = replace(operation, data_digest=canonical_digest(body))
    context = SimpleNamespace(
        data_digest=canonical_digest(body), deadline_at=operation.deadline_at, runtime_path=operation.runtime_path
    )
    call = NearTeeCall(context=context, decision=RouteDecision(candidate_from_profile(profile), None, None, ()),
        proof_hashes=(), body=body, key="offline-fixture-key", inference_timeout_seconds=20,
        headers={"x-no-aliasing": "true"})
    bind_accounting_profile(operation.operation_id, profile.id)
    encrypted_response = b'{"encrypted_response":"abcd"}'
    exact_request = None
    calls = []

    class Peer:
        def getpeercert(self, *, binary_form):
            assert binary_form is True
            return peer_der

        def get_extra_info(self, name):
            assert name == "ssl_object"
            return self

        async def aclose(self):
            pass

    class Body(httpx.AsyncByteStream):
        def __init__(self, value):
            self.value = value

        async def __aiter__(self):
            yield self.value

    async def resolve(*, model, key, deadline_at, verify_gateway, verify_model):
        assert model == profile.model and key == "offline-fixture-key" and deadline_at == operation.deadline_at
        calls.append("resolve")
        return recipient

    async def forbidden_verifier(*_args):
        pytest.fail("the resolver double must not call a real verifier")

    async def prepare_sdk(plaintext, model_key):
        assert b"private fixture" in plaintext.content and model_key == recipient.model_key

        async def decrypt(response):
            assert response.content == encrypted_response
            return httpx.Response(200, json={"id": completion_id, "model": model,
                "choices": [{"index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "verified"}}]})

        prepared = httpx.Request("POST", plaintext.url, json={"model": model, "encrypted_request": "deadbeef"},
            headers={**wire_headers(), "x-model-pub-key": model_key.hex()})
        return SimpleNamespace(request=prepared, decrypt_response=decrypt)

    async def intercepted_httpcore(_transport, outgoing):
        nonlocal exact_request
        assert outgoing.url.host == "cloud-api.near.ai"
        path = outgoing.url.path
        calls.append(path)
        if path == "/v1/chat/completions":
            trace = outgoing.extensions["trace"]
            await trace("connection.start_tls.complete", {"return_value": Peer()})
            await trace("http11.send_request_headers.started", {})
            exact_request = outgoing.content
            assert b"private fixture" not in exact_request
            return httpx.Response(200, stream=Body(encrypted_response),
                headers={"content-type": "application/json", "inference-id": billing_id})
        if path == "/v1/signature/" + completion_id:
            assert outgoing.method == "GET" and outgoing.content == b""
            assert list(outgoing.url.params.multi_items()) == [("signing_algo", "ed25519")]
            message = f"{model}:{sha256(exact_request).hexdigest()}:{sha256(encrypted_response).hexdigest()}"
            signature = signer.sign(message.encode()).hex() if case == "valid" else "00" * 64
            receipt = {"text": message, "signature": signature, "signing_address": recipient.model_key.hex(),
                "signature_kind": "provider_tee", "signing_algo": "ed25519"}
            return httpx.Response(200, stream=Body(json.dumps(receipt).encode()))
        assert path == "/v1/billing/costs"
        return httpx.Response(200, stream=Body(json.dumps(
            {"requests": [{"requestId": billing_id, "costNanoUsd": 1001}]}).encode()))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", intercepted_httpcore)
    monkeypatch.setattr(near_attestation_evidence, "resolve_attested_near_recipient", resolve)

    async def admitted(authorize_write):
        return await near_tee_attested_completion(
            call, authorize_write=authorize_write, verify_gateway=forbidden_verifier,
            verify_model=forbidden_verifier, prepare_sdk=prepare_sdk,
        )

    with bind_precontact_guard(lambda: near_tee_precontact_reason(call)):
        if case == "valid":
            result = await broker.execute_attested_near(operation, admitted)
            assert result.text == "verified" and result.provider_request_id == billing_id
            expected_calls = ["resolve", "/v1/chat/completions", "/v1/signature/" + completion_id, "/v1/billing/costs"]
        elif case == "forged_signature":
            with pytest.raises(GpuAdmissionUncertainError) as refused:
                await broker.execute_attested_near(operation, admitted)
            assert isinstance(refused.value.__cause__, NearAttestationDenied)
            assert refused.value.__cause__.code == "near_attestation_signature_invalid"
            expected_calls = ["resolve", "/v1/chat/completions", "/v1/signature/" + completion_id]
        else:
            with pytest.raises(InferenceProviderContactDenied, match="near_attestation_accounting_binding_required"):
                await broker.execute_attested_near(operation, admitted)
            expected_calls = []
    assert calls == expected_calls
    row = (await DurableJobRepository().inference_accounting_snapshot())["operations"][0]
    if case == "wrong_reservation":
        assert row["contact_started_at"] is None and row["recovery_reason"] == "provider_contact_denied"
    else:
        assert row["contact_started_at"] is not None
        assert row["state"] == ("settled" if case == "valid" else "unknown")

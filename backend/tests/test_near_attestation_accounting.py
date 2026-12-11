"""The verified NEAR write borrows authority from the ordinary serial broker."""

import asyncio
import ssl

import httpx
import pytest

from src.model_fabric import near_attestation_transport
from src.model_fabric.accounting import bind_accounting_profile
from src.model_fabric.near_attestation_policy import NearAttestationDenied
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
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

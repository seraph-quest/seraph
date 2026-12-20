"""Canonical prefunded calls cannot evade a later policy change at contact.

#1284: contact no longer denies for an amount; a provider policy revision
change between reservation and contact is the durable denial exercised here.
"""
import asyncio
import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from tests.test_inference_accounting import accounting_db, capture_current_near_billing, request
from tests.near_tee_support import capture_fixture_near_billing, write_near_tee_text_configuration
from src.model_fabric import accounting
from src.model_fabric.accounting import bind_accounting_profile
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.workflows.inference_accounting import InferenceAccountingError
from src.utils.clock import get_clock
from src.workflows.job_runtime import DurableJobRepository
from src.workspace.production import ProductionWorkspace, read_lifecycle_receipt
from tests.support.clock import use_fake_clock


DENIAL = "provider_policy_revision_changed"


async def settle_contacted_handle(broker, handle, operation_id, cost_microusd):
    """Settle a directly-prepared contacted handle from fixture billing (#1484).

    A NEAR TEE row settles from its own billing readback; the broker sets the
    runtime/profile/billing context around a provider callback, so a direct
    replay of a contacted handle sets that context here.
    """
    runtime_token = accounting._current_runtime.set(handle.request.runtime_path)
    profile_token = accounting._current_profile.set(handle.profile_id)
    billing_token = accounting._near_billing.set({"operation_id": operation_id})
    try:
        capture_fixture_near_billing(operation_id, cost_microusd)
        return await broker._finish_accounting(handle, payload=None)
    finally:
        accounting._near_billing.reset(billing_token)
        accounting._current_profile.reset(profile_token)
        accounting._current_runtime.reset(runtime_token)


def change_policy(configuration):
    from dataclasses import replace
    from src.model_fabric.configuration import write_model_fabric_configuration
    write_model_fabric_configuration(replace(configuration, egress_revision=configuration.egress_revision + 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["async", "sync", "stream"])
async def test_prefunded_ordinary_broker_denial_survives_finally_reopen_and_recovery(accounting_db, monkeypatch, mode):
    root, engine, factory = accounting_db
    configuration = write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    # Both handles come from the actual canonical broker admission/reservation,
    # before the first settlement. No admission or accounting fixture receipts.
    bind_accounting_profile("first-slot", "near_tee.text")
    first = await broker._prepare_accounting(request("first-slot"))
    bind_accounting_profile("prefunded-sibling", "near_tee.text")
    sibling = await broker._prepare_accounting(request("prefunded-sibling"))
    await broker._contact_accounting(first)
    await settle_contacted_handle(broker, first, "first-slot", 150)
    change_policy(configuration)
    calls = []
    prepare = broker._prepare_accounting
    async def held_handle(value):
        assert value.operation_id == sibling.request.operation_id
        return sibling
    # Replay the already-created canonical handle through the real broker's
    # execution/finally paths; preparation cannot reserve the same row twice.
    monkeypatch.setattr(broker, "_prepare_accounting", held_handle)
    async def callback():
        calls.append("forbidden")
        return {"usage": {"cost": "0.000001"}}
    async def stream():
        calls.append("forbidden")
        yield {"usage": {"cost": "0.000001"}}
    with pytest.raises(InferenceAccountingError, match=DENIAL):
        if mode == "sync":
            await asyncio.to_thread(broker.execute_sync, sibling.request, lambda: calls.append("forbidden"))
        elif mode == "stream":
            async for _ in broker.stream(sibling.request, stream):
                pass
        else:
            await broker.execute(sibling.request, callback)
    monkeypatch.setattr(broker, "_prepare_accounting", prepare)
    assert calls == []
    assert broker._active_operation_id is None
    await engine.dispose()
    snapshot = await repository.inference_accounting_snapshot()
    assert snapshot["accounting_continuity_verified"] is True
    assert snapshot["spent_microusd"] == 150
    row = next(item for item in snapshot["operations"] if item["operation_id"] == "prefunded-sibling")
    assert row["state"] == "reserved" and row["contact_started_at"] is None
    assert row["recovery_reason"] == "provider_contact_denied"
    assert row["bound_microusd"] == 0 and row["payload_digest"] == sibling.request.data_digest
    denial = next(item for item in json.loads(row["evidence_json"]) if item["kind"] == "provider_contact_denied")
    assert denial["reason"] == DENIAL
    assert any(item.get("kind") == "provider_contact_denial_quiesced" for item in json.loads(row["evidence_json"]))
    assert read_lifecycle_receipt(ProductionWorkspace(host_root=root))["inference_accounting"]["revision"] == snapshot["revision"]
    assert (await repository.get_job(sibling.job_id))["status"] == "blocked"
    # Actual stale-running recovery must also retain this held canonical row.
    from sqlalchemy import text
    async with factory.accounting_sessions() as db:
        await db.execute(text("UPDATE workflow_run_states SET status='running', lease_expires_at=:expired WHERE run_identity=:job"),
            {"expired": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10), "job": sibling.job_id})
    recovered = await repository.recover_inference_accounting()
    assert recovered == [{"job_id": sibling.job_id, "operation_id": "prefunded-sibling", "status": "blocked", "reason": "provider_contact_denied"}]
    after = await repository.inference_accounting_snapshot()
    assert after["accounting_continuity_verified"] is True
    assert after["spent_microusd"] == 150
    assert next(item for item in after["operations"] if item["operation_id"] == "prefunded-sibling") == row


@pytest.mark.asyncio
async def test_normal_contact_still_settles_under_current_policy(accounting_db):
    write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()
    calls = []
    async def callback():
        calls.append("contact")
        capture_current_near_billing(2)
        return {"usage": {"cost": "0.000002"}}
    bind_accounting_profile("normal-contact", "near_tee.text")
    await RemoteInferenceAdmissionBroker(durable_accounting=True).execute(request("normal-contact"), callback)
    snapshot = await repository.inference_accounting_snapshot()
    assert calls == ["contact"]
    assert snapshot["accounting_continuity_verified"] is True
    assert snapshot["spent_microusd"] == 2
    assert [row["state"] for row in snapshot["operations"]] == ["settled"]


@pytest.mark.asyncio
@pytest.mark.parametrize("lookalike", [False, True])
async def test_contacted_or_forged_denial_preserves_unknown_lane_and_debt(accounting_db, lookalike):
    from src.workflows.inference_accounting import InferenceProviderContactDenied
    from src.model_fabric.gpu_admission import GpuAdmissionUncertainError
    write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    calls = []
    async def callback():
        calls.append("actual callback started")
        error = InferenceProviderContactDenied("provider_charge_exceeded_reservation") if lookalike else RuntimeError("provider_contact_denied")
        raise error
    bind_accounting_profile("forged-denial", "near_tee.text")
    with pytest.raises(GpuAdmissionUncertainError):
        await broker.execute(request("forged-denial"), callback)
    snapshot = await repository.inference_accounting_snapshot()
    assert calls == ["actual callback started"]
    row = snapshot["operations"][0]
    assert row["state"] == "unknown" and row["contact_started_at"] is not None
    assert snapshot["unpriced_requests"] == 1
    # #1284: the returned callback's uncertain outcome frees the lane; the
    # caller still adopts nothing and the row stays an unpriced contact.
    assert broker._active_operation_id is None


@contextmanager
def accounting_at(timestamp):
    """Run the body at ``timestamp``: the durable runtime reads the clock seam, accounting its own ``datetime``."""
    class SeamDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return get_clock().now(tz)

    with use_fake_clock(start=timestamp), patch("src.workflows.inference_accounting.datetime", SeamDatetime):
        yield


async def prepare_denied_broker(repository, monkeypatch, *, run_broker=True):
    configuration = write_near_tee_text_configuration()
    await repository.ensure_inference_ledger()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    bind_accounting_profile("first-slot", "near_tee.text")
    first = await broker._prepare_accounting(request("first-slot"))
    await broker._contact_accounting(first)
    await settle_contacted_handle(broker, first, "first-slot", 150)
    bind_accounting_profile("held-slot", "near_tee.text")
    sibling = await broker._prepare_accounting(request("held-slot"))
    change_policy(configuration)
    calls = []
    if run_broker:
        async def prepare(_value):
            return sibling
        async def forbidden():
            calls.append("forbidden")
        monkeypatch.setattr(broker, "_prepare_accounting", prepare)
        with pytest.raises(InferenceAccountingError, match=DENIAL):
            await broker.execute(sibling.request, forbidden)
    else:
        with pytest.raises(InferenceAccountingError, match=DENIAL):
            await broker._contact_accounting(sibling)
    assert calls == []
    return broker, sibling


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["cancel", "expiry"])
async def test_authorized_quiescent_never_contacted_hold_release_survives_reopen(accounting_db, monkeypatch, terminal):
    _root, engine, _factory = accounting_db
    repository = DurableJobRepository()
    _broker, sibling = await prepare_denied_broker(repository, monkeypatch)
    if terminal == "cancel":
        await repository.cancel_job(sibling.job_id)
        released = await repository.settle_inference_cost(sibling.request.operation_id, reason="cancelled_before_contact")
    else:
        # The denial above had its whole deadline; only now does time pass it, however slow the host is.
        with accounting_at(sibling.request.deadline_at + 1):
            await repository.transition_job(sibling.job_id, "failed", reason="deadline_expired")
            released = await repository.settle_inference_cost(sibling.request.operation_id, reason="expired_before_contact")
    assert released["state"] == "released" and released["contact_started_at"] is None
    await engine.dispose()
    snapshot = await repository.inference_accounting_snapshot()
    assert snapshot["accounting_continuity_verified"] is True
    assert snapshot["spent_microusd"] == 150
    assert next(row for row in snapshot["operations"] if row["operation_id"] == "held-slot")["state"] == "released"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["actual_terminal", "callback_completion", "current_fence"])
async def test_denied_hold_release_requires_actual_closed_authority_and_quiescence(accounting_db, monkeypatch, missing):
    _root, _engine, factory = accounting_db
    repository = DurableJobRepository()
    _broker, sibling = await prepare_denied_broker(repository, monkeypatch, run_broker=missing != "callback_completion")
    if missing != "actual_terminal":
        await repository.cancel_job(sibling.job_id, **({"owner": sibling.owner, "fencing_token": sibling.fence} if missing == "callback_completion" else {}))
    if missing == "current_fence":
        from sqlalchemy import text
        async with factory.accounting_sessions() as db:
            await db.execute(text("UPDATE workflow_run_states SET fencing_token=fencing_token+1 WHERE run_identity=:job"), {"job": sibling.job_id})
    row = await repository.settle_inference_cost(sibling.request.operation_id, reason="cancelled_before_contact")
    assert row["state"] == "reserved" and row["contact_started_at"] is None
    snapshot = await repository.inference_accounting_snapshot()
    assert snapshot["accounting_continuity_verified"] is True
    assert snapshot["spent_microusd"] == 150
    assert next(row for row in snapshot["operations"] if row["operation_id"] == "held-slot")["state"] == "reserved"


@pytest.mark.asyncio
async def test_caller_constructed_or_wrong_row_quiescence_proof_is_rejected(accounting_db):
    from src.workflows.inference_accounting import _DenialQuiescenceProof
    repository = DurableJobRepository()
    for proof in ({"callback_completed": True}, _DenialQuiescenceProof(receipt={"job_id": "wrong-row", "callback_completed": True})):
        with pytest.raises(InferenceAccountingError, match="proof_invalid"):
            await repository.record_provider_denial_quiescence(proof)

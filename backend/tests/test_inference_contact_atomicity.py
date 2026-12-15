"""Actual SQLite writer ordering and contact-time authority changes."""
import asyncio
import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_inference_accounting import accounting_db, request
from tests.near_tee_support import capture_fixture_near_billing, write_near_tee_text_configuration
from src.model_fabric import accounting
from src.model_fabric.accounting import bind_accounting_profile
from tests.support.sync import Signal, assert_blocked
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
from src.workflows.inference_accounting import InferenceAccountingError, InferenceProviderContactDenied
from src.workflows.job_runtime import DurableJobRepository
from src.workspace.production import ProductionWorkspace, read_accounting_checkpoint



def change_policy(configuration):
    from dataclasses import replace
    from src.model_fabric.configuration import write_model_fabric_configuration
    write_model_fabric_configuration(replace(configuration, egress_revision=configuration.egress_revision+1))


@pytest.mark.asyncio
async def test_prefunded_contact_rechecks_actual_current_policy(accounting_db, monkeypatch):
    # #1284: the month (period) half is gone; a new month never denies contact.
    configuration = write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    bind_accounting_profile("current-authority", "near_tee.text")
    handle = await broker._prepare_accounting(request("current-authority"))
    change_policy(configuration)
    expected = "provider_policy_revision_changed"
    async def held(_request):
        return handle
    monkeypatch.setattr(broker, "_prepare_accounting", held)
    calls = []
    async def forbidden():
        calls.append("provider")
    with pytest.raises(InferenceProviderContactDenied, match=expected):
        await broker.execute(handle.request, forbidden)
    assert calls == [] and broker._active_operation_id is None
    await accounting_db[1].dispose()
    snapshot = await repository.inference_accounting_snapshot()
    row = snapshot["operations"][0]
    assert snapshot["accounting_continuity_verified"] is True
    assert row["state"] == "reserved" and row["contact_started_at"] is None
    assert row["bound_microusd"] == 0
    assert any(item.get("kind") == "provider_contact_denied" and item["reason"] == expected
        for item in json.loads(row["evidence_json"]))


@pytest.mark.asyncio
async def test_settlement_writer_barrier_precedes_prefunded_sibling_contact(accounting_db, monkeypatch):
    # #1284: the large settled charge no longer denies the sibling; it still
    # contacts only after the settlement transaction commits.
    write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    bind_accounting_profile("writer-first", "near_tee.text")
    first = await broker._prepare_accounting(request("writer-first"))
    bind_accounting_profile("writer-sibling", "near_tee.text")
    sibling = await broker._prepare_accounting(request("writer-sibling"))
    await broker._contact_accounting(first)
    entered, release = asyncio.Event(), asyncio.Event()
    persist = repository._persist_accounting_witness
    async def blocked_persist(db, workspace, account, rows):
        if any(row.operation_id == first.request.operation_id and row.state == "settled" for row in rows):
            entered.set()
            await asyncio.wait_for(release.wait(), 3)
        await persist(db, workspace, account, rows)
    # Both real handles refer to the same canonical repository instance here.
    first.repository = sibling.repository = repository
    monkeypatch.setattr(repository, "_persist_accounting_witness", blocked_persist)
    from sqlalchemy import event
    contact_requested_writer_lock = Signal("sibling contact issued BEGIN IMMEDIATE")
    def observe(_conn, _cursor, statement, *_args):
        # Only the sibling contact starts a writer transaction once the
        # settlement holds the lock (it began before ``entered``).
        if entered.is_set() and statement.strip().upper().startswith("BEGIN IMMEDIATE"):
            contact_requested_writer_lock.set()
    event.listen(accounting_db[1].sync_engine, "before_cursor_execute", observe)
    # A NEAR TEE row settles from its own billing readback (#1484); the direct
    # replay of the contacted handle sets the runtime/profile/billing context
    # the broker would set around a provider callback.
    runtime_token = accounting._current_runtime.set("chat_agent")
    profile_token = accounting._current_profile.set("near_tee.text")
    billing_token = accounting._near_billing.set({"operation_id": "writer-first"})
    capture_fixture_near_billing("writer-first", 150)
    settle = asyncio.create_task(broker._finish_accounting(first, payload=None))
    contact = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        contact = asyncio.create_task(broker._contact_accounting(sibling))
        # The contact is observed queued on the SQLite writer lock the open
        # settlement transaction holds, not merely slow to start.
        await assert_blocked(contact, at=contact_requested_writer_lock,
                             what="second writer must wait for actual settlement transaction")
        release.set()
        await asyncio.wait_for(settle, 5)
        await asyncio.wait_for(contact, 5)
    finally:
        accounting._near_billing.reset(billing_token)
        accounting._current_profile.reset(profile_token)
        accounting._current_runtime.reset(runtime_token)
        release.set()
        await asyncio.gather(settle, *([contact] if contact is not None else []), return_exceptions=True)
        event.remove(accounting_db[1].sync_engine, "before_cursor_execute", observe)
    snapshot = await repository.inference_accounting_snapshot()
    assert snapshot["accounting_continuity_verified"] is True
    assert snapshot["spent_microusd"] == 150
    sibling_row = next(row for row in snapshot["operations"] if row["operation_id"] == "writer-sibling")
    assert sibling_row["state"] == "contact_started" and sibling_row["contact_started_at"] is not None


@pytest.mark.asyncio
async def test_denial_witness_commit_failure_cannot_issue_completion_authority(accounting_db, monkeypatch):
    root, engine, _factory = accounting_db
    configuration = write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    bind_accounting_profile("crash-first", "near_tee.text")
    first = await broker._prepare_accounting(request("crash-first"))
    bind_accounting_profile("crash-sibling", "near_tee.text")
    sibling = await broker._prepare_accounting(request("crash-sibling"))
    await broker._contact_accounting(first)
    runtime_token = accounting._current_runtime.set("chat_agent")
    profile_token = accounting._current_profile.set("near_tee.text")
    billing_token = accounting._near_billing.set({"operation_id": "crash-first"})
    try:
        capture_fixture_near_billing("crash-first", 150)
        await broker._finish_accounting(first, payload=None)
    finally:
        accounting._near_billing.reset(billing_token)
        accounting._current_profile.reset(profile_token)
        accounting._current_runtime.reset(runtime_token)
    change_policy(configuration)
    original = AsyncSession.commit
    fail_once = True
    async def fail_commit(db):
        nonlocal fail_once
        checkpoint = read_accounting_checkpoint(ProductionWorkspace(host_root=root))
        if fail_once and checkpoint and any(row.get("recovery_reason") == "provider_contact_denied" for row in checkpoint["operations"]):
            fail_once = False
            raise RuntimeError("injected denial witness before commit")
        await original(db)
    monkeypatch.setattr(AsyncSession, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="injected denial witness"):
        await broker._contact_accounting(sibling)
    assert fail_once is False and sibling.committed_denial is None and sibling.contacted is False
    await engine.dispose()
    snapshot = await repository.inference_accounting_snapshot()
    assert snapshot["status"] == "unavailable" and snapshot["reason_code"] == "accounting_continuity_unavailable"
    with pytest.raises(InferenceAccountingError, match="continuity_unavailable"):
        await repository.settle_inference_cost(sibling.request.operation_id, reason="cancelled_before_contact")

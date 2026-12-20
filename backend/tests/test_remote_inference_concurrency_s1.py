"""Deterministic tests for S1 concurrent remote lane and local GPU cooperative preemption (#1673)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
import json
import threading

import pytest
from pydantic import ValidationError

from src.api.model_fabric_settings import InferenceLaneInput, OpenRouterSetupInput
from src.model_fabric.configuration import (
    DEFAULT_CONCURRENT_REMOTE_INTERACTIVE_RESERVE,
    DEFAULT_CONCURRENT_REMOTE_MAX_INFLIGHT,
    InferenceLaneConfig,
    LaneConcurrencyMode,
    ModelFabricConfiguration,
    NearTeeSetup,
    NearTeeSlot,
    OpenRouterSetup,
    OwnServerSetup,
    OwnServerSlot,
    _configuration_from_payload,
    _configuration_payload,
    default_lane_concurrency_mode,
    effective_provider_profiles,
    validate_inference_lane,
    validate_openrouter_setup,
    write_model_fabric_configuration,
)
from src.model_fabric.gpu_admission import (
    GPU_PREEMPTED_BY_INTERACTIVE_REASON,
    GpuAdmissionBroker,
    GpuAdmissionExpiredError,
    GpuAdmissionLeaseError,
    GpuPriority,
    current_admission_lease,
)
from src.model_fabric.accounting import current_near_accounting_operation_id
from src.model_fabric.remote_inference_admission import (
    RemoteInferenceAdmissionBroker,
    RemoteInferenceAdmissionRequest,
    RemoteInferenceAdmissionUncertainError,
    RemoteInferencePriority,
    bind_accounting_profile,
    configure_remote_inference_admission,
    get_remote_inference_admission_broker,
)
from src.security.trust_contract import EgressClass
from src.workflows.job_runtime import DurableJobRepository
from src.workspace.accounting_witness import configuration_digest
from tests.near_tee_support import (
    capture_fixture_near_billing,
    write_near_tee_text_configuration,
)
from tests.support.accounting import accounting_db  # noqa: F401
from tests.support.brokers import new_concurrent_inference_broker, use_inference_broker
from tests.support.clock import fake_clock  # noqa: F401
from tests.support.sync import wait_until, within


def _request(
    operation_id: str,
    *,
    owner_id: str = "operator:test-s1",
    priority: RemoteInferencePriority = RemoteInferencePriority.SCREENSHOT_BACKGROUND,
    deadline_at: float = 10_000_000_000.0,
    runtime_path: str = "screenshot_image_analysis",
    session_id: str = "session-s1",
) -> RemoteInferenceAdmissionRequest:
    return RemoteInferenceAdmissionRequest(
        operation_id=operation_id,
        job_id=f"job-{operation_id}",
        owner_id=owner_id,
        priority=priority,
        deadline_at=deadline_at,
        runtime_path=runtime_path,
        session_id=session_id,
        capability_version="text.v1",
    )


@pytest.mark.asyncio
async def test_concurrent_lane_runs_three_background_and_reserves_slot_for_interactive(monkeypatch):
    broker = use_inference_broker(
        monkeypatch,
        new_concurrent_inference_broker(
            max_inflight=4,
            interactive_reserve=1,
            durable_accounting=False,
        ),
    )

    bg_started = {f"bg-{idx}": asyncio.Event() for idx in range(1, 5)}
    bg_release = {f"bg-{idx}": asyncio.Event() for idx in range(1, 5)}
    chat_started = asyncio.Event()
    chat_release = asyncio.Event()

    async def run_bg(op_id: str) -> str:
        async def callback() -> str:
            bg_started[op_id].set()
            await bg_release[op_id].wait()
            return f"done:{op_id}"

        return await broker.execute(
            _request(op_id, priority=RemoteInferencePriority.SCREENSHOT_BACKGROUND),
            callback,
        )

    async def run_chat() -> str:
        async def callback() -> str:
            chat_started.set()
            await chat_release.wait()
            return "done:chat-1"

        return await broker.execute(
            _request(
                "chat-1",
                priority=RemoteInferencePriority.INTERACTIVE_CHAT,
                runtime_path="chat_agent",
            ),
            callback,
        )

    t1 = asyncio.create_task(run_bg("bg-1"))
    t2 = asyncio.create_task(run_bg("bg-2"))
    t3 = asyncio.create_task(run_bg("bg-3"))
    await within(
        asyncio.gather(bg_started["bg-1"].wait(), bg_started["bg-2"].wait(), bg_started["bg-3"].wait()),
        what="three background ops enter concurrent slots",
    )

    # Fourth background op must stay queued because slot 4 is reserved for interactive chat.
    t4 = asyncio.create_task(run_bg("bg-4"))
    await wait_until(
        lambda: "bg-4" in broker._queue,
        what="bg-4 queued behind interactive reserve",
    )
    assert not bg_started["bg-4"].is_set()

    status = await broker.status()
    assert status["serial_remote_inference"] is False
    assert status["max_inflight"] == 4
    assert status["interactive_reserve"] == 1
    assert status["active_count"] == 3
    assert set(status["active_operation_ids"]) == {"bg-1", "bg-2", "bg-3"}
    assert [item["operation_id"] for item in status["queued"]] == ["bg-4"]

    # Interactive chat acquires the reserved 4th slot immediately while bg-1..3 stay active.
    t_chat = asyncio.create_task(run_chat())
    await within(chat_started.wait(), what="interactive chat acquires reserved 4th slot immediately")
    assert not bg_started["bg-4"].is_set()

    status_full = await broker.status()
    assert status_full["active_count"] == 4
    assert set(status_full["active_operation_ids"]) == {"bg-1", "bg-2", "bg-3", "chat-1"}

    # Dedicated interactive capacity: releasing bg-1 WHILE chat-1 is still active
    # lets bg-4 immediately occupy the 3rd non-interactive slot (4/4 utilization,
    # never holding a slot permanently idle while interactive chat runs).
    bg_release["bg-1"].set()
    assert await t1 == "done:bg-1"
    await within(bg_started["bg-4"].wait(), what="bg-4 acquires freed non-interactive slot while chat runs")
    status_full_2 = await broker.status()
    assert status_full_2["active_count"] == 4
    assert set(status_full_2["active_operation_ids"]) == {"bg-2", "bg-3", "bg-4", "chat-1"}

    chat_release.set()
    assert await t_chat == "done:chat-1"

    for op_id in ("bg-2", "bg-3", "bg-4"):
        bg_release[op_id].set()
    assert await asyncio.gather(t2, t3, t4) == ["done:bg-2", "done:bg-3", "done:bg-4"]
    final_status = await broker.status()
    assert final_status["active_count"] == 0
    assert final_status["active_operation_ids"] == ()


@pytest.mark.asyncio
async def test_per_slot_blocked_isolation_does_not_wedge_other_concurrent_slots(fake_clock):
    broker = new_concurrent_inference_broker(
        max_inflight=4,
        interactive_reserve=1,
        durable_accounting=False,
    )
    now = fake_clock.time()
    slow_started = asyncio.Event()
    slow_finish = asyncio.Event()

    async def slow_callback() -> str:
        slow_started.set()
        try:
            await slow_finish.wait()
        except asyncio.CancelledError:
            # Simulate an uncooperative provider taking time before exiting.
            await slow_finish.wait()
            raise
        return "late"

    slow_task = asyncio.create_task(
        broker.execute(
            _request("slow-blocked", deadline_at=now + 10.0),
            slow_callback,
        )
    )
    await within(slow_started.wait(), what="slow op starts in slot 1")

    fake_clock.advance(15.0)
    status_blocked = await broker.status()
    assert status_blocked["blocked_count"] == 1
    assert "slow-blocked" in status_blocked["active_operation_ids"]

    # Another background op and an interactive op still acquire remaining free slots and succeed.
    async def fast_bg() -> str:
        return "bg-ok"

    async def fast_chat() -> str:
        return "chat-ok"

    assert await broker.execute(
        _request("bg-ok", deadline_at=now + 120.0),
        fast_bg,
    ) == "bg-ok"
    assert await broker.execute(
        _request(
            "chat-ok",
            priority=RemoteInferencePriority.INTERACTIVE_CHAT,
            runtime_path="chat_agent",
            deadline_at=now + 120.0,
        ),
        fast_chat,
    ) == "chat-ok"

    slow_finish.set()
    with pytest.raises(RemoteInferenceAdmissionUncertainError) as exc_info:
        await slow_task
    assert exc_info.value.receipt.status == "blocked"

    after_status = await broker.status()
    assert after_status["blocked_count"] == 0
    assert after_status["active_count"] == 0


@pytest.mark.asyncio
async def test_trim_history_never_evicts_active_concurrent_operations():
    broker = new_concurrent_inference_broker(
        max_inflight=4,
        interactive_reserve=1,
        durable_accounting=False,
        history_limit=4,
    )
    leases = []
    for idx in range(3):
        op_id = f"active-{idx}"
        await broker.enqueue(_request(op_id, owner_id=f"owner-{idx}"))
        leases.append(await broker.acquire(op_id))

    # Generate > history_limit terminal operations to force _trim_history_locked repeatedly.
    for idx in range(12):
        expired_req = _request(f"expired-{idx}", owner_id="owner-noise", deadline_at=1.0)
        with pytest.raises(GpuAdmissionExpiredError):
            await broker.enqueue(expired_req)

    status = await broker.status()
    assert status["active_count"] == 3
    assert set(status["active_operation_ids"]) == {"active-0", "active-1", "active-2"}

    # All 3 active leases remain intact and release cleanly without stale-lease errors.
    for lease in leases:
        receipt = await broker.release(lease, outcome="succeeded")
        assert receipt.status == "succeeded"


@pytest.mark.asyncio
async def test_serial_local_gpu_cooperative_preemption_signals_async_and_sync_leases(monkeypatch):
    broker = use_inference_broker(
        monkeypatch,
        RemoteInferenceAdmissionBroker(
            concurrency_mode=LaneConcurrencyMode.SERIAL_LOCAL_GPU,
            durable_accounting=False,
        ),
    )
    status = await broker.status()
    assert status["max_inflight"] == 1
    assert status["interactive_reserve"] == 0
    assert status["serial_remote_inference"] is True
    assert status["preemption_enabled"] is True

    # Async cooperative preemption
    bg_started = asyncio.Event()
    bg_saw_preempt = asyncio.Event()
    chat_started = asyncio.Event()

    async def cooperative_bg() -> str:
        lease = current_admission_lease()
        assert lease is not None
        assert isinstance(lease.preemption_event, asyncio.Event)
        assert lease.preemption_requested is False
        bg_started.set()
        await lease.preemption_event.wait()
        assert lease.preemption_requested is True
        bg_saw_preempt.set()
        raise asyncio.CancelledError

    bg_task = asyncio.create_task(
        broker.execute(
            _request("bg-preempt", priority=RemoteInferencePriority.ACCEPTED_SCHEDULED_GOAL),
            cooperative_bg,
            uncertain_on_error=False,
        )
    )
    await within(bg_started.wait(), what="background op acquires serial local GPU slot")

    async def chat_cb() -> str:
        chat_started.set()
        return "chat-won"

    chat_task = asyncio.create_task(
        broker.execute(
            _request(
                "chat-preemptor",
                priority=RemoteInferencePriority.INTERACTIVE_CHAT,
                runtime_path="chat_agent",
            ),
            chat_cb,
        )
    )
    await within(bg_saw_preempt.wait(), what="background op observes cooperative preemption event")

    with pytest.raises(asyncio.CancelledError):
        await bg_task
    bg_receipt = broker.receipt_for("bg-preempt")
    assert bg_receipt.status == "cancelled"
    assert bg_receipt.preemption_requested is True
    assert bg_receipt.preemption_reason == GPU_PREEMPTED_BY_INTERACTIVE_REASON
    assert bg_receipt.reason_code == GPU_PREEMPTED_BY_INTERACTIVE_REASON

    assert await within(chat_task, what="interactive chat acquires after preemption") == "chat-won"
    assert chat_started.is_set()

    # Sync lease exposes threading.Event and signals cleanly when interactive enqueues.
    await broker.enqueue(_request("sync-bg", priority=RemoteInferencePriority.SCREENSHOT_BACKGROUND))
    sync_lease = broker._acquire_sync("sync-bg")
    assert isinstance(sync_lease.preemption_event, threading.Event)
    assert not sync_lease.preemption_requested

    await broker.enqueue(
        _request(
            "sync-chat",
            priority=RemoteInferencePriority.INTERACTIVE_CHAT,
            runtime_path="chat_agent",
        )
    )
    assert sync_lease.preemption_event.is_set()
    assert sync_lease.preemption_requested is True
    released = broker._release_sync(sync_lease, outcome="cancelled")
    assert released.reason_code == GPU_PREEMPTED_BY_INTERACTIVE_REASON
    chat_lease = await broker.acquire("sync-chat")
    assert chat_lease.operation_id == "sync-chat"
    await broker.release(chat_lease, outcome="succeeded")


@pytest.mark.asyncio
async def test_serial_local_gpu_preemption_preserves_durable_accounting_contact_fence(
    accounting_db,
    monkeypatch,
):
    write_near_tee_text_configuration()
    repository = DurableJobRepository()
    await repository.ensure_inference_ledger()

    broker = use_inference_broker(
        monkeypatch,
        RemoteInferenceAdmissionBroker(
            concurrency_mode=LaneConcurrencyMode.SERIAL_LOCAL_GPU,
            durable_accounting=True,
        ),
    )

    bg_contacted = asyncio.Event()
    bg_op_id = "op-bg-durable-preempt"
    chat_op_id = "op-chat-durable-next"

    async def bg_provider() -> dict[str, object]:
        # Contact has already been durably committed by DurableInferenceBrokerMixin.
        lease = current_admission_lease()
        assert lease is not None and isinstance(lease.preemption_event, asyncio.Event)
        bg_contacted.set()
        await lease.preemption_event.wait()
        raise asyncio.CancelledError

    async def chat_provider() -> dict[str, object]:
        capture_fixture_near_billing(current_near_accounting_operation_id(), 5)
        return {"id": "chat-after-preempt", "ok": True}

    bg_request = replace(
        _request(
            bg_op_id,
            owner_id="service:accounting",
            priority=RemoteInferencePriority.REPORTS_RESEARCH_MEMORY,
            runtime_path="end_of_day_goal_report",
        ),
        data_digest="a" * 64,
    )
    chat_request = replace(
        _request(
            chat_op_id,
            owner_id="service:accounting",
            priority=RemoteInferencePriority.INTERACTIVE_CHAT,
            runtime_path="chat_agent",
        ),
        data_digest="b" * 64,
    )

    bind_accounting_profile(bg_op_id, "near_tee.text")
    bg_task = asyncio.create_task(broker.execute(bg_request, bg_provider))
    await within(bg_contacted.wait(), what="durable background op crossed provider contact fence")

    bind_accounting_profile(chat_op_id, "near_tee.text")
    chat_task = asyncio.create_task(broker.execute(chat_request, chat_provider))

    with pytest.raises(RemoteInferenceAdmissionUncertainError) as preempted:
        await bg_task
    assert preempted.value.receipt.reason_code == GPU_PREEMPTED_BY_INTERACTIVE_REASON
    assert preempted.value.receipt.preemption_requested is True

    chat_result = await within(chat_task, what="interactive chat completes after preempted op yields")
    assert chat_result == {"id": "chat-after-preempt", "ok": True}

    snapshot = await repository.inference_accounting_snapshot()
    by_op = {row["operation_id"]: row for row in snapshot["operations"]}
    # Contact occurred before preemption yield -> MUST NEVER claim uncontacted or auto-replay.
    assert by_op[bg_op_id]["contact_started_at"] is not None
    assert by_op[bg_op_id]["state"] == "unknown"
    assert by_op[chat_op_id]["contact_started_at"] is not None
    assert by_op[chat_op_id]["state"] == "settled"
    assert by_op[chat_op_id]["actual_cost_microusd"] == 5


@pytest.mark.asyncio
async def test_fake_clock_bounded_aging_prevents_starvation_without_starving_chat(fake_clock):
    broker = RemoteInferenceAdmissionBroker(
        max_inflight=1,
        interactive_reserve=0,
        durable_accounting=False,
        aging_interval_seconds=30.0,
        max_aging_boost=3,
    )
    t0 = fake_clock.time()
    await broker.enqueue(_request("holder", deadline_at=t0 + 500.0))
    holder = await broker.acquire("holder")

    # Background op (rank 1) queued at t0.
    await broker.enqueue(
        _request(
            "bg-aged",
            priority=RemoteInferencePriority.SCREENSHOT_BACKGROUND,
            deadline_at=t0 + 500.0,
        )
    )

    # Advance FakeClock past two aging intervals (65s -> rank 1 + 2 = 3).
    fake_clock.advance(65.0)

    # Newly arriving scheduled op (rank 3) has higher sequence than bg-aged -> bg-aged wins!
    await broker.enqueue(
        _request(
            "sched-new",
            priority=RemoteInferencePriority.ACCEPTED_SCHEDULED_GOAL,
            deadline_at=t0 + 500.0,
        )
    )
    await broker.release(holder, outcome="succeeded")

    first = await broker.acquire("bg-aged")
    assert first.operation_id == "bg-aged"
    await broker.release(first, outcome="succeeded")

    second = await broker.acquire("sched-new")
    assert second.operation_id == "sched-new"

    # Even after a long wait (600s), bounded aging caps at APPROVED_OPERATOR (4)
    # so INTERACTIVE_CHAT (5) is never starved behind background work.
    await broker.enqueue(
        _request(
            "bg-very-old",
            priority=RemoteInferencePriority.SCREENSHOT_BACKGROUND,
            deadline_at=t0 + 2000.0,
        )
    )
    fake_clock.advance(600.0)
    await broker.enqueue(
        _request(
            "chat-fresh",
            priority=RemoteInferencePriority.INTERACTIVE_CHAT,
            runtime_path="chat_agent",
            deadline_at=t0 + 2000.0,
        )
    )
    await broker.release(second, outcome="succeeded")

    chat_lease = await broker.acquire("chat-fresh")
    assert chat_lease.operation_id == "chat-fresh"
    await broker.release(chat_lease, outcome="succeeded")
    bg_lease = await broker.acquire("bg-very-old")
    assert bg_lease.operation_id == "bg-very-old"
    await broker.release(bg_lease, outcome="succeeded")


def test_lane_config_dto_openrouter_parity_and_digest_stability(monkeypatch):
    # Legacy lane omits interactive_reserve & concurrency_mode when None -> byte-identical digest.
    legacy_lane = InferenceLaneConfig(
        max_queued=8,
        max_inflight=1,
        max_outstanding_per_owner=4,
        max_retries=1,
    )
    serialized = legacy_lane.to_dict()
    assert "interactive_reserve" not in serialized
    assert "concurrency_mode" not in serialized
    assert serialized == {
        "schema_version": "seraph.inference.lane.v1",
        "max_queued": 8,
        "max_inflight": 1,
        "max_outstanding_per_owner": 4,
        "max_retries": 1,
    }
    cfg = ModelFabricConfiguration(status="ready", updated_at="2026-12-20T00:00:00+00:00", inference_lane=legacy_lane)
    payload = _configuration_payload(cfg)
    legacy_raw = {**payload, "inference_lane": dict(serialized)}
    assert configuration_digest(payload) == configuration_digest(legacy_raw)
    assert _configuration_from_payload(json.loads(json.dumps(payload))).inference_lane == legacy_lane

    # Active InferenceLaneConfig allows 1..8 and validates reserve/mode combinations.
    concurrent = InferenceLaneConfig(
        max_inflight=4,
        interactive_reserve=1,
        concurrency_mode=LaneConcurrencyMode.CONCURRENT_REMOTE.value,
    )
    validate_inference_lane(concurrent)
    assert concurrent.to_dict()["interactive_reserve"] == 1
    assert concurrent.to_dict()["concurrency_mode"] == "concurrent_remote"

    for bad_lane in (
        InferenceLaneConfig(max_inflight=0),
        InferenceLaneConfig(max_inflight=9),
        InferenceLaneConfig(max_inflight=1, interactive_reserve=1),
        InferenceLaneConfig(max_inflight=4, interactive_reserve=4),
        InferenceLaneConfig(max_inflight=2, concurrency_mode=LaneConcurrencyMode.SERIAL_LOCAL_GPU.value),
        InferenceLaneConfig(max_inflight=4, concurrency_mode="bogus_mode"),
    ):
        with pytest.raises(ValueError):
            validate_inference_lane(bad_lane)

    # Legacy OpenRouter setup stays strictly pinned to max_inflight == 1.
    or_setup = OpenRouterSetup(
        model_ids=("openai/gpt-4o-mini",),
        capabilities=("text",),
        allowed_upstreams=("openai",),
        egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True,
        max_inflight=2,
    )
    with pytest.raises(ValueError, match="exactly one in-flight"):
        validate_openrouter_setup(or_setup)

    with pytest.raises(ValidationError):
        OpenRouterSetupInput(
            data_collection="deny",
            data_retention_policy="deny",
            max_inflight=2,
        )

    # Active InferenceLaneInput defaults concurrent_remote to (4, 1) and enforces bounds.
    dto_default_remote = InferenceLaneInput(concurrency_mode=LaneConcurrencyMode.CONCURRENT_REMOTE)
    assert dto_default_remote.max_inflight == DEFAULT_CONCURRENT_REMOTE_MAX_INFLIGHT == 4
    assert dto_default_remote.interactive_reserve == DEFAULT_CONCURRENT_REMOTE_INTERACTIVE_RESERVE == 1

    with pytest.raises(ValidationError):
        InferenceLaneInput(max_inflight=9)
    with pytest.raises(ValidationError):
        InferenceLaneInput(max_inflight=4, interactive_reserve=4)
    with pytest.raises(ValidationError):
        InferenceLaneInput(max_inflight=2, concurrency_mode=LaneConcurrencyMode.SERIAL_LOCAL_GPU)

    # configure_remote_inference_admission wires defaults cleanly.
    broker = use_inference_broker(monkeypatch, RemoteInferenceAdmissionBroker(durable_accounting=False))
    configure_remote_inference_admission(concurrency_mode=LaneConcurrencyMode.CONCURRENT_REMOTE)
    assert broker.max_inflight == 4
    assert broker.interactive_reserve == 1
    assert broker.serial_remote_inference is False

    configure_remote_inference_admission(concurrency_mode=LaneConcurrencyMode.SERIAL_LOCAL_GPU)
    assert broker.max_inflight == 1
    assert broker.interactive_reserve == 0
    assert broker.serial_remote_inference is True
    assert broker._preemption_enabled is True
    assert get_remote_inference_admission_broker() is broker


@pytest.mark.asyncio
async def test_completed_denial_quiescence_rejects_second_concurrent_slot_active():
    from types import SimpleNamespace
    from src.workflows.inference_accounting import (
        InferenceProviderContactDenied,
        _CONTACT_DENIAL_SEAL,
        _completed_denial_quiescence,
    )

    broker = new_concurrent_inference_broker(
        max_inflight=4,
        interactive_reserve=1,
        durable_accounting=False,
    )
    req_a = replace(_request("op-slot-a"), data_digest="a" * 64)
    req_b = replace(_request("op-slot-b"), data_digest="b" * 64)
    await broker.enqueue(req_a)
    await broker.enqueue(req_b)
    lease_a = await broker.acquire("op-slot-a")
    lease_b = await broker.acquire("op-slot-b")

    # Slot 1 holds A (_active_operation_id == "op-slot-a"), slot 2 holds B.
    assert broker._active_operation_id == "op-slot-a"
    assert broker._is_active_operation_locked("op-slot-b") is True

    denial_b = InferenceProviderContactDenied(
        "contact_denied",
        _seal=_CONTACT_DENIAL_SEAL,
        _binding=(req_b.operation_id, req_b.job_id, req_b.owner_id, req_b.data_digest, "digest-1", "owner", 1),
        _witness={"ledger_digest": "deadbeef"},
    )
    denial_b.bind_broker_handle(
        SimpleNamespace(
            request=req_b,
            job_id=req_b.job_id,
            policy_digest="digest-1",
            owner="owner",
            fence=1,
        )
    )

    # Even if op B's callback were marked completed/failed while still active in slot 2,
    # quiescence MUST NOT be granted while B remains in _active_operations!
    with broker._condition:
        op_b = broker._operations["op-slot-b"]
        op_b.callback_completed = True
        op_b.status = "failed"
    assert _completed_denial_quiescence(denial_b, req_b, broker) is None

    # Restore running state so release cleanly unregisters B from _active_operations.
    with broker._condition:
        op_b.status = "running"
    await broker.release(lease_b, outcome="failed", reason_code="contact_denied")
    assert broker._is_active_operation_locked("op-slot-b") is False

    # Now that B left _active_operations (while A is still active in slot 1), quiescence succeeds.
    with broker._condition:
        op_b.status = "failed"
        op_b.reconciliation_required = False
    proof = _completed_denial_quiescence(denial_b, req_b, broker)
    assert proof is not None
    assert proof.receipt["operation_id"] == "op-slot-b"
    assert proof.receipt["provider_never_contacted"] is True

    await broker.release(lease_a, outcome="succeeded")


@pytest.mark.asyncio
async def test_effective_provider_profiles_resets_stale_lane_and_maps_provider_modes(
    accounting_db,
    monkeypatch,
):
    broker = use_inference_broker(
        monkeypatch,
        RemoteInferenceAdmissionBroker(durable_accounting=False),
    )

    # Concurrent mode rejects explicit preemption_enabled=True so status() never lies.
    with pytest.raises(ValueError, match="preemption_enabled"):
        RemoteInferenceAdmissionBroker(
            max_inflight=4,
            interactive_reserve=1,
            preemption_enabled=True,
            durable_accounting=False,
        )

    # 1. Start with a concurrent 4-slot NEAR TEE lane.
    near_slot = NearTeeSlot(
        model_id="Qwen/Qwen3.8-27B",
        max_input_tokens=8192,
        max_output_tokens=1024,
        enabled=True,
        purpose_consent_revision=1,
    )
    write_model_fabric_configuration(
        ModelFabricConfiguration(
            status="ready",
            egress_revision=1,
            egress_revoked=False,
            inference_lane=InferenceLaneConfig(
                max_inflight=4,
                interactive_reserve=1,
                concurrency_mode=LaneConcurrencyMode.CONCURRENT_REMOTE.value,
            ),
            near_tee=NearTeeSetup(credential_fingerprint="0123456789ab", slots={"text": near_slot}),
        )
    )
    effective_provider_profiles({})
    assert broker.max_inflight == 4
    assert broker.interactive_reserve == 1
    assert broker.concurrency_mode is LaneConcurrencyMode.CONCURRENT_REMOTE
    assert broker._preemption_enabled is False

    # 2. Switch to NEAR TEE with inference_lane=None -> stale max_inflight=4 MUST reset to 1,
    #    and NEAR TEE must NOT activate SERIAL_LOCAL_GPU preemption!
    near_no_lane = ModelFabricConfiguration(
        status="ready",
        egress_revision=2,
        egress_revoked=False,
        inference_lane=None,
        near_tee=NearTeeSetup(credential_fingerprint="0123456789ab", slots={"text": near_slot}),
    )
    assert default_lane_concurrency_mode(near_no_lane) is LaneConcurrencyMode.CONCURRENT_REMOTE
    write_model_fabric_configuration(near_no_lane)
    effective_provider_profiles({})
    assert broker.max_inflight == 1
    assert broker.interactive_reserve == 0
    assert broker.concurrency_mode is LaneConcurrencyMode.CONCURRENT_REMOTE
    assert broker._preemption_enabled is False

    # 3. NEAR TEE with explicit max_inflight=1 and concurrency_mode=None still stays CONCURRENT_REMOTE (no preemption!).
    write_model_fabric_configuration(
        replace(near_no_lane, egress_revision=3, inference_lane=InferenceLaneConfig(max_inflight=1))
    )
    effective_provider_profiles({})
    assert broker.max_inflight == 1
    assert broker.concurrency_mode is LaneConcurrencyMode.CONCURRENT_REMOTE
    assert broker._preemption_enabled is False

    # 4. Operator own_server defaults to SERIAL_LOCAL_GPU with max_inflight=1 and preemption_enabled=True.
    own_cfg = ModelFabricConfiguration(
        status="ready",
        egress_revision=4,
        egress_revoked=False,
        inference_lane=None,
        own_server=OwnServerSetup(
            base_url="http://127.0.0.1:11434/v1",
            slot_providers={"text": "own_server"},
            slots={
                "text": OwnServerSlot(
                    model_id="qwen2.5:14b",
                    max_input_tokens=8192,
                    max_output_tokens=1024,
                    enabled=True,
                ),
            },
        ),
    )
    assert default_lane_concurrency_mode(own_cfg) is LaneConcurrencyMode.SERIAL_LOCAL_GPU
    write_model_fabric_configuration(own_cfg)
    effective_provider_profiles({})
    assert broker.max_inflight == 1
    assert broker.interactive_reserve == 0
    assert broker.concurrency_mode is LaneConcurrencyMode.SERIAL_LOCAL_GPU
    assert broker._preemption_enabled is True

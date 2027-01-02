"""#1026 / #996 / #994 / #986: NativeCompositionHost in-process governed services.

Zero Node subprocesses, zero live/paid/local inference calls. Uses the canonical
``db`` fixture (``tests/support/db.py``) and ``fake_clock`` where time matters.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import subprocess

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from config.settings import RuntimeCompositionMode, settings
from src.auth.service import create_session
from src.db.engine import get_session
from src.db.models import (
    AuditEvent,
    Goal,
    Memory,
    MemoryProposal,
    MemoryProposalDecisionEffect,
    MemoryProposalStatus,
    MemoryStatus,
    MemoryTombstone,
    RuntimeCompositionState,
    Session,
    WorkBoardAttempt,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.goals.contracts import GoalSuccessCriterion
from src.memory import m5
from src.runtime_plugins import bridge, governed_services, interfaces
from src.runtime_plugins.bridge import MAX_CALLBACKS, CordisHost, HostBlocked, select_composition_host
from src.runtime_plugins.cutover import (
    NATIVE_MIGRATION_EVENT,
    migrate_cordis_rows_for_native_host,
)
from src.runtime_plugins.dispatch import (
    BLOCKED_METHODS,
    NativeServiceBlocked,
    OriginalServiceInvocation,
)
from src.runtime_plugins.memory_mutations import (
    APPLY,
    FORGET,
    execute_memory_mutation,
)
from src.runtime_plugins.native_host import (
    NativeCompositionHost,
    default_native_service_specs,
    native_host,
)
from src.runtime_plugins.ownership import (
    DOMAINS,
    bind_invocation,
    seed_legacy_inventory_sync,
)
from src.runtime_plugins.read_admission import native_capability_inventory
from src.runtime_plugins.service_jobs import (
    admit_service_job,
    claim_service_job,
    execute_native_read,
    open_invocation,
)
from src.runtime_plugins.trust import COACH_DOMAIN
from src.workflows.job_runtime import DurableJobRepository
from tests.support.brokers import use_inference_broker
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.test_inference_accounting import accounting_db  # noqa: F401 - fixture
from tests.test_mail_reply_operator_vertical import prepared_flow
from tests.test_research_native_vertical import real_auth  # noqa: F401 - fixture


class _NoInferenceBroker:
    def __getattr__(self, name: str):
        raise AssertionError(f"unexpected inference broker access: {name}")


@pytest_asyncio.fixture
async def native_db(db, tmp_path, monkeypatch):  # noqa: F811
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "runtime_composition_mode", RuntimeCompositionMode.NATIVE)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "isolated-1026-native-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    stopped_cordis = CordisHost(native_services=True)
    monkeypatch.setattr(bridge, "cordis_host", stopped_cordis)

    def _forbid_popen(*_args, **_kwargs):
        raise AssertionError("Node/subprocess execution is forbidden in native mode")

    monkeypatch.setattr(subprocess, "Popen", _forbid_popen)

    async with get_session() as session:
        seeded = await session.run_sync(lambda sync: seed_legacy_inventory_sync(sync.connection()))
        assert seeded == len(DOMAINS)

    host = NativeCompositionHost()
    await host.start()
    try:
        yield host, workspace
    finally:
        await host.stop()


async def _operator():
    _token, operator = await create_session()
    return operator


async def _seed_proposal(operator, prefix: str = "n1026") -> dict:
    principal_id, session_id = operator.principal.principal_id, operator.session_id
    now = datetime.now(timezone.utc)
    async with get_session() as session:
        goal = Goal(
            id=f"{prefix}-goal",
            title="Native review goal",
            revision=1,
            status="active",
            owner_principal_id=principal_id,
            owner_session_id=session_id,
            success_criterion_json=GoalSuccessCriterion(
                description="Verified artifact exists",
                verifier_kind="artifact_readback",
                evidence_refs=[f"operator:{prefix}"],
            ).model_dump_json(),
        )
        task = WorkBoardTask(
            task_id=f"{prefix}-task",
            owner_principal_id=principal_id,
            owner_session_id=session_id,
            origin_session_id=session_id,
            goal_id=goal.id,
            goal_revision=1,
            title="Native review task",
            body="Bounded",
            capability_id="workflow.goal-snapshot-to-file",
            typed_input_ref=f"input:{prefix}",
            typed_input_digest=m5.m5_digest(
                {"version": m5.M5_DIGEST_VERSION, "inputs": {"file_path": f"reports/{prefix}.md"}}
            ),
            executor_id="seraph-work-board:workflow.goal-snapshot-to-file",
            idempotency_key=f"{prefix}-key",
            task_revision=1,
            status=WorkBoardStatus.done,
            completed_at=now,
        )
        session.add(goal)
        session.add(task)
        if await session.get(Session, session_id) is None:
            session.add(Session(id=session_id, owner_principal_id=principal_id))
        await session.flush()
        run_id = f"{prefix}-run"
        session.add(
            WorkBoardAttempt(
                attempt_id=f"{prefix}-attempt",
                task_id=task.task_id,
                workflow_run_id=run_id,
                task_revision_at_claim=1,
                lease_owner="seraph-work-board",
                fencing_token=4,
                started_at=now,
                ended_at=now,
                outcome="succeeded",
                receipt_refs_json=json.dumps(
                    [
                        {
                            "receipt_kind": "readback",
                            "status": "succeeded",
                            "verified": True,
                            "workflow_run_id": run_id,
                            "readback_id": f"readback:{prefix}",
                            "artifact_id": f"artifact:{prefix}",
                            "content_sha256": "a" * 64,
                            "verified_at": now.isoformat(),
                        }
                    ],
                    separators=(",", ":"),
                ),
            )
        )
        session.add(
            WorkflowRunState(
                run_identity=run_id,
                root_run_identity=run_id,
                workflow_name="goal-snapshot-to-file",
                tool_name="goal-snapshot-to-file",
                session_id=session_id,
                operator_session_id=session_id,
                owner_kind="user",
                owner_principal_id=principal_id,
                goal_id=goal.id,
                goal_revision=1,
                status="succeeded",
                job_kind="workflow.goal-snapshot-to-file",
                capability_version="1",
                idempotency_scope="work-board-attempt",
                idempotency_key=f"{task.task_id}:{prefix}-attempt",
                arguments_json=json.dumps({"redacted": True, "shape": "dict", "keys": ["file_path"]}),
                input_digest="b" * 64,
                run_fingerprint="c" * 64,
                started_at=now,
                finished_at=now,
            )
        )
    return await m5.create_memory_proposal(
        owner_principal_id=principal_id,
        owner_session_id=session_id,
        task_id=f"{prefix}-task",
        expected_task_revision=1,
        attempt_id=f"{prefix}-attempt",
        candidate_text=f"Verified native proposal evidence for {prefix}.",
        decision_effect=MemoryProposalDecisionEffect.require_operator_confirmation,
    )


async def test_native_host_memory_forget_and_apply_reviewed_in_process(native_db, monkeypatch):
    host, _workspace = native_db
    operator = await _operator()
    jobs = DurableJobRepository()

    async with get_session() as session:
        session.add(
            Memory(
                id="mem-native-1026",
                content="private native content",
                summary="private native summary",
                source_session_id=operator.session_id,
            )
        )

    accept_proposal = await _seed_proposal(operator, "n1026-accept")
    reject_proposal = await _seed_proposal(operator, "n1026-reject")

    use_inference_broker(monkeypatch, _NoInferenceBroker())
    forgot = await execute_memory_mutation(
        operator=operator,
        method=FORGET,
        request={"memory_id": "mem-native-1026", "acknowledge_irreversible": True},
        idempotency_key="native-forget-1026",
        host=host,
        jobs=jobs,
    )
    assert forgot["job"]["status"] == "succeeded"
    assert forgot["effect_committed"] is True
    assert forgot["memory_status"] == "forgotten"

    accepted = await execute_memory_mutation(
        operator=operator,
        method=APPLY,
        request={
            "proposal_id": accept_proposal["proposal_id"],
            "action": "accept",
            "expected_revision": accept_proposal["revision"],
            "expected_task_revision": accept_proposal["source_task_revision"],
            "expected_goal_revision": accept_proposal["goal_revision"],
            "expected_preview_text_digest": accept_proposal["proposed_text_digest"],
            "decision_effect": "require_operator_confirmation",
        },
        idempotency_key="native-accept-1026",
        host=host,
        jobs=jobs,
    )
    assert accepted["job"]["status"] == "succeeded"
    assert accepted["effect_committed"] is True
    assert accepted["memory_status"] == "reviewed_update"

    rejected = await execute_memory_mutation(
        operator=operator,
        method=APPLY,
        request={
            "proposal_id": reject_proposal["proposal_id"],
            "action": "reject",
            "expected_revision": reject_proposal["revision"],
            "expected_task_revision": reject_proposal["source_task_revision"],
            "expected_goal_revision": reject_proposal["goal_revision"],
            "expected_preview_text_digest": reject_proposal["proposed_text_digest"],
        },
        idempotency_key="native-reject-1026",
        host=host,
        jobs=jobs,
    )
    assert rejected["job"]["status"] == "succeeded"
    assert rejected["effect_committed"] is True

    async with get_session() as session:
        tombstone = (
            await session.execute(
                select(MemoryTombstone).where(MemoryTombstone.memory_id == "mem-native-1026")
            )
        ).scalar_one()
        memory = await session.get(Memory, "mem-native-1026")
        assert tombstone.id == forgot["outcome"]["tombstone_id"]
        assert memory is not None and memory.status == MemoryStatus.archived

        acc_row = await session.get(MemoryProposal, accept_proposal["proposal_id"])
        rej_row = await session.get(MemoryProposal, reject_proposal["proposal_id"])
        assert acc_row is not None and acc_row.status is MemoryProposalStatus.accepted
        assert rej_row is not None and rej_row.status is MemoryProposalStatus.rejected


async def test_native_host_service_jobs_read_journey_with_echo_check(native_db):
    host, _workspace = native_db
    operator = await _operator()
    jobs = DurableJobRepository()
    _inventory, inventory_digest = native_capability_inventory()
    candidate = {
        "schema_version": 1,
        "method": "capabilities.list",
        "cursor": None,
        "limit": 5,
        "native_inventory_digest": inventory_digest,
    }
    outcome = await execute_native_read(
        operator=operator,
        candidate=candidate,
        idempotency_key="native-read-1026",
        host=host,
        jobs=jobs,
    )
    assert outcome["job"]["status"] == "succeeded"
    assert outcome["memory_status"] == "no_learning"
    assert outcome["result"]["status"] == "succeeded"
    assert outcome["artifact_readback"]["status"] == "succeeded"
    assert outcome["completion"]["audit_event_ref"]


async def test_native_host_governed_mail_send_and_tampered_echo_fails_closed(
    accounting_db, real_auth, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(settings, "runtime_composition_mode", RuntimeCompositionMode.NATIVE)
    stopped_cordis = CordisHost(native_services=True)
    monkeypatch.setattr(bridge, "cordis_host", stopped_cordis)
    client, _post, google, _model_calls, preview, _body, _owner, _source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, near=True
    )
    job_id = preview["job_id"]
    try:
        async with DurableJobRepository()._session() as session:
            await session.run_sync(lambda sync: seed_legacy_inventory_sync(sync.connection()))
            await session.commit()
        await native_host.start()
        assert select_composition_host(override=bridge.cordis_host) is native_host
        real_request = native_host.request_service

        async def _tamper_echo(method: str, payload: dict, *, original_scope):
            result = await real_request(method, payload, original_scope=original_scope)
            return {**result, "value": {"receipt_ref": "tampered-ref", "artifact_refs": []}}

        monkeypatch.setattr(native_host, "request_service", _tamper_echo)
        response = await client.post(
            f"/api/capabilities/mail/reply-sends/{job_id}/cordis-execute",
            json={
                "decision": "approved",
                "expected_digest": preview["preview"]["decision_digest"],
            },
        )
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "mail_reply_send_in_doubt"
        assert detail["reason_code"] == "native_child_result_mismatch"
        assert len([call for call in google.calls if call[1].endswith("/messages/send")]) == 1
    finally:
        await native_host.stop()
        await client.aclose()


async def test_native_host_stopped_and_declined_fail_closed(native_db):
    host, _workspace = native_db
    operator = await _operator()
    jobs = DurableJobRepository()
    candidate = {"schema_version": 1, "method": "tasks.admit", "checkpoint_refs": ["step-1"]}
    job, replayed = await admit_service_job(
        operator=operator,
        origin_method="tasks.admit",
        native_branch="workflow",
        candidate={"schema_version": 1, "checkpoint_refs": ["step-1"]},
        idempotency_key="native-stopped-1026",
        reviewed_composition=host.reviewed,
        jobs=jobs,
    )
    owner, fence = await claim_service_job(job, host=host, jobs=jobs)
    scope = await open_invocation(
        job_id=job["job_id"],
        owner=owner,
        fence=fence,
        host=host,
        admission_replayed=replayed,
        candidate={"schema_version": 1, "checkpoint_refs": ["step-1"]},
        jobs=jobs,
    )
    await host.stop()
    with pytest.raises(HostBlocked) as stopped_exc:
        await host.request_service(
            "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope
        )
    assert stopped_exc.value.args[0] == "native_services_unavailable"

    host.decline("management_only_test")
    with pytest.raises(HostBlocked) as declined_exc:
        await host.request_service(
            "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope
        )
    assert declined_exc.value.args[0] == "native_services_unavailable"


async def test_native_host_blocked_methods_return_typed_blocked_envelope(native_db):
    host, _workspace = native_db
    assert host.reviewed is not None
    future_ms = 9_999_999_999_000
    for method, payload in (
        ("agent-loop.startTurn", {"turn_ref": "turn-1"}),
        ("guardian.startTurn", {"turn_ref": "turn-2"}),
        ("board-workers.startTurn", {"turn_ref": "turn-3"}),
        ("scheduler.register", {"request_ref": "sched-1"}),
    ):
        branch = {
            "agent-loop.startTurn": "agent_loop",
            "guardian.startTurn": "guardian",
            "board-workers.startTurn": "board_workers",
            "scheduler.register": "base",
        }[method]
        async with get_session() as session:
            binding = await bind_invocation(
                session,
                method=method,
                native_branch=branch,
                goal_bound=False,
                reviewed_composition=host.reviewed,
            )
        scope = OriginalServiceInvocation(
            witness={
                "invocation_ref": f"inv:{method}",
                "original_deadline_at": future_ms,
                "package_digest": host.reviewed.package_digest,
                "host_composition_digest": host.reviewed.composition_digest,
                "host_boot_nonce": host.boot_nonce,
            },
            binding=binding,
            host_boot_nonce=host.boot_nonce,
        )
        result = await host.request_service(method, payload, original_scope=scope)
        assert result == {
            "status": "blocked",
            "reason_code": BLOCKED_METHODS[method],
            "memory_status": "no_learning",
        }


async def test_native_host_enforces_callback_budget_inflight_and_deadline(native_db, fake_clock):
    host, _workspace = native_db
    operator = await _operator()
    jobs = DurableJobRepository()
    job, replayed = await admit_service_job(
        operator=operator,
        origin_method="tasks.admit",
        native_branch="workflow",
        candidate={"schema_version": 1, "checkpoint_refs": ["step-1"]},
        idempotency_key="native-guards-1026",
        reviewed_composition=host.reviewed,
        jobs=jobs,
    )
    owner, fence = await claim_service_job(job, host=host, jobs=jobs)
    scope = await open_invocation(
        job_id=job["job_id"],
        owner=owner,
        fence=fence,
        host=host,
        admission_replayed=replayed,
        candidate={"schema_version": 1, "checkpoint_refs": ["step-1"]},
        jobs=jobs,
    )

    # Concurrent duplicate invocation_ref is rejected.
    entered = asyncio.Event()
    release = asyncio.Event()
    real_dispatch = host.service_dispatch.dispatch

    async def _gated_dispatch(frame, *, called_scope):
        entered.set()
        await release.wait()
        return await real_dispatch(frame, called_scope=called_scope)

    host.service_dispatch.dispatch = _gated_dispatch
    first = asyncio.create_task(
        host.request_service("tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope)
    )
    await entered.wait()
    with pytest.raises(HostBlocked) as dup_exc:
        await host.request_service("tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope)
    assert dup_exc.value.args[0] == "native_original_scope_already_pending"
    release.set()
    res = await first
    assert res["status"] == "succeeded"

    # Restore real dispatch and verify callback budget cap (16).
    host.service_dispatch.dispatch = real_dispatch
    for _ in range(MAX_CALLBACKS - 1):
        out = await host.request_service(
            "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope
        )
        assert out["status"] == "succeeded"
    with pytest.raises(HostBlocked) as cap_exc:
        await host.request_service(
            "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope
        )
    assert cap_exc.value.args[0] == "native_callback_budget_exceeded"

    # Expired original deadline fails closed via fake_clock without sleeping.
    expired_scope = OriginalServiceInvocation(
        witness={**scope.witness, "invocation_ref": "inv-expired-1026", "original_deadline_at": int(fake_clock.time() * 1000) - 10},
        binding=scope.binding,
        host_boot_nonce=host.boot_nonce,
    )
    with pytest.raises(HostBlocked) as deadline_exc:
        await host.request_service(
            "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=expired_scope
        )
    assert deadline_exc.value.args[0] == "deadline_expired"


async def test_native_migration_defers_coach_when_unselected_or_unproved(native_db, monkeypatch):
    from src.runtime_plugins import profiles
    from src.runtime_plugins.trust import COACH_BUNDLE

    async with get_session() as session:
        await session.execute(
            update(RuntimeCompositionState)
            .where(RuntimeCompositionState.runtime_domain == COACH_DOMAIN)
            .values(owner_kind="cordis", epoch=2, composition_digest="d" * 64, state="ready")
        )

    specs_with_coach = default_native_service_specs()
    coach_host = NativeCompositionHost(services=specs_with_coach)
    await coach_host.start()
    try:
        assert coach_host.boot_proof(COACH_DOMAIN) is not None
        receipts = await migrate_cordis_rows_for_native_host(coach_host)
    finally:
        await coach_host.stop()

    by_domain = {item["runtime_domain"]: item for item in receipts}
    assert by_domain[COACH_DOMAIN] == {
        "runtime_domain": COACH_DOMAIN,
        "action": "deferred",
        "reason": "coach_bundle_not_selected",
    }

    async with get_session() as session:
        row = await session.get(RuntimeCompositionState, COACH_DOMAIN)
        assert row is not None
        assert row.owner_kind == "cordis"
        assert row.epoch == 2
        assert row.state == "ready"
        events = (
            await session.execute(
                select(AuditEvent.details_json).where(
                    AuditEvent.event_type == NATIVE_MIGRATION_EVENT
                )
            )
        ).scalars().all()
        assert not any(json.loads(raw).get("runtime_domain") == COACH_DOMAIN for raw in events)

    # Selecting COACH_BUNDLE without a native boot proof for COACH_DOMAIN still fails closed.
    composed = profiles.compose_profile(
        "local",
        deployment_environment="development",
        local_no_login=False,
        operator_patch=[{"id": profiles.OPT_IN_BUNDLES[COACH_BUNDLE], "value": True}],
        connector_pins={},
    )
    monkeypatch.setattr(profiles, "_booted", composed)
    specs_without_coach = tuple(
        spec for spec in default_native_service_specs() if spec.domain != COACH_DOMAIN
    )
    host_no_coach = NativeCompositionHost(services=specs_without_coach)
    await host_no_coach.start()
    try:
        assert host_no_coach.boot_proof(COACH_DOMAIN) is None
        receipts_unproved = await migrate_cordis_rows_for_native_host(host_no_coach)
    finally:
        await host_no_coach.stop()

    by_domain_unproved = {item["runtime_domain"]: item for item in receipts_unproved}
    assert by_domain_unproved[COACH_DOMAIN] == {
        "runtime_domain": COACH_DOMAIN,
        "action": "deferred",
        "reason": "native_boot_proof_missing",
    }
    async with get_session() as session:
        row = await session.get(RuntimeCompositionState, COACH_DOMAIN)
        assert row is not None
        assert (row.owner_kind, row.epoch, row.state) == ("cordis", 2, "ready")

    # Selecting COACH_BUNDLE with a valid native boot proof migrates to owner_kind == "native".
    coach_host_proved = NativeCompositionHost(services=specs_with_coach)
    await coach_host_proved.start()
    try:
        expected_digest = coach_host_proved.reviewed.plugin_digests[COACH_DOMAIN]
        receipts_migrated = await migrate_cordis_rows_for_native_host(coach_host_proved)
    finally:
        await coach_host_proved.stop()

    by_domain_migrated = {item["runtime_domain"]: item for item in receipts_migrated}
    assert by_domain_migrated[COACH_DOMAIN]["action"] == "migrated_to_native"
    assert by_domain_migrated[COACH_DOMAIN]["owner_kind"] == "native"
    assert by_domain_migrated[COACH_DOMAIN]["epoch"] == 3
    assert by_domain_migrated[COACH_DOMAIN]["state"] == "ready"
    assert by_domain_migrated[COACH_DOMAIN]["target"] == "native"
    assert by_domain_migrated[COACH_DOMAIN]["prior"]["owner_kind"] == "cordis"
    assert by_domain_migrated[COACH_DOMAIN]["prior"]["epoch"] == 2

    async with get_session() as session:
        row = await session.get(RuntimeCompositionState, COACH_DOMAIN)
        assert row is not None
        assert (row.owner_kind, row.epoch, row.composition_digest, row.state) == (
            "native",
            3,
            expected_digest,
            "ready",
        )
        events = (
            await session.execute(
                select(AuditEvent.details_json).where(
                    AuditEvent.event_type == NATIVE_MIGRATION_EVENT
                )
            )
        ).scalars().all()
        assert any(
            (payload := json.loads(raw)).get("runtime_domain") == COACH_DOMAIN
            and payload.get("target") == "native"
            and payload.get("owner_kind") == "native"
            and payload.get("epoch") == 3
            for raw in events
        )


async def test_native_host_callback_budget_not_reset_by_blocked_or_capacity(native_db, fake_clock):
    from src.runtime_plugins.native_host import _MAX_CALLBACK_TRACKED_INVOCATIONS

    host, _workspace = native_db
    operator = await _operator()
    jobs = DurableJobRepository()
    job, replayed = await admit_service_job(
        operator=operator,
        origin_method="tasks.admit",
        native_branch="workflow",
        candidate={"schema_version": 1, "checkpoint_refs": ["step-1"]},
        idempotency_key="native-budget-no-evict-1026",
        reviewed_composition=host.reviewed,
        jobs=jobs,
    )
    owner, fence = await claim_service_job(job, host=host, jobs=jobs)
    scope = await open_invocation(
        job_id=job["job_id"],
        owner=owner,
        fence=fence,
        host=host,
        admission_replayed=replayed,
        candidate={"schema_version": 1, "checkpoint_refs": ["step-1"]},
        jobs=jobs,
    )

    # Consume 1 callback on the real invocation.
    first = await host.request_service(
        "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope
    )
    assert first["status"] == "succeeded"
    assert host._native_callback_counts[job["job_id"]][0] == 1

    # 4096 BLOCKED_METHODS calls must not increment or evict tracked callback state.
    async with get_session() as session:
        blocked_binding = await bind_invocation(
            session,
            method="scheduler.register",
            native_branch="base",
            goal_bound=False,
            reviewed_composition=host.reviewed,
        )
    future_ms = int(fake_clock.time() * 1000) + 60_000
    for idx in range(_MAX_CALLBACK_TRACKED_INVOCATIONS):
        blocked_scope = OriginalServiceInvocation(
            witness={
                "invocation_ref": f"inv:blocked-{idx}",
                "original_deadline_at": future_ms,
                "package_digest": host.reviewed.package_digest,
                "host_composition_digest": host.reviewed.composition_digest,
                "host_boot_nonce": host.boot_nonce,
            },
            binding=blocked_binding,
            host_boot_nonce=host.boot_nonce,
        )
        res = await host.request_service(
            "scheduler.register", {"request_ref": f"sched-{idx}"}, original_scope=blocked_scope
        )
        assert res["status"] == "blocked"
        assert res["reason_code"] == "native_scheduler_not_bound"

    assert len(host._native_callback_counts) == 1
    assert host._native_callback_counts[job["job_id"]][0] == 1

    # Fill remaining slots with active (unexpired) entries -> new keys fail closed,
    # existing active invocation keeps its exact budget count.
    for idx in range(_MAX_CALLBACK_TRACKED_INVOCATIONS - 1):
        host._native_callback_counts[f"inv:active-{idx}"] = (1, future_ms)
    other_scope = OriginalServiceInvocation(
        witness={**scope.witness, "invocation_ref": "inv:overflow-1026"},
        binding=scope.binding,
        host_boot_nonce=host.boot_nonce,
    )
    with pytest.raises(HostBlocked) as cap_exc:
        await host.request_service(
            "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=other_scope
        )
    assert cap_exc.value.args[0] == "rpc_capacity_exhausted"
    assert host._native_callback_counts[job["job_id"]][0] == 1

    # Existing invocation still increments from 1 -> 2 (not reset).
    second = await host.request_service(
        "tasks.inspect", {"job_ref": job["job_id"]}, original_scope=scope
    )
    assert second["status"] == "succeeded"
    assert host._native_callback_counts[job["job_id"]][0] == 2


async def test_native_host_boot_gen_prevents_stale_finally_decrement(native_db):
    host, _workspace = native_db
    assert host.reviewed is not None
    async with get_session() as session:
        binding = await bind_invocation(
            session,
            method="tasks.inspect",
            native_branch="base",
            goal_bound=False,
            reviewed_composition=host.reviewed,
        )
    future_ms = 9_999_999_999_000
    scope = OriginalServiceInvocation(
        witness={
            "invocation_ref": "inv:boot-gen-1026",
            "original_deadline_at": future_ms,
            "package_digest": host.reviewed.package_digest,
            "host_composition_digest": host.reviewed.composition_digest,
            "host_boot_nonce": host.boot_nonce,
        },
        binding=binding,
        host_boot_nonce=host.boot_nonce,
    )
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _slow_dispatch(_frame, *, called_scope):
        entered.set()
        await release.wait()
        return {"status": "blocked", "reason_code": "native_original_job_cas_changed", "memory_status": "no_learning"}

    host.service_dispatch.dispatch = _slow_dispatch
    in_flight = asyncio.create_task(
        host.request_service("tasks.inspect", {"job_ref": "job-1"}, original_scope=scope)
    )
    await entered.wait()
    await host.stop()
    await host.start()
    host._unresolved = 1
    host._native_inflight.add("inv:boot-gen-1026")
    release.set()
    with pytest.raises(HostBlocked) as exc:
        await in_flight
    assert exc.value.args[0] == "boot_changed_or_admission_closed"
    assert host._unresolved == 1
    assert "inv:boot-gen-1026" in host._native_inflight
    host._unresolved = 0
    host._native_inflight.discard("inv:boot-gen-1026")


async def test_native_host_missing_witness_key_raises_host_blocked(native_db):
    host, _workspace = native_db
    assert host.reviewed is not None
    async with get_session() as session:
        binding = await bind_invocation(
            session,
            method="tasks.inspect",
            native_branch="base",
            goal_bound=False,
            reviewed_composition=host.reviewed,
        )
    scope = OriginalServiceInvocation(
        witness={"original_deadline_at": 9_999_999_999_000},
        binding=binding,
        host_boot_nonce=host.boot_nonce,
    )
    with pytest.raises(HostBlocked) as exc:
        await host.request_service("tasks.inspect", {"job_ref": "job-1"}, original_scope=scope)
    assert exc.value.args[0] == "native_original_scope_missing_or_method_changed"


def test_recovery_copy_leads_with_native_mode():
    action, text = interfaces.interface_recovery("cordis_boot_proof_missing")
    assert action == "start_cordis_or_roll_back"
    assert "SERAPH_RUNTIME_COMPOSITION_MODE=native" in text
    assert "LEGACY_RETIRED_SCHEMA" in text
    assert "cordis_legacy" in text

    from src.guardian.goal_discovery import RESEARCH_RECOVERY
    from src.runtime_plugins.dispatch import SUPPORTED_METHODS

    assert "SERAPH_RUNTIME_COMPOSITION_MODE=native" in RESEARCH_RECOVERY
    assert "cordis_legacy" not in RESEARCH_RECOVERY
    assert "research.buildPlan" in SUPPORTED_METHODS
    assert "research.executeAccepted" in SUPPORTED_METHODS
    assert "source-extraction.extract" in SUPPORTED_METHODS


async def test_upgrade_901_migrates_all_transferable_cordis_rows_to_native_and_fences_old_jobs(
    native_db, monkeypatch
):
    from datetime import timedelta
    from sqlalchemy import text
    from src.coach import conversation as coach_conversation
    from src.db.engine import LEGACY_RETIRED_SCHEMA, set_state_gate
    from src.runtime_plugins import native_host as native_host_mod, profiles
    from src.runtime_plugins.agent_turns import (
        AGENT_LOOP_DOMAIN,
        LOOP_NAMES,
        chat_route,
        chat_runtime_status,
    )
    from src.runtime_plugins.coach_seam import coach_seam
    from src.runtime_plugins.cutover import cutover_manifest
    from src.runtime_plugins.dispatch import NativeTurnSequencer
    from src.runtime_plugins.ownership import (
        PRESETS_DOMAIN,
        RuntimeCompositionBinding,
        validate_invocation,
    )
    from src.runtime_plugins.trust import COACH_BUNDLE, PINNED_DOMAINS
    from src.workflows.job_runtime import DurableJobIdentity, DurableJobSpec

    composed = profiles.compose_profile(
        "local",
        deployment_environment="development",
        local_no_login=False,
        operator_patch=[{"id": profiles.OPT_IN_BUNDLES[COACH_BUNDLE], "value": True}],
        connector_pins={},
    )
    monkeypatch.setattr(profiles, "_booted", composed)
    set_state_gate("active")

    manifest_domains = [entry.domain for entry in cutover_manifest()]
    assert COACH_DOMAIN in manifest_domains
    assert not (set(manifest_domains) & set(PINNED_DOMAINS))

    operator = await _operator()
    jobs = DurableJobRepository()
    old_binding: RuntimeCompositionBinding | None = None
    old_job_id = "cordis-pre-upgrade-job-1026"

    async with get_session() as session:
        await session.execute(text(f"PRAGMA user_version = {int(LEGACY_RETIRED_SCHEMA)}"))
        await session.execute(
            update(RuntimeCompositionState)
            .where(RuntimeCompositionState.runtime_domain.in_(manifest_domains))
            .values(owner_kind="cordis", epoch=2, composition_digest="c" * 64, state="ready")
        )
        old_binding = await bind_invocation(
            session, method="tasks.inspect", native_branch="base", goal_bound=False
        )
        assert any(
            dep.runtime_domain == "seraph.capabilities.v1" and dep.owner_kind == "cordis"
            for dep in old_binding.dependency_vector
        ) is False
        old_step_binding = await bind_invocation(
            session, method="agent-loop.startTurn", native_branch="agent_loop", goal_bound=False
        )
        assert any(
            dep.runtime_domain == AGENT_LOOP_DOMAIN
            and dep.owner_kind == "cordis"
            and dep.epoch == 2
            for dep in old_step_binding.dependency_vector
        )
        await session.commit()

    # Pre-existing unstarted durable job bound to the old cordis epoch=2 vector.
    spec = DurableJobSpec(
        identity=DurableJobIdentity(
            job_id=old_job_id,
            owner_kind="user",
            owner_principal_id=operator.principal.principal_id,
            job_kind="cordis_turn_step_v1",
            capability_version="1",
            idempotency_scope="upgrade-1026",
            idempotency_key="pre-upgrade-1026",
        ),
        inputs={"schema_version": 1, "kind": "final_answer"},
        session_id=operator.session_id,
        operator_session_id=operator.session_id,
        declared_authority={
            "principal": operator.principal.principal_id,
            "owner_kind": "user",
            "session_id": operator.session_id,
            "grants": [],
        },
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        max_attempts=1,
        composition_binding=old_step_binding,
        run_fingerprint="f" * 64,
    )
    admitted = await jobs.admit_job(spec)
    assert admitted["status"] == "accepted"

    upgraded_host = NativeCompositionHost(services=default_native_service_specs())
    await upgraded_host.start()
    monkeypatch.setattr(native_host_mod, "native_host", upgraded_host)
    monkeypatch.setattr(coach_conversation, "_provider_reason", lambda: None)
    try:
        receipts = await migrate_cordis_rows_for_native_host(upgraded_host)
        by_domain = {item["runtime_domain"]: item for item in receipts}
        assert set(by_domain) == set(manifest_domains)
        for domain in manifest_domains:
            assert by_domain[domain]["action"] == "migrated_to_native", domain
            assert by_domain[domain]["owner_kind"] == "native", domain
            assert by_domain[domain]["epoch"] == 3, domain
            assert by_domain[domain]["state"] == "ready", domain
            assert by_domain[domain]["target"] == "native", domain
            assert by_domain[domain]["prior"]["owner_kind"] == "cordis", domain
            assert by_domain[domain]["prior"]["epoch"] == 2, domain

        # Second migration pass is a clean no-op with unchanged monotonic epochs.
        assert await migrate_cordis_rows_for_native_host(upgraded_host) == []

        async with get_session() as session:
            user_version = (await session.execute(text("PRAGMA user_version"))).scalar_one()
            assert user_version == LEGACY_RETIRED_SCHEMA
            rows = {
                row.runtime_domain: row
                for row in (await session.execute(select(RuntimeCompositionState))).scalars()
            }
            for domain in manifest_domains:
                assert (rows[domain].owner_kind, rows[domain].epoch, rows[domain].state) == (
                    "native",
                    3,
                    "ready",
                ), domain
            for pinned in PINNED_DOMAINS:
                assert (rows[pinned].owner_kind, rows[pinned].epoch, rows[pinned].state) == (
                    "legacy",
                    1,
                    "ready",
                ), pinned
            events = (
                await session.execute(
                    select(AuditEvent.details_json).where(
                        AuditEvent.event_type == NATIVE_MIGRATION_EVENT
                    )
                )
            ).scalars().all()
            audited_domains = {
                payload["runtime_domain"]
                for raw in events
                if (payload := json.loads(raw)).get("owner_kind") == "native"
                and payload.get("epoch") == 3
            }
            assert set(manifest_domains) <= audited_domains

            # Pre-existing job binding is now rejected on validation.
            with pytest.raises(Exception, match="composition_dependency_changed"):
                await validate_invocation(session, old_step_binding)

        # Pre-existing unstarted durable job was visibly fenced by transition_owner.
        old_job = await jobs.get_job(old_job_id)
        assert old_job["status"] == "blocked"
        assert old_job["failure_reason"] == "composition_owner_changed"

        # Runtime status reports native.agent-loop.v1 and routes through turn admission.
        status = await chat_runtime_status(upgraded_host)
        assert status["loop"] == LOOP_NAMES["native"] == "native.agent-loop.v1"
        assert status["owner_kind"] == "native"
        assert status["owner_epoch"] == 3
        assert chat_route(status) == "cordis"

        # Coach seam + conversation_status() report available with native loop.
        coach_state = await coach_seam.attach(
            upgraded_host, bundles=composed.profile.bundles, audit=False
        )
        assert coach_state["state"] == "active"
        assert coach_state["owner_kind"] == "native"
        conv_status = await coach_conversation.conversation_status()
        assert conv_status.available is True
        assert conv_status.reason is None
        assert conv_status.privacy == "own_server"

        # External RPC remains blocked while in-process NativeTurnSequencer succeeds.
        from src.agent.presets import preset_digest, preset_max_steps

        preset_id = "chat.agent"
        projection = {
            "schema_version": 1,
            "kind": "final_answer",
            "call_count": 0,
            "step_index": 1,
            "max_steps": preset_max_steps(preset_id),
            "output_ref": "turn-output:" + "a" * 48,
            "preset_id": preset_id,
            "preset_digest": preset_digest(preset_id),
        }
        step_candidate = {
            "schema_version": 1,
            "method": "agent-loop.startTurn",
            "turn_ref": "cordis-turn:native-seq-1026",
            "projection": projection,
        }
        step_job, replayed = await admit_service_job(
            operator=operator,
            origin_method="agent-loop.startTurn",
            native_branch="agent_loop",
            candidate=step_candidate,
            idempotency_key="native-seq-step-1026",
            reviewed_composition=upgraded_host.reviewed,
            jobs=jobs,
        )
        step_owner, step_fence = await claim_service_job(step_job, host=upgraded_host, jobs=jobs)
        step_scope = await open_invocation(
            job_id=step_job["job_id"],
            owner=step_owner,
            fence=step_fence,
            host=upgraded_host,
            admission_replayed=replayed,
            candidate=step_candidate,
            jobs=jobs,
        )
        blocked_rpc = await upgraded_host.request_service(
            "agent-loop.startTurn", {"turn_ref": step_job["job_id"]}, original_scope=step_scope
        )
        assert blocked_rpc["status"] == "blocked"
        assert blocked_rpc["reason_code"] == "native_turn_producer_not_bound"

        seq_result = await NativeTurnSequencer().sequence_step(
            host=upgraded_host,
            jobs=jobs,
            scope=step_scope,
            origin_method="agent-loop.startTurn",
            candidate=step_candidate,
            expected=["settlement"],
            effect_type="cordis_turn_step",
            owner=step_owner,
            fence=step_fence,
            result_summary="Native sequencer step decided; no_learning",
        )
        assert seq_result.decisions == ("settlement",)
        finished_step = await jobs.get_job(step_job["job_id"])
        assert finished_step["status"] == "succeeded"
        assert any(
            eff.get("effect_id") == seq_result.readback_effect_id
            and eff.get("receipt_kind") == "readback"
            and eff.get("status") == "succeeded"
            and eff.get("fencing_token") == step_fence
            for eff in finished_step["effects"]
        )
        # Ensure presets domain is native@3 in the bound vector.
        assert any(
            dep.runtime_domain == PRESETS_DOMAIN and dep.owner_kind == "native" and dep.epoch == 3
            for dep in step_scope.binding.dependency_vector
        )
    finally:
        await coach_seam.detach()
        await upgraded_host.stop()


def test_native_composition_dump_validates_all_four_relocated_connector_manifests(tmp_path):
    from src.runtime_plugins.composition_dump import offline_composition_dump
    from src.runtime_plugins.native_host import build_native_composition

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reviewed = build_native_composition()
    assert reviewed.root is not None
    assert reviewed.root.name == "src"

    dump = offline_composition_dump(workspace, composition_mode="native")
    connectors = dump["connectors"]
    assert connectors["read"] is True
    by_id = {item["connector_id"]: item for item in connectors["providers"]}
    assert set(by_id) == {"gmail", "google_calendar", "github", "forgejo"}
    for connector_id, entry in by_id.items():
        assert entry["manifest_state"] == "valid", f"{connector_id}: {entry}"


def test_check_dependencies_rejects_legacy_prereq_on_cordis_to_native():
    from types import SimpleNamespace
    from src.runtime_plugins.cutover import _check_dependencies
    from src.runtime_plugins.ownership import CompositionBindingError

    rows = {
        "seraph.settings.v1": SimpleNamespace(owner_kind="legacy"),
        "seraph.http.v1": SimpleNamespace(owner_kind="cordis"),
    }
    with pytest.raises(CompositionBindingError, match="composition_prerequisite_not_native"):
        _check_dependencies(rows, "seraph.http.v1", "native")


async def test_allow_facade_upgrade_rejects_non_facade_failures(native_db):
    from src.runtime_plugins.ownership import _boot_proved

    host, _workspace = native_db
    domain = "seraph.goals.v1"
    assert host.reviewed is not None
    digest = host.reviewed.plugin_digests[domain]

    orig_plugins = list(host._plugins)
    orig_reports = dict(host._provider_reports)
    try:
        # Non-facade report reason (e.g. missing DB table) must still fail closed.
        host._plugins = [
            {**item, "state": "blocked", "reason": "goals_tables_missing"}
            if item.get("id") == domain else item
            for item in orig_plugins
        ]
        host._provider_reports = {
            domain: [{"domain": domain, "state": "degraded", "reason_code": "goals_tables_missing"}]
        }
        assert _boot_proved(domain, "native", digest, host, allow_facade_upgrade=True) is False

        # Mismatched report domain must fail closed even with a facade-wait reason code.
        host._plugins = [
            {**item, "state": "blocked", "reason": "provider_facade_digest_mismatch"}
            if item.get("id") == domain else item
            for item in orig_plugins
        ]
        host._provider_reports = {
            domain: [{"domain": "seraph.memory.v1", "state": "degraded", "reason_code": "provider_facade_digest_mismatch"}]
        }
        assert _boot_proved(domain, "native", digest, host, allow_facade_upgrade=True) is False

        # Non-blocked plugin state must fail closed under allow_facade_upgrade.
        host._plugins = [
            {**item, "state": "stopped", "reason": "provider_facade_digest_mismatch"}
            if item.get("id") == domain else item
            for item in orig_plugins
        ]
        host._provider_reports = {
            domain: [{"domain": domain, "state": "degraded", "reason_code": "provider_facade_digest_mismatch"}]
        }
        assert _boot_proved(domain, "native", digest, host, allow_facade_upgrade=True) is False

        # Exact matching blocked plugin + degraded report with facade-wait reason passes.
        host._plugins = [
            {**item, "state": "blocked", "reason": "provider_facade_digest_mismatch"}
            if item.get("id") == domain else item
            for item in orig_plugins
        ]
        host._provider_reports = {
            domain: [{"domain": domain, "state": "degraded", "reason_code": "provider_facade_digest_mismatch"}]
        }
        assert _boot_proved(domain, "native", digest, host, allow_facade_upgrade=True) is True
        # Non-facade domain never gets allow_facade_upgrade relaxation.
        assert _boot_proved("seraph.browser.v1", "native", host.reviewed.plugin_digests["seraph.browser.v1"],
                            host, allow_facade_upgrade=True) is True  # ready plugin passes normally
        host._plugins = [
            {**item, "state": "blocked", "reason": "provider_facade_digest_mismatch"}
            if item.get("id") == "seraph.browser.v1" else item
            for item in host._plugins
        ]
        host._provider_reports["seraph.browser.v1"] = [
            {"domain": "seraph.browser.v1", "state": "degraded", "reason_code": "provider_facade_digest_mismatch"}
        ]
        assert _boot_proved("seraph.browser.v1", "native", host.reviewed.plugin_digests["seraph.browser.v1"],
                            host, allow_facade_upgrade=True) is False
    finally:
        host._plugins = orig_plugins
        host._provider_reports = orig_reports

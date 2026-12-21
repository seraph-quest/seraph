"""Journey tests for the scheduled standing /goal contract driver (#1108).

Exercises ``init_scheduler()`` registration (immediately paused so zero stray
timer ticks fire), ``list_active_operator_sessions(now)`` scoping,
``max_iterations`` / ``max_wall_clock_seconds`` budgets, ``fenced_step()``
epoch fencing, and zero model inference under ``use_fake_clock``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json

from apscheduler.triggers.interval import IntervalTrigger
import pytest
from sqlalchemy import update
from sqlmodel import col, select

from src.auth import service as auth_service
from src.db import engine as db_engine
from src.db.engine import commit_guard
from src.db.models import (
    AuditEvent,
    Goal,
    OperatorSession,
    RuntimeCompositionState,
)
from src.goals.standing_contracts import (
    DeterministicExitGate,
    ExitGateKind,
    StandingGoalCreateRequest,
    StandingGoalStatus,
    standing_goal_service,
)
from src.runtime_plugins.lifecycle import (
    SCHEDULER_GATED_JOBS,
    runtime_lifecycle,
)
from src.runtime_plugins.ownership import SCHEDULER_DOMAIN
from src.scheduler.engine import init_scheduler, shutdown_scheduler
from src.scheduler.jobs import standing_goal_driver as standing_goal_driver_job
from src.security.trust_contract import PrincipalType, TrustPrincipal
from tests.support.clock import use_fake_clock
from tests.support.composition import set_scheduler_default
from tests.test_cordis_services_core import service_db  # noqa: F401

pytestmark = pytest.mark.asyncio


def _hash(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_session(
    *,
    session_id: str,
    principal_id: str,
    now: datetime,
    idle_delta: timedelta = timedelta(hours=2),
    absolute_delta: timedelta = timedelta(days=1),
    revoked_at: datetime | None = None,
    replaced_by_id: str | None = None,
    is_bearer_tombstone: bool = False,
) -> OperatorSession:
    return OperatorSession(
        id=session_id,
        token_hash=_hash(f"token:{session_id}"),
        principal_id=principal_id,
        created_at=now - timedelta(minutes=10),
        last_seen_at=now - timedelta(minutes=1),
        idle_expires_at=now + idle_delta,
        absolute_expires_at=now + absolute_delta,
        revoked_at=revoked_at,
        replaced_by_id=replaced_by_id,
        is_bearer_tombstone=is_bearer_tombstone,
    )


def _make_operator(session_id: str, principal_id: str, now: datetime) -> auth_service.AuthenticatedOperator:
    return auth_service.AuthenticatedOperator(
        session_id=session_id,
        principal=TrustPrincipal(
            principal_id=principal_id,
            principal_type=PrincipalType.OPERATOR,
            grants=(),
        ),
        idle_expires_at=now + timedelta(hours=2),
        absolute_expires_at=now + timedelta(days=1),
    )


async def _activate_scheduler_lifecycle(monkeypatch) -> None:
    set_scheduler_default(monkeypatch, True)
    runtime_lifecycle.managed = True
    runtime_lifecycle.closing = False
    runtime_lifecycle.scheduler_enabled = True
    runtime_lifecycle.host = None
    runtime_lifecycle._active.clear()
    runtime_lifecycle._last_attempt.clear()
    runtime_lifecycle._notified.clear()
    status = await runtime_lifecycle.activate(SCHEDULER_DOMAIN)
    assert status["state"] == "active"


async def _teardown_scheduler_lifecycle() -> None:
    shutdown_scheduler()
    runtime_lifecycle._active.clear()
    runtime_lifecycle._last_attempt.clear()
    runtime_lifecycle._notified.clear()
    runtime_lifecycle.managed = False
    runtime_lifecycle.closing = False


async def _bump_epoch_unguarded(epoch: int) -> None:
    with commit_guard(None):
        async with db_engine.get_session() as bump_db:
            await bump_db.execute(
                update(RuntimeCompositionState)
                .where(col(RuntimeCompositionState.runtime_domain) == SCHEDULER_DOMAIN)
                .values(epoch=epoch)
            )


async def test_init_scheduler_registers_standing_goal_driver_with_expected_trigger(
    service_db,  # noqa: F811
    monkeypatch,
):
    set_scheduler_default(monkeypatch, True)
    scheduler = init_scheduler()
    assert scheduler is not None
    scheduler.pause()
    try:
        job = scheduler.get_job(standing_goal_driver_job.STANDING_GOAL_DRIVER_JOB_ID)
        assert job is not None
        assert isinstance(job.trigger, IntervalTrigger)
        assert job.trigger.interval.total_seconds() == 5 * 60
        assert job.coalesce is True
        assert job.max_instances == 1
        assert job.misfire_grace_time == 120
        assert job.id in SCHEDULER_GATED_JOBS
    finally:
        shutdown_scheduler()


async def test_standing_goal_driver_skips_when_no_active_sessions(
    service_db,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(auth_service, "local_no_login_active", lambda: False)
    start_dt = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()):
        counts = await standing_goal_driver_job.run_standing_goal_driver()
        assert counts == {
            "sessions_checked": 0,
            "contracts_checked": 0,
            "completed_count": 0,
            "exhausted_count": 0,
            "failed_contracts": 0,
        }


async def test_standing_goal_driver_evaluates_active_sessions_only_and_enforces_budgets(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(auth_service, "local_no_login_active", lambda: False)
    start_dt = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)
        async with db_engine.get_session() as db:
            db.add_all(
                [
                    _make_session(session_id="sess-active", principal_id="op-active", now=now),
                    _make_session(
                        session_id="sess-revoked",
                        principal_id="op-revoked",
                        now=now,
                        revoked_at=now - timedelta(minutes=1),
                    ),
                    _make_session(
                        session_id="sess-tombstone",
                        principal_id="op-tomb",
                        now=now,
                        is_bearer_tombstone=True,
                    ),
                    _make_session(
                        session_id="sess-expired",
                        principal_id="op-exp",
                        now=now,
                        idle_delta=timedelta(minutes=-5),
                    ),
                    Goal(
                        id="goal-active",
                        title="Active standing goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id="op-active",
                        owner_session_id="sess-active",
                    ),
                    Goal(
                        id="goal-revoked",
                        title="Revoked standing goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id="op-revoked",
                        owner_session_id="sess-revoked",
                    ),
                    Goal(
                        id="goal-tomb",
                        title="Tombstone standing goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id="op-tomb",
                        owner_session_id="sess-tombstone",
                    ),
                    Goal(
                        id="goal-exp",
                        title="Expired standing goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id="op-exp",
                        owner_session_id="sess-expired",
                    ),
                ]
            )

        active_op = _make_operator("sess-active", "op-active", now)
        revoked_op = _make_operator("sess-revoked", "op-revoked", now)

        complete_contract = await standing_goal_service.create_contract(
            operator=active_op,
            request=StandingGoalCreateRequest(
                goal_id="goal-active",
                title="File exists check",
                exit_gates=(
                    DeterministicExitGate(
                        gate_id="g-file",
                        kind=ExitGateKind.FILE_EXISTS,
                        relative_path="marker.txt",
                    ),
                ),
                max_iterations=3,
                max_wall_clock_seconds=600,
            ),
        )
        wall_contract = await standing_goal_service.create_contract(
            operator=active_op,
            request=StandingGoalCreateRequest(
                goal_id="goal-active",
                title="Wall-clock cap check",
                exit_gates=(
                    DeterministicExitGate(
                        gate_id="g-missing",
                        kind=ExitGateKind.FILE_EXISTS,
                        relative_path="never.txt",
                    ),
                ),
                max_iterations=5,
                max_wall_clock_seconds=30,
            ),
        )
        revoked_contract = await standing_goal_service.create_contract(
            operator=revoked_op,
            request=StandingGoalCreateRequest(
                goal_id="goal-revoked",
                title="Should never run",
                exit_gates=(
                    DeterministicExitGate(
                        gate_id="g-rev",
                        kind=ExitGateKind.FILE_EXISTS,
                        relative_path="marker.txt",
                    ),
                ),
                max_iterations=3,
                max_wall_clock_seconds=600,
            ),
        )

        # Create marker so complete_contract passes; advance clock past wall_contract cap.
        (tmp_path / "marker.txt").write_text("done", encoding="utf-8")
        clock.advance(45)

        counts = await standing_goal_service.evaluate_due_contracts(
            now=clock.now(timezone.utc),
            workspace_root=tmp_path,
        )
        assert counts == {
            "sessions_checked": 1,
            "contracts_checked": 2,
            "completed_count": 1,
            "exhausted_count": 1,
            "failed_contracts": 0,
        }

        updated_complete = await standing_goal_service.get_contract(
            operator=active_op,
            contract_id=complete_contract.contract_id,
        )
        assert updated_complete.status is StandingGoalStatus.COMPLETED
        assert updated_complete.iteration_count == 1

        updated_wall = await standing_goal_service.get_contract(
            operator=active_op,
            contract_id=wall_contract.contract_id,
        )
        assert updated_wall.status is StandingGoalStatus.BUDGET_EXHAUSTED
        assert updated_wall.iteration_count == 0
        assert updated_wall.checkpoints[-1].note == "wall_clock_budget_exhausted"

        untouched_revoked = await standing_goal_service.get_contract(
            operator=revoked_op,
            contract_id=revoked_contract.contract_id,
        )
        assert untouched_revoked.status is StandingGoalStatus.ACTIVE
        assert untouched_revoked.iteration_count == 0

        # Subsequent tick skips already-terminal contracts.
        counts_2 = await standing_goal_service.evaluate_due_contracts(
            now=clock.now(timezone.utc),
            workspace_root=tmp_path,
        )
        assert counts_2["contracts_checked"] == 0


async def test_standing_goal_driver_fences_stale_scheduler_epoch(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(auth_service, "local_no_login_active", lambda: False)
    start_dt = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)
        async with db_engine.get_session() as db:
            db.add_all(
                [
                    _make_session(session_id="sess-fence", principal_id="op-fence", now=now),
                    Goal(
                        id="goal-fence",
                        title="Fenced goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id="op-fence",
                        owner_session_id="sess-fence",
                    ),
                ]
            )
        op = _make_operator("sess-fence", "op-fence", now)
        contract = await standing_goal_service.create_contract(
            operator=op,
            request=StandingGoalCreateRequest(
                goal_id="goal-fence",
                title="Must not commit on stale epoch",
                exit_gates=(
                    DeterministicExitGate(
                        gate_id="g-f",
                        kind=ExitGateKind.FILE_EXISTS,
                        relative_path="ok.txt",
                    ),
                ),
                max_iterations=3,
                max_wall_clock_seconds=600,
            ),
        )
        (tmp_path / "ok.txt").write_text("ok", encoding="utf-8")

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = init_scheduler()
        assert scheduler is not None
        scheduler.pause()
        try:
            job = scheduler.get_job(standing_goal_driver_job.STANDING_GOAL_DRIVER_JOB_ID)
            assert job is not None

            original_eval = standing_goal_service.evaluate_iteration

            async def _bump_then_eval(**kwargs):
                await _bump_epoch_unguarded(99)
                kwargs["workspace_root"] = tmp_path
                return await original_eval(**kwargs)

            monkeypatch.setattr(standing_goal_service, "evaluate_iteration", _bump_then_eval)
            await job.func()

            after = await standing_goal_service.get_contract(
                operator=op,
                contract_id=contract.contract_id,
            )
            assert after.status is StandingGoalStatus.ACTIVE
            assert after.iteration_count == 0

            async with db_engine.get_session() as db:
                events = (
                    await db.execute(
                        select(AuditEvent).where(
                            col(AuditEvent.tool_name) == standing_goal_driver_job.STANDING_GOAL_DRIVER_JOB_ID,
                            col(AuditEvent.event_type) == "scheduler_job_blocked",
                        )
                    )
                ).scalars().all()
            assert events, "expected scheduler_job_blocked audit event on stale epoch"
            details = json.loads(events[-1].details_json)
            assert details["reason"] == "composition_dependency_changed"
            assert details["allow_model_inference"] is False
        finally:
            await _teardown_scheduler_lifecycle()


async def test_standing_goal_driver_isolates_corrupt_session_and_reports_partial_counts(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(auth_service, "local_no_login_active", lambda: False)
    start_dt = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)
        async with db_engine.get_session() as db:
            db.add_all(
                [
                    _make_session(session_id="sess-bad", principal_id="op-bad", now=now),
                    _make_session(session_id="sess-good", principal_id="op-good", now=now),
                    Goal(
                        id="goal-corrupt",
                        title="Corrupt envelope goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id="op-bad",
                        owner_session_id="sess-bad",
                        goal_programmes_json="{not-valid-json",
                    ),
                    Goal(
                        id="goal-good",
                        title="Healthy goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id="op-good",
                        owner_session_id="sess-good",
                    ),
                ]
            )
        good_op = _make_operator("sess-good", "op-good", now)
        good_contract = await standing_goal_service.create_contract(
            operator=good_op,
            request=StandingGoalCreateRequest(
                goal_id="goal-good",
                title="Healthy file check",
                exit_gates=(
                    DeterministicExitGate(
                        gate_id="g-ok",
                        kind=ExitGateKind.FILE_EXISTS,
                        relative_path="healthy.txt",
                    ),
                ),
                max_iterations=3,
                max_wall_clock_seconds=600,
            ),
        )
        (tmp_path / "healthy.txt").write_text("ok", encoding="utf-8")

        shared_counts = {
            "sessions_checked": 0,
            "contracts_checked": 0,
            "completed_count": 0,
            "exhausted_count": 0,
            "failed_contracts": 0,
        }
        await standing_goal_service.evaluate_due_contracts(
            now=now,
            workspace_root=tmp_path,
            counts=shared_counts,
        )
        assert shared_counts == {
            "sessions_checked": 2,
            "contracts_checked": 1,
            "completed_count": 1,
            "exhausted_count": 0,
            "failed_contracts": 1,
        }
        refreshed = await standing_goal_service.get_contract(
            operator=good_op,
            contract_id=good_contract.contract_id,
        )
        assert refreshed.status is StandingGoalStatus.COMPLETED

        # Verify mid-tick LifecycleBlocked preserves partial counts in the shared dict.
        second_contract = await standing_goal_service.create_contract(
            operator=good_op,
            request=StandingGoalCreateRequest(
                goal_id="goal-good",
                title="Blocked mid-tick",
                exit_gates=(
                    DeterministicExitGate(
                        gate_id="g-b1",
                        kind=ExitGateKind.FILE_EXISTS,
                        relative_path="healthy.txt",
                    ),
                ),
                max_iterations=3,
                max_wall_clock_seconds=600,
            ),
        )
        third_contract = await standing_goal_service.create_contract(
            operator=good_op,
            request=StandingGoalCreateRequest(
                goal_id="goal-good",
                title="Blocked on second",
                exit_gates=(
                    DeterministicExitGate(
                        gate_id="g-b2",
                        kind=ExitGateKind.FILE_EXISTS,
                        relative_path="healthy.txt",
                    ),
                ),
                max_iterations=3,
                max_wall_clock_seconds=600,
            ),
        )
        from src.runtime_plugins.lifecycle import LifecycleBlocked

        original_eval = standing_goal_service.evaluate_iteration

        async def _eval_then_block(**kwargs):
            if kwargs["contract_id"] == third_contract.contract_id:
                raise LifecycleBlocked("composition_dependency_changed")
            kwargs["workspace_root"] = tmp_path
            return await original_eval(**kwargs)

        monkeypatch.setattr(standing_goal_service, "evaluate_iteration", _eval_then_block)
        monkeypatch.setattr(
            standing_goal_service,
            "evaluate_due_contracts",
            lambda **kwargs: standing_goal_service.__class__.evaluate_due_contracts(
                standing_goal_service,
                now=kwargs["now"],
                workspace_root=tmp_path,
                counts=kwargs["counts"],
            ),
        )
        with pytest.raises(LifecycleBlocked):
            await standing_goal_driver_job.run_standing_goal_driver()
        async with db_engine.get_session() as db:
            blocked_events = (
                await db.execute(
                    select(AuditEvent).where(
                        col(AuditEvent.tool_name) == standing_goal_driver_job.STANDING_GOAL_DRIVER_JOB_ID,
                        col(AuditEvent.event_type) == "scheduler_job_blocked",
                    )
                )
            ).scalars().all()
        assert blocked_events
        blocked_details = json.loads(blocked_events[-1].details_json)
        assert blocked_details["contracts_checked"] == 1
        assert blocked_details["completed_count"] == 1
        assert blocked_details["allow_model_inference"] is False
        assert second_contract.contract_id != third_contract.contract_id

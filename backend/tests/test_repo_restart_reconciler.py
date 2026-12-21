"""Tests for ADR-043 kernel-proof restart reconciler, boot recovery, and source-recovery delegation."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest
from sqlmodel import col, select

from src.api import workflows as workflows_api
from src.db import engine as db_engine
from src.db.models import (
    AuditEvent,
    Goal,
    WorkBoardAttempt,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.execution import process_gone
from src.execution import repo_restart_reconciler as reconciler_mod
from src.execution.repo_restart_reconciler import (
    PHYSICAL_CLEANUP_CHECKPOINT_ID,
    RecoveryOutcome,
    RecoveryRefusalCode,
    RepoRestartReconciler,
    RepoRestartRecoveryError,
    SourceRecoveryAction,
)
from src.runtime_plugins.application import _run_adr043_boot_recovery
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.auth.service import AuthenticatedOperator
from src.workflows import repo_repair_source_recovery as source_recovery_mod
from src.workflows.repo_restart_recovery import ROOT_KIND, ROOT_SCOPE
from tests.support.clock import use_fake_clock
from tests.test_cordis_services_core import service_db  # noqa: F401

pytestmark = pytest.mark.asyncio


class _FakeLane:
    def __init__(self) -> None:
        self.released = False

    def release(self) -> None:
        self.released = True


def _checkpoint(checkpoint_id: str, payload: dict[str, Any], *, fence: int = 3) -> dict[str, Any]:
    return {
        "checkpoint_id": checkpoint_id,
        "safe": True,
        "fencing_token": fence,
        "payload": payload,
        "state_digest": reconciler_mod._digest_payload(payload),
    }


async def _seed_orphan_run(
    *,
    job_id: str,
    owner_principal_id: str = "op-adr043",
    owner_session_id: str = "sess-old",
    task_id: str | None = None,
    attempt_id: str | None = None,
    iteration_id: str = "iter-boot-1",
    fence: int = 3,
    revision: int = 5,
    run_status: str = "running",
    extra_checkpoints: list[dict[str, Any]] | None = None,
) -> None:
    now = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    checkpoints = [
        _checkpoint(
            f"repository:prepared:{iteration_id}",
            {"iteration_index": 1, "iteration_id": iteration_id},
            fence=fence,
        ),
        _checkpoint(
            f"repository:execution:{iteration_id}",
            {"iteration_index": 1, "iteration_id": iteration_id, "dispatched": True},
            fence=fence,
        ),
    ]
    if extra_checkpoints:
        checkpoints.extend(extra_checkpoints)

    async with db_engine.get_session() as db:
        db.add(
            WorkflowRunState(
                run_identity=job_id,
                root_run_identity=job_id,
                workflow_name=ROOT_KIND,
                job_kind=ROOT_KIND,
                idempotency_scope=ROOT_SCOPE,
                idempotency_key=f"idem:{job_id}",
                request_digest="a" * 64,
                authority_digest="b" * 64,
                owner_principal_id=owner_principal_id,
                operator_session_id=owner_session_id,
                status=run_status,
                revision=revision,
                fencing_token=fence,
                checkpoint_receipts_json=json.dumps(checkpoints, sort_keys=True),
                created_at=now,
                updated_at=now,
            )
        )
        if task_id is not None:
            existing_goal = await db.get(Goal, "goal-adr043")
            if existing_goal is None:
                db.add(
                    Goal(
                        id="goal-adr043",
                        title="ADR-043 recovery goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                    )
                )
                await db.flush()
            db.add(
                WorkBoardTask(
                    task_id=task_id,
                    title=f"Orphaned task {task_id}",
                    goal_id="goal-adr043",
                    capability_id=ROOT_KIND,
                    idempotency_key=f"idem:{task_id}",
                    idempotency_payload_digest="c" * 64,
                    status=WorkBoardStatus.running,
                    task_revision=2,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            await db.flush()
        if task_id is not None and attempt_id is not None:
            db.add(
                WorkBoardAttempt(
                    attempt_id=attempt_id,
                    task_id=task_id,
                    attempt_number=1,
                    workflow_run_id=job_id,
                    fencing_token=fence,
                    task_revision_at_claim=1,
                    created_at=now,
                    updated_at=now,
                )
            )


async def test_reconciler_closes_unregistered_boot_orphan_on_boot_changed_proof(
    service_db,  # noqa: F811
    tmp_path: Path,
):
    now = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)
    with use_fake_clock(start=now.timestamp()):
        await _seed_orphan_run(
            job_id="job-boot-gone",
            task_id="task-boot-gone",
            attempt_id="att-boot-gone",
        )
        fake_lane = _FakeLane()
        reconciler = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone(
                "boot_changed",
                fake_lane,  # type: ignore[arg-type]
            ),
            workspace_root=tmp_path,
        )

        receipt = await reconciler.reconcile_run(
            owner_principal_id="op-adr043",
            job_id="job-boot-gone",
            task_id="task-boot-gone",
            attempt_id="att-boot-gone",
            action=SourceRecoveryAction.SETTLE_ORIGINAL_HOST_BOOT_CLEANUP,
        )
        assert receipt.outcome is RecoveryOutcome.CLOSED_NO_RESULT
        assert receipt.producer_gone_kind == "boot_changed"
        assert receipt.new_run_status == "failed"
        assert receipt.new_task_status == WorkBoardStatus.blocked.value
        assert receipt.physical_cleanup_record is not None
        assert fake_lane.released is True

        async with db_engine.get_session() as db:
            run = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == "job-boot-gone")
                )
            ).scalar_one()
            attempt = await db.get(WorkBoardAttempt, "att-boot-gone")
            task = (
                await db.execute(
                    select(WorkBoardTask).where(col(WorkBoardTask.task_id) == "task-boot-gone")
                )
            ).scalar_one()
            audit = await db.get(AuditEvent, receipt.audit_event_id)

        assert run.status == "failed"
        assert run.revision == 6
        checkpoint_ids = {item["checkpoint_id"] for item in json.loads(run.checkpoint_receipts_json)}
        assert PHYSICAL_CLEANUP_CHECKPOINT_ID in checkpoint_ids
        assert attempt is not None and attempt.ended_at is not None and attempt.outcome == "failed"
        assert task.status is WorkBoardStatus.blocked
        assert task.task_revision == 3
        assert audit is not None and audit.event_type == "repo_restart_recovery_closed_no_result"


async def test_reconciler_refuses_alive_unproven_owner_and_fence_mismatches(
    service_db,  # noqa: F811
    tmp_path: Path,
):
    now = datetime(2026, 12, 21, 9, 45, tzinfo=timezone.utc)
    with use_fake_clock(start=now.timestamp()):
        await _seed_orphan_run(
            job_id="job-alive",
            task_id="task-alive",
            attempt_id="att-alive",
        )
        alive_obs = process_gone.Alive(pid=9191, pidfd=-1)
        reconciler_alive = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": alive_obs,
            workspace_root=tmp_path,
        )
        with pytest.raises(RepoRestartRecoveryError) as alive_exc:
            await reconciler_alive.reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-alive",
                task_id="task-alive",
                attempt_id="att-alive",
            )
        assert alive_exc.value.code is RecoveryRefusalCode.PRODUCER_STILL_ALIVE
        assert alive_obs.pidfd == -1

        reconciler_unproven = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Unproven("no_pidfd"),
            workspace_root=tmp_path,
        )
        with pytest.raises(RepoRestartRecoveryError) as unproven_exc:
            await reconciler_unproven.reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-alive",
            )
        assert unproven_exc.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED

        with pytest.raises(RepoRestartRecoveryError) as owner_exc:
            await reconciler_alive.reconcile_run(
                owner_principal_id="other-principal",
                job_id="job-alive",
            )
        assert owner_exc.value.code is RecoveryRefusalCode.OWNER_MISMATCH
        assert owner_exc.value.status_code == 403

        with pytest.raises(RepoRestartRecoveryError) as fence_exc:
            await reconciler_alive.reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-alive",
                expected_fencing_token=99,
            )
        assert fence_exc.value.code is RecoveryRefusalCode.LEASE_FENCE_MISMATCH

        # Verify zero mutation across all refusals.
        async with db_engine.get_session() as db:
            run = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == "job-alive")
                )
            ).scalar_one()
        assert run.status == "running"
        assert run.revision == 5


async def test_boot_recovery_helper_reconciles_dead_and_stays_fail_soft(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path: Path,
):
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=now.timestamp()):
        await _seed_orphan_run(
            job_id="job-boot-ok",
            task_id="task-boot-ok",
            attempt_id="att-boot-ok",
        )
        await _seed_orphan_run(
            job_id="job-boot-unproven",
            task_id="task-boot-unproven",
            attempt_id="att-boot-unproven",
        )

        class _FakeSource:
            _restart_orphans = None

        fake_source = _FakeSource()

        async def _fake_record(source):
            recorded = frozenset({"job-boot-ok", "job-boot-unproven"})
            source._restart_orphans = recorded
            return recorded

        monkeypatch.setattr(
            "src.workflows.repo_restart_recovery.record_boot_orphans",
            _fake_record,
        )

        def _observe(facts, *, boot_reader=..., lane="retain"):
            return process_gone.Gone("boot_changed", _FakeLane())  # type: ignore[arg-type]

        calls: list[str] = []
        base_reconciler = RepoRestartReconciler(observe_producer=_observe, workspace_root=tmp_path)

        async def _selective_reconcile(**kwargs):
            calls.append(kwargs["job_id"])
            if kwargs["job_id"] == "job-boot-unproven":
                raise RepoRestartRecoveryError(
                    RecoveryRefusalCode.WITNESS_UNVERIFIED,
                    "still unproven",
                )
            return await base_reconciler.reconcile_run(**kwargs)

        monkeypatch.setattr(reconciler_mod.repo_restart_reconciler, "reconcile_run", _selective_reconcile)

        # Must NOT raise even though job-boot-unproven raised RepoRestartRecoveryError.
        await _run_adr043_boot_recovery(fake_source)
        assert calls == ["job-boot-ok", "job-boot-unproven"]
        assert fake_source._restart_orphans == frozenset({"job-boot-ok", "job-boot-unproven"})

        async with db_engine.get_session() as db:
            ok_run = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == "job-boot-ok")
                )
            ).scalar_one()
            ok_att = await db.get(WorkBoardAttempt, "att-boot-ok")
            held_run = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == "job-boot-unproven")
                )
            ).scalar_one()

        assert ok_run.status == "failed"
        assert ok_att is not None and ok_att.ended_at is not None
        assert held_run.status == "running"


async def test_workflows_source_recovery_delegates_for_boot_orphan_and_preserves_503_for_live_producer(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path: Path,
):
    now = datetime(2026, 12, 21, 10, 15, tzinfo=timezone.utc)
    with use_fake_clock(start=now.timestamp()):
        await _seed_orphan_run(
            job_id="job-orphan-api",
            task_id="task-orphan-api",
            attempt_id="att-orphan-api",
        )
        operator = AuthenticatedOperator(
            session_id="sess-fresh",
            principal=TrustPrincipal(
                principal_id="op-adr043",
                principal_type=PrincipalType.OPERATOR,
                grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
            ),
            idle_expires_at=now,
            absolute_expires_at=now,
        )

        class _DummyCallback:
            def __init__(self, done: bool) -> None:
                self._done = done

            def done(self) -> bool:
                return self._done

        class _DummyJob:
            def __init__(self, job_id: str) -> None:
                self.job_id = job_id

        class _FakeSource:
            def __init__(self, orphans, callbacks=None, model_callbacks=None, lanes=None, jobs=None) -> None:
                self._restart_orphans = orphans
                self._iterative_process_callbacks = callbacks or {}
                self._iterative_model_callbacks = model_callbacks or {}
                self._iterative_lanes = lanes or {}
                self._iterative_process_jobs = jobs or {}

        app = FastAPI()
        app.include_router(workflows_api.router, prefix="/api")

        monkeypatch.setattr(
            workflows_api,
            "_require_authenticated_capability_operator",
            lambda _request: operator,
        )
        monkeypatch.setattr(
            workflows_api,
            "_owned_repo_repair_job",
            AsyncMock(return_value=("job-orphan-api", None)),
        )
        monkeypatch.setattr(
            workflows_api,
            "_repo_repair_source_root",
            AsyncMock(return_value=True),
        )
        monkeypatch.setattr(
            source_recovery_mod,
            "recover_original_repository_cleanup",
            AsyncMock(
                side_effect=source_recovery_mod.RepositorySourceRecoveryError(
                    "repository_source_recovery_unavailable",
                    status_code=503,
                )
            ),
        )

        # Case 1: Live producer callback present -> MUST return HTTP 503 repository_source_recovery_unavailable.
        live_source = _FakeSource(
            orphans=frozenset({"job-orphan-api"}),
            callbacks={"iter-boot-1": _DummyCallback(done=False)},
            jobs={"iter-boot-1": _DummyJob("job-orphan-api")},
        )
        monkeypatch.setattr(
            workflows_api,
            "_repo_repair_source_owner",
            lambda: (object(), live_source, object()),
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            resp_live = await client.post(
                "/api/workflows/repo-repair/job-orphan-api/source-recovery",
                json={"expected_job_revision": 5, "action": "reconcile_original_cleanup"},
            )
            assert resp_live.status_code == 503
            assert resp_live.json()["detail"] == {
                "code": "repository_source_recovery_unavailable",
                "operator_visible": True,
                "no_learning": True,
            }

            # Case 1b: Live quarantine process callback -> MUST return HTTP 503.
            quarantine_proc_source = _FakeSource(
                orphans=frozenset({"job-orphan-api"}),
                callbacks={"quarantine:iter-boot-1": _DummyCallback(done=False)},
                jobs={"iter-boot-1": _DummyJob("job-orphan-api")},
            )
            monkeypatch.setattr(
                workflows_api,
                "_repo_repair_source_owner",
                lambda: (object(), quarantine_proc_source, object()),
            )
            resp_q_proc = await client.post(
                "/api/workflows/repo-repair/job-orphan-api/source-recovery",
                json={"expected_job_revision": 5, "action": "reconcile_original_cleanup"},
            )
            assert resp_q_proc.status_code == 503
            assert resp_q_proc.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # Case 1c: Live quarantine model callback -> MUST return HTTP 503.
            quarantine_model_source = _FakeSource(
                orphans=frozenset({"job-orphan-api"}),
                model_callbacks={"quarantine:iter-boot-1": _DummyCallback(done=False)},
                jobs={"iter-boot-1": _DummyJob("job-orphan-api")},
            )
            monkeypatch.setattr(
                workflows_api,
                "_repo_repair_source_owner",
                lambda: (object(), quarantine_model_source, object()),
            )
            resp_q_model = await client.post(
                "/api/workflows/repo-repair/job-orphan-api/source-recovery",
                json={"expected_job_revision": 5, "action": "reconcile_original_cleanup"},
            )
            assert resp_q_model.status_code == 503
            assert resp_q_model.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # Case 1d: Held iterative lane for job_id -> MUST return HTTP 503.
            lane_source = _FakeSource(
                orphans=frozenset({"job-orphan-api"}),
                lanes={"job-orphan-api": _FakeLane()},
            )
            monkeypatch.setattr(
                workflows_api,
                "_repo_repair_source_owner",
                lambda: (object(), lane_source, object()),
            )
            resp_lane = await client.post(
                "/api/workflows/repo-repair/job-orphan-api/source-recovery",
                json={"expected_job_revision": 5, "action": "reconcile_original_cleanup"},
            )
            assert resp_lane.status_code == 503
            assert resp_lane.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # Case 2: Non-orphan run -> MUST return HTTP 503 repository_source_recovery_unavailable.
            non_orphan_source = _FakeSource(orphans=frozenset())
            monkeypatch.setattr(
                workflows_api,
                "_repo_repair_source_owner",
                lambda: (object(), non_orphan_source, object()),
            )
            resp_non_orphan = await client.post(
                "/api/workflows/repo-repair/job-orphan-api/source-recovery",
                json={"expected_job_revision": 5, "action": "reconcile_original_cleanup"},
            )
            assert resp_non_orphan.status_code == 503
            assert resp_non_orphan.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # Case 3: Recorded boot orphan without live producer -> delegates to repo_restart_reconciler with no-store.
            orphan_source = _FakeSource(orphans=frozenset({"job-orphan-api"}))
            monkeypatch.setattr(
                workflows_api,
                "_repo_repair_source_owner",
                lambda: (object(), orphan_source, object()),
            )
            monkeypatch.setattr(
                reconciler_mod,
                "repo_restart_reconciler",
                RepoRestartReconciler(
                    observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone(
                        "boot_changed",
                        _FakeLane(),  # type: ignore[arg-type]
                    ),
                    workspace_root=tmp_path,
                ),
            )
            resp_reconciled = await client.post(
                "/api/workflows/repo-repair/job-orphan-api/source-recovery",
                json={"expected_job_revision": 5, "action": "settle_original_host_boot_cleanup"},
            )
            assert resp_reconciled.status_code == 200, resp_reconciled.text
            assert resp_reconciled.headers.get("cache-control") == "no-store"
            body = resp_reconciled.json()
            assert body["outcome"] == RecoveryOutcome.CLOSED_NO_RESULT.value
            assert body["task_id"] == "task-orphan-api"
            assert body["attempt_id"] == "att-orphan-api"

            # Case 4: Real projection check raising original_producer_registration_missing delegates cleanly.
            await _seed_orphan_run(
                job_id="job-reg-missing",
                task_id="task-reg-missing",
                attempt_id="att-reg-missing",
            )
            monkeypatch.setattr(
                workflows_api,
                "_owned_repo_repair_job",
                AsyncMock(return_value=("job-reg-missing", None)),
            )
            missing_source = _FakeSource(orphans=frozenset({"job-reg-missing"}))
            monkeypatch.setattr(
                workflows_api,
                "_repo_repair_source_owner",
                lambda: (object(), missing_source, object()),
            )

            class _FakeWorkLimits:
                max_iterations = 1

            class _FakeWork:
                limits = _FakeWorkLimits()

            class _FakeRepoRepairSourceMod:
                @staticmethod
                def read_repository_original(_run):
                    return ({"repository_attempt_id": "att-reg-missing", "original_input": {}}, _FakeWork())

                @staticmethod
                def read_repository_inventory(_run):
                    return {"schema": "repository.checkpoint_inventory.v4"}

                @staticmethod
                def _source_digest(_val):
                    return "d" * 64

                @staticmethod
                def iteration_identity(_job_id, _att_id, _digest, _idx):
                    return "iter-boot-1"

                @staticmethod
                def _repository_record(run, cid):
                    for item in json.loads(run.checkpoint_receipts_json or "[]"):
                        if item.get("checkpoint_id") == cid:
                            return item.get("payload")
                    return None

            monkeypatch.setattr(source_recovery_mod, "_source", lambda: _FakeRepoRepairSourceMod)

            async def _real_projection_recovery(service, jobs, *, job_id, owner, expected_job_revision, action):
                async with db_engine.get_session() as db:
                    run = (
                        await db.execute(
                            select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == job_id)
                        )
                    ).scalar_one()
                source_recovery_mod.repository_source_recovery_projection(service, jobs, run)
                raise source_recovery_mod.RepositorySourceRecoveryError(
                    "repository_source_recovery_unavailable",
                    status_code=503,
                )

            monkeypatch.setattr(
                source_recovery_mod,
                "recover_original_repository_cleanup",
                _real_projection_recovery,
            )
            resp_missing_reg = await client.post(
                "/api/workflows/repo-repair/job-reg-missing/source-recovery",
                json={"expected_job_revision": 5, "action": "settle_original_host_boot_cleanup"},
            )
            assert resp_missing_reg.status_code == 200, resp_missing_reg.text
            assert resp_missing_reg.headers.get("cache-control") == "no-store"
            missing_body = resp_missing_reg.json()
            assert missing_body["outcome"] == RecoveryOutcome.CLOSED_NO_RESULT.value
            assert missing_body["task_id"] == "task-reg-missing"
            assert missing_body["attempt_id"] == "att-reg-missing"

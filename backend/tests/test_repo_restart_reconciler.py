"""Tests for ADR-043 kernel-proof restart reconciler, boot recovery, and source-recovery delegation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest
from sqlmodel import col, select

from src.api import work_board as work_board_api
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
    StopDelegationStatus,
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
        assert receipt.new_run_status == "running"
        assert receipt.new_task_status == WorkBoardStatus.running.value
        assert receipt.stop_status is StopDelegationStatus.UNAVAILABLE
        assert receipt.physical_cleanup_record is not None
        assert receipt.physical_cleanup_record["stage"]["removed"] is True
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

        # Without a canonical Stop owner, physical-cleanup:v1 commits and leaves the Root non-terminal.
        assert run.status == "running"
        assert run.revision == 6
        checkpoint_ids = {item["checkpoint_id"] for item in json.loads(run.checkpoint_receipts_json)}
        assert PHYSICAL_CLEANUP_CHECKPOINT_ID in checkpoint_ids
        assert attempt is not None and attempt.ended_at is None
        assert task.status is WorkBoardStatus.running
        assert task.task_revision == 2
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

        # Physical-cleanup:v1 committed while Root stays running (no direct jump to failed without Stop owner).
        assert ok_run.status == "running"
        assert PHYSICAL_CLEANUP_CHECKPOINT_ID in {
            item["checkpoint_id"] for item in json.loads(ok_run.checkpoint_receipts_json)
        }
        assert ok_att is not None and ok_att.ended_at is None
        assert held_run.status == "running"
        assert held_run.revision == 5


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
                session_id="sess-fresh",
                operator_session_id="sess-fresh",
                authenticated=True,
                revoked=False,
                grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
            ),
            idle_expires_at=now + timedelta(hours=1),
            absolute_expires_at=now + timedelta(hours=1),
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


def _patch_trusted_dir_for_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep real ``_open_trusted_directory`` when host allows walking '/', else scope walk to ``tmp_path``."""
    import os
    import stat
    from src.execution import repo_sandbox

    real_open = repo_sandbox._open_trusted_directory
    try:
        fd = real_open(tmp_path)
    except PermissionError:
        pass
    else:
        os.close(fd)
        return

    resolved_tmp = tmp_path.resolve()

    def _scoped_open(path: Path) -> int:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            rel = path.relative_to(tmp_path)
        except ValueError:
            rel = path.resolve().relative_to(resolved_tmp)
        fd = os.open(tmp_path, flags)
        try:
            for part in rel.parts:
                if part in ("", "."):
                    continue
                if part == "..":
                    raise ValueError("directory_traversal_refused")
                nxt = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = nxt
                meta = os.fstat(fd)
                if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid():
                    raise ValueError("directory_untrusted")
            return fd
        except Exception:
            os.close(fd)
            raise

    monkeypatch.setattr(repo_sandbox, "_open_trusted_directory", _scoped_open)


async def test_reconciler_stage_removal_outside_write_lock_and_fail_closed_on_failure(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path: Path,
):
    """ADR-043: never hold BEGIN IMMEDIATE across dir_fd removal and never write stage.removed=False."""
    import hashlib
    import os
    import sqlite3

    _patch_trusted_dir_for_tmp(tmp_path, monkeypatch)

    now = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=now.timestamp()):
        ws = tmp_path / "ws_stage_lock"
        staging_root = ws / "artifacts" / "repo-sandbox" / "staging"
        prod_dir = staging_root / "original-producers" / "iter-stage-lock"
        stage_dir = staging_root / "stage-lock-1"
        prod_dir.mkdir(parents=True, mode=0o700)
        stage_dir.mkdir(parents=True, mode=0o700)
        for p in (ws, ws / "artifacts", ws / "artifacts" / "repo-sandbox", staging_root, prod_dir.parent):
            p.chmod(0o700)

        st_stage = os.stat(stage_dir)
        st_dir = os.stat(prod_dir)
        guard_path = ws / "guard.lock"
        guard_path.write_bytes(b"")
        st_guard = os.stat(guard_path)

        admission = {
            "stage": str(stage_dir),
            "isolation": {"payload": {}},
            "original_producer": {
                "directory": str(prod_dir),
                "dispatch_marker": "dispatch.json",
                "stage_identity": [st_stage.st_dev, st_stage.st_ino],
                "max_output_bytes": 4096,
            },
        }
        adm_bytes = json.dumps(admission, sort_keys=True, separators=(",", ":")).encode("utf-8")
        (prod_dir / "admission.json").write_bytes(adm_bytes)
        (prod_dir / "admission.json").chmod(0o600)
        adm_digest = hashlib.sha256(adm_bytes).hexdigest()

        ready = {
            "admission_digest": adm_digest,
            "pid": 999999,
            "start_identity": "12345",
            "boot_id": "boot-a",
            "directory_identity": [st_dir.st_dev, st_dir.st_ino],
            "guard_identity": [st_guard.st_dev, st_guard.st_ino],
        }
        reg = {
            "schema": "repository.original_producer.v2",
            "job_id": "job-stage-lock",
            "owner_principal_id": "op-adr043",
            "root_fence": 3,
            "iteration_index": 1,
            "directory_path": str(prod_dir),
            "guard_path": str(guard_path),
            "admission_digest": adm_digest,
            "ready": ready,
            "ready_digest": hashlib.sha256(
                json.dumps(ready, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "native_host_binding": {"pid_namespace": [1, 2]},
            "stage_identity": [st_stage.st_dev, st_stage.st_ino],
        }
        await _seed_orphan_run(
            job_id="job-stage-lock",
            iteration_id="iter-stage-lock",
            task_id="task-stage-lock",
            attempt_id="att-stage-lock",
            extra_checkpoints=[
                _checkpoint("repository:producer:iter-stage-lock", reg, fence=3),
            ],
        )

        # Case 1: stage_remover returning False MUST fail closed with zero DB mutation!
        fake_lane_1 = _FakeLane()
        rec_fail = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone(
                "boot_changed",
                fake_lane_1,  # type: ignore[arg-type]
            ),
            stage_remover=lambda _path, _ident: False,
            workspace_root=ws,
        )
        with pytest.raises(RepoRestartRecoveryError) as exc_rm:
            await rec_fail.reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-stage-lock",
                task_id="task-stage-lock",
                attempt_id="att-stage-lock",
            )
        assert exc_rm.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED
        assert fake_lane_1.released is True
        async with db_engine.get_session() as db:
            run = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == "job-stage-lock")
                )
            ).scalar_one()
        assert run.revision == 5
        assert PHYSICAL_CLEANUP_CHECKPOINT_ID not in {
            item["checkpoint_id"] for item in json.loads(run.checkpoint_receipts_json)
        }

        # Case 2: Prove SQLite write lock is NOT held while stage_remover runs, and Stop owner runs AFTER lane release!
        db_file = str(db_engine.engine.url.database)
        order: list[str] = []
        fake_lane_2 = _FakeLane()

        def _lock_checking_remover(_path: Path, _ident: tuple[int, int] | None) -> bool:
            conn = sqlite3.connect(db_file, timeout=1.0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
            finally:
                conn.close()
            order.append("stage_removed_unlocked")
            return True

        async def _fake_stop_runner(**kwargs):
            assert fake_lane_2.released is True
            order.append("stop_runner_called")
            async with db_engine.get_session() as db:
                r = (
                    await db.execute(
                        select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == kwargs["job_id"])
                    )
                ).scalar_one()
                assert r.status == "running"
                r.status = "cancelled"
                r.revision += 1
                db.add(r)
            return {"pending": False}

        rec_ok = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone(
                "boot_changed",
                fake_lane_2,  # type: ignore[arg-type]
            ),
            stage_remover=_lock_checking_remover,
            stop_runner=_fake_stop_runner,
            workspace_root=ws,
        )
        receipt = await rec_ok.reconcile_run(
            owner_principal_id="op-adr043",
            job_id="job-stage-lock",
            task_id="task-stage-lock",
            attempt_id="att-stage-lock",
        )
        assert order == ["stage_removed_unlocked", "stop_runner_called"]
        assert receipt.stop_status is StopDelegationStatus.COMPLETED
        assert receipt.new_run_status == "cancelled"
        assert receipt.physical_cleanup_record is not None
        assert receipt.physical_cleanup_record["stage"]["removed"] is True

        # Medium #4: AuditEvent details MUST match the exact final receipt_digest and stop_status.
        async with db_engine.get_session() as db:
            audit_row = await db.get(AuditEvent, receipt.audit_event_id)
        assert audit_row is not None
        audit_details = json.loads(audit_row.details_json)
        assert audit_details["receipt_digest"] == receipt.receipt_digest
        assert audit_details["stop_status"] == StopDelegationStatus.COMPLETED.value
        assert audit_details["new_run_status"] == "cancelled"

        # Medium #2: unknown stage presence on a registered producer MUST refuse fail-closed!
        reg_unknown = {**reg, "job_id": "job-stage-unknown"}
        await _seed_orphan_run(
            job_id="job-stage-unknown",
            iteration_id="iter-stage-lock",
            task_id="task-stage-unknown",
            attempt_id="att-stage-unknown",
            extra_checkpoints=[
                _checkpoint("repository:producer:iter-stage-lock", reg_unknown, fence=3),
            ],
        )
        # Rename stage_dir so lstat sees absent? No, replace with a symlink/file to produce "unknown"!
        stage_dir.rmdir()
        stage_dir.write_text("not-a-dir", encoding="utf-8")
        rec_unknown_stage = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("boot_changed"),
            workspace_root=ws,
        )
        with pytest.raises(RepoRestartRecoveryError) as exc_unknown_stage:
            await rec_unknown_stage.reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-stage-unknown",
                task_id="task-stage-unknown",
                attempt_id="att-stage-unknown",
            )
        assert exc_unknown_stage.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED

        # Medium #6: undispatched/uncompleted close_no_result with source_service+jobs MUST stay PENDING
        # without calling stop_repository_root (no dangling stop-intent:v1!).
        stage_dir.unlink()
        stop_called: list[str] = []
        import src.workflows.repo_repair_stop as stop_mod

        async def _forbid_stop(*args, **kwargs):
            stop_called.append("called")
            raise AssertionError("stop_repository_root must not be called without cleanup+readback")

        monkeypatch.setattr(stop_mod, "stop_repository_root", _forbid_stop)
        receipt_pending_stop = await RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("boot_changed"),
            workspace_root=ws,
        ).reconcile_run(
            owner_principal_id="op-adr043",
            job_id="job-stage-unknown",
            task_id="task-stage-unknown",
            attempt_id="att-stage-unknown",
            source_service=object(),
            jobs=object(),
        )
        assert stop_called == []
        assert receipt_pending_stop.stop_status is StopDelegationStatus.PENDING
        assert receipt_pending_stop.new_run_status == "running"

        # Low: pre-v3 sealed inventory refuses repository:physical-cleanup:v1 fail-closed!
        await _seed_orphan_run(
            job_id="job-inv-v2",
            iteration_id="iter-inv-v2",
            task_id="task-inv-v2",
            attempt_id="att-inv-v2",
            extra_checkpoints=[
                _checkpoint(
                    "repository:inventory:v1",
                    {"schema": "repository.checkpoint_inventory.v2"},
                    fence=3,
                ),
            ],
        )
        with pytest.raises(RepoRestartRecoveryError) as exc_inv_v2:
            await RepoRestartReconciler(
                observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("boot_changed"),
                workspace_root=ws,
            ).reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-inv-v2",
                task_id="task-inv-v2",
                attempt_id="att-inv-v2",
            )
        assert exc_inv_v2.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED


async def test_reconciler_adopt_requires_canonical_writer_and_delegates(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path: Path,
):
    """ADR-043: adopt MUST delegate to canonical writer; never write synthetic cleanup/readback checkpoints."""
    import hashlib
    import os

    _patch_trusted_dir_for_tmp(tmp_path, monkeypatch)

    now = datetime(2026, 12, 21, 11, 30, tzinfo=timezone.utc)
    with use_fake_clock(start=now.timestamp()):
        ws = tmp_path / "ws_adopt"
        staging_root = ws / "artifacts" / "repo-sandbox" / "staging"
        prod_dir = staging_root / "original-producers" / "iter-adopt"
        stage_dir = staging_root / "stage-adopt"
        prod_dir.mkdir(parents=True, mode=0o700)
        stage_dir.mkdir(parents=True, mode=0o700)
        for p in (ws, ws / "artifacts", ws / "artifacts" / "repo-sandbox", staging_root, prod_dir.parent):
            p.chmod(0o700)
        st_stage = os.stat(stage_dir)
        st_dir = os.stat(prod_dir)
        guard_path = ws / "guard.lock"
        guard_path.write_bytes(b"")
        st_guard = os.stat(guard_path)
        admission = {
            "stage": str(stage_dir),
            "isolation": {"payload": {}},
            "original_producer": {
                "directory": str(prod_dir),
                "dispatch_marker": "dispatch.json",
                "stage_identity": [st_stage.st_dev, st_stage.st_ino],
                "max_output_bytes": 4096,
            },
        }
        adm_bytes = json.dumps(admission, sort_keys=True, separators=(",", ":")).encode("utf-8")
        (prod_dir / "admission.json").write_bytes(adm_bytes)
        (prod_dir / "admission.json").chmod(0o600)
        (prod_dir / "completion.json").write_bytes(b"{}")
        (prod_dir / "completion.json").chmod(0o600)
        adm_digest = hashlib.sha256(adm_bytes).hexdigest()
        ready = {
            "admission_digest": adm_digest,
            "pid": 888888,
            "start_identity": "54321",
            "boot_id": "boot-a",
            "directory_identity": [st_dir.st_dev, st_dir.st_ino],
            "guard_identity": [st_guard.st_dev, st_guard.st_ino],
        }
        reg = {
            "schema": "repository.original_producer.v2",
            "job_id": "job-adopt-canon",
            "owner_principal_id": "op-adr043",
            "root_fence": 3,
            "iteration_index": 1,
            "directory_path": str(prod_dir),
            "guard_path": str(guard_path),
            "admission_digest": adm_digest,
            "ready": ready,
            "ready_digest": hashlib.sha256(
                json.dumps(ready, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "native_host_binding": {"pid_namespace": [1, 2]},
            "stage_identity": [st_stage.st_dev, st_stage.st_ino],
        }
        await _seed_orphan_run(
            job_id="job-adopt-canon",
            iteration_id="iter-adopt",
            task_id="task-adopt-canon",
            attempt_id="att-adopt-canon",
            extra_checkpoints=[
                _checkpoint("repository:producer:iter-adopt", reg, fence=3),
            ],
        )

        def _fake_verify(r: dict[str, Any], *, maximum_output: int):
            return (
                {
                    "outcome": "completed_requested_checks",
                    "manifest": {
                        "process_cleanup": {
                            "oracle": "linux_subreaper_waitpid_echild",
                            "cleanup_proven": True,
                        }
                    },
                },
                {},
            )

        # Without canonical writer -> MUST fail closed, zero synthetic checkpoints!
        rec_no_writer = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("boot_changed"),
            verify_completion=_fake_verify,
            workspace_root=ws,
        )
        with pytest.raises(RepoRestartRecoveryError) as exc_no_writer:
            await rec_no_writer.reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-adopt-canon",
                task_id="task-adopt-canon",
                attempt_id="att-adopt-canon",
            )
        assert exc_no_writer.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED
        async with db_engine.get_session() as db:
            run = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == "job-adopt-canon")
                )
            ).scalar_one()
        cids = {item["checkpoint_id"] for item in json.loads(run.checkpoint_receipts_json)}
        assert "repository:cleanup:iter-adopt" not in cids
        assert "repository:readback:iter-adopt" not in cids

        # Medium #5: publisher that silently no-ops (neither commits cleanup/readback nor settles) MUST fail closed!
        async def _noop_publisher(**kwargs):
            return {"status": "running"}

        with pytest.raises(RepoRestartRecoveryError) as exc_noop:
            await RepoRestartReconciler(
                observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("boot_changed"),
                verify_completion=_fake_verify,
                completion_publisher=_noop_publisher,
                workspace_root=ws,
            ).reconcile_run(
                owner_principal_id="op-adr043",
                job_id="job-adopt-canon",
                task_id="task-adopt-canon",
                attempt_id="att-adopt-canon",
            )
        assert exc_noop.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED

        # With canonical writer -> delegates cleanly and reads back committed DB state.
        fake_lane = _FakeLane()
        published: list[str] = []

        async def _fake_publisher(**kwargs):
            assert fake_lane.released is True
            published.append(kwargs["job_id"])
            async with db_engine.get_session() as db:
                r = (
                    await db.execute(
                        select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == kwargs["job_id"])
                    )
                ).scalar_one()
                r.status = "succeeded"
                r.revision += 1
                db.add(r)
            return {"status": "succeeded"}

        rec_with_writer = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone(
                "boot_changed",
                fake_lane,  # type: ignore[arg-type]
            ),
            verify_completion=_fake_verify,
            completion_publisher=_fake_publisher,
            workspace_root=ws,
        )
        receipt = await rec_with_writer.reconcile_run(
            owner_principal_id="op-adr043",
            job_id="job-adopt-canon",
            task_id="task-adopt-canon",
            attempt_id="att-adopt-canon",
        )
        assert published == ["job-adopt-canon"]
        assert receipt.outcome is RecoveryOutcome.ADOPTED_RESULT
        assert receipt.new_run_status == "succeeded"
        assert receipt.new_revision == 6


async def test_work_board_source_recovery_enforces_boot_orphan_gate(
    service_db,  # noqa: F811
    monkeypatch,
    tmp_path: Path,
):
    """POST /api/work-board/tasks/{task_id}/source-recovery matches workflows.py boot-orphan fence."""
    now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=now.timestamp()):
        await _seed_orphan_run(
            job_id="job-wb-fence",
            task_id="task-wb-fence",
            attempt_id="att-wb-fence",
        )
        operator = AuthenticatedOperator(
            session_id="sess-fresh",
            principal=TrustPrincipal(
                principal_id="op-adr043",
                principal_type=PrincipalType.OPERATOR,
                session_id="sess-fresh",
                operator_session_id="sess-fresh",
                authenticated=True,
                revoked=False,
                grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
            ),
            idle_expires_at=now + timedelta(hours=1),
            absolute_expires_at=now + timedelta(hours=1),
        )
        app = FastAPI()

        @app.middleware("http")
        async def attach_operator(request, call_next):
            request.state.operator = operator
            return await call_next(request)

        app.include_router(work_board_api.router, prefix="/api")

        from src.work_board.general_task import GeneralTaskService
        from src.workflows.repo_repair import RepoRepairService

        def _make_dispatcher(orphans, *, lanes=None, started=True, has_jobs=True):
            source = object.__new__(RepoRepairService)
            source._restart_orphans = orphans
            source._iterative_lanes = lanes or {}
            source._iterative_process_callbacks = {}
            source._iterative_model_callbacks = {}
            source._iterative_process_jobs = {}
            source.jobs = object() if has_jobs else None
            tasks = object.__new__(GeneralTaskService)
            tasks.started = started
            tasks.repository_source_service = source
            return type("_Disp", (), {"general_tasks": tasks})()

        reconcile_run_calls: list[dict[str, Any]] = []
        base_reconciler = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("boot_changed"),
            workspace_root=tmp_path,
        )

        orig_reconcile_run = base_reconciler.reconcile_run

        async def _spy_reconcile_run(**kwargs):
            reconcile_run_calls.append(kwargs)
            return await orig_reconcile_run(**kwargs)

        async def _forbid_reconcile_task(**kwargs):
            raise AssertionError("work_board must call reconcile_run with exact attempt_id, not reconcile_task")

        monkeypatch.setattr(base_reconciler, "reconcile_run", _spy_reconcile_run)
        monkeypatch.setattr(base_reconciler, "reconcile_task", _forbid_reconcile_task)
        monkeypatch.setattr(reconciler_mod, "repo_restart_reconciler", base_reconciler)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            # 1. _restart_orphans is None -> 503.
            monkeypatch.setattr(work_board_api, "dispatcher", _make_dispatcher(None))
            r_none = await client.post(
                "/api/work-board/tasks/task-wb-fence/source-recovery",
                json={"expected_task_revision": 2},
            )
            assert r_none.status_code == 503
            assert r_none.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # 1b. tasks.started is False -> 503 (mirrors workflows.py owner check).
            monkeypatch.setattr(work_board_api, "dispatcher", _make_dispatcher(frozenset({"job-wb-fence"}), started=False))
            r_stopped = await client.post(
                "/api/work-board/tasks/task-wb-fence/source-recovery",
                json={"expected_task_revision": 2},
            )
            assert r_stopped.status_code == 503
            assert r_stopped.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # 2. job_id NOT in _restart_orphans -> 503.
            monkeypatch.setattr(work_board_api, "dispatcher", _make_dispatcher(frozenset()))
            r_missing = await client.post(
                "/api/work-board/tasks/task-wb-fence/source-recovery",
                json={"expected_task_revision": 2},
            )
            assert r_missing.status_code == 503
            assert r_missing.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # 3. job_id in _restart_orphans BUT live lane present -> 503.
            monkeypatch.setattr(
                work_board_api,
                "dispatcher",
                _make_dispatcher(frozenset({"job-wb-fence"}), lanes={"job-wb-fence": _FakeLane()}),
            )
            r_live = await client.post(
                "/api/work-board/tasks/task-wb-fence/source-recovery",
                json={"expected_task_revision": 2},
            )
            assert r_live.status_code == 503
            assert r_live.json()["detail"]["code"] == "repository_source_recovery_unavailable"

            # 3b. Foreign workflow run owner returns 403 BEFORE 503!
            await _seed_orphan_run(
                job_id="job-wb-foreign",
                owner_principal_id="other-principal",
                task_id="task-wb-foreign",
                attempt_id="att-wb-foreign",
            )
            async with db_engine.get_session() as db:
                foreign_task = (
                    await db.execute(select(WorkBoardTask).where(col(WorkBoardTask.task_id) == "task-wb-foreign"))
                ).scalar_one()
                foreign_task.owner_principal_id = "op-adr043"
                db.add(foreign_task)
            r_foreign = await client.post(
                "/api/work-board/tasks/task-wb-foreign/source-recovery",
                json={"expected_task_revision": 2},
            )
            assert r_foreign.status_code == 403
            assert r_foreign.json()["detail"]["code"] == RecoveryRefusalCode.OWNER_MISMATCH.value

            # 4. job_id in _restart_orphans and NO live producer -> 200 via reconcile_run (exact attempt_id).
            monkeypatch.setattr(work_board_api, "dispatcher", _make_dispatcher(frozenset({"job-wb-fence"})))
            r_ok = await client.post(
                "/api/work-board/tasks/task-wb-fence/source-recovery",
                json={"expected_task_revision": 2},
            )
            assert r_ok.status_code == 200, r_ok.text
            assert r_ok.headers.get("cache-control") == "no-store"
            assert r_ok.json()["outcome"] == RecoveryOutcome.CLOSED_NO_RESULT.value
            assert len(reconcile_run_calls) == 1
            assert reconcile_run_calls[0]["job_id"] == "job-wb-fence"
            assert reconcile_run_calls[0]["attempt_id"] == "att-wb-fence"

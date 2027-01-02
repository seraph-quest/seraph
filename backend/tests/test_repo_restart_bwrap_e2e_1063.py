"""Linux bwrap --die-with-parent + WorkBoard HTTP 409 E2E test (#1063, ADR-043).

Spawns a real disposable producer process holding the lane flock and running a
real ``bwrap --die-with-parent`` child in its own PID namespace:
1. While the producer + bwrap sandbox are alive, ``POST /api/work-board/tasks/{task_id}/source-recovery``
   MUST return HTTP ``409`` (``PRODUCER_STILL_ALIVE``) with zero DB mutation,
   zero stage deletion, and zero wall-clock heuristic.
2. After killing the producer (hard ``SIGKILL`` crash simulation), the real
   ``process_gone.observe`` kernel proof reconciles the boot orphan cleanly
   (HTTP ``200``, ``Cache-Control: no-store``, ``repository:physical-cleanup:v1``
   committed with ``stage.removed=True``, stage directory removed via ``dir_fd``,
   Root left non-terminal pending canonical Stop owner, and lane lock freed).

Skips cleanly off Linux or when ``bwrap`` is not installed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from fastapi import FastAPI
import httpx
import pytest
from sqlmodel import col, select

from src.api import work_board as work_board_api
from src.auth.service import AuthenticatedOperator
from src.db import engine as db_engine
from src.db.models import (
    Goal,
    WorkBoardAttempt,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.execution import process_gone
from src.execution import repo_restart_reconciler as reconciler_mod
from src.execution.process_reap import kill_then_reap
from src.execution.repo_restart_reconciler import (
    PHYSICAL_CLEANUP_CHECKPOINT_ID,
    RecoveryOutcome,
    RecoveryRefusalCode,
    RepoRestartReconciler,
    StopDelegationStatus,
)
from src.execution.repo_supervisor import start_identity as read_start_identity
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.workflows.repair_capacity import RepoRepairCapacityLane
from src.workflows.repo_restart_recovery import ROOT_KIND, ROOT_SCOPE
from tests.support.clock import use_fake_clock
from tests.support.processes import spawned  # noqa: F401

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        sys.platform != "linux" or shutil.which("bwrap") is None,
        reason="requires Linux with bubblewrap (bwrap) installed",
    ),
]

_PRODUCER_SCRIPT = """
import os
import subprocess
import sys

guard_fd = int(sys.argv[1])
ready_fd = int(sys.argv[2])
stage_dir = sys.argv[3]

# Keep guard_fd open until kernel closes it at exit; close_fds=True keeps it out of bwrap.
bwrap_cmd = [
    "bwrap",
    "--unshare-pid",
    "--die-with-parent",
    "--ro-bind", "/", "/",
    "--bind", stage_dir, stage_dir,
    "--proc", "/proc",
    "--dev", "/dev",
    "--chdir", stage_dir,
    "/bin/sh", "-c", "printf R; read _",
]
child = subprocess.Popen(
    bwrap_cmd,
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    close_fds=True,
)
byte = child.stdout.read(1)
if byte != b"R":
    stderr = child.stderr.read().decode("utf-8", errors="replace")
    raise RuntimeError(f"bwrap readiness failed (got={byte!r}): {stderr}")
os.write(ready_fd, b"R")
os.close(ready_fd)
child.wait()
"""


def _checkpoint(checkpoint_id: str, payload: dict[str, Any], *, fence: int = 3) -> dict[str, Any]:
    return {
        "checkpoint_id": checkpoint_id,
        "safe": True,
        "fencing_token": fence,
        "payload": payload,
        "state_digest": reconciler_mod._digest_payload(payload),
    }


def _kill_process(proc: subprocess.Popen) -> None:
    def _send(signum: int) -> bool:
        try:
            proc.send_signal(signum)
        except ProcessLookupError:
            return False
        return True

    outcome = kill_then_reap(proc, send_signal=_send)
    assert outcome.status == "killed_and_reaped"


async def test_bwrap_live_producer_returns_409_then_reconciles_after_sigkill(
    db,  # noqa: F811
    spawned,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
    job_id = "job-bwrap-e2e-1063"
    task_id = "task-bwrap-e2e-1063"
    attempt_id = "att-bwrap-e2e-1063"
    iteration_id = "iter-bwrap-e2e-1"
    owner_principal_id = "op-bwrap-1063"

    workspace = tmp_path / "workspace"
    staging_root = workspace / "artifacts" / "repo-sandbox" / "staging"
    producer_dir = staging_root / "original-producers" / iteration_id
    stage_dir = staging_root / "stage-bwrap-1"
    producer_dir.mkdir(parents=True, mode=0o700)
    stage_dir.mkdir(parents=True, mode=0o700)
    for directory in (
        tmp_path,
        workspace,
        workspace / "artifacts",
        workspace / "artifacts" / "repo-sandbox",
        staging_root,
        producer_dir.parent,
    ):
        directory.chmod(0o700)
    (stage_dir / "artifact.txt").write_text("sandbox-confined-work\n", encoding="utf-8")

    # Acquire real workspace lane flock and hand it exclusively to the disposable producer.
    lane = RepoRepairCapacityLane(workspace).acquire()
    lock_path = lane.lock_path
    lane.release()

    guard_fd = -1
    ready = spawned.ready_pipe()
    try:
        guard_fd = os.open(lock_path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        fcntl.flock(guard_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = spawned.popen(
            [sys.executable, "-c", _PRODUCER_SCRIPT, str(guard_fd), str(ready.child_fd), str(stage_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=(guard_fd,),
            ready=ready,
            start_new_session=True,
        )
    finally:
        # Simulate restarted backend: only the producer retains the guard flock description.
        if guard_fd >= 0:
            os.close(guard_fd)

    assert ready.wait() == b"R"
    try:
        boot_id = process_gone.current_boot_id()
        assert boot_id is not None
        pid_ns_stat = os.stat("/proc/self/ns/pid")
        proc_start = read_start_identity(proc.pid)
        st_dir = os.stat(producer_dir)
        st_stage = os.stat(stage_dir)
        st_guard = os.stat(lock_path)

        admission = {
            "stage": str(stage_dir),
            "isolation": {"kind": "bwrap", "die_with_parent": True},
            "original_producer": {
                "directory": str(producer_dir),
                "dispatch_marker": "dispatch.json",
                "stage_identity": [st_stage.st_dev, st_stage.st_ino],
                "max_output_bytes": 4096,
            },
        }
        admission_bytes = json.dumps(admission, sort_keys=True, separators=(",", ":")).encode("utf-8")
        admission_path = producer_dir / "admission.json"
        admission_path.write_bytes(admission_bytes)
        admission_path.chmod(0o600)
        admission_digest = hashlib.sha256(admission_bytes).hexdigest()

        dispatch_marker = producer_dir / "dispatch.json"
        dispatch_marker.write_bytes(b'{"dispatched":true}')
        dispatch_marker.chmod(0o600)

        ready_payload = {
            "admission_digest": admission_digest,
            "pid": proc.pid,
            "start_identity": str(proc_start),
            "boot_id": boot_id,
            "directory_identity": [st_dir.st_dev, st_dir.st_ino],
            "guard_identity": [st_guard.st_dev, st_guard.st_ino],
        }
        registration = {
            "schema": "repository.original_producer.v2",
            "job_id": job_id,
            "owner_principal_id": owner_principal_id,
            "root_fence": 3,
            "iteration_index": 1,
            "directory_path": str(producer_dir),
            "guard_path": str(lock_path),
            "admission_digest": admission_digest,
            "ready": ready_payload,
            "ready_digest": hashlib.sha256(
                json.dumps(ready_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "native_host_binding": {"pid_namespace": [pid_ns_stat.st_dev, pid_ns_stat.st_ino]},
            "stage_identity": [st_stage.st_dev, st_stage.st_ino],
        }

        checkpoints = [
            _checkpoint(f"repository:prepared:{iteration_id}", {"iteration_index": 1, "iteration_id": iteration_id}),
            _checkpoint(
                f"repository:execution:{iteration_id}",
                {"iteration_index": 1, "iteration_id": iteration_id, "dispatched": True},
            ),
            _checkpoint(f"repository:producer:{iteration_id}", registration),
        ]

        with use_fake_clock(start=now.timestamp()):
            async with db_engine.get_session() as session:
                session.add(
                    Goal(
                        id="goal-bwrap-1063",
                        title="ADR-043 bwrap E2E goal",
                        level="weekly",
                        domain="productivity",
                        status="active",
                        owner_principal_id=owner_principal_id,
                        owner_session_id="sess-old-bwrap",
                    )
                )
                session.add(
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
                        operator_session_id="sess-old-bwrap",
                        status="running",
                        revision=5,
                        fencing_token=3,
                        checkpoint_receipts_json=json.dumps(checkpoints, sort_keys=True),
                        created_at=now,
                        updated_at=now,
                    )
                )
                await session.flush()
                session.add(
                    WorkBoardTask(
                        task_id=task_id,
                        title="Bwrap E2E task",
                        goal_id="goal-bwrap-1063",
                        capability_id=ROOT_KIND,
                        idempotency_key=f"idem:{task_id}",
                        idempotency_payload_digest="c" * 64,
                        status=WorkBoardStatus.running,
                        task_revision=2,
                        owner_principal_id=owner_principal_id,
                        owner_session_id="sess-old-bwrap",
                        created_at=now,
                        updated_at=now,
                    )
                )
                await session.flush()
                session.add(
                    WorkBoardAttempt(
                        attempt_id=attempt_id,
                        task_id=task_id,
                        attempt_number=1,
                        workflow_run_id=job_id,
                        fencing_token=3,
                        task_revision_at_claim=1,
                        created_at=now,
                        updated_at=now,
                    )
                )

            operator = AuthenticatedOperator(
                session_id="sess-fresh-bwrap",
                principal=TrustPrincipal(
                    principal_id=owner_principal_id,
                    principal_type=PrincipalType.OPERATOR,
                    session_id="sess-fresh-bwrap",
                    operator_session_id="sess-fresh-bwrap",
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

            fake_source = object.__new__(RepoRepairService)
            fake_source._restart_orphans = frozenset({job_id})
            fake_source._iterative_lanes = {}
            fake_source._iterative_process_callbacks = {}
            fake_source._iterative_model_callbacks = {}
            fake_source._iterative_process_jobs = {}
            fake_source.jobs = object()

            fake_tasks = object.__new__(GeneralTaskService)
            fake_tasks.started = True
            fake_tasks.repository_source_service = fake_source

            class _FakeDispatcher:
                general_tasks = fake_tasks

            monkeypatch.setattr(work_board_api, "dispatcher", _FakeDispatcher())
            monkeypatch.setattr(
                reconciler_mod,
                "repo_restart_reconciler",
                RepoRestartReconciler(workspace_root=workspace),
            )

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                # 1. While producer + bwrap --die-with-parent are alive -> HTTP 409, zero mutation!
                alive_resp = await client.post(
                    f"/api/work-board/tasks/{task_id}/source-recovery",
                    json={"expected_task_revision": 2, "expected_job_revision": 5, "expected_fencing_token": 3},
                )
                assert alive_resp.status_code == 409, alive_resp.text
                alive_detail = alive_resp.json()["detail"]
                assert alive_detail["code"] == RecoveryRefusalCode.PRODUCER_STILL_ALIVE.value
                assert alive_detail["details"]["pid"] == proc.pid
                assert stage_dir.exists()

                async with db_engine.get_session() as session:
                    run_alive = (
                        await session.execute(
                            select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == job_id)
                        )
                    ).scalar_one()
                    att_alive = await session.get(WorkBoardAttempt, attempt_id)
                    task_alive = (
                        await session.execute(
                            select(WorkBoardTask).where(col(WorkBoardTask.task_id) == task_id)
                        )
                    ).scalar_one()
                assert run_alive.status == "running"
                assert run_alive.revision == 5
                assert att_alive is not None and att_alive.ended_at is None
                assert task_alive.status is WorkBoardStatus.running

                # 2. Terminate producer (SIGKILL); kernel tears down bwrap --die-with-parent & releases flock.
                _kill_process(proc)

                reconciled_resp = await client.post(
                    f"/api/work-board/tasks/{task_id}/source-recovery",
                    json={"expected_task_revision": 2, "expected_job_revision": 5, "expected_fencing_token": 3},
                )
                assert reconciled_resp.status_code == 200, reconciled_resp.text
                assert reconciled_resp.headers.get("cache-control") == "no-store"
                receipt = reconciled_resp.json()
                assert receipt["outcome"] == RecoveryOutcome.CLOSED_NO_RESULT.value
                assert receipt["classification"] == "interrupted_confined"
                assert receipt["descendants_gone_kind"] == "isolated_producer_gone"
                assert receipt["stop_status"] == StopDelegationStatus.PENDING.value
                assert receipt["physical_cleanup_record"]["stage"]["removed"] is True
                assert receipt["new_run_status"] == "running"
                assert not stage_dir.exists()

                async with db_engine.get_session() as session:
                    run_done = (
                        await session.execute(
                            select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == job_id)
                        )
                    ).scalar_one()
                assert run_done.status == "running"
                assert run_done.revision == 6
                checkpoint_ids = {item["checkpoint_id"] for item in json.loads(run_done.checkpoint_receipts_json)}
                assert PHYSICAL_CLEANUP_CHECKPOINT_ID in checkpoint_ids

                # Verify the workspace lane lock is released after reconciliation.
                contender = RepoRepairCapacityLane(workspace)
                assert contender.try_acquire()
                contender.release()
    finally:
        if proc.poll() is None:
            _kill_process(proc)

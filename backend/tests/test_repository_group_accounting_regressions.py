"""Actual original group rows; repository-source positive proof is separate."""
import pytest
from sqlalchemy import select, update

from src.db.models import InferenceCostReservation, WorkflowRunState
from src.model_fabric.accounting import DurableInferenceBrokerMixin
from src.workflows.general_task_accounting import entry_for, validate_recovered_entry
from src.workflows.inference_accounting import InferenceAccountingError
from src.work_board.repository import BoardError
from tests.general_task_method_lifecycle import native_admission_lifecycle
from tests.test_general_task_persistence import task_runtime
from tests.test_work_board_m6_provider_free_journey import isolated_runtime

# ADR-035 (#1484): pins group accounting over a general-task continuation whose
# planner runs on the NEAR TEE text slot (the retired OpenRouter planner route
# is gone); repository-source positive proof is separate.


async def prepare_near_literal_planner(sessions, workspace, monkeypatch, owner, plan):
    """The real planner on an intercepted NEAR TEE text slot answering ``plan``.

    Every NEAR completion body is recorded in ``state["contacts"]``; NEAR
    bills nothing for it. Proposal and accounting owners stay real.
    """
    import json
    from config.settings import settings
    from src.auth.service import authenticate_session
    from src.db.models import Goal, GoalLevel, GoalStatus
    from src.work_board.general_task_planner import GeneralTaskPlanner
    from src.workflows.job_runtime import DurableJobRepository
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    from tests.near_tee_support import install_isolated_broker, prepare_near_tee_vertical, scripted_near_gateway
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(workspace.parent / "planning-deployment-lifecycle"))
    prepare_lifecycle_directory(ProductionWorkspace(host_root=workspace))
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "planner-disposable-password")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    state = {"content": json.dumps(plan.model_dump(mode="json")), "contacts": []}

    def answer(body):
        state["contacts"].append(body)
        return state["content"]
    install_isolated_broker(monkeypatch)
    await prepare_near_tee_vertical(monkeypatch, near=scripted_near_gateway(answer, cost_nano=0),
        jobs=DurableJobRepository(), capabilities=("text", "structured_output"))
    operator = await authenticate_session(owner.session_id, touch=False)
    assert operator.principal.principal_id == owner.principal_id
    async with sessions() as db:
        db.add(Goal(id="goal:fixture", title="Disposable planning goal", level=GoalLevel.daily,
            status=GoalStatus.active, revision=1, owner_principal_id=owner.principal_id,
            owner_session_id=owner.session_id))
    return GeneralTaskPlanner(), state


async def continuation_fixture(task_runtime, monkeypatch, *, max_calls=2):
    """As test_general_task_continuation_accounting's fixture, planning on NEAR TEE."""
    from src.db.models import WorkBoardAttempt, WorkBoardTask
    from src.work_board.contracts import WorkBoardOwner
    from src.workflows.general_task_guard import read_manifest
    from tests.test_general_task_contract import request
    from tests.test_general_task_native_guard import running_task
    creation = request()
    limits = {"wall_seconds": 600, "max_inference_calls": max_calls}
    creation = creation.model_copy(update={"input": creation.input.model_copy(update={
        "inference_egress_acknowledged": True,
        "limits": creation.input.limits.model_copy(update=limits)})})
    sessions, dispatcher, service, envelope, current = await running_task(task_runtime, creation_request=creation)
    owner = WorkBoardOwner(principal_id=current["manifest"]["owner_principal_id"],
        session_id=current["manifest"]["original_root_id"])
    planner, transport = await prepare_near_literal_planner(sessions, task_runtime[1], monkeypatch, owner,
        envelope.plan.model_copy(update={"revision": 2}))
    async with sessions() as db:
        parent = await dispatcher.jobs._fetch(db, current["job"]["job_id"])
        manifest = read_manifest(parent)
        task = await db.scalar(select(WorkBoardTask).where(WorkBoardTask.task_id == manifest.task_id))
        attempt = await db.scalar(select(WorkBoardAttempt).where(WorkBoardAttempt.attempt_id == manifest.attempt_id))
        for row in (parent, task, attempt):
            db.expunge(row)
    return sessions, dispatcher, planner, transport, owner, parent, task, attempt, manifest, envelope


@pytest.mark.asyncio
async def test_released_precontact_calls_do_not_renew_original_group_allowance(task_runtime, monkeypatch, native_admission_lifecycle):
    sessions, dispatcher, planner, transport, owner, parent, task, attempt, manifest, envelope = await continuation_fixture(task_runtime, monkeypatch, max_calls=1)
    async def deny_before_contact(_broker, _handle):
        raise InferenceAccountingError("literal_precontact_denial")
    monkeypatch.setattr(DurableInferenceBrokerMixin, "_contact_accounting", deny_before_contact)
    async with sessions() as db:
        with pytest.raises(BoardError):
            await planner.continue_plan(db, owner, parent=parent, task=task, attempt=attempt,
                manifest=manifest, envelope=envelope, request_key="precontact-one")
    async with sessions() as db:
        rows = list((await db.execute(select(InferenceCostReservation))).scalars())
        assert len(rows) == envelope.proposal_group.max_inference_calls == 1
        assert all(row.state == "released" and row.contact_started_at is None for row in rows)
        assert [entry_for(row)["call_ordinal"] for row in rows] == [1]
        assert all(entry_for(row)["group"] == envelope.proposal_group.model_dump(mode="json") for row in rows)
        with pytest.raises(BoardError, match="call_limit"):
            await planner.continue_plan(db, owner, parent=parent, task=task, attempt=attempt,
                manifest=manifest, envelope=envelope, request_key="release-cannot-refund-call")
        assert len(list((await db.execute(select(InferenceCostReservation))).scalars())) == 1
    assert transport["contacts"] == []


@pytest.mark.asyncio
async def test_original_row_recovery_rechecks_role_binding_and_current_parent(task_runtime, monkeypatch, native_admission_lifecycle):
    sessions, dispatcher, planner, transport, owner, parent, task, attempt, manifest, envelope = await continuation_fixture(task_runtime, monkeypatch)
    async with sessions() as db:
        await planner.continue_plan(db, owner, parent=parent, task=task, attempt=attempt,
            manifest=manifest, envelope=envelope, request_key="recovery-authority-probe")
    async with sessions() as db:
        rows = list((await db.execute(select(InferenceCostReservation))).scalars())
        assert len(rows) == 1
        run = await dispatcher.jobs._fetch(db, rows[0].job_id)
        original = entry_for(rows[0])
        binding = {key: original[key] for key in ("role", "task_id", "task_attempt_id", "plan_revision",
            "selected_grant_digest", "parent_owner", "parent_fence")}
        binding["group"] = envelope.proposal_group
        for changed in ({"role": "repository_iteration"}, {"parent_fence": parent.fencing_token + 1},
            {"task_id": "another-task"}):
            with pytest.raises(InferenceAccountingError, match="binding_invalid"):
                await validate_recovered_entry(db, run, rows[0], rows, {**binding, **changed},
                    runtime_path="general_task_planner")
        await db.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == parent.run_identity)
            .values(lease_owner="foreign-parent-owner"))
        with pytest.raises(InferenceAccountingError, match="continuation_not_bound"):
            await validate_recovered_entry(db, run, rows[0], rows, binding, runtime_path="general_task_planner")
        assert entry_for(rows[0])["role"] == "continuation"
        assert rows[0].operation_id == original["original_operation_id"]
    assert len(transport["contacts"]) == 1

"""The real general-task planner on an intercepted NEAR TEE text slot (#1484).

The NEAR counterpart of ``general_task_test_transport.prepare_literal_planner``
(whose retired OpenRouter planner route no longer admits): proposal and
accounting owners stay real; only the NEAR gateway is intercepted.
"""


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

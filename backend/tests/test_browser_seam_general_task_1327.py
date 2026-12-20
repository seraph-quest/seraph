"""#1327: a general-task ``browse_webpage`` step is admitted by the browser seam at its child's claim.

The real durable ledger and ``ToolRegistry`` run the step. While the seam is
closed the fresh child is held inside the claim writer (``hold_native_claim``):
it stays queued with no attempt, lease or effect and the step is a no-contact
queued wait, never an unknown effect. Once admitted, the step runs to the end
and nothing asks the seam again. No browser starts: the page fetch is a fake.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from src.runtime_plugins.browser_seam import UNAVAILABLE_CODE, browser_seam
from src.runtime_plugins.capability_seams import SeamBlock
from src.work_board.general_task import digest
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures
from tests.general_task_method_lifecycle import native_admission_lifecycle  # noqa: F401 - fixture
from tests.test_general_task_native_guard import running_task
from tests.test_general_task_persistence import task_runtime  # noqa: F401 - fixture
from tests.test_work_board_m6_provider_free_journey import isolated_runtime  # noqa: F401 - fixture

_BLOCK = SeamBlock("seraph.browser.v1", "Browser capability", "blocked", "capability_owner_blocked")


async def _admitted_browse_step(task_runtime, request, monkeypatch, key):
    from src.auth.service import authenticate_session
    from src.native_tools.registry import ToolRegistry
    from src.work_board.contracts import GeneralTaskCreate, GeneralTaskInput, PlanSpec
    from src.work_board.general_task_native import admit_native_step
    import src.tools.browser_tool as browser_tool
    launched: list[str] = []
    monkeypatch.setattr(browser_tool, "_run_browse_sync", lambda url, action: launched.append(url) or "page text")
    registry = ToolRegistry()
    registry.start()
    request.addfinalizer(registry.stop)
    descriptors = {item.tool_id: item for item in registry.descriptors()}
    descriptor = descriptors["browse_webpage"]
    creation = GeneralTaskCreate(goal_revision=1, idempotency_key=key, expected_plan_revision=1,
        input=GeneralTaskInput(goal_ref="goal-1", intent="Read one public page",
            requested_output=descriptor.output_schema,
            tool_set_digest=digest([item.model_dump(mode="json") for item in registry.descriptors()])),
        plan=PlanSpec(revision=1, steps=[{"step_id": "browse", "tool_id": "browse_webpage",
            "input": {"url": "https://example.com/", "action": "extract"},
            "output_contract": descriptor.output_schema}]))
    _sessions, dispatcher, service, envelope, original = await running_task(
        task_runtime, creation_request=creation, registry_override=registry)
    jobs = dispatcher.jobs
    binding, _ = await admit_native_step(jobs, original["job"]["job_id"],
        owner=original["job"]["lease"]["owner"], fence=original["job"]["lease"]["fencing_token"],
        step=envelope.plan.steps[0], descriptor=envelope.descriptors[0], inputs=envelope.plan.steps[0].input)
    operator = await authenticate_session(binding.original_root_id, touch=False)
    principal = replace(operator.principal, session_id=binding.original_root_id,
                        operator_session_id=binding.original_root_id, job_id=binding.invocation_id)
    return service, jobs, binding, principal, launched


@pytest.mark.asyncio
async def test_a_browse_step_is_held_untouched_at_its_claim_then_admitted_once_and_run_to_the_end(
        task_runtime, monkeypatch, request, native_admission_lifecycle, fixture_dns):
    from src.work_board.general_task_native import _execute_interpreter_child
    service, jobs, binding, principal, launched = await _admitted_browse_step(
        task_runtime, request, monkeypatch, "browse-seam")
    owner = "general-task-native:" + binding.invocation_id
    asked: list[int] = []

    def closed():
        asked.append(1)
        return _BLOCK
    monkeypatch.setattr(browser_seam, "evaluate", closed)
    held, _artifact, _reference = await _execute_interpreter_child(service, jobs, binding,
                                                                   child_owner=owner, principal=principal)
    assert (held["status"], held["reason"], held["unknown_effect"]) == ("queued", UNAVAILABLE_CODE, False)
    child = await jobs.get_job(binding.invocation_id)
    assert (child["status"], child["attempt_count"], child["lease"]["owner"], child["lease"]["fencing_token"],
            child["effects"]) == ("queued", 0, None, 0, [])
    assert launched == [] and asked == [1]

    # Admitted at the claim, then the seam closes: the step is not asked again and runs to the end.
    asked.clear()
    decisions = iter([None])

    def admit_once():
        asked.append(1)
        return next(decisions, _BLOCK)
    monkeypatch.setattr(browser_seam, "evaluate", admit_once)
    done, _artifact, _reference = await _execute_interpreter_child(service, jobs, binding,
                                                                   child_owner=owner, principal=principal)
    assert done.get("unknown_effect") is not True and done.get("status") != "queued", done
    assert launched == ["https://example.com/"] and asked == [1]
    child = await jobs.get_job(binding.invocation_id)
    assert child["attempt_count"] == 1

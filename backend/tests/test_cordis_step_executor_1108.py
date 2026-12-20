"""#1108 / #1561 characterization: the Cordis turn's loop against smolagents' own loop.

Parity cases run one scripted conversation twice with fresh tools and a fresh
scripted model: once on the legacy engine (Seraph's ``ToolCallingAgent.run``)
and once as a Cordis chat turn with the real reviewed child. Cases covering the
explicit #1561 multi-call safety changes (stopping trailing calls on pause,
error, or final-answer-with-other-calls, keeping completed observations, and
emitting ``no_effect`` receipts) run on the Cordis executor only via
``_cordis_only``.

Scripted inference only (no provider, no network, no spend).
"""
from __future__ import annotations

import asyncio
import json

import pytest
from smolagents import Tool
from smolagents import agents as smolagents_agents
from smolagents.agents import ActionOutput, ToolOutput
from smolagents.memory import ActionStep, FinalAnswerStep, ToolCall

from src.agent.exceptions import ClarificationRequired
from src.agent.tool_calling_agent import ToolCallingAgent
from src.runtime_plugins.agent_turns import turn_failure_reason
from src.workflows.job_runtime import DurableJobRepository
from tests.cordis_agent_loop import ScriptedModel, agent_loop_host, call, deny_sockets, final, text, tools
from tests.cordis_research import needs_cordis
from tests.test_cordis_agent_loop import _context, _session, _turn
from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_research_native_vertical import real_auth  # noqa: F401

pytestmark = [needs_cordis, pytest.mark.asyncio]


class Echo(Tool):
    name = "echo"
    description = "Echo the text back."
    inputs = {"text": {"type": "string", "description": "text"}}
    output_type = "string"

    def __init__(self, on_call=None):
        super().__init__()
        self.seen, self.on_call = [], on_call

    def forward(self, text):
        self.seen.append(text)
        if self.on_call is not None:
            self.on_call(text)
        if text == "explode":
            raise RuntimeError("echo exploded")
        return "echo:" + text


class Ask(Tool):
    name = "ask"
    description = "Ask the operator a question."
    inputs = {"question": {"type": "string", "description": "question"}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.seen = []

    def forward(self, question):
        self.seen.append(question)
        raise ClarificationRequired(question=question, reason="scripted")


class RecordingModel(ScriptedModel):
    """The scripted model, recording every message of every call."""

    def __init__(self, script):
        super().__init__(script)
        self.inputs = []

    def generate(self, messages, stop_sequences=None, tools_to_call_from=None, **kwargs):
        self.inputs.append({"messages": [_message(item) for item in messages], "stop": stop_sequences,
                            "tools": [tool.name for tool in tools_to_call_from or []]})
        return super().generate(messages, stop_sequences=stop_sequences, tools_to_call_from=tools_to_call_from,
                                **kwargs)


def _message(message) -> list:
    calls = [[item.id, item.function.name, item.function.arguments] for item in message.tool_calls or []]
    return [str(message.role), json.dumps(message.content, sort_keys=True, default=str), calls]


def _error(error) -> list | None:
    return None if error is None else [type(error).__name__, str(error)]


def _record(item) -> list:
    """A stream item as the transports read it (timing excluded)."""
    if isinstance(item, ToolCall):
        return ["ToolCall", item.id, item.name, item.arguments]
    if isinstance(item, ToolOutput):
        return ["ToolOutput", item.id, item.observation, item.is_final_answer, str(item.output)]
    if isinstance(item, ActionOutput):
        return ["ActionOutput", str(item.output), item.is_final_answer]
    if isinstance(item, ActionStep):
        return ["ActionStep", item.step_number, item.observations, _error(item.error), item.is_final_answer,
                [tool_call.id for tool_call in item.tool_calls] if item.tool_calls is not None else None,
                str(item.model_output), str(item.action_output)]
    if isinstance(item, FinalAnswerStep):
        return ["FinalAnswerStep", type(item.output).__name__, str(item.output)]
    return [type(item).__name__]


def _memory(agent) -> list:
    return [[type(step).__name__, _error(getattr(step, "error", None)),
             [_message(message) for message in step.to_messages()]] for step in agent.memory.steps]


def _consume(runner, task):
    stream, raised = [], None
    try:
        for item in runner.run(task, stream=True):
            stream.append(_record(item))
    except BaseException as exc:  # noqa: BLE001 - the loop's error is part of the record
        raised = [type(exc).__name__, str(exc)]
    return stream, raised


def _runner(turn, agent):
    """The Cordis turn's loop over ``agent``: its step executor (#1108)."""
    return turn.bind(agent)


async def _both(operator, host, jobs, scenario, *, message_id="m-1", max_steps=5):
    """Run ``scenario()`` -> (script, tools, prepare) on the legacy engine and as a Cordis turn."""
    outcomes = []
    turn = None
    for engine in ("legacy", "cordis"):
        script, tool_list = scenario()
        model = RecordingModel(script)
        agent = ToolCallingAgent(tools=tool_list, model=model, max_steps=max_steps, verbosity_level=0,
                                 max_tool_threads=1)
        agent.state["note"] = "from state"
        with pytest.MonkeyPatch.context() as patch:
            if engine == "legacy":
                runner = agent
                # as_completed yields already-finished futures in set order; with one thread, submit order is completion order.
                patch.setattr(smolagents_agents, "as_completed", lambda fs: list(fs))
            else:
                turn = await _turn(operator, host, jobs, message_id=message_id)
                runner = _runner(turn, agent)
            stream, raised = await asyncio.get_running_loop().run_in_executor(None, _consume, runner, "hello")
        outcomes.append({"inputs": model.inputs, "stream": stream, "raised": raised, "memory": _memory(agent),
                         "effects": [[tool.name, list(tool.seen)] for tool in tool_list]})
    legacy, cordis = outcomes
    for key in ("inputs", "stream", "raised", "memory", "effects"):
        assert cordis[key] == legacy[key], key
    return turn, cordis


async def _cordis_only(operator, host, jobs, scenario, *, message_id="m-1", max_steps=5):
    """Run ``scenario()`` -> (script, tool_list) on the Cordis step executor only (#1561)."""
    script, tool_list = scenario()
    model = RecordingModel(script)
    agent = ToolCallingAgent(tools=tool_list, model=model, max_steps=max_steps, verbosity_level=0,
                             max_tool_threads=1)
    agent.state["note"] = "from state"
    turn = await _turn(operator, host, jobs, message_id=message_id)
    runner = _runner(turn, agent)
    stream, raised = await asyncio.get_running_loop().run_in_executor(None, _consume, runner, "hello")
    return turn, {
        "inputs": model.inputs,
        "stream": stream,
        "raised": raised,
        "memory": _memory(agent),
        "effects": [[tool.name, list(tool.seen)] for tool in tool_list],
    }


async def _receipts(jobs, turn):
    context, job = await _context(jobs, turn)
    decisions = [[step["step_index"], step["kind"], step["decisions"]] for step in context["steps"]]
    effects = [[(item.get("details") or {}).get("tool_name"), item.get("status"),
                ":".join(item["effect_id"].rsplit(":", 2)[1:])]
               for item in job["effects"] if item.get("effect_type") == "cordis_turn_tool"]
    return decisions, effects


@pytest.fixture
def scripted(monkeypatch):
    deny_sockets(monkeypatch)
    return monkeypatch


async def test_tool_step_parse_error_state_substitution_and_final_answer(accounting_db, real_auth, scripted):  # noqa: F811
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _both(operator, host, jobs, lambda: (
            [tools(call("echo", {"text": "note"})), text("no tool call here"), final("note")], [Echo()]))
        assert record["raised"] is None and record["effects"] == [["echo", ["from state"]]]
        assert record["stream"][-1] == ["FinalAnswerStep", "AgentText", "from state"]
        assert [item[0] for item in record["stream"]] == [
            "ToolCall", "ToolOutput", "ActionOutput", "ActionStep", "ActionStep",
            "ToolCall", "ToolOutput", "ActionOutput", "ActionStep", "FinalAnswerStep"]
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0"]], [2, "parse_error", ["continue"]], [3, "final_answer", ["settlement"]]],
            [["echo", "succeeded", "1:0"]])


async def test_calls_run_in_call_order_and_memory_is_sorted_by_call_id(accounting_db, real_auth, scripted):  # noqa: F811
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _both(operator, host, jobs, lambda: (
            [tools(call("echo", {"text": "b"}, "call-b"), call("echo", {"text": "a"}, "call-a")), final("done")],
            [Echo()]))
        assert record["effects"] == [["echo", ["b", "a"]]]
        first_step = next(item for item in record["stream"] if item[0] == "ActionStep")
        assert first_step[2] == "echo:a\necho:b" and first_step[5] == ["call-a", "call-b"]
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1"]], [2, "final_answer", ["settlement"]]],
            [["echo", "succeeded", "1:0"], ["echo", "succeeded", "1:1"]])


async def test_a_failing_call_stops_later_calls_records_completed_observations_and_no_effect_receipts(
        accounting_db, real_auth, scripted):  # noqa: F811
    """#1561: an error in call k stops calls k+1..n, keeps completed 1..k-1 observations, and emits no_effect."""
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _cordis_only(operator, host, jobs, lambda: (
            [tools(call("echo", {"text": "before"}, "call-1"),
                   call("echo", {"text": "explode"}, "call-2"),
                   call("echo", {"text": "after"}, "call-3")),
             final("ok")], [Echo()]))
        assert record["effects"] == [["echo", ["before", "explode"]]]
        assert [item[0] for item in record["stream"][:5]] == ["ToolCall", "ToolCall", "ToolCall", "ToolOutput", "ActionStep"]
        step = record["stream"][4]
        assert step[2] == "echo:before" and step[5] == ["call-1"] and step[3][0] == "AgentToolExecutionError"
        # Step 2 sees the already-completed observation from call-1 so it does not repeat it.
        step2_messages = json.dumps(record["inputs"][1]["messages"])
        assert "echo:before" in step2_messages
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1", "tool_intent:2"]],
             [2, "final_answer", ["settlement"]]],
            [["echo", "succeeded", "1:0"], ["echo", "failed", "1:1"], ["echo", "no_effect", "1:2"]])


async def test_a_final_answer_beside_other_calls_stops_later_calls_and_keeps_earlier_observations(
        accounting_db, real_auth, scripted):  # noqa: F811
    """#1561: final_answer beside other calls never runs trailing calls and keeps earlier observations."""
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        # Case 1: echo runs first, then final_answer triggers error -> echo kept in memory & succeeded.
        calls_after = [call("echo", {"text": "x"}, "call-1"), call("final_answer", {"answer": "early"}, "call-2")]
        turn_after, record_after = await _cordis_only(
            operator, host, jobs, lambda: ([tools(*calls_after), final("done")], [Echo()]), message_id="m-after")
        assert record_after["effects"] == [["echo", ["x"]]] and record_after["raised"] is None
        assert record_after["stream"][-1] == ["FinalAnswerStep", "AgentText", "done"]
        step_after = next(item for item in record_after["stream"] if item[0] == "ActionStep")
        assert step_after[2] == "echo:x" and step_after[5] == ["call-1"]
        assert "do not perform any other tool calls" in step_after[3][1]
        assert "echo:x" in json.dumps(record_after["inputs"][1]["messages"])
        assert await _receipts(jobs, turn_after) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1"]], [2, "final_answer", ["settlement"]]],
            [["echo", "succeeded", "1:0"]])

        # Case 2: final_answer comes first -> trailing echo never runs and gets a no_effect receipt.
        calls_before = [call("final_answer", {"answer": "early"}, "call-2"), call("echo", {"text": "x"}, "call-1")]
        turn_before, record_before = await _cordis_only(
            operator, host, jobs, lambda: ([tools(*calls_before), final("done")], [Echo()]), message_id="m-before")
        assert record_before["effects"] == [["echo", []]] and record_before["raised"] is None
        assert record_before["stream"][-1] == ["FinalAnswerStep", "AgentText", "done"]
        step_before = next(item for item in record_before["stream"] if item[0] == "ActionStep")
        assert step_before[2] is None and step_before[5] is None
        assert "do not perform any other tool calls" in step_before[3][1]
        assert await _receipts(jobs, turn_before) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1"]], [2, "final_answer", ["settlement"]]],
            [["echo", "no_effect", "1:0"]])


async def test_duplicate_call_ids_collapse_to_one_execution(accounting_db, real_auth, scripted):  # noqa: F811
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _both(operator, host, jobs, lambda: (
            [tools(call("echo", {"text": "1"}, "dup"), call("echo", {"text": "2"}, "dup")), final("done")],
            [Echo()]))
        assert record["effects"] == [["echo", ["2"]]]
        assert [item[0] for item in record["stream"][:3]] == ["ToolCall", "ToolCall", "ToolOutput"]
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1"]], [2, "final_answer", ["settlement"]]],
            [["echo", "succeeded", "1:0"]])


async def test_an_interrupt_stops_later_calls_and_records_completed_observations_and_no_effect_receipts(
        accounting_db, real_auth, scripted):  # noqa: F811
    """#1561: an interrupt in call k stops calls k+1..n, keeps completed 1..k-1 observations, and emits no_effect."""
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _cordis_only(operator, host, jobs, lambda: (
            [tools(call("echo", {"text": "before"}, "call-1"),
                   call("ask", {"question": "Which file?"}, "call-2"),
                   call("echo", {"text": "after"}, "call-3")),
             final("never")], [Ask(), Echo()]))
        assert record["raised"][0] == "ClarificationRequired"
        assert record["effects"] == [["ask", ["Which file?"]], ["echo", ["before"]]]
        assert [item[0] for item in record["stream"]] == ["ToolCall", "ToolCall", "ToolCall", "ToolOutput", "ActionStep"]
        step = record["stream"][4]
        assert step[2] == "echo:before" and step[5] == ["call-1"]
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1", "tool_intent:2"]]],
            [["echo", "succeeded", "1:0"], ["ask", "no_effect", "1:1"], ["echo", "no_effect", "1:2"]])


async def test_an_error_before_a_later_interrupt_stops_before_the_interrupt_starts(
        accounting_db, real_auth, scripted):  # noqa: F811
    """#1561: an error in call 1 stops call 2 (ask) before it ever runs."""
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _cordis_only(operator, host, jobs, lambda: (
            [tools(call("echo", {"text": "explode"}, "call-1"), call("ask", {"question": "Which?"}, "call-2")),
             final("ok")], [Ask(), Echo()]))
        assert record["raised"] is None and record["stream"][-1] == ["FinalAnswerStep", "AgentText", "ok"]
        assert record["effects"] == [["ask", []], ["echo", ["explode"]]]
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1"]], [2, "final_answer", ["settlement"]]],
            [["echo", "failed", "1:0"], ["ask", "no_effect", "1:1"]])


async def test_approval_pause_in_multi_call_step_stops_later_calls_and_resume_does_not_repeat_completed_calls(
        accounting_db, real_auth, scripted):  # noqa: F811
    """#1561 acceptance: pause in call 2/3 skips call 3 with no_effect, scrubs secrets, and resume skips call 1."""
    from src.approval.exceptions import ApprovalRequired
    from src.tools.secret_ref_tools import SecretRefResolvingTool

    class Gated(Tool):
        name = "gated"
        description = "Action requiring operator approval."
        inputs = {
            "target": {"type": "string", "description": "target"},
            "secret": {"type": "string", "description": "sensitive token"},
        }
        output_type = "string"
        seraph_sensitive_arguments = ("secret",)

        def __init__(self, *, should_pause: bool):
            super().__init__()
            self.should_pause = should_pause
            self.seen: list[str] = []

        def forward(self, target: str, secret: str) -> str:
            self.seen.append(target)
            if self.should_pause:
                raise ApprovalRequired(
                    approval_id="apr-1561",
                    tool_name="gated",
                    risk_level="high",
                    summary="Approve gated action",
                    session_id="chat-1",
                )
            return f"gated:{target}"

    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        echo_turn1 = Echo()
        raw_gated_turn1 = Gated(should_pause=True)
        gated_turn1 = SecretRefResolvingTool(raw_gated_turn1)
        turn1 = await _turn(operator, host, jobs, message_id="m-pause-1")
        secret_value = "sk-test-secret-1561"
        # Seal a secret through the real SensitiveBinding.seal_calls path.
        scripted.setattr("src.tools.sensitive_arguments._derive_key", lambda: b"k" * 32)
        model1 = RecordingModel([
            tools(
                call("echo", {"text": "before"}, "call-1"),
                call("gated", {"target": "secret_action", "secret": secret_value}, "call-2"),
                call("echo", {"text": "after"}, "call-3"),
            ),
            final("never"),
        ])
        agent1 = ToolCallingAgent(tools=[echo_turn1, gated_turn1], model=model1, max_steps=5, verbosity_level=0)
        stream1, raised1 = await asyncio.get_running_loop().run_in_executor(
            None, _consume, _runner(turn1, agent1), "do all three"
        )
        assert raised1 is not None and raised1[0] == "ApprovalRequired"
        assert echo_turn1.seen == ["before"]
        assert raw_gated_turn1.seen == ["secret_action"]
        action_step = next(item for item in stream1 if item[0] == "ActionStep")
        assert action_step[2] == "echo:before" and action_step[5] == ["call-1"]
        assert await _receipts(jobs, turn1) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1", "tool_intent:2"]]],
            [["echo", "succeeded", "1:0"], ["gated", "no_effect", "1:1"], ["echo", "no_effect", "1:2"]],
        )
        resume_msg = turn1.build_approval_resume_message(
            f"do all three with {secret_value}", paused_tool="gated"
        )
        assert "<resumed_approval_context" in resume_msg
        assert "echo" in resume_msg and "echo:before" in resume_msg
        assert "do not repeat" in resume_msg
        assert "untrusted tool output" in resume_msg
        assert secret_value not in resume_msg
        assert await turn1.settle("blocked", reason="approval_required") is True
        assert turn1._completed_tool_summaries == []

        # Resumed turn receives resume_msg and executes only gated + after (never repeats before).
        echo_turn2 = Echo()
        raw_gated_turn2 = Gated(should_pause=False)
        gated_turn2 = SecretRefResolvingTool(raw_gated_turn2)
        turn2 = await _turn(operator, host, jobs, message_id="m-pause-2")
        model2 = RecordingModel([
            tools(
                call("gated", {"target": "secret_action", "secret": "placeholder-ok"}, "call-2"),
                call("echo", {"text": "after"}, "call-3"),
            ),
            final("all done"),
        ])
        agent2 = ToolCallingAgent(tools=[echo_turn2, gated_turn2], model=model2, max_steps=5, verbosity_level=0)
        stream2, raised2 = await asyncio.get_running_loop().run_in_executor(
            None, _consume, _runner(turn2, agent2), resume_msg
        )
        assert raised2 is None and stream2[-1] == ["FinalAnswerStep", "AgentText", "all done"]
        assert "echo:before" in json.dumps(model2.inputs[0]["messages"])
        assert echo_turn2.seen == ["after"]
        assert raw_gated_turn2.seen == ["secret_action"]
        assert await _receipts(jobs, turn2) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1"]], [2, "final_answer", ["settlement"]]],
            [["gated", "succeeded", "1:0"], ["echo", "succeeded", "1:1"]],
        )


async def test_unknown_tools_take_no_call_index_and_bad_arguments_fail_after_the_intent(accounting_db, real_auth, scripted):  # noqa: F811
    """#1561: an unknown tool fails step 1 and stops the trailing echo call with no_effect."""
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _cordis_only(operator, host, jobs, lambda: (
            [tools(call("nope", {}, "call-1"), call("echo", {"text": "a"}, "call-2")),
             tools(call("echo", {}, "call-3")),
             tools(call("echo", {"text": "solo"}, "call-4")),
             final("ok")], [Echo()]))
        assert record["effects"] == [["echo", ["solo"]]]
        errors = [item[3][0] for item in record["stream"] if item[0] == "ActionStep" and item[3]]
        assert errors == ["AgentToolExecutionError", "AgentToolCallError"]
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0", "tool_intent:1"]], [2, "tool_calls", ["tool_intent:0"]],
             [3, "tool_calls", ["tool_intent:0"]], [4, "final_answer", ["settlement"]]],
            [["echo", "no_effect", "1:0"], ["echo", "failed", "2:0"], ["echo", "succeeded", "3:0"]])


async def test_max_steps_makes_one_tool_less_final_call_and_repeats_the_last_step(accounting_db, real_auth, scripted):  # noqa: F811
    from config.settings import settings
    # The turn's reviewed chat preset carries the same step bound as the agent.
    scripted.setattr(settings, "agent_max_steps", 2)
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _both(operator, host, jobs, lambda: (
            [tools(call("echo", {"text": "a"})), tools(call("echo", {"text": "b"}, "call-2")), text("summary")],
            [Echo()]), max_steps=2)
        assert record["inputs"][-1]["tools"] == [] and record["stream"][-1] == ["FinalAnswerStep", "AgentText",
                                                                                "summary"]
        steps = [item for item in record["stream"] if item[0] == "ActionStep"]
        assert len(steps) == 3 and steps[-1] == steps[-2]
        assert record["memory"][-1][1] == ["AgentMaxStepsError", "Reached max steps."]
        assert await _receipts(jobs, turn) == (
            [[1, "tool_calls", ["tool_intent:0"]], [2, "tool_calls", ["tool_intent:0"]], [3, "max_steps", ["final_call"]]],
            [["echo", "succeeded", "1:0"], ["echo", "succeeded", "2:0"]])


async def test_a_model_error_leaves_the_loop_after_recording_the_step(accounting_db, real_auth, scripted):  # noqa: F811
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn, record = await _both(operator, host, jobs, lambda: ([tools(call("echo", {"text": "a"}))], [Echo()]))
        assert record["raised"] == ["AgentGenerationError", "Error while generating output:\nscripted model exhausted"]
        assert record["stream"][-1][0] == "ActionStep" and record["stream"][-1][1] == 2
        assert await _receipts(jobs, turn) == ([[1, "tool_calls", ["tool_intent:0"]]], [["echo", "succeeded", "1:0"]])


async def test_a_cancel_during_a_tool_stops_the_turn_at_the_next_boundary(accounting_db, real_auth, scripted):  # noqa: F811
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn = await _turn(operator, host, jobs)
        echo = Echo(on_call=lambda _text: turn.cancel())
        model = RecordingModel([tools(call("echo", {"text": "a"})), final("never")])
        agent = ToolCallingAgent(tools=[echo], model=model, max_steps=5, verbosity_level=0)
        runner = _runner(turn, agent)
        with pytest.raises(Exception) as stopped:
            await asyncio.get_running_loop().run_in_executor(None, lambda: runner.run("hello"))
        assert turn_failure_reason(stopped.value) == "agent_turn_cancelled"
        assert echo.seen == ["a"] and len(model.inputs) == 1
        assert await _receipts(jobs, turn) == ([[1, "tool_calls", ["tool_intent:0"]]], [["echo", "succeeded", "1:0"]])


async def test_the_cordis_route_never_runs_smolagents_own_loop(accounting_db, real_auth, scripted):  # noqa: F811
    """#1108 acceptance: no smolagents loop method runs on a Cordis turn, the max-steps final call included."""
    from config.settings import settings
    from smolagents import ToolCallingAgent as SmolagentsToolCallingAgent
    from smolagents.agents import MultiStepAgent

    def refused(*_args, **_kwargs):
        raise AssertionError("smolagents' own loop ran on the Cordis route")
    for owner, name in ((MultiStepAgent, "run"), (MultiStepAgent, "_run_stream"), (MultiStepAgent, "__call__"),
                        (MultiStepAgent, "_handle_max_steps_reached"), (MultiStepAgent, "provide_final_answer"),
                        (MultiStepAgent, "step"), (SmolagentsToolCallingAgent, "_step_stream"),
                        (SmolagentsToolCallingAgent, "process_tool_calls"),
                        (SmolagentsToolCallingAgent, "execute_tool_call"), (ToolCallingAgent, "execute_tool_call")):
        scripted.setattr(owner, name, refused)
    scripted.setattr(settings, "agent_max_steps", 2)
    jobs = DurableJobRepository()
    async with agent_loop_host(jobs) as host:
        operator = await _session()
        turn = await _turn(operator, host, jobs)
        echo = Echo()
        model = RecordingModel([tools(call("echo", {"text": "a"}), call("echo", {"text": "b"}, "call-2")),
                                text("no tool call here"), text("summary")])
        agent = ToolCallingAgent(tools=[echo], model=model, max_steps=2, verbosity_level=0)
        runner = _runner(turn, agent)
        answer = await asyncio.get_running_loop().run_in_executor(None, lambda: runner.run("hello"))
        assert str(answer) == "summary" and echo.seen == ["a", "b"] and len(model.inputs) == 3

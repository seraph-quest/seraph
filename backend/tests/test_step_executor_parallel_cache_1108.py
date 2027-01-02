"""Unit tests for #1108 Wave 2: fail-closed read_only metadata, parallel leading read-only
batching, structured self-recovering tool-error observations, cache_prefix_digest wiring,
and stable FoldedSpan compaction.

Zero live/paid/free/local inference calls, zero external network calls, zero sleeps.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from smolagents import Tool
from smolagents.memory import ActionStep, Timing
from smolagents.models import ChatMessage, ChatMessageToolCall, ChatMessageToolCallFunction, MessageRole
from smolagents.utils import AgentToolCallError, AgentToolExecutionError

from src.agent.context_window import ContextBlockKind, build_structured_context_window
from src.agent.factory import assemble_prompt_sections
from src.agent.self_context import unfold_span
from src.agent.tool_calling_agent import ToolCallingAgent
from src.llm_runtime import FallbackLiteLLMModel, _normalize_cache_prefix_digest
from src.native_tools.registry import TOOL_METADATA, ToolDescriptor, get_tool_descriptor, is_tool_read_only
from src.runtime_plugins.agent_turns import CordisTurn
from src.runtime_plugins.step_executor import (
    SkippedCallReason,
    StepExecutor,
    StructuredToolErrorObservation,
    ToolErrorCode,
)
from src.tools.sensitive_arguments import SensitiveBinding


class _FakeTurn:
    def __init__(self, *, deadline: datetime | None = None) -> None:
        self.job_id = "job-1108-w2"
        self.deadline = deadline
        self.sensitive = SensitiveBinding("principal-1108")
        self._completed_tool_summaries: list[tuple[str, str, str]] = []
        self.decisions: list[tuple[str, int]] = []
        self.intents: list[tuple[int, int, str]] = []
        self.outcomes: list[tuple[int, int, str, str, dict | None]] = []

    def run_sync(self, value):
        return value

    def check_live(self):
        return None

    def pin_surface(self, _digest: str):
        return None

    def decide(self, kind: str, *, step_index: int, **_kwargs):
        self.decisions.append((kind, step_index))
        return kind

    def tool_intent(self, *, step_index: int, call_index: int, tool_name: str):
        self.intents.append((step_index, call_index, tool_name))

    def tool_outcome(
        self,
        *,
        step_index: int,
        call_index: int,
        tool_name: str,
        outcome: str,
        details: dict | None = None,
    ):
        self.outcomes.append((step_index, call_index, tool_name, outcome, details))

    def record_completed_tool(self, *, tool_name: str, arguments: object, observation: str) -> None:
        CordisTurn.record_completed_tool(
            self,  # type: ignore[arg-type]
            tool_name=tool_name,
            arguments=arguments,
            observation=observation,
        )


def _make_agent(tools: list[Tool], *, model=None) -> ToolCallingAgent:
    return ToolCallingAgent(
        tools=tools,
        model=model or SimpleNamespace(model_id="fake"),
        max_steps=4,
        verbosity_level=0,
    )


def _msg_with_calls(*calls: tuple[str, str, dict]) -> ChatMessage:
    return ChatMessage(
        role=MessageRole.ASSISTANT,
        content="",
        tool_calls=[
            ChatMessageToolCall(
                id=call_id,
                type="function",
                function=ChatMessageToolCallFunction(name=name, arguments=args),
            )
            for call_id, name, args in calls
        ],
    )


class _BarrierReadTool(Tool):
    name = "ro_probe"
    description = "Read-only test probe."
    inputs = {"label": {"type": "string", "description": "label"}}
    output_type = "string"

    def __init__(
        self,
        *,
        barrier: threading.Barrier | None = None,
        release_second: threading.Event | None = None,
        events: list[str] | None = None,
        lock: threading.Lock | None = None,
        fail_on: str | None = None,
        thread_ids: list[int] | None = None,
    ) -> None:
        super().__init__()
        self._barrier = barrier
        self._release_second = release_second
        self._events = events
        self._lock = lock or threading.Lock()
        self._fail_on = fail_on
        self._thread_ids = thread_ids

    def forward(self, label: str) -> str:
        if self._thread_ids is not None:
            with self._lock:
                self._thread_ids.append(threading.get_ident())
        if self._barrier is not None:
            self._barrier.wait(timeout=5.0)
        if self._release_second is not None:
            if label == "first":
                assert self._release_second.wait(timeout=5.0)
            else:
                self._release_second.set()
        if self._events is not None:
            with self._lock:
                self._events.append(f"ro:{label}")
        if self._fail_on == label:
            raise RuntimeError(f"boom:{label}")
        return f"read:{label}"


class _WriteTool(Tool):
    name = "mut_probe"
    description = "Mutating test probe."
    inputs = {"label": {"type": "string", "description": "label"}}
    output_type = "string"

    def __init__(self, *, events: list[str], lock: threading.Lock) -> None:
        super().__init__()
        self._events = events
        self._lock = lock

    def forward(self, label: str) -> str:
        with self._lock:
            self._events.append(f"mut:{label}")
        return f"write:{label}"


class _ErrorTool(Tool):
    name = "err_probe"
    description = "Raises configured exceptions."
    inputs = {"kind": {"type": "string", "description": "error kind"}, "payload": {"type": "string", "description": "payload"}}
    output_type = "string"

    def forward(self, kind: str, payload: str) -> str:
        if kind == "permission":
            raise PermissionError(f"denied for {payload}")
        if kind == "timeout":
            raise TimeoutError(f"timed out with Bearer tok_super_secret_123456")
        if kind == "not_found":
            raise FileNotFoundError(f"missing api_key=raw_key_999888777")
        raise RuntimeError(f"failed with sk-testsecret9876543210\nBearer abc.def.ghi\t{payload}")


def test_tool_descriptor_and_read_only_fail_closed(monkeypatch: pytest.MonkeyPatch):
    # Descriptor default is strictly fail-closed False.
    default_desc = ToolDescriptor(
        name="custom",
        description="desc",
        policy_modes=("safe",),
        execution_boundaries=("local_compute",),
    )
    assert default_desc.read_only is False

    # Verified read-only native tools are True.
    for ro_name in (
        "read_file",
        "preview_workspace_patch",
        "fill_template",
        "view_soul",
        "get_goals",
        "get_goal_progress",
        "coach_search_records",
        "session_search",
        "unfold_context_span",
        "get_scheduled_jobs",
        "skill_read",
        "memory_search",
        "mail_list_connections",
        "mail_list_messages",
        "calendar_list_connections",
        "calendar_list_events",
        "forgejo_connection_status",
        "telegram_status",
        "routine_list",
        "source_watch_list",
        "governed_schedule_list",
        "screen_artifact_list",
        "document_build_list",
        "device_mesh_list",
        "list_pending_action_cards",
        "wiki_search",
        "wiki_get_page",
    ):
        desc = get_tool_descriptor(ro_name)
        assert desc is not None and desc.read_only is True, f"{ro_name} should be read_only=True"
        assert is_tool_read_only(ro_name) is True

    # Mutating, approval-gated, shell, sensitive, stateful, MCP, and unknown tools fail closed.
    for unsafe_name in (
        "write_file",
        "apply_workspace_patch",
        "execute_code",
        "shell_execute",
        "run_command",
        "start_process",
        "stop_process",
        "list_processes",
        "read_process_output",
        "store_secret",
        "delete_secret",
        "tool_search",
        "http_request",
        "browser_interact",
        "telegram_queue_message",
        "execute_approved_action",
        "delegate_task",
        "final_answer",
        "mcp_external_read",
        "completely_unknown_tool",
        "",
    ):
        assert is_tool_read_only(unsafe_name) is False, f"{unsafe_name} must fail closed"

    # Unregistered tool self-declaring seraph_read_only=True must NEVER be trusted.
    fake_self_declared = SimpleNamespace(name="unregistered_ro", seraph_read_only=True)
    assert is_tool_read_only("unregistered_ro", tool=fake_self_declared) is False

    # Registered read-only tool with wrapper disqualification returns False.
    assert is_tool_read_only("read_file", tool=SimpleNamespace(name="read_file", seraph_sensitive_arguments=("x",))) is False
    assert is_tool_read_only("read_file", tool=SimpleNamespace(name="read_file", seraph_source_context={"src": "mcp"})) is False
    assert is_tool_read_only("read_file", tool=SimpleNamespace(name="read_file", seraph_read_only=False)) is False

    # Non-boolean truthy value fails closed.
    monkeypatch.setitem(
        TOOL_METADATA,
        "ro_truthy_test",
        {"description": "bad", "policy_modes": ["safe"], "execution_boundaries": ["local_compute"], "read_only": "yes"},
    )
    assert is_tool_read_only("ro_truthy_test") is False


def test_leading_read_only_batch_runs_concurrently_and_preserves_input_order(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(
        TOOL_METADATA,
        "ro_probe",
        {
            "description": "ro test probe",
            "policy_modes": ["safe", "balanced", "full"],
            "execution_boundaries": ["local_compute"],
            "read_only": True,
        },
    )
    barrier = threading.Barrier(2, timeout=5.0)
    release_first = threading.Event()
    ro_tool = _BarrierReadTool(barrier=barrier, release_second=release_first)
    turn = _FakeTurn()
    executor = StepExecutor(turn, _make_agent([ro_tool]))
    executor._step = 1
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0))

    # Even though "second" completes before "first", emitted ToolOutputs stay in exact input order [c0, c1].
    items = list(
        executor._process_tool_calls(
            _msg_with_calls(
                ("c0", "ro_probe", {"label": "first"}),
                ("c1", "ro_probe", {"label": "second"}),
            ),
            step,
        )
    )
    outputs = [item for item in items if hasattr(item, "observation")]
    assert [(out.id, out.observation) for out in outputs] == [
        ("c0", "read:first"),
        ("c1", "read:second"),
    ]
    assert turn.intents == [(1, 0, "ro_probe"), (1, 1, "ro_probe")]
    assert turn.outcomes == [
        (1, 0, "ro_probe", "succeeded", None),
        (1, 1, "ro_probe", "succeeded", None),
    ]


def test_stops_at_first_non_read_only_call(monkeypatch: pytest.MonkeyPatch):
    """[R1, R2, W1, R3] runs R1||R2 concurrently, then W1, then R3 inline (never hanging on R1||R2 barrier)."""
    monkeypatch.setitem(
        TOOL_METADATA,
        "ro_probe",
        {
            "description": "ro test probe",
            "policy_modes": ["safe", "balanced", "full"],
            "execution_boundaries": ["local_compute"],
            "read_only": True,
        },
    )
    events: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=5.0)

    class _MixedProbe(_BarrierReadTool):
        def forward(self, label: str) -> str:
            if label in {"r1", "r2"}:
                barrier.wait(timeout=5.0)
            with lock:
                events.append(f"ro:{label}")
            return f"read:{label}"

    ro_tool = _MixedProbe()
    mut_tool = _WriteTool(events=events, lock=lock)
    turn = _FakeTurn()
    executor = StepExecutor(turn, _make_agent([ro_tool, mut_tool]))
    executor._step = 1
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0))

    items = list(
        executor._process_tool_calls(
            _msg_with_calls(
                ("c1", "ro_probe", {"label": "r1"}),
                ("c2", "ro_probe", {"label": "r2"}),
                ("c3", "mut_probe", {"label": "w1"}),
                ("c4", "ro_probe", {"label": "r3"}),
            ),
            step,
        )
    )
    outputs = [item for item in items if hasattr(item, "observation")]
    assert [(out.id, out.observation) for out in outputs] == [
        ("c1", "read:r1"),
        ("c2", "read:r2"),
        ("c3", "write:w1"),
        ("c4", "read:r3"),
    ]
    assert set(events[:2]) == {"ro:r1", "ro:r2"}
    assert events[2:] == ["mut:w1", "ro:r3"]


def test_single_read_only_call_runs_inline_without_thread_pool(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(
        TOOL_METADATA,
        "ro_probe",
        {
            "description": "ro test probe",
            "policy_modes": ["safe", "balanced", "full"],
            "execution_boundaries": ["local_compute"],
            "read_only": True,
        },
    )
    thread_ids: list[int] = []
    ro_tool = _BarrierReadTool(thread_ids=thread_ids)
    turn = _FakeTurn()
    executor = StepExecutor(turn, _make_agent([ro_tool]))
    executor._step = 1
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0))

    with patch("src.runtime_plugins.step_executor.ThreadPoolExecutor", side_effect=AssertionError("no pool for 1 call")):
        items = list(executor._process_tool_calls(_msg_with_calls(("c1", "ro_probe", {"label": "solo"})), step))

    assert thread_ids == [threading.get_ident()]
    assert items[-1].observation == "read:solo"


def test_parallel_read_only_deadline_and_error_handling(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(
        TOOL_METADATA,
        "ro_probe",
        {
            "description": "ro test probe",
            "policy_modes": ["safe", "balanced", "full"],
            "execution_boundaries": ["local_compute"],
            "read_only": True,
        },
    )
    # Expired deadline cancels before launching any worker.
    events: list[str] = []
    lock = threading.Lock()
    ro_tool = _BarrierReadTool(events=events, lock=lock)
    expired_turn = _FakeTurn(deadline=datetime.now(timezone.utc) - timedelta(seconds=1))
    executor = StepExecutor(expired_turn, _make_agent([ro_tool]))
    executor._step = 1
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    with pytest.raises(TimeoutError, match="agent_turn_deadline_expired"):
        list(
            executor._process_tool_calls(
                _msg_with_calls(("c1", "ro_probe", {"label": "a"}), ("c2", "ro_probe", {"label": "b"})),
                step,
            )
        )
    assert events == []
    assert [o[3] for o in expired_turn.outcomes] == ["no_effect", "no_effect"]
    assert all(o[4]["skipped_reason"] == SkippedCallReason.DEADLINE_EXPIRED.value for o in expired_turn.outcomes)

    # Error in parallel prefix stops trailing sequential call with no_effect, while recording truthful peer outcome.
    barrier = threading.Barrier(2, timeout=5.0)
    failing_ro = _BarrierReadTool(barrier=barrier, events=events, lock=lock, fail_on="r1")
    mut_tool = _WriteTool(events=events, lock=lock)
    turn2 = _FakeTurn()
    executor2 = StepExecutor(turn2, _make_agent([failing_ro, mut_tool]))
    executor2._step = 1
    step2 = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    with pytest.raises(AgentToolExecutionError) as exc_info:
        list(
            executor2._process_tool_calls(
                _msg_with_calls(
                    ("c1", "ro_probe", {"label": "r1"}),
                    ("c2", "ro_probe", {"label": "r2"}),
                    ("c3", "mut_probe", {"label": "never"}),
                ),
                step2,
            )
        )
    parsed = StructuredToolErrorObservation.model_validate_json(str(exc_info.value))
    assert parsed.error_code is ToolErrorCode.EXECUTION_FAILED
    assert parsed.retryable is True
    assert parsed.recovery_hint
    assert "mut:never" not in events
    assert turn2.outcomes == [
        (1, 0, "ro_probe", "failed", None),
        (1, 1, "ro_probe", "succeeded", None),
        (
            1,
            2,
            "mut_probe",
            "no_effect",
            {"skipped_not_started": True, "skipped_reason": SkippedCallReason.TOOL_ERROR.value},
        ),
    ]


def test_structured_error_observation_redacts_secrets_and_classifies_codes():
    from src.tools.secret_ref_tools import SecretRefResolvingTool

    class _SensitiveTool(Tool):
        name = "store_token"
        description = "Stores a secret."
        inputs = {"secret": {"type": "string", "description": "secret"}}
        output_type = "string"
        seraph_sensitive_arguments = ("secret",)

        def forward(self, secret: str) -> str:
            return "ok"

    turn = _FakeTurn()
    sealed_secret = "ultra-private-sealed-value-7788"
    wrapped = SecretRefResolvingTool(_SensitiveTool())
    with patch("src.tools.sensitive_arguments._derive_key", return_value=b"k" * 32):
        _sealed, refusal = turn.sensitive.seal_calls([(wrapped, "store_token", {"secret": sealed_secret})])[0]
    assert refusal is None
    err_tool = _ErrorTool()
    executor = StepExecutor(turn, _make_agent([err_tool]))

    # Execution failure with sealed secret, sk- token, Bearer token, control chars, and private payload.
    private_payload = f"private-raw-body-{sealed_secret}"
    with pytest.raises(AgentToolExecutionError) as exec_exc:
        executor._invoke("err_probe", {"kind": "other", "payload": private_payload}, child=None)
    obs = StructuredToolErrorObservation.model_validate_json(str(exec_exc.value))
    assert obs.error_code is ToolErrorCode.EXECUTION_FAILED
    assert obs.retryable is True
    assert sealed_secret not in obs.render()
    assert "sk-testsecret9876543210" not in obs.message
    assert "abc.def.ghi" not in obs.message
    assert "\n" not in obs.message and "\t" not in obs.message

    # Argument validation error omits raw payload.
    with pytest.raises(AgentToolCallError) as arg_exc:
        executor._invoke("err_probe", {"wrong_key": private_payload}, child=None)
    arg_obs = StructuredToolErrorObservation.model_validate_json(str(arg_exc.value))
    assert arg_obs.error_code is ToolErrorCode.INVALID_ARGUMENTS
    assert arg_obs.retryable is True
    assert private_payload not in arg_obs.render()

    # Unknown tool.
    with pytest.raises(AgentToolExecutionError) as unk_exc:
        executor._invoke("does_not_exist", {"secret": private_payload}, child=None)
    unk_obs = StructuredToolErrorObservation.model_validate_json(str(unk_exc.value))
    assert unk_obs.error_code is ToolErrorCode.UNKNOWN_TOOL
    assert unk_obs.retryable is False
    assert private_payload not in unk_obs.render()

    # PermissionError / TimeoutError / FileNotFoundError classifications + credential kv redaction.
    with pytest.raises(AgentToolExecutionError) as perm_exc:
        executor._invoke("err_probe", {"kind": "permission", "payload": "x"}, child=None)
    assert StructuredToolErrorObservation.model_validate_json(str(perm_exc.value)).error_code is ToolErrorCode.PERMISSION_DENIED

    with pytest.raises(AgentToolExecutionError) as to_exc:
        executor._invoke("err_probe", {"kind": "timeout", "payload": "x"}, child=None)
    to_obs = StructuredToolErrorObservation.model_validate_json(str(to_exc.value))
    assert to_obs.error_code is ToolErrorCode.TIMEOUT
    assert "tok_super_secret_123456" not in to_obs.render()

    with pytest.raises(AgentToolExecutionError) as nf_exc:
        executor._invoke("err_probe", {"kind": "not_found", "payload": "x"}, child=None)
    nf_obs = StructuredToolErrorObservation.model_validate_json(str(nf_exc.value))
    assert nf_obs.error_code is ToolErrorCode.NOT_FOUND
    assert "raw_key_999888777" not in nf_obs.render()


def test_cache_prefix_digest_flows_into_runtime_metadata_and_rejects_prompt_text():
    valid_digest = hashlib.sha256(b"static-prefix").hexdigest()
    assert _normalize_cache_prefix_digest(valid_digest) == valid_digest
    assert _normalize_cache_prefix_digest("not-a-digest prompt leak") is None
    assert _normalize_cache_prefix_digest(valid_digest.upper()) is None
    assert _normalize_cache_prefix_digest(valid_digest[:-1]) is None
    assert _normalize_cache_prefix_digest(None) is None

    # StepExecutor forwards agent.cache_prefix_digest to model.generate only when set.
    seen_kwargs: list[dict] = []

    class _CapturingModel:
        model_id = "fake"

        def generate(self, messages, stop_sequences=None, tools_to_call_from=None, **kwargs):
            seen_kwargs.append(dict(kwargs))
            return ChatMessage(
                role=MessageRole.ASSISTANT,
                content="",
                tool_calls=[
                    ChatMessageToolCall(
                        id="f1",
                        type="function",
                        function=ChatMessageToolCallFunction(name="final_answer", arguments={"answer": "done"}),
                    )
                ],
            )

    turn = _FakeTurn()
    agent = _make_agent([], model=_CapturingModel())
    agent.cache_prefix_digest = valid_digest
    executor = StepExecutor(turn, agent)
    step = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    list(executor._step_stream(step))
    assert seen_kwargs[0]["cache_prefix_digest"] == valid_digest

    # FallbackLiteLLMModel.generate pops cache_prefix_digest before payload/body construction
    # and forwards it cleanly to the own-server / NEAR TEE completion metadata path.
    captured_own_calls: list[dict] = []
    model = object.__new__(FallbackLiteLLMModel)
    model.model_id = "test-model"
    model.api_base = None
    model.api_key = None
    model.custom_role_conversions = None
    model.flatten_messages_as_text = False
    model._runtime_profile = "default"
    model._runtime_path = "chat_agent"
    model._seraph_max_tokens = 256
    model._seraph_transport_options = {}
    model._fallback_models = ()
    model.kwargs = {}

    fake_ctx = SimpleNamespace(
        allowed_provider_kinds=("own_server",),
        requirements=SimpleNamespace(capabilities=()),
    )

    def _fake_own_completion(**kwargs):
        captured_own_calls.append(kwargs)
        return ChatMessage(role=MessageRole.ASSISTANT, content="ok")

    with (
        patch("src.llm_runtime.assert_runtime_not_revoked"),
        patch("src.llm_runtime.reject_legacy_external_agent_model"),
        patch("src.llm_runtime._near_tee_runtime_controls", return_value=None),
        patch("src.llm_runtime._own_server_runtime_controls", return_value=None),
        patch("src.llm_runtime._openrouter_runtime_controls", return_value={}),
        patch("src.llm_runtime._current_llm_request_id", return_value="req-1108"),
        patch("src.llm_runtime._own_server_completion_sync", side_effect=_fake_own_completion),
    ):
        model.generate(
            [{"role": "user", "content": "hi"}],
            request_context=fake_ctx,
            cache_prefix_digest=valid_digest,
        )
    assert len(captured_own_calls) == 1
    assert captured_own_calls[0]["cache_prefix_digest"] == valid_digest


def test_folded_span_compaction_preserves_prefix_digest_across_turns():
    # With keep_first=2, keep_recent=4, compaction_step=4:
    # len 10..13 align middle_end to 6 (span:2-6); len 14 advances deterministically to 10 (span:2-10).
    base_messages = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i}: " + ("payload " * 40), "id": f"m{i}"}
        for i in range(10)
    ]
    w10 = build_structured_context_window(
        base_messages,
        token_budget=220,
        keep_first=2,
        keep_recent=4,
        use_llm_summary=False,
        compaction_step=4,
    )
    assert len(w10.folded_spans) == 1
    assert w10.prefix_digest
    # Folded summary precedes volatile context graph block.
    block_kinds = [b.kind for b in w10.blocks]
    if ContextBlockKind.CONTEXT_GRAPH in block_kinds:
        assert block_kinds.index(ContextBlockKind.FOLDED_SUMMARY) < block_kinds.index(ContextBlockKind.CONTEXT_GRAPH)

    # Adding 1, 2, 3 more turns (including semantic graph triggers) preserves span_id, summary, and prefix_digest!
    for extra in range(1, 4):
        extended = [
            *base_messages,
            *[
                {
                    "role": "user",
                    "content": f"Goal: new turn {10 + j} Decision: keep prefix stable",
                    "id": f"m{10 + j}",
                }
                for j in range(extra)
            ],
        ]
        wn = build_structured_context_window(
            extended,
            token_budget=220,
            keep_first=2,
            keep_recent=4,
            use_llm_summary=False,
            compaction_step=4,
        )
        assert wn.folded_spans[0].span_id == w10.folded_spans[0].span_id
        assert wn.folded_spans[0].summary == w10.folded_spans[0].summary
        assert wn.prefix_digest == w10.prefix_digest
        assert unfold_span(extended, wn.folded_spans[0].span_id) == base_messages[2:6]

    # At turn 14, compaction advances deterministically by one full chunk (span:2-10).
    extended_14 = [
        *base_messages,
        *[{"role": "user", "content": f"Turn {10 + j}: " + ("payload " * 20), "id": f"m{10 + j}"} for j in range(4)],
    ]
    w14 = build_structured_context_window(
        extended_14,
        token_budget=220,
        keep_first=2,
        keep_recent=4,
        use_llm_summary=False,
        compaction_step=4,
    )
    assert w14.folded_spans[0].start_turn_index == 2
    assert w14.folded_spans[0].end_turn_index == 10
    assert unfold_span(extended_14, w14.folded_spans[0].span_id) == extended_14[2:10]

    # PromptAssembly.cache_prefix_digest stays invariant when folded conversation_history changes.
    a1 = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        additional_context=w10.rendered_text,
    )
    a2 = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        additional_context=w14.rendered_text,
    )
    assert a1.cache_prefix_digest == a2.cache_prefix_digest

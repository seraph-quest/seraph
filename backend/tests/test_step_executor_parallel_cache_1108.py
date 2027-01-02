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

    # The 22 verified zero-write, zero-egress native tools are read_only=True.
    for ro_name in (
        "fill_template",
        "get_goals",
        "get_goal_progress",
        "session_search",
        "unfold_context_span",
        "get_scheduled_jobs",
        "skill_read",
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

    # Mutating, approval-gated, shell, sensitive, stateful, write-locking, egress, MCP, and unknown tools fail closed.
    for unsafe_name in (
        "memory_search",
        "coach_search_records",
        "read_file",
        "preview_workspace_patch",
        "view_soul",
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
    assert is_tool_read_only("fill_template", tool=SimpleNamespace(name="fill_template", seraph_sensitive_arguments=("x",))) is False
    assert is_tool_read_only("fill_template", tool=SimpleNamespace(name="fill_template", seraph_source_context={"src": "mcp"})) is False
    assert is_tool_read_only("fill_template", tool=SimpleNamespace(name="fill_template", seraph_read_only=False)) is False
    assert is_tool_read_only("fill_template", tool=SimpleNamespace(name="fill_template", seraph_read_only="yes")) is False
    assert is_tool_read_only("fill_template", tool=SimpleNamespace(name="fill_template", force_approval=True)) is False

    # __slots__-based wrapper exposing disqualifying attributes is traversed and fails closed.
    class _SlotWrapper:
        __slots__ = ("wrapped_tool",)

        def __init__(self, wrapped_tool):
            self.wrapped_tool = wrapped_tool

    slotted = _SlotWrapper(SimpleNamespace(name="fill_template", force_approval=True))
    assert is_tool_read_only("fill_template", tool=slotted) is False

    # Wrapper chain exceeding max depth (12) fails closed.
    deep: object = SimpleNamespace(name="fill_template")
    for _ in range(13):
        deep = _SlotWrapper(deep)
    assert is_tool_read_only("fill_template", tool=deep) is False

    # Real ApprovalTool(force_approval=True) fails closed.
    from src.tools.approval import ApprovalTool

    class _DummyROTool(Tool):
        name = "fill_template"
        description = "dummy"
        inputs = {"x": {"type": "string", "description": "x"}}
        output_type = "string"

        def forward(self, x: str) -> str:
            return x

    gated = ApprovalTool(_DummyROTool(), force_approval=True)
    assert is_tool_read_only("fill_template", tool=gated) is False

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
    assert _normalize_cache_prefix_digest(valid_digest + "\n") is None
    assert _normalize_cache_prefix_digest(" " + valid_digest) is None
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

    # Verify cache_prefix_digest is stripped BEFORE build_canonical_inference_context payload
    # and invalid digest normalizes to None without altering routing/payload.
    captured_payloads: list[dict] = []

    def _fake_build_ctx(_runtime_path, *, payload, **_kwargs):
        captured_payloads.append(payload)
        return fake_ctx

    with (
        patch("src.llm_runtime.assert_runtime_not_revoked"),
        patch("src.llm_runtime.reject_legacy_external_agent_model"),
        patch("src.llm_runtime._near_tee_runtime_controls", return_value=None),
        patch("src.llm_runtime._own_server_runtime_controls", return_value=None),
        patch("src.llm_runtime._openrouter_runtime_controls", return_value={}),
        patch("src.llm_runtime._current_llm_request_id", return_value="req-1108-strip"),
        patch("src.llm_runtime._own_server_completion_sync", side_effect=_fake_own_completion),
        patch("src.model_fabric.caller_context.is_canonical_inference_route", return_value=True),
        patch("src.model_fabric.caller_context.build_canonical_inference_context", side_effect=_fake_build_ctx),
        patch("src.llm_runtime.get_current_trust_principal", return_value=SimpleNamespace(session_id="s1", job_id="j1")),
    ):
        model.generate(
            [{"role": "user", "content": "hi"}],
            cache_prefix_digest="invalid-prompt-text\n",
        )
    assert len(captured_payloads) == 1
    assert "cache_prefix_digest" not in captured_payloads[0]["options"]
    assert captured_own_calls[-1]["cache_prefix_digest"] is None


def test_parallel_batch_concurrency_cap_and_abort_receipts(monkeypatch: pytest.MonkeyPatch):
    from src.approval.exceptions import ApprovalRequired
    from src.auth.cancellation import RuntimeRevokedError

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

    # 1. Verify MAX_PARALLEL_READ_ONLY_CALLS = 4 concurrency cap across 6 calls.
    cap_lock = threading.Lock()
    active_count = 0
    max_active = 0
    four_active = threading.Event()
    release_all = threading.Event()

    class _CapProbe(Tool):
        name = "ro_probe"
        description = "cap probe"
        inputs = {"label": {"type": "string", "description": "label"}}
        output_type = "string"

        def forward(self, label: str) -> str:
            nonlocal active_count, max_active
            with cap_lock:
                active_count += 1
                max_active = max(max_active, active_count)
                if active_count == 4:
                    four_active.set()
            assert four_active.wait(timeout=5.0)
            release_all.wait(timeout=5.0)
            with cap_lock:
                active_count -= 1
            return f"ok:{label}"

    # Release gate as soon as 4 workers are active simultaneously.
    def _releaser() -> None:
        assert four_active.wait(timeout=5.0)
        release_all.set()

    releaser_thread = threading.Thread(target=_releaser, daemon=True)
    releaser_thread.start()
    turn_cap = _FakeTurn()
    exec_cap = StepExecutor(turn_cap, _make_agent([_CapProbe()]))
    exec_cap._step = 1
    step_cap = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    items_cap = list(
        exec_cap._process_tool_calls(
            _msg_with_calls(*[(f"c{i}", "ro_probe", {"label": f"l{i}"}) for i in range(6)]),
            step_cap,
        )
    )
    releaser_thread.join(timeout=5.0)
    assert max_active == 4
    outputs_cap = [item for item in items_cap if hasattr(item, "observation")]
    assert [o.id for o in outputs_cap] == [f"c{i}" for i in range(6)]
    assert [o[3] for o in turn_cap.outcomes] == ["succeeded"] * 6

    # 2. ApprovalRequired during batch: completed peer recorded succeeded & preserved; in-flight peer recorded unknown.
    peer_done = threading.Event()
    inflight_started = threading.Event()
    release_inflight = threading.Event()

    class _ApprovalBatchProbe(Tool):
        name = "ro_probe"
        description = "approval probe"
        inputs = {"label": {"type": "string", "description": "label"}}
        output_type = "string"

        def forward(self, label: str) -> str:
            if label == "ok":
                peer_done.set()
                return "done:ok"
            if label == "pause":
                assert peer_done.wait(timeout=5.0)
                assert inflight_started.wait(timeout=5.0)
                raise ApprovalRequired(
                    approval_id="apr-batch",
                    tool_name="ro_probe",
                    risk_level="high",
                    summary="Approve",
                    session_id="s-1",
                )
            inflight_started.set()
            assert release_inflight.wait(timeout=5.0)
            return "late"

    turn_apr = _FakeTurn()
    exec_apr = StepExecutor(turn_apr, _make_agent([_ApprovalBatchProbe()]))
    exec_apr._step = 1
    step_apr = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    with pytest.raises(ApprovalRequired):
        list(
            exec_apr._process_tool_calls(
                _msg_with_calls(
                    ("c0", "ro_probe", {"label": "ok"}),
                    ("c1", "ro_probe", {"label": "pause"}),
                    ("c2", "ro_probe", {"label": "inflight"}),
                ),
                step_apr,
            )
        )
    release_inflight.set()
    assert [(o[1], o[3]) for o in turn_apr.outcomes] == [
        (0, "succeeded"),
        (1, "no_effect"),
        (2, "unknown"),
    ]
    assert step_apr.observations == "done:ok"

    # 3. RuntimeRevokedError during batch: completed peer recorded succeeded; in-flight peer recorded unknown.
    peer_done2 = threading.Event()
    inflight_started2 = threading.Event()
    release_inflight2 = threading.Event()

    class _RevokeBatchProbe(Tool):
        name = "ro_probe"
        description = "revoke probe"
        inputs = {"label": {"type": "string", "description": "label"}}
        output_type = "string"

        def forward(self, label: str) -> str:
            if label == "ok":
                peer_done2.set()
                return "done:ok"
            if label == "revoke":
                assert peer_done2.wait(timeout=5.0)
                assert inflight_started2.wait(timeout=5.0)
                raise RuntimeRevokedError("session revoked")
            inflight_started2.set()
            assert release_inflight2.wait(timeout=5.0)
            return "late"

    turn_rev = _FakeTurn()
    exec_rev = StepExecutor(turn_rev, _make_agent([_RevokeBatchProbe()]))
    exec_rev._step = 1
    step_rev = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    with pytest.raises(RuntimeRevokedError):
        list(
            exec_rev._process_tool_calls(
                _msg_with_calls(
                    ("c0", "ro_probe", {"label": "ok"}),
                    ("c1", "ro_probe", {"label": "revoke"}),
                    ("c2", "ro_probe", {"label": "inflight"}),
                ),
                step_rev,
            )
        )
    release_inflight2.set()
    assert [(o[1], o[3]) for o in turn_rev.outcomes] == [
        (0, "succeeded"),
        (1, "unknown"),
        (2, "unknown"),
    ]

    # 4. Mid-batch TimeoutError records "unknown" (never "failed") for started in-flight workers.
    started_a = threading.Event()
    started_b = threading.Event()
    release_timeout = threading.Event()

    class _HangingProbe(Tool):
        name = "ro_probe"
        description = "hanging probe"
        inputs = {"label": {"type": "string", "description": "label"}}
        output_type = "string"

        def forward(self, label: str) -> str:
            if label == "a":
                started_a.set()
            else:
                started_b.set()
            release_timeout.wait(timeout=5.0)
            return f"late:{label}"

    turn_to = _FakeTurn(deadline=datetime.now(timezone.utc) + timedelta(seconds=60))
    exec_to = StepExecutor(turn_to, _make_agent([_HangingProbe()]))
    exec_to._step = 1
    step_to = ActionStep(step_number=1, timing=Timing(start_time=0.0))

    def _wait_after_start(fs, timeout=None, return_when=None):
        del timeout, return_when
        assert started_a.wait(timeout=5.0)
        assert started_b.wait(timeout=5.0)
        return set(), set(fs)

    with (
        patch("src.runtime_plugins.step_executor.wait_futures", side_effect=_wait_after_start),
        pytest.raises(TimeoutError, match="agent_turn_deadline_expired"),
    ):
        list(
            exec_to._process_tool_calls(
                _msg_with_calls(
                    ("c0", "ro_probe", {"label": "a"}),
                    ("c1", "ro_probe", {"label": "b"}),
                ),
                step_to,
            )
        )
    release_timeout.set()
    assert [(o[1], o[3]) for o in turn_to.outcomes] == [(0, "unknown"), (1, "unknown")]

    # 5. executor.submit() raising records no_effect for all reserved unstarted intents.
    turn_sub = _FakeTurn()
    exec_sub = StepExecutor(turn_sub, _make_agent([_BarrierReadTool()]))
    exec_sub._step = 1
    step_sub = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    with (
        patch("src.runtime_plugins.step_executor.ThreadPoolExecutor.submit", side_effect=RuntimeError("pool full")),
        pytest.raises(RuntimeError, match="pool full"),
    ):
        list(
            exec_sub._process_tool_calls(
                _msg_with_calls(
                    ("c0", "ro_probe", {"label": "a"}),
                    ("c1", "ro_probe", {"label": "b"}),
                ),
                step_sub,
            )
        )
    assert [(o[1], o[3]) for o in turn_sub.outcomes] == [(0, "no_effect"), (1, "no_effect")]


def test_parallel_batch_fatal_interrupt_beats_earlier_tool_error_and_worker_deadline_propagates(
    monkeypatch: pytest.MonkeyPatch,
):
    from src.approval.exceptions import ApprovalRequired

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

    # 1. [R0 -> AgentToolExecutionError, R1 -> ApprovalRequired]: ApprovalRequired MUST propagate,
    #    never swallowed by R0's AgentToolExecutionError, while R0 keeps its failed receipt.
    err_raised = threading.Event()

    class _ErrorAndPauseProbe(Tool):
        name = "ro_probe"
        description = "error and pause"
        inputs = {"label": {"type": "string", "description": "label"}}
        output_type = "string"

        def forward(self, label: str) -> str:
            if label == "err":
                err_raised.set()
                raise RuntimeError("ordinary failure")
            assert err_raised.wait(timeout=5.0)
            raise ApprovalRequired(
                approval_id="apr-win",
                tool_name="ro_probe",
                risk_level="high",
                summary="Approve",
                session_id="s-1",
            )

    turn_ap = _FakeTurn()
    exec_ap = StepExecutor(turn_ap, _make_agent([_ErrorAndPauseProbe()]))
    exec_ap._step = 1
    step_ap = ActionStep(step_number=1, timing=Timing(start_time=0.0))
    # Guarantee wait_futures sees R0's failure BEFORE R1's ApprovalRequired via a two-phase hook.
    from concurrent.futures import ALL_COMPLETED, wait as cf_wait
    wait_calls = 0

    def _ordered_wait(fs, timeout=None, return_when=None):
        nonlocal wait_calls
        wait_calls += 1
        ordered = list(fs)
        if wait_calls == 1:
            done, _ = cf_wait(ordered, timeout=timeout or 5.0, return_when=ALL_COMPLETED)
            r0_done = {f for f in done if type(f.exception()).__name__ == "AgentToolExecutionError"}
            assert r0_done
            return r0_done, done - r0_done
        return cf_wait(ordered, timeout=timeout or 5.0, return_when=return_when)

    with (
        patch("src.runtime_plugins.step_executor.wait_futures", side_effect=_ordered_wait),
        pytest.raises(ApprovalRequired) as apr_exc,
    ):
        list(
            exec_ap._process_tool_calls(
                _msg_with_calls(
                    ("c0", "ro_probe", {"label": "err"}),
                    ("c1", "ro_probe", {"label": "pause"}),
                ),
                step_ap,
            )
        )
    assert apr_exc.value.approval_id == "apr-win"
    assert [(o[1], o[3]) for o in turn_ap.outcomes] == [(0, "failed"), (1, "no_effect")]

    # 2. Worker-detected rem <= 0 propagates TimeoutError, records DEADLINE_EXPIRED, and never runs trailing W1.
    events: list[str] = []
    lock = threading.Lock()
    ro_tool = _BarrierReadTool(events=events, lock=lock)
    mut_tool = _WriteTool(events=events, lock=lock)
    turn_wd = _FakeTurn(deadline=datetime.now(timezone.utc) + timedelta(seconds=60))
    exec_wd = StepExecutor(turn_wd, _make_agent([ro_tool, mut_tool]))
    exec_wd._step = 1
    step_wd = ActionStep(step_number=1, timing=Timing(start_time=0.0))

    # First call (pre-submit check on main thread) returns positive headroom;
    # subsequent calls (inside workers before transition to STARTED) return <= 0.
    remaining_values = iter([10.0, 0.0, 0.0, 0.0])

    def _shrinking_deadline():
        return next(remaining_values, 0.0)

    with (
        patch.object(exec_wd, "_remaining_deadline_seconds", side_effect=_shrinking_deadline),
        pytest.raises(TimeoutError, match="agent_turn_deadline_expired"),
    ):
        list(
            exec_wd._process_tool_calls(
                _msg_with_calls(
                    ("c0", "ro_probe", {"label": "a"}),
                    ("c1", "ro_probe", {"label": "b"}),
                    ("c2", "mut_probe", {"label": "never"}),
                ),
                step_wd,
            )
        )
    assert events == []
    # Both reserved parallel intents get DEADLINE_EXPIRED no_effect receipts; trailing W1 is never reserved/run.
    assert [o[3] for o in turn_wd.outcomes] == ["no_effect", "no_effect"]
    assert all(
        o[4]["skipped_reason"] == SkippedCallReason.DEADLINE_EXPIRED.value
        for o in turn_wd.outcomes
    )


def test_structured_error_observation_hardened_redaction():
    turn = _FakeTurn()
    executor = StepExecutor(turn, _make_agent([]))
    secret_hint = "hint " + ("x" * 400) + " github_pat_1234567890abcdef"
    raw_msg = (
        '\x1b[31m\u202e{"api_key": "raw_json_secret_99"}\x1b[0m '
        "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c "
        "gcp=AIzaSyDummyKeyValue1234567890 "
        "aws=AKIAIOSFODNN7EXAMPLE "
        "https://api.telegram.org/bot123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11/sendMessage"
    )
    obs = executor._build_error_observation(
        "tool\x1b[31m\u202e_api_key=name_secret_42",
        error_code=ToolErrorCode.EXECUTION_FAILED,
        retryable=True,
        message=raw_msg,
        recovery_hint=secret_hint,
    )
    rendered = obs.render()
    for forbidden in (
        "\x1b",
        "\u202e",
        "raw_json_secret_99",
        "eyJhbGciOiJIUzI1NiJ9",
        "AIzaSyDummyKeyValue1234567890",
        "AKIAIOSFODNN7EXAMPLE",
        "ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        "name_secret_42",
        "github_pat_1234567890abcdef",
    ):
        assert forbidden not in rendered, f"leaked {forbidden!r} in {rendered!r}"
    assert len(obs.recovery_hint) <= 240


def test_folded_span_compaction_preserves_prefix_digest_across_turns():
    # With keep_first=2, keep_recent=4, compaction_step=4:
    # len 10..13 align middle_end to 6 (span:2-6); len 14 advances deterministically to 10 (span:2-10).
    base_messages = [
        {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": (
                "Goal: preserve folded prefix stability. "
                if i == 0
                else "Decision: keep compaction deterministic. "
                if i == 1
                else f"Turn {i}: " + ("payload " * 40)
            ),
            "id": f"m{i}",
        }
        for i in range(10)
    ]
    w10 = build_structured_context_window(
        base_messages,
        token_budget=600,
        keep_first=2,
        keep_recent=4,
        use_llm_summary=False,
        compaction_step=4,
    )
    assert len(w10.folded_spans) == 1
    assert w10.prefix_digest
    # Folded summary unconditionally precedes volatile context graph block.
    block_kinds = [b.kind for b in w10.blocks]
    assert ContextBlockKind.CONTEXT_GRAPH in block_kinds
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
            token_budget=600,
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
        token_budget=600,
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

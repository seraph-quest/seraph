"""The Cordis-driven step executor for chat turns (#1108).

One ``StepExecutor`` drives one Cordis turn's loop (a chat, onboarding or
delegated child turn): every step boundary, model step, tool step, approval
pause, cancellation and settlement decision goes through the turn
(``CordisTurn``) and its reviewed ``agent-loop.startTurn`` sequencer. smolagents'
own loop (``MultiStepAgent.run``, ``_run_stream``, ``_step_stream``,
``process_tool_calls``, ``execute_tool_call``, ``__call__`` and the max-steps
handler) is never called on the Cordis route.

The agent object the factories build stays the bundle of what a turn uses:
its prompt templates and instructions, its memory (and smolagents' memory
serialization, so the model sees exactly the messages it saw before), its
model owner (``model.generate`` with native tool calling, governed route,
broker and ledger) and its wrapped tool stack (approval, audit, secret refs).

The loop reproduces the observable behaviour of smolagents 1.26.0 that the
legacy-vs-Cordis parity suites pin, including the parts that look odd:

* A step with two or more calls runs them in call order, each in a copy of the
  context taken before the first runs. After a pause (``ApprovalRequired`` or
  ``ClarificationRequired``), revocation, ordinary tool error, or a final
  answer given beside other calls, no later call of the step runs (#1561):
  unstarted runnable calls receive ``no_effect`` receipts, and completed
  non-final calls remain recorded in ``memory_step`` (and in the turn's
  approval resume summary) so retries do not repeat them.
* Memory records calls and observations sorted by call id; duplicate ids
  collapse to one execution (both ``ToolCall`` objects are still yielded).
* The stream yields the step's ``ActionStep`` even when the step raises, and
  after the max-steps final call it yields the last ``ActionStep`` again.
* The max-steps final call turns a model error into the text "Error in
  generating final LLM output: ..." (today's behaviour, kept).

Budget-free: no cost, token or time limit is added. The bounds are the
existing ones: the preset's ``max_steps``, ``MAX_TOOL_CALLS`` per step,
``MAX_CHILDREN`` per turn and the turn's existing chat-timeout deadline.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait as wait_futures
from contextvars import Context, copy_context
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import logging
import re
import threading
import time
from typing import Any, cast

from pydantic import BaseModel

# smolagents ships no type information (no py.typed); each import is ignored for exactly that code,
# as the other smolagents importers carry it as baseline errors (#1517 ratchet, this module's baseline is 0).
from smolagents.agent_types import AgentAudio, AgentImage, handle_agent_output_types  # type: ignore[import-untyped]
from smolagents.memory import (  # type: ignore[import-untyped]
    ActionStep, FinalAnswerStep, SystemPromptStep, TaskStep, Timing, ToolCall)
from smolagents.models import ChatMessage, MessageRole, parse_json_if_needed  # type: ignore[import-untyped]
from smolagents.monitoring import LogLevel  # type: ignore[import-untyped]
from smolagents.tools import validate_tool_arguments  # type: ignore[import-untyped]
from smolagents.utils import (  # type: ignore[import-untyped]
    AgentError, AgentExecutionError, AgentGenerationError, AgentMaxStepsError, AgentParsingError,
    AgentToolCallError, AgentToolExecutionError)

# smolagents.agents is reached only through Seraph's agent module (tests/test_agent_control_flow_propagation.py).
from src.agent.tool_calling_agent import ActionOutput, RunResult, ToolOutput, populate_template
from src.audit.formatting import sanitize_inline_secrets
from src.native_tools.registry import is_tool_read_only
from src.tools.policy import get_tool_approval_behavior
from src.utils.clock import get_clock

STOP_SEQUENCES = ("Observation:", "Calling tools:")
MAX_PARALLEL_READ_ONLY_CALLS = 4
_MAX_ERROR_MESSAGE_CHARS = 240
_MAX_RECOVERY_HINT_CHARS = 240
_HEX_DIGITS = frozenset("0123456789abcdef")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL_CHAR_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]"
)
_CREDENTIAL_KV_RE = re.compile(
    r"(?i)(['\"]?)(?<![A-Za-z0-9])(api[_-]?key|token|secret|password|passwd|passphrase|credential|authorization|cookie)\1"
    r"\s*([:=])\s*(?:'[^']*'|\"[^\"]*\"|[^\s,;}\]]+)"
)
_EXTRA_TOKEN_RE = re.compile(
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"
    r"|AIza[0-9A-Za-z_-]{16,}"
    r"|github_pat_[A-Za-z0-9_]{12,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|(?<=/bot)\d{5,}:[A-Za-z0-9_-]{16,}(?=/|$)"
)
logger = logging.getLogger(__name__)


class _ParallelCallState(StrEnum):
    PENDING = "pending"
    STARTED = "started"
    CANCELLED = "cancelled"


class _SkippedBeforeStart:
    """Sentinel returned when a worker loses the start/cancel transition or sees cancellation before invoke."""


_SKIPPED_BEFORE_START = _SkippedBeforeStart()


class SkippedCallReason(StrEnum):
    APPROVAL_OR_CLARIFICATION_PAUSE = "approval_or_clarification_pause"
    FINAL_ANSWER_WITH_OTHER_CALLS = "final_answer_with_other_calls"
    TOOL_ERROR = "tool_error"
    STREAM_ABORTED = "stream_aborted"
    DEADLINE_EXPIRED = "deadline_expired"


class ToolErrorCode(StrEnum):
    """Typed error categories for structured self-recovering tool observations."""

    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENTS = "invalid_arguments"
    PERMISSION_DENIED = "permission_denied"
    TIMEOUT = "timeout"
    NOT_FOUND = "not_found"
    DELEGATION_FAILED = "delegation_failed"
    EXECUTION_FAILED = "execution_failed"


class StructuredToolErrorObservation(BaseModel):
    """Safe, structured tool error observation emitted back to the model."""

    error_code: ToolErrorCode
    tool_name: str
    retryable: bool
    message: str
    recovery_hint: str

    def render(self) -> str:
        return json.dumps(
            {
                "error_code": self.error_code.value,
                "tool_name": self.tool_name,
                "retryable": self.retryable,
                "message": self.message,
                "recovery_hint": self.recovery_hint,
            },
            sort_keys=True,
            ensure_ascii=False,
        )


def _strip_control_chars(text: str) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    cleaned = _CONTROL_CHAR_RE.sub(" ", cleaned)
    return cleaned.strip()


def _cap_text(text: str, limit: int) -> str:
    if len(text) > limit:
        return text[: max(1, limit - 3)].rstrip() + "..."
    return text


def _classify_tool_error(exc: BaseException, *, is_managed_agent: bool = False) -> tuple[ToolErrorCode, bool, str]:
    if isinstance(exc, (ValueError, TypeError)):
        return (
            ToolErrorCode.INVALID_ARGUMENTS,
            True,
            "Check required argument names and types for this tool and retry.",
        )
    if isinstance(exc, PermissionError):
        return (
            ToolErrorCode.PERMISSION_DENIED,
            False,
            "This action is not permitted under the current policy or scope; use a permitted alternative.",
        )
    if isinstance(exc, TimeoutError):
        return (
            ToolErrorCode.TIMEOUT,
            True,
            "The tool call timed out; retry with a narrower request or report the timeout.",
        )
    if isinstance(exc, FileNotFoundError):
        return (
            ToolErrorCode.NOT_FOUND,
            False,
            "The requested resource was not found; verify the identifier or path before retrying.",
        )
    if is_managed_agent:
        return (
            ToolErrorCode.DELEGATION_FAILED,
            True,
            "Retry the specialist request with clearer scope or choose another specialist.",
        )
    return (
        ToolErrorCode.EXECUTION_FAILED,
        True,
        "Inspect the error code and adjust arguments or choose another tool.",
    )


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def supported(agent) -> bool:
    """Only Seraph's interrupt-aware agent, without smolagents features the executor does not run."""
    from src.agent.tool_calling_agent import ToolCallingAgent
    # Exactly Seraph's class: a subclass overriding a loop method would otherwise be bypassed silently.
    return (type(agent) is ToolCallingAgent and getattr(agent, "planning_interval", None) is None
            and not getattr(agent, "stream_outputs", False) and not getattr(agent, "final_answer_checks", None)
            and not getattr(agent, "provide_run_summary", False) and not getattr(agent, "return_full_result", False)
            and getattr(agent, "python_executor", None) is None)


class StepExecutor:
    """Drives one Cordis turn's loop over one agent; ``run`` has ``agent.run``'s shape."""

    def __init__(self, turn, agent):
        from .agent_turns import TurnBlocked
        if not supported(agent):
            raise TurnBlocked("agent_turn_agent_unsupported")
        self.turn, self.agent = turn, agent
        self._step = 0
        self._call = 0
        # #1096: the turn tree's sealed values, and this step's refusals keyed by the identity of
        # the sealed argument objects (held in ``_sealed`` so the ids stay unique for the step).
        self.sensitive = turn.sensitive
        self._refusals: dict[int, str] = {}
        self._sealed: list[Any] = []
        self._last_call_executed: bool = False

    # -------------------------------------------------------- entry

    def run(self, task: str, stream: bool = False, reset: bool = True, images=None,
            additional_args: dict | None = None, max_steps: int | None = None):
        agent = self.agent
        max_steps = max_steps or agent.max_steps
        agent.task = task
        agent.interrupt_switch = False
        if additional_args:
            agent.state.update(additional_args)
            agent.task += f"""
You have been provided with these additional arguments, that you can access directly using the keys as variables:
{str(additional_args)}."""
        agent.memory.system_prompt = SystemPromptStep(system_prompt=agent.system_prompt)
        if reset:
            agent.memory.reset()
            agent.monitor.reset()
        agent.logger.log_task(
            content=agent.task.strip(),
            subtitle=f"{type(agent.model).__name__} - {(agent.model.model_id if hasattr(agent.model, 'model_id') else '')}",
            level=LogLevel.INFO, title=agent.name if hasattr(agent, "name") else None)
        agent.memory.steps.append(TaskStep(task=agent.task, task_images=images))
        if stream:
            return self._run_stream(agent.task, max_steps, images)
        steps = list(self._run_stream(agent.task, max_steps, images))
        assert isinstance(steps[-1], FinalAnswerStep)
        return steps[-1].output

    def surface(self) -> str:
        """The turn's tool surface (names, schemas, descriptions), instructions (which carry the
        onboarding URL allowlist) and temperature: pinned at step 1, compared after."""
        agent = self.agent
        return _sha(json.dumps([sorted(
            [name, str(getattr(tool, "description", "")), getattr(tool, "inputs", {}),
             str(getattr(tool, "output_type", ""))] for name, tool in {**agent.tools, **agent.managed_agents}.items()),
            _sha(str(getattr(agent, "instructions", "") or "")), str(getattr(agent.model, "temperature", None))],
            sort_keys=True, default=str))

    # -------------------------------------------------------- the loop

    def _finalize(self, memory_step) -> None:
        if not isinstance(memory_step, FinalAnswerStep):
            memory_step.timing.end_time = time.time()
        self.agent.step_callbacks.callback(memory_step, agent=self.agent)

    def _run_stream(self, task: str, max_steps: int, images):
        agent = self.agent
        agent.step_number = 1
        returned_final_answer = False
        final_answer = None
        action_step = None
        while not returned_final_answer and agent.step_number <= max_steps:
            if agent.interrupt_switch:
                raise AgentError("Agent interrupted.", agent.logger)
            bound_before = self.sensitive.bound_count()
            action_step = ActionStep(step_number=agent.step_number, timing=Timing(start_time=time.time()),
                                     observations_images=images)
            agent.logger.log_rule(f"Step {agent.step_number}", level=LogLevel.INFO)
            try:
                for output in self._step_stream(action_step):
                    yield output
                    if isinstance(output, ActionOutput) and output.is_final_answer:
                        final_answer = output.output
                        agent.logger.log(f"Final answer: {final_answer}", level=LogLevel.INFO)
                        returned_final_answer = True
                        action_step.is_final_answer = True
            except AgentGenerationError:
                # Not a model mistake: the loop stops.
                raise
            except AgentError as error:
                # A model mistake (parse, tool or call error) is an observation; the loop goes on.
                action_step.error = error
            finally:
                # #1096: the step (observations, errors, calls) carries no sealed value before it is
                # recorded, framed or replayed; a newly sealed value leaves the stored ingress at once.
                self.sensitive.scrub_step(action_step)
                if self.sensitive.bound_count() != bound_before:
                    self._scrub_transcript()
                self._finalize(action_step)
                agent.memory.steps.append(action_step)
                yield action_step
                agent.step_number += 1
        if not returned_final_answer and agent.step_number == max_steps + 1:
            final_answer = self._max_steps_reached(task)
            yield action_step
        final_answer_step = FinalAnswerStep(handle_agent_output_types(final_answer))
        self._finalize(final_answer_step)
        yield final_answer_step

    def _generate_kwargs(self) -> dict[str, Any]:
        digest = getattr(self.agent, "cache_prefix_digest", None)
        if isinstance(digest, str) and len(digest) == 64 and all(ch in _HEX_DIGITS for ch in digest):
            return {"cache_prefix_digest": digest}
        return {}

    def _redact_error_text(self, text: str, *, limit: int = _MAX_ERROR_MESSAGE_CHARS) -> str:
        scrubbed = self.sensitive.scrub_text(text)
        scrubbed = sanitize_inline_secrets(scrubbed)
        scrubbed = _EXTRA_TOKEN_RE.sub("[redacted]", scrubbed)
        scrubbed = _CREDENTIAL_KV_RE.sub(r"\1\2\1\3[redacted]", scrubbed)
        cleaned = _strip_control_chars(scrubbed)
        return _cap_text(cleaned, limit)

    def _build_error_observation(
        self,
        tool_name: str,
        *,
        error_code: ToolErrorCode,
        retryable: bool,
        message: str,
        recovery_hint: str,
    ) -> StructuredToolErrorObservation:
        safe_tool = self._redact_error_text(str(tool_name), limit=80) or "unknown"
        safe_message = self._redact_error_text(message, limit=_MAX_ERROR_MESSAGE_CHARS) or error_code.value
        safe_hint = self._redact_error_text(recovery_hint, limit=_MAX_RECOVERY_HINT_CHARS)
        return StructuredToolErrorObservation(
            error_code=error_code,
            tool_name=safe_tool,
            retryable=retryable,
            message=safe_message,
            recovery_hint=safe_hint,
        )

    def _remaining_deadline_seconds(self) -> float | None:
        deadline = getattr(self.turn, "deadline", None)
        if not isinstance(deadline, datetime):
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        now = get_clock().now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return (deadline - now).total_seconds()

    def _is_parallel_read_only_eligible(self, tool_call: ToolCall) -> bool:
        from src.tools.sensitive_arguments import static_refusal

        tool_name = tool_call.name
        agent = self.agent
        if tool_name in {"final_answer", "delegate_task"} or tool_name in agent.managed_agents:
            return False
        target = agent.tools.get(tool_name)
        if target is None:
            return False
        if (
            self._refusals.get(id(tool_call.arguments)) is not None
            or static_refusal(target) is not None
        ):
            return False
        if get_tool_approval_behavior(tool_name, is_mcp=tool_name.startswith("mcp_")) == "always":
            return False
        return is_tool_read_only(tool_name, tool=target)

    def _split_leading_read_only_prefix(
        self,
        queued: list[tuple[Context, ToolCall]],
    ) -> tuple[list[tuple[Context, ToolCall]], list[tuple[Context, ToolCall]]]:
        split_at = 0
        for _context, tool_call in queued:
            if not self._is_parallel_read_only_eligible(tool_call):
                break
            split_at += 1
        return queued[:split_at], queued[split_at:]

    def _format_tool_output(self, tool_call: ToolCall, result: Any) -> ToolOutput:
        agent = self.agent
        if type(result) in (AgentImage, AgentAudio):
            observation_name = "image.png" if type(result) is AgentImage else "audio.mp3"
            agent.state[observation_name] = result
            observation = f"Stored '{observation_name}' in memory."
        else:
            observation = str(result).strip()
        agent.logger.log(f"Observations: {observation.replace('[', '|')}", level=LogLevel.INFO)
        return ToolOutput(
            id=tool_call.id,
            output=result,
            is_final_answer=tool_call.name == "final_answer",
            observation=observation,
            tool_call=tool_call,
        )

    def _execute_parallel_read_only_prefix(
        self,
        prefix: list[tuple[Context, ToolCall]],
    ) -> tuple[list[tuple[ToolCall, ToolOutput | None, BaseException | None]], BaseException | None]:
        """Run a leading contiguous read-only batch concurrently, returning results in exact input order.

        Call indices and ``tool_intent`` receipts are reserved sequentially on the
        calling thread before workers start. All ``turn`` calls, ``agent.state``
        writes, and ``tool_outcome`` receipts stay on the calling thread.

        Each call transitions ``PENDING -> STARTED | CANCELLED`` under a per-call
        lock before invoking the tool, so ``no_effect`` is recorded only when a
        call is proven never to have started. Because Python cannot preempt hung
        synchronous worker threads, aborting on deadline expiry, interrupt, or
        revocation exits via ``shutdown(wait=False, cancel_futures=True)`` and
        records ``outcome="unknown"`` for any worker that already entered
        ``STARTED`` and has not yet returned.
        """
        from src.agent.tool_calling_agent import control_flow_interrupt, runtime_revocation
        from src.tools.sensitive_arguments import active_binding

        turn, agent = self.turn, self.agent
        turn.run_sync(turn.check_live())

        reserved: list[tuple[int, int, Context, ToolCall]] = []
        for context, tool_call in prefix:
            step_index, call_index = self._step, self._call
            self._call += 1
            turn.run_sync(
                turn.tool_intent(step_index=step_index, call_index=call_index, tool_name=tool_call.name)
            )
            reserved.append((step_index, call_index, context, tool_call))

        def _record_outcome_safe(
            step_index: int,
            call_index: int,
            tool_name: str,
            outcome: str,
            details: dict[str, Any] | None = None,
        ) -> None:
            try:
                turn.run_sync(
                    turn.tool_outcome(
                        step_index=step_index,
                        call_index=call_index,
                        tool_name=tool_name,
                        outcome=outcome,
                        details=details,
                    )
                )
            except Exception:
                logger.warning(
                    "Turn %s could not record %s receipt for %s:%s (%s)",
                    turn.job_id, outcome, step_index, call_index, tool_name, exc_info=True,
                )

        deadline_seconds = self._remaining_deadline_seconds()
        if deadline_seconds is not None and deadline_seconds <= 0:
            for step_index, call_index, _context, tool_call in reserved:
                _record_outcome_safe(
                    step_index,
                    call_index,
                    tool_call.name,
                    "no_effect",
                    {
                        "skipped_not_started": True,
                        "skipped_reason": SkippedCallReason.DEADLINE_EXPIRED.value,
                    },
                )
            return [], TimeoutError("agent_turn_deadline_expired")

        call_locks = [threading.Lock() for _ in reserved]
        call_states = [_ParallelCallState.PENDING for _ in reserved]
        abort_event = threading.Event()
        deadline_hit = threading.Event()
        sensitive = self.sensitive

        def _cancel_pending(idx: int) -> bool:
            with call_locks[idx]:
                if call_states[idx] is _ParallelCallState.PENDING:
                    call_states[idx] = _ParallelCallState.CANCELLED
                    return True
                return False

        def _worker(idx: int, ctx: Context, tc: ToolCall) -> Any:
            with call_locks[idx]:
                if call_states[idx] is not _ParallelCallState.PENDING:
                    return _SKIPPED_BEFORE_START
                rem = self._remaining_deadline_seconds()
                if rem is not None and rem <= 0:
                    deadline_hit.set()
                    abort_event.set()
                    call_states[idx] = _ParallelCallState.CANCELLED
                    return _SKIPPED_BEFORE_START
                if abort_event.is_set():
                    call_states[idx] = _ParallelCallState.CANCELLED
                    return _SKIPPED_BEFORE_START
                call_states[idx] = _ParallelCallState.STARTED
            tool_arguments = tc.arguments or {}
            agent.logger.log(
                f"Calling tool: '{tc.name}' with arguments: {tool_arguments}", level=LogLevel.INFO
            )

            def _run_in_ctx() -> Any:
                with active_binding(sensitive):
                    return self._call_tool(tc.name, tool_arguments)

            return ctx.run(_run_in_ctx)

        max_workers = max(1, min(len(reserved), MAX_PARALLEL_READ_ONLY_CALLS))
        executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="seraph-ro-tool",
        )
        futures: list[Future[Any]] = []
        future_to_index: dict[Future[Any], int] = {}
        results: list[tuple[Any, BaseException | None, bool]] = [(None, None, False)] * len(reserved)
        fatal_error: BaseException | None = None
        all_done = False

        try:
            for idx, (_step_index, _call_index, context, tool_call) in enumerate(reserved):
                try:
                    fut = executor.submit(_worker, idx, context, tool_call)
                except BaseException as exc:  # noqa: BLE001 - clean up unstarted intents and re-raise
                    abort_event.set()
                    fatal_error = exc
                    for j in range(idx, len(reserved)):
                        _cancel_pending(j)
                    for prev_idx, prev_fut in enumerate(futures):
                        if prev_fut.cancel():
                            _cancel_pending(prev_idx)
                    break
                futures.append(fut)
                future_to_index[fut] = idx

            if fatal_error is None:
                pending: set[Future[Any]] = set(futures)
                deadline_at = (
                    get_clock().monotonic() + deadline_seconds
                    if deadline_seconds is not None
                    else None
                )
                while pending:
                    if deadline_at is not None:
                        remaining = deadline_at - get_clock().monotonic()
                        if remaining <= 0:
                            abort_event.set()
                            fatal_error = TimeoutError("agent_turn_deadline_expired")
                            for fut in pending:
                                fut.cancel()
                                _cancel_pending(future_to_index[fut])
                            break
                        done, pending = wait_futures(pending, timeout=remaining, return_when=FIRST_COMPLETED)
                        if not done:
                            abort_event.set()
                            fatal_error = TimeoutError("agent_turn_deadline_expired")
                            for fut in pending:
                                fut.cancel()
                                _cancel_pending(future_to_index[fut])
                            break
                    else:
                        done, pending = wait_futures(pending, return_when=FIRST_COMPLETED)

                    for fut in done:
                        idx = future_to_index[fut]
                        try:
                            value = fut.result()
                            if value is _SKIPPED_BEFORE_START:
                                results[idx] = (_SKIPPED_BEFORE_START, None, False)
                                if deadline_hit.is_set() and fatal_error is None:
                                    fatal_error = TimeoutError("agent_turn_deadline_expired")
                                    for other in pending:
                                        other.cancel()
                                        _cancel_pending(future_to_index[other])
                            else:
                                results[idx] = (value, None, True)
                        except BaseException as exc:  # noqa: BLE001 - classified below
                            results[idx] = (None, exc, True)
                            if (
                                control_flow_interrupt(exc) is not None
                                or runtime_revocation(exc) is not None
                                or not isinstance(exc, AgentError)
                            ):
                                abort_event.set()
                                fatal_error = exc if fatal_error is None else fatal_error
                                for other in pending:
                                    other.cancel()
                                    _cancel_pending(future_to_index[other])
                    if fatal_error is not None:
                        break
                else:
                    all_done = True
        finally:
            executor.shutdown(wait=all_done, cancel_futures=not all_done)

        is_fatal_non_interrupt = (
            fatal_error is not None
            and not isinstance(fatal_error, AgentError)
            and control_flow_interrupt(fatal_error) is None
            and not isinstance(fatal_error, TimeoutError)
        )
        outcomes_recorded: list[tuple[ToolCall, ToolOutput | None, BaseException | None]] = []
        first_error: BaseException | None = None

        # First pass: record truthful receipts for every reserved call in input order.
        for idx, (step_index, call_index, _context, tool_call) in enumerate(reserved):
            value, item_exc, completed = results[idx]
            if completed and item_exc is None:
                # Always record succeeded for completed peers, even when another peer revoked/paused.
                _record_outcome_safe(step_index, call_index, tool_call.name, "succeeded")
            elif completed and item_exc is not None:
                if control_flow_interrupt(item_exc) is not None:
                    _record_outcome_safe(step_index, call_index, tool_call.name, "no_effect")
                elif isinstance(item_exc, AgentError):
                    _record_outcome_safe(step_index, call_index, tool_call.name, "failed")
                else:
                    _record_outcome_safe(
                        step_index,
                        call_index,
                        tool_call.name,
                        "unknown",
                        {"in_flight_error": type(item_exc).__name__},
                    )
            else:
                with call_locks[idx]:
                    state = call_states[idx]
                if state is _ParallelCallState.CANCELLED:
                    reason = (
                        SkippedCallReason.DEADLINE_EXPIRED
                        if isinstance(fatal_error, TimeoutError)
                        else SkippedCallReason.APPROVAL_OR_CLARIFICATION_PAUSE
                        if fatal_error is not None and control_flow_interrupt(fatal_error) is not None
                        else SkippedCallReason.STREAM_ABORTED
                    )
                    _record_outcome_safe(
                        step_index,
                        call_index,
                        tool_call.name,
                        "no_effect",
                        {"skipped_not_started": True, "skipped_reason": reason.value},
                    )
                else:
                    # Transitioned to STARTED and still running on abort/timeout/interrupt: never "failed".
                    abort_reason = (
                        SkippedCallReason.DEADLINE_EXPIRED.value
                        if isinstance(fatal_error, TimeoutError)
                        else SkippedCallReason.APPROVAL_OR_CLARIFICATION_PAUSE.value
                        if fatal_error is not None and control_flow_interrupt(fatal_error) is not None
                        else type(fatal_error).__name__ if fatal_error is not None else "unknown"
                    )
                    _record_outcome_safe(
                        step_index,
                        call_index,
                        tool_call.name,
                        "unknown",
                        {"in_flight_at_abort": True, "abort_reason": abort_reason},
                    )

        # Second pass: build emitted outputs in exact input order, preserving completed peers
        # before raising AgentError or control-flow interrupts so resume context stays accurate.
        if not is_fatal_non_interrupt:
            for idx, (_step_index, _call_index, _context, tool_call) in enumerate(reserved):
                value, item_exc, completed = results[idx]
                if completed and item_exc is None:
                    tool_output = self._format_tool_output(tool_call, value)
                    outcomes_recorded.append((tool_call, tool_output, None))
            if fatal_error is None:
                for idx, (_step_index, _call_index, _context, tool_call) in enumerate(reserved):
                    _value, item_exc, completed = results[idx]
                    if completed and item_exc is not None:
                        if first_error is None:
                            first_error = item_exc
                            outcomes_recorded.append((tool_call, None, item_exc))
                            break

        return outcomes_recorded, (fatal_error if fatal_error is not None else first_error)

    def _step_stream(self, memory_step: ActionStep):
        """One step: boundary checks, one model call, the sequencer's decision, then the tool step."""
        turn, agent = self.turn, self.agent
        self._step, self._call = memory_step.step_number, 0
        # #1096: nothing a call sealed reaches the model again (task, prompt, earlier steps).
        self.sensitive.scrub_agent(agent)
        turn.run_sync(turn.check_live())
        # Pinned at the first step and compared at every later one.
        turn.run_sync(turn.pin_surface(self.surface()))
        try:
            input_messages = agent.write_memory_to_messages().copy()
            memory_step.model_input_messages = input_messages
            try:
                chat_message = agent.model.generate(
                    input_messages,
                    stop_sequences=list(STOP_SEQUENCES),
                    tools_to_call_from=agent.tools_and_managed_agents,
                    **self._generate_kwargs(),
                )
                agent.logger.log_markdown(content=str(chat_message.content or chat_message.raw or ""),
                                          title="Output message of the LLM:", level=LogLevel.DEBUG)
                memory_step.model_output_message = chat_message
                memory_step.model_output = chat_message.content
                memory_step.token_usage = chat_message.token_usage
            except Exception as e:
                raise AgentGenerationError(f"Error while generating output:\n{e}", agent.logger) from e
            if chat_message.tool_calls is None or len(chat_message.tool_calls) == 0:
                try:
                    chat_message = agent.model.parse_tool_calls(chat_message)
                except Exception as e:
                    raise AgentParsingError(f"Error while parsing tool call from model output: {e}", agent.logger)
            else:
                for tool_call in chat_message.tool_calls:
                    tool_call.function.arguments = parse_json_if_needed(tool_call.function.arguments)
            final_answer, got_final_answer = None, False
            tool_step = self._process_tool_calls(chat_message, memory_step)
            try:
                for output in tool_step:
                    yield output
                    if isinstance(output, ToolOutput) and output.is_final_answer:
                        if len(chat_message.tool_calls) > 1:
                            raise AgentExecutionError(
                                "If you want to return an answer, please do not perform any other tool calls than "
                                "the final answer tool call!", agent.logger)
                        if got_final_answer:
                            raise AgentToolExecutionError(
                                "You returned multiple final answers. Please return only one single final answer!",
                                agent.logger)
                        final_answer = output.output
                        got_final_answer = True
                        if isinstance(final_answer, str) and final_answer in agent.state.keys():
                            final_answer = agent.state[final_answer]
            finally:
                # Closing the tool step records completed observations and marks unstarted calls as no_effect.
                tool_step.close()
            yield ActionOutput(output=final_answer, is_final_answer=got_final_answer)
        except AgentParsingError as exc:
            # A reply without a parsable tool call is an observation; the loop continues.
            output = memory_step.model_output or ""
            turn.run_sync(turn.decide("parse_error", step_index=memory_step.step_number, output_digest=_sha(output)))
            # Its error text and the model output it quotes carry no bound value (#1096).
            self.sensitive.scrub_exception(exc)
            self.sensitive.scrub_step(memory_step)
            raise
        except BaseException as exc:
            self.sensitive.scrub_exception(exc)
            raise

    def _seal(self, chat_message: ChatMessage, memory_step: ActionStep) -> None:
        """#1096 choke point: seal the sensitive argument values of every call of the step before
        anything logs, digests, frames, remembers or executes them, and before any tool wrapper
        sees them. Every call is sealed first, then every call is re-scrubbed with the values the
        whole step sealed, so an earlier call cannot carry a value a later call seals."""
        agent = self.agent
        available = {**agent.tools, **agent.managed_agents}
        calls = list(chat_message.tool_calls or [])
        results = self.sensitive.seal_calls([(available.get(item.function.name), item.function.name,
                                              item.function.arguments) for item in calls])
        self._refusals, self._sealed = {}, []
        for item, (sealed, refusal) in zip(calls, results):
            item.function.arguments = sealed
            self._sealed.append(sealed)
            if refusal is not None:
                self._refusals[id(sealed)] = refusal
        # Same-step echoes: the model's own text and raw provider payload. The sealed argument
        # objects stay as they are: the refusals above are keyed by their identity.
        self.sensitive.scrub_message(chat_message, tool_calls=False)
        if isinstance(memory_step.model_output, str):
            memory_step.model_output = self.sensitive.scrub_text(memory_step.model_output)
        if memory_step.model_output_message is not None and memory_step.model_output_message is not chat_message:
            self.sensitive.scrub_message(memory_step.model_output_message, tool_calls=False)

    def _scrub_transcript(self) -> None:
        try:
            self.turn.run_sync(self.turn.scrub_transcript())
        except Exception:
            # Settlement scrubs the same rows again inside its own transaction.
            import logging
            logging.getLogger(__name__).warning("Turn %s could not scrub its ingress row yet", self.turn.job_id)

    def _process_tool_calls(self, chat_message: ChatMessage, memory_step: ActionStep):
        from .agent_turns import MAX_TOOL_CALLS
        from .dispatch import _digest
        turn, agent = self.turn, self.agent
        self._seal(chat_message, memory_step)
        calls = list(chat_message.tool_calls or [])
        only_final = [item.function.name for item in calls] == ["final_answer"]
        output_digest = _digest([[item.function.name, item.function.arguments] for item in calls]
                                + [str(chat_message.content or "")])
        if len(calls) > MAX_TOOL_CALLS:
            # Over the per-step bound: nothing runs, and the model sees why (an observation).
            turn.run_sync(turn.decide("parse_error", step_index=memory_step.step_number, output_digest=output_digest))
            raise AgentExecutionError(
                f"You requested {len(calls)} tool calls in one step; at most {MAX_TOOL_CALLS} are allowed. "
                "Make fewer calls per step.", agent.logger)
        turn.run_sync(turn.decide("final_answer" if only_final else "tool_calls", step_index=memory_step.step_number,
                                  call_count=0 if only_final else len(calls), output_digest=output_digest))
        assert chat_message.tool_calls is not None
        parallel_calls: dict[str, ToolCall] = {}
        for chat_tool_call in chat_message.tool_calls:
            tool_call = ToolCall(name=chat_tool_call.function.name, arguments=chat_tool_call.function.arguments,
                                 id=chat_tool_call.id)
            yield tool_call
            parallel_calls[tool_call.id] = tool_call
        outputs: dict[str, ToolOutput] = {}
        if len(parallel_calls) == 1:
            tool_output = self._run_tool_call(next(iter(parallel_calls.values())))
            outputs[tool_output.id] = tool_output
            if not tool_output.is_final_answer and self._last_call_executed:
                turn.record_completed_tool(
                    tool_name=tool_output.tool_call.name,
                    arguments=tool_output.tool_call.arguments,
                    observation=tool_output.observation,
                )
            yield tool_output
            memory_step.tool_calls = [parallel_calls[key] for key in sorted(parallel_calls.keys())]
            memory_step.observations = memory_step.observations or ""
            for tool_output in [outputs[key] for key in sorted(outputs.keys())]:
                memory_step.observations += tool_output.observation + "\n"
            memory_step.observations = (memory_step.observations.rstrip("\n") if memory_step.observations
                                        else memory_step.observations)
        else:
            # Each call runs in a copy of the context taken before any of them runs.
            queued = [(copy_context(), tool_call) for tool_call in parallel_calls.values()]
            ro_prefix, sequential_tail = self._split_leading_read_only_prefix(queued)
            error: BaseException | None = None
            completed_normally = False
            saw_final_answer = False
            try:
                if len(ro_prefix) >= 2:
                    queued = sequential_tail
                    batch_results, batch_error = self._execute_parallel_read_only_prefix(ro_prefix)
                    for tool_call, tool_output, item_error in batch_results:
                        if item_error is not None:
                            error = item_error
                            break
                        if tool_output is None:
                            continue
                        outputs[tool_output.id] = tool_output
                        turn.record_completed_tool(
                            tool_name=tool_call.name,
                            arguments=tool_call.arguments,
                            observation=tool_output.observation,
                        )
                        yield tool_output
                    if error is None and batch_error is not None:
                        error = batch_error
                if error is None:
                    while queued:
                        context, tool_call = queued.pop(0)
                        try:
                            tool_output = context.run(self._run_tool_call, tool_call)
                        except BaseException as exc:  # noqa: BLE001 - the step's first failure, raised below
                            error = exc
                            break
                        outputs[tool_output.id] = tool_output
                        if tool_output.is_final_answer:
                            saw_final_answer = True
                        elif self._last_call_executed:
                            turn.record_completed_tool(
                                tool_name=tool_call.name,
                                arguments=tool_call.arguments,
                                observation=tool_output.observation,
                            )
                        yield tool_output
                    else:
                        completed_normally = True
            finally:
                recorded_outputs = (
                    outputs if completed_normally
                    else {key: value for key, value in outputs.items() if not value.is_final_answer}
                )
                self._record_completed_memory(memory_step, recorded_outputs)
                if queued:
                    from src.agent.tool_calling_agent import control_flow_interrupt
                    if error is None:
                        skipped_reason = (
                            SkippedCallReason.FINAL_ANSWER_WITH_OTHER_CALLS
                            if saw_final_answer
                            else SkippedCallReason.STREAM_ABORTED
                        )
                    elif control_flow_interrupt(error) is not None:
                        skipped_reason = SkippedCallReason.APPROVAL_OR_CLARIFICATION_PAUSE
                    else:
                        skipped_reason = SkippedCallReason.TOOL_ERROR
                    self._record_skipped_calls(queued, reason=skipped_reason, abort_error=error)
            if error is not None:
                raise error

    def _record_completed_memory(self, memory_step: ActionStep, outputs: dict[str, ToolOutput]) -> None:
        if not outputs:
            return
        keys = sorted(outputs.keys())
        memory_step.tool_calls = [outputs[key].tool_call for key in keys]
        memory_step.observations = memory_step.observations or ""
        for key in keys:
            memory_step.observations += outputs[key].observation + "\n"
        memory_step.observations = (memory_step.observations.rstrip("\n") if memory_step.observations
                                    else memory_step.observations)

    def _record_skipped_calls(
        self,
        queued: list[tuple[Context, ToolCall]],
        *,
        reason: SkippedCallReason,
        abort_error: BaseException | None,
    ) -> None:
        from src.agent.tool_calling_agent import control_flow_interrupt
        from src.tools.sensitive_arguments import static_refusal
        # Never perform synchronous DB writes when unwinding cancellation, revocation,
        # TurnBlocked, KeyboardInterrupt, or SystemExit.
        if abort_error is not None and (
            not isinstance(abort_error, AgentError) and control_flow_interrupt(abort_error) is None
        ):
            return
        turn, agent = self.turn, self.agent
        available = {**agent.tools, **agent.managed_agents}
        for _context, tool_call in queued:
            tool_name = tool_call.name
            if tool_name == "final_answer" or tool_name not in available:
                continue
            step_index, call_index = self._step, self._call
            self._call += 1
            target = agent.managed_agents.get(tool_name) or agent.tools.get(tool_name)
            if (
                self._refusals.get(id(tool_call.arguments)) is not None
                or static_refusal(target) is not None
                or tool_name == "delegate_task"
            ):
                continue
            try:
                turn.run_sync(turn.tool_intent(step_index=step_index, call_index=call_index, tool_name=tool_name))
                turn.run_sync(turn.tool_outcome(
                    step_index=step_index,
                    call_index=call_index,
                    tool_name=tool_name,
                    outcome="no_effect",
                    details={"skipped_not_started": True, "skipped_reason": reason.value},
                ))
            except Exception:
                # Preserve the active control-flow interrupt, tool error, or GeneratorExit.
                logger.warning(
                    "Turn %s could not record no_effect receipt for skipped call %s:%s (%s)",
                    turn.job_id, step_index, call_index, tool_name, exc_info=True,
                )
                break

    def _run_tool_call(self, tool_call: ToolCall) -> ToolOutput:
        agent = self.agent
        raw_arguments = tool_call.arguments
        tool_name, tool_arguments = tool_call.name, raw_arguments or {}
        agent.logger.log(f"Calling tool: '{tool_name}' with arguments: {tool_arguments}", level=LogLevel.INFO)
        result = self._execute_tool_call(tool_name, tool_arguments, raw_arguments=raw_arguments)
        if type(result) in (AgentImage, AgentAudio):
            observation_name = "image.png" if type(result) is AgentImage else "audio.mp3"
            agent.state[observation_name] = result
            observation = f"Stored '{observation_name}' in memory."
        else:
            observation = str(result).strip()
        agent.logger.log(f"Observations: {observation.replace('[', '|')}", level=LogLevel.INFO)
        return ToolOutput(id=tool_call.id, output=result, is_final_answer=tool_name == "final_answer",
                          observation=observation, tool_call=tool_call)

    # -------------------------------------------------------- tool step

    def _execute_tool_call(self, tool_name: str, arguments, *, raw_arguments: Any = None):
        """One call: the Cordis-only refusals, delegation, or intent -> wrapped tool -> outcome.

        ``final_answer`` and unknown tools take no call index; every other call does.
        """
        from src.agent.tool_calling_agent import control_flow_interrupt
        self._last_call_executed = False
        turn, agent = self.turn, self.agent
        if tool_name == "final_answer" or tool_name not in {**agent.tools, **agent.managed_agents}:
            # final_answer settles; an unknown tool fails before any effect (an observation).
            return self._call_tool(tool_name, arguments)
        step_index, call_index = self._step, self._call
        self._call += 1
        # #1096: a call the choke point refused never runs (no intent, no effect), a specialist
        # included; the model is told exactly why.
        from src.tools.sensitive_arguments import static_refusal
        target = agent.managed_agents.get(tool_name) or agent.tools.get(tool_name)
        refusal = (
            self._refusals.get(id(raw_arguments))
            or self._refusals.get(id(arguments))
            or static_refusal(target)
        )
        if refusal is not None:
            return refusal
        if tool_name in agent.managed_agents:
            # A specialist runs as a durable child turn of this one on its own executor (#1020 PR2).
            result = turn.delegate(agent, tool_name, arguments, step_index=step_index, call_index=call_index,
                                   execute=self._call_tool)
            self._last_call_executed = True
            return result
        if tool_name == "delegate_task":
            # A delegated child never delegates again; a parent delegates only through its specialists.
            return "Error: Nested delegation is not allowed."
        turn.run_sync(turn.tool_intent(step_index=step_index, call_index=call_index, tool_name=tool_name))
        from src.tools.sensitive_arguments import active_binding
        try:
            # The resolver directly around the real tool restores this call's sealed values only.
            with active_binding(self.sensitive):
                result = self._call_tool(tool_name, arguments)
        except BaseException as exc:
            # An approval or clarification pause stops before the tool's effect.
            no_effect = control_flow_interrupt(exc) is not None
            turn.run_sync(turn.tool_outcome(step_index=step_index, call_index=call_index, tool_name=tool_name,
                                            outcome="no_effect" if no_effect else "failed"))
            raise
        turn.run_sync(turn.tool_outcome(step_index=step_index, call_index=call_index, tool_name=tool_name,
                                        outcome="succeeded"))
        self._last_call_executed = True
        return result

    def _call_tool(self, tool_name: str, arguments, child: "StepExecutor | None" = None) -> Any:
        """Run one tool or managed agent; a pause or revocation in the error's cause chain leaves the loop."""
        from src.agent.tool_calling_agent import control_flow_interrupt, runtime_revocation
        try:
            return self._invoke(tool_name, arguments, child)
        except AgentToolExecutionError as error:
            exit_error = control_flow_interrupt(error) or runtime_revocation(error)
            if exit_error is None:
                raise
            raise exit_error from None

    def _invoke(self, tool_name: str, arguments, child: "StepExecutor | None"):
        agent = self.agent
        available_tools = {**agent.tools, **agent.managed_agents}
        if tool_name not in available_tools:
            sorted_names = sorted(available_tools)
            shown = sorted_names[:12]
            suffix = f" (+{len(sorted_names) - 12} more)" if len(sorted_names) > 12 else ""
            obs = self._build_error_observation(
                tool_name,
                error_code=ToolErrorCode.UNKNOWN_TOOL,
                retryable=False,
                message=f"Unknown tool '{tool_name}'.",
                recovery_hint=f"Choose one of the available tools: {', '.join(shown)}{suffix}.",
            )
            raise AgentToolExecutionError(obs.render(), agent.logger)
        tool = available_tools[tool_name]
        if isinstance(arguments, dict):
            arguments = {key: agent.state.get(value, value) if isinstance(value, str) else value
                         for key, value in arguments.items()}
        is_managed_agent = tool_name in agent.managed_agents
        if is_managed_agent and child is None:
            # A specialist runs only as a durable child turn (via ``CordisTurn.delegate``): a block, never an
            # observation, so it is raised before the tool-error wrapping below.
            from .agent_turns import TurnBlocked
            raise TurnBlocked("agent_turn_child_not_bound")
        try:
            validate_tool_arguments(tool, arguments)
        except (ValueError, TypeError) as e:
            obs = self._build_error_observation(
                tool_name,
                error_code=ToolErrorCode.INVALID_ARGUMENTS,
                retryable=True,
                message=f"{type(e).__name__}: invalid arguments for tool schema.",
                recovery_hint="Check required argument names and types for this tool and retry.",
            )
            raise AgentToolCallError(obs.render(), agent.logger) from e
        except Exception as e:
            error_code, retryable, hint = _classify_tool_error(e, is_managed_agent=is_managed_agent)
            obs = self._build_error_observation(
                tool_name,
                error_code=error_code,
                retryable=retryable,
                message=f"{type(e).__name__}: {e}",
                recovery_hint=hint,
            )
            raise AgentToolExecutionError(obs.render(), agent.logger) from e
        try:
            if is_managed_agent:
                runner = cast(StepExecutor, child)  # not None: an unbound managed call was refused above
                return runner.run_managed(**arguments) if isinstance(arguments, dict) else runner.run_managed(arguments)
            if isinstance(arguments, dict):
                return tool(**arguments, sanitize_inputs_outputs=True)
            return tool(arguments, sanitize_inputs_outputs=True)
        except Exception as e:
            error_code, retryable, hint = _classify_tool_error(e, is_managed_agent=is_managed_agent)
            obs = self._build_error_observation(
                tool_name,
                error_code=error_code,
                retryable=retryable,
                message=f"{type(e).__name__}: {e}",
                recovery_hint=hint,
            )
            raise AgentToolExecutionError(obs.render(), agent.logger) from e

    def run_managed(self, task: str, **kwargs) -> str:
        """A delegated specialist's run, framed by its managed-agent task and report templates."""
        agent = self.agent
        full_task = populate_template(agent.prompt_templates["managed_agent"]["task"],
                                      variables=dict(name=agent.name, task=task))
        result = self.run(full_task, **kwargs)
        report = result.output if isinstance(result, RunResult) else result
        return populate_template(agent.prompt_templates["managed_agent"]["report"],
                                 variables=dict(name=agent.name, final_answer=report))

    # -------------------------------------------------------- max steps

    def _max_steps_reached(self, task: str) -> Any:
        """The sequencer's ``final_call`` decision, then one tool-less final call (today's text on error)."""
        turn, agent = self.turn, self.agent
        turn.run_sync(turn.decide("max_steps", step_index=agent.max_steps + 1, output_digest=_sha("max_steps")))
        turn.run_sync(turn.check_live())
        # The final call re-sends the task as a template argument (#1096).
        task = self.sensitive.scrub_agent(agent, task)
        started = time.time()
        final_answer = self._final_answer_message(task)
        final_memory_step = ActionStep(step_number=agent.step_number,
                                       error=AgentMaxStepsError("Reached max steps.", agent.logger),
                                       timing=Timing(start_time=started, end_time=time.time()),
                                       token_usage=final_answer.token_usage)
        final_memory_step.action_output = final_answer.content
        self._finalize(final_memory_step)
        agent.memory.steps.append(final_memory_step)
        return final_answer.content

    def _final_answer_message(self, task: str) -> ChatMessage:
        agent = self.agent
        task = self.sensitive.scrub_agent(agent, task)
        messages = [ChatMessage(role=MessageRole.SYSTEM, content=[
            {"type": "text", "text": agent.prompt_templates["final_answer"]["pre_messages"]}])]
        messages += agent.write_memory_to_messages()[1:]
        messages.append(ChatMessage(role=MessageRole.USER, content=[{"type": "text", "text": populate_template(
            agent.prompt_templates["final_answer"]["post_messages"], variables={"task": task})}]))
        try:
            return agent.model.generate(messages, **self._generate_kwargs())
        except Exception as e:
            return ChatMessage(role=MessageRole.ASSISTANT,
                               content=[{"type": "text", "text": f"Error in generating final LLM output: {e}"}])

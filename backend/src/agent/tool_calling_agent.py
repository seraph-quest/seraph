"""Seraph's ToolCallingAgent: smolagents' agent with control-flow interrupts kept intact.

smolagents' ``ToolCallingAgent.execute_tool_call`` catches every exception a
tool raises and re-raises it as ``AgentToolExecutionError``, which the agent
loop records as an ordinary error observation before asking the model again.
That is right for tool failures, but it swallows deliberate pauses such as
``ApprovalRequired`` and ``ClarificationRequired``: the chat transports never
see them, so the operator gets no approval prompt or clarification.

Every Seraph agent factory builds this subclass. It re-raises any
``AgentControlFlowInterrupt`` found in the tool error's explicit cause chain
out of ``agent.run``; all other tool errors still become observations. A
managed or delegated sub-agent built from this class propagates the same way,
because the parent unwraps the interrupt again from its own tool call.

A ``RuntimeRevokedError`` (the operator session was revoked mid-run) also
leaves the loop at once, so no further model request follows the revoking
tool call (#1116). It is not an ``AgentControlFlowInterrupt``: it is not a
pause, and the tool may already have had effects, so turn bookkeeping that
records an interrupt as ``no_effect`` must not see it as one.
"""
from __future__ import annotations

from typing import Any

from smolagents import ToolCallingAgent as _SmolagentsToolCallingAgent
from smolagents.utils import AgentToolExecutionError
# The loop's step data types and prompt templating, for the Cordis step executor (#1108): this module
# stays the only one that reaches smolagents.agents (smolagents ships no type information).
from smolagents.agents import ActionOutput, RunResult, ToolOutput, populate_template  # type: ignore[import-untyped]

from src.agent.exceptions import AgentControlFlowInterrupt
from src.auth.cancellation import RuntimeRevokedError


def control_flow_interrupt(error: BaseException) -> AgentControlFlowInterrupt | None:
    """The interrupt in ``error``'s explicit ``raise ... from`` chain, if any."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < 8:
        if isinstance(current, AgentControlFlowInterrupt):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


def runtime_revocation(error: BaseException) -> RuntimeRevokedError | None:
    """The revocation in ``error``'s explicit ``raise ... from`` chain, if any."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < 8:
        if isinstance(current, RuntimeRevokedError):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None


class ToolCallingAgent(_SmolagentsToolCallingAgent):
    def __init__(self, *args: Any, prompt_tool_names: set[str] | None = None, **kwargs: Any) -> None:
        self.prompt_tool_names: set[str] | None = (
            set(prompt_tool_names) if prompt_tool_names is not None else None
        )
        self.cache_prefix_digest: str | None = None
        self.prompt_assembly: Any = None
        super().__init__(*args, **kwargs)

    @property
    def tools_and_managed_agents(self) -> list[Any]:
        if self.prompt_tool_names is not None:
            visible = [
                tool for name, tool in self.tools.items() if name in self.prompt_tool_names
            ]
            return visible + list(self.managed_agents.values())
        return list(self.tools.values()) + list(self.managed_agents.values())

    def initialize_system_prompt(self) -> str:
        prompt_tools = (
            {name: tool for name, tool in self.tools.items() if name in self.prompt_tool_names}
            if self.prompt_tool_names is not None
            else self.tools
        )
        return populate_template(
            self.prompt_templates["system_prompt"],
            variables={
                "tools": prompt_tools,
                "managed_agents": self.managed_agents,
                "custom_instructions": self.instructions,
            },
        )

    def execute_tool_call(self, tool_name: str, arguments: dict[str, str] | str) -> Any:
        try:
            return super().execute_tool_call(tool_name, arguments)
        except AgentToolExecutionError as error:
            exit_error = control_flow_interrupt(error) or runtime_revocation(error)
            if exit_error is None:
                raise
            raise exit_error from None

"""Hermes-style execute_code runtime surface backed by the sandbox."""

from smolagents import tool

from src.tools.shell_tool import run_sandboxed_code, sandbox_call_admission


@tool
def execute_code(
    code: str,
    language: str = "python",
    enable_tool_rpc: bool = False,
    timeout_seconds: int = 30,
) -> str:
    """Execute bounded code inside Seraph's sandbox and return the output.

    This is the preferred Hermes-parity runtime surface for sandboxed code
    execution. When ``enable_tool_rpc`` is explicitly True, execution runs
    inside an OS-isolated sandbox through the fail-closed Unix-socket RPC bridge
    with policy-gated read-only tools and approval batching for mutations.

    Args:
        code: The code to execute inside the sandbox.
        language: The execution language. Only `python` is supported.
        enable_tool_rpc: Whether to enable Seraph's Unix-socket `seraph_tools` RPC bridge.
        timeout_seconds: Wall-clock timeout in seconds (1-120, default 30) when RPC bridge is enabled.

    Returns:
        The stdout output, structured approval batch summary, or a formatted error string.
    """
    return run_sandboxed_code(
        code,
        language=language,
        enable_tool_rpc=enable_tool_rpc,
        timeout_seconds=timeout_seconds,
    )


# #1366: execute_code consumes the sandbox seam (seraph.sandbox.v1); the approval
# and authority wrappers find this hook and admit the call through it.
setattr(execute_code, "get_capability_admission", sandbox_call_admission)

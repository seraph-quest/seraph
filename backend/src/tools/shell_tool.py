"""Legacy shell execution alias backed by the sandboxed code runner."""

from collections.abc import Mapping
import logging
import math
from typing import Callable

import httpx

from config.settings import settings
from src.audit.runtime import log_integration_event_sync, log_integration_timeout_event_sync
from src.tools.execute_code_rpc import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
    ExecuteCodeRpcBroker,
    ExecuteCodeRpcConfig,
    ExecuteCodeStatus,
    RpcToolSpec,
    format_rpc_execution_output,
)

logger = logging.getLogger(__name__)

# #1366: set in the wrapper's admission scope once the sandbox seam admitted this call.
_ADMITTED_KEY = "sandbox_seam_admitted"


def sandbox_call_admission(arguments: dict) -> Callable[[], None]:
    """The sandbox seam admission of one ``execute_code`` call (#1366, ``get_capability_admission``).

    The approval wrapper runs the returned check inside the approval's consuming
    transaction (a refusal leaves the approval approved and unconsumed); the
    authority wrapper runs it as the last step before the call. An admitted call
    is marked in that invocation's own admission scope, so ``run_sandboxed_code``
    does not ask the seam again: a seam that closes after admission cannot stop
    admitted work. The scope is captured here because the check may run in the
    consuming transaction's thread.
    """
    from src.runtime_plugins.sandbox_seam import require_sandbox
    from src.tools.approval import current_admission_scope
    scope = current_admission_scope()

    def admit() -> None:
        require_sandbox()
        if scope is not None:
            scope[_ADMITTED_KEY] = True
    return admit


def _require_sandbox_unless_admitted() -> None:
    """The one seam check of a call no wrapper admitted, made right before the sandbox request."""
    from src.tools.approval import current_admission_scope
    scope = current_admission_scope()
    if scope is not None and scope.pop(_ADMITTED_KEY, False):
        return
    from src.runtime_plugins.sandbox_seam import require_sandbox
    require_sandbox()


def run_sandboxed_code(
    code: str,
    language: str = "python",
    *,
    enable_tool_rpc: bool = False,
    timeout_seconds: int | float | None = None,
    extra_tools: Mapping[str, RpcToolSpec] | None = None,
    require_operator_grants: bool = True,
) -> str:
    """Execute code in a secure sandboxed environment and return the output.

    Use this tool to run Python code, perform calculations, process data,
    or test code snippets. When ``enable_tool_rpc=True`` is explicitly set,
    execution runs via ``ExecuteCodeRpcBroker`` inside OS isolation over a
    private Unix-domain socket with Seraph's policy and approval gates.

    Args:
        code: The code to execute. For Python, write it directly.
              For bash commands, wrap them in subprocess.run().
        language: The programming language. Currently only 'python' is supported.
        enable_tool_rpc: Run with the Unix-socket ``seraph_tools`` RPC bridge.
        timeout_seconds: Wall-clock timeout in seconds (max 120s) for RPC runs.
        extra_tools: Optional caller-injected RPC tool descriptors.
        require_operator_grants: Require active operator capability authority
            for RPC tool calls (defaults to True).

    Returns:
        The stdout output of the code, structured approval summary, or error
        messages if execution failed.
    """
    if language != "python":
        return f"Error: Only 'python' is currently supported, got '{language}'."

    # Limit code size to prevent DoS
    max_code_size = 100_000  # 100KB
    if len(code) > max_code_size:
        return f"Error: Code too large ({len(code)} bytes). Maximum is {max_code_size} bytes."

    # #1366: the sandbox seam admits the call before any request reaches the sandbox.
    from src.runtime_plugins.sandbox_seam import SandboxCapabilityUnavailable
    try:
        _require_sandbox_unless_admitted()
    except SandboxCapabilityUnavailable as exc:
        return f"Error: {exc}"

    if not isinstance(enable_tool_rpc, bool):
        return f"Error: enable_tool_rpc must be a boolean, got {enable_tool_rpc!r}."

    if enable_tool_rpc or extra_tools is not None:
        if isinstance(timeout_seconds, bool):
            return f"Error: timeout_seconds must be a finite number > 0 and <= {int(MAX_TIMEOUT_SECONDS)}, got {timeout_seconds!r}."
        try:
            effective_timeout = (
                float(DEFAULT_TIMEOUT_SECONDS)
                if timeout_seconds is None
                else float(timeout_seconds)
            )
        except (TypeError, ValueError):
            return f"Error: timeout_seconds must be a finite number > 0 and <= {int(MAX_TIMEOUT_SECONDS)}, got {timeout_seconds!r}."
        if not math.isfinite(effective_timeout) or effective_timeout < MIN_TIMEOUT_SECONDS or effective_timeout > MAX_TIMEOUT_SECONDS:
            return (
                f"Error: timeout_seconds must be >= {MIN_TIMEOUT_SECONDS} and <= {int(MAX_TIMEOUT_SECONDS)}, "
                f"got {timeout_seconds}."
            )
        config = ExecuteCodeRpcConfig(
            timeout_seconds=effective_timeout,
            require_operator_grants=require_operator_grants,
        )
        broker = ExecuteCodeRpcBroker(config=config, extra_tools=extra_tools)
        rpc_result = broker.execute(code)
        if rpc_result.status is ExecuteCodeStatus.TIMED_OUT:
            log_integration_timeout_event_sync(
                integration_type="sandbox",
                name="execute_code_rpc",
                details={
                    "timeout_seconds": effective_timeout,
                    "rpc_calls_total": rpc_result.rpc_calls_total,
                },
            )
        else:
            log_integration_event_sync(
                integration_type="sandbox",
                name="execute_code_rpc",
                outcome=rpc_result.status.value,
                details={
                    "returncode": rpc_result.exit_code,
                    "stdout_length": len(rpc_result.stdout),
                    "stdout_truncated": rpc_result.stdout_truncated,
                    "rpc_calls_total": rpc_result.rpc_calls_total,
                    "rpc_calls_allowed": rpc_result.rpc_calls_allowed,
                    "rpc_calls_denied": rpc_result.rpc_calls_denied,
                    "pending_approval_count": len(rpc_result.pending_approvals),
                },
            )
        return format_rpc_execution_output(rpc_result)

    sandbox_url = settings.sandbox_url
    try:
        with httpx.Client(timeout=settings.sandbox_timeout) as client:
            response = client.post(
                f"{sandbox_url}/eval",
                json={"input": code},
            )
            response.raise_for_status()
            result = response.json()

        stdout = result.get("stdout", "")
        returncode = result.get("returncode", -1)

        if returncode != 0:
            log_integration_event_sync(
                integration_type="sandbox",
                name="snekbox",
                outcome="returned_nonzero",
                details={
                    "returncode": returncode,
                    "stdout_length": len(stdout),
                    "stderr_present": bool(result.get("stderr", "")),
                },
            )
            stderr = result.get("stderr", "")
            if stderr:
                return f"Exit code {returncode}:\n{stdout}\n--- stderr ---\n{stderr}"
            return f"Exit code {returncode}:\n{stdout}" if stdout else f"Execution failed with exit code {returncode}."

        log_integration_event_sync(
            integration_type="sandbox",
            name="snekbox",
            outcome="succeeded",
            details={
                "returncode": returncode,
                "stdout_length": len(stdout),
            },
        )
        return stdout if stdout else "(no output)"

    except httpx.TimeoutException:
        log_integration_timeout_event_sync(
            integration_type="sandbox",
            name="snekbox",
            details={"timeout_seconds": settings.sandbox_timeout},
        )
        return f"Error: Code execution timed out after {settings.sandbox_timeout}s."
    except httpx.ConnectError:
        from src.audit.formatting import sanitize_inline_secrets
        log_integration_event_sync(
            integration_type="sandbox",
            name="snekbox",
            outcome="unavailable",
            details={"sandbox_url": sanitize_inline_secrets(sandbox_url)},
        )
        return "Error: Sandbox service is not available. The snekbox container may not be running."
    except Exception as e:
        from src.audit.formatting import sanitize_inline_secrets
        safe_err = sanitize_inline_secrets(str(e))
        log_integration_event_sync(
            integration_type="sandbox",
            name="snekbox",
            outcome="failed",
            details={"error": safe_err},
        )
        logger.error("Shell execution failed (%s): %s", type(e).__name__, safe_err)
        return f"Error: {safe_err}"


def shell_execute(code: str, language: str = "python") -> str:
    """Legacy alias for sandboxed code execution.

    `execute_code` is the preferred runtime surface. Keep this alias until
    existing skills, workflows, and user-authored packages finish migrating.

    Args:
        code: The code to execute inside the sandbox.
        language: The execution language. Only `python` is supported in v1.

    Returns:
        The stdout output or a formatted error string from the sandbox.
    """
    return run_sandboxed_code(code, language=language)

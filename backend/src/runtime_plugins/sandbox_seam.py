"""The sandbox, process and tool-package capability seam (#1329, ADR-036 §5): ``seraph.sandbox.v1``.

Service definition: the domain row ``seraph.sandbox.v1`` in ``seraph-capabilities``
(its owner decides whether process and tool-package execution may start) and
the readiness-only Cordis plugin of the same id
(``runtime/cordis/src/plugins/sandbox``), optional in the reviewed profile. It
has no service method, timer, queue or store.

Provider: the retained Python process sandbox. ``ProcessRuntimeManager``
(``src.tools.process_tools``) owns ``run_command`` (``run_owned_argv``: bounded
pipe capture, process-group kill and reap) and ``start_process`` children, both
launched through ``process_limit_bootstrap`` into the OS-enforced bubblewrap
workspace view (#1103, ADR-038, ``execution.process_isolation``). A host that
cannot provide that view refuses with ``process_isolation_unavailable:<reason>``
before the seam is asked (and before any approval is created), so the seam's
one check stays the last step before the child exists; ``tool_package_runner`` owns the
isolated tool-package supervisor (``tool_package_supervisor``). The provider
has no start or stop step of its own: it holds no resource until a consumer
spawns, so the seam has no activate or deactivate hook.

Consumers, each gated on the seam (a never-attached seam serves as before), and
each refusal raised before any child process exists:

* the tool registry: ``withhold_spawning_tools`` drops ``run_command``,
  ``start_process`` and ``execute_code`` from the agent and specialist tool sets;
* ``ProcessRuntimeManager.run_command`` (the ``run_command`` tool and the
  capability-pack adapter), refused before ``run_owned_argv``;
* ``ProcessRuntimeManager.start_process``, refused after its view is built and before
  the log file or the child is created;
* WorkBoard tool-package dispatch: the capability preflight and the native
  executor before its claim (the job stays queued with no reservation, a proven
  pre-launch state), and ``tool_package_runner.execute`` before the supervisor
  ``Popen``.
* ``execute_code`` (#1366), whose provider is the snekbox HTTP sandbox
  (``settings.sandbox_url``) rather than a local child: it runs arbitrary code,
  the same execution authority as ``run_command``, so a lost seam must stop it
  too. The tool declares ``get_capability_admission``; the approval wrapper runs
  that one check inside the approval's consuming transaction (a refusal leaves
  the approval approved and unconsumed) and the authority wrapper runs it as
  the last step before the call. A call no wrapper admitted (the legacy
  ``shell_execute`` alias, a direct call) is checked in ``run_sandboxed_code``
  right before the HTTP request. A refusal sends no request; an admitted call
  is not asked again and runs to the end.

Never gated: listing, reading, stopping and session cleanup of processes that
already run, and the tool-package supervisor's reap and cleanup readback. They
keep working while the seam is down, so no child is ever orphaned by a lost
seam. ``run_owned_argv`` itself stays ungated because the GitHub CLI reader
(#1335) shares it; its ``run_command`` caller is gated.

Authority still comes only from ``seraph-trust``: exact approvals, consent, the
durable job ledger (at-most-once claims and fencing) and the audit trail are
unchanged.
"""
from __future__ import annotations

from .capability_seams import CapabilitySeam, register_seam
from .ownership import SANDBOX_DOMAIN

UNAVAILABLE_CODE = "sandbox_capability_unavailable"
# Tools that start sandboxed execution: a local process, or code in the HTTP
# sandbox (``execute_code``, #1366). Reading, listing and stopping are cleanup and stay.
SPAWNING_TOOLS = frozenset({"run_command", "start_process", "execute_code"})


class SandboxCapabilityUnavailable(ValueError):
    """A process, tool-package or sandboxed-code start refused because the seam is not active; nothing ran.

    A ``ValueError`` so the process tools' existing typed error path renders it.
    """

    def __init__(self, reason: str):
        super().__init__(f"sandbox capability is unavailable ({reason}).")
        self.code = UNAVAILABLE_CODE
        self.reason = reason


def require_sandbox() -> None:
    """Raise ``SandboxCapabilityUnavailable`` unless the seam lets a process start now."""
    block = sandbox_seam.evaluate()
    if block is not None:
        raise SandboxCapabilityUnavailable(block.reason)


def withhold_spawning_tools(tools: list) -> list:
    """The tool set without the process-starting tools while the seam is not active."""
    if sandbox_seam.evaluate() is None:
        return tools
    return [tool for tool in tools if getattr(tool, "name", None) not in SPAWNING_TOOLS]


sandbox_seam = CapabilitySeam(SANDBOX_DOMAIN, capability="Sandbox capability")
register_seam(sandbox_seam)


__all__ = ["SPAWNING_TOOLS", "UNAVAILABLE_CODE", "SandboxCapabilityUnavailable", "require_sandbox",
           "sandbox_seam", "withhold_spawning_tools"]

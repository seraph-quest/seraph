"""The MCP external-adapter seam (#1331, ADR-036 §5): ``seraph.external-adapters.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.external-adapters.v1`` (its owner
decides whether a new MCP connection or tool call is admitted) and the
readiness-only Cordis plugin of the same id
(``runtime/cordis/src/plugins/external_adapters``), optional in the reviewed
profile. It has no service method, timer, queue or store. MCP servers stay in
ADR-026's external-adapter trust tier: the seam grants no egress, credential or
execution authority.

Provider: the retained Python MCP client manager (``src.tools.mcp_manager``) in
two roles (``PROVIDER_ROLES``): ``connect`` (``MCPManager.connect``: endpoint
policy, credential resolution and the MCP session handshake) and ``call`` (a
tool call through the existing approval, audit and secret-ref wrappers). The
application's composition still loads the operator's ``mcp-servers.json`` and disconnects every
client at shutdown; the seam has no activate or deactivate hook.

**Admission semantics** (as the repository and documents seams): the seam
decides once, as the last step before the commit that admits the work; inside
that transaction where there is one. Work past its admitting commit runs to the
end even if the seam closes later. A refusal never spends an approval, holds
capacity or leaves an unknown external effect. The admission points:

* a chat, specialist or workflow MCP tool call without an approval: in
  ``ApprovalTool``/``AuthorityTool`` immediately before the call crosses the
  wrapper (no durable commit admits it);
* the same call with an approval: inside ``consume_approved``'s transaction,
  after its last await and before the approved -> consumed update, so a refusal
  leaves the approval approved and unconsumed;
* a WorkBoard general-task MCP step: inside ``claim_job``'s ``BEGIN IMMEDIATE``
  writer, after its last await and before the claim update, for a fresh
  (zero-attempt) ``mcp:`` native child only. A refused child stays queued with
  no attempt, fence, lease or effect (``MCPPreclaimHeld``) and its parent keeps
  its native wait, which the dispatcher continues once the seam serves again.
  An admitted child is not checked again: its approval wait, approved resume
  and call run to the end (``admitted_task_call``);
* a new MCP session (``MCPManager.connect``) at its start, before endpoint
  policy, credential resolution or any contact; it runs synchronously, so no
  seam transition interleaves. A refused connection is deferred and connected
  when the seam serves again (``ExternalAdaptersSeam``: on refresh, or on the
  next open ``evaluate``);
* the connection tests (``POST /api/mcp/servers/{name}/test`` and the
  extension connector test) immediately before their probe client contacts the
  server. For the MCP test route this is defence in depth behind the route
  gate; the extension connector test has no other gate;
* source operations of a managed MCP connector: a ``collect_source_evidence``
  read right before its MCP call (``require``; the capabilities route answers
  the typed 503), and an ``execute_source_mutation`` through its declared
  ``get_capability_admission`` hook, which ``ApprovalTool`` runs inside the
  approval's consuming transaction. While the seam is closed the source
  inventory also reports those operations not executable
  (``capability_unavailable``).

A workflow step that calls an MCP tool is admitted at its wrapper like a chat
call, step by step: a seam that closes mid-run fails that step cleanly with the
typed refusal (no approval spent, no contact), and steps already run stand.

Existing MCP sessions are not torn down when the seam closes: an admitted call
may be in flight on them, and cutting it would leave an unknown external
effect. While the seam is closed nothing new is admitted on them, and the
agent and specialist tool lists withhold every MCP tool (``agent_tools_available``).
Shutdown still disconnects every client (the composition's provider-worker step).
The WorkBoard task descriptors stay as they are (withholding them after a claim
would turn an admitted step into an unknown effect); the claim holds instead.

Consumers, each gated on the seam (a never-attached seam serves as before):

* the ``/api/mcp/*`` routes (``CapabilitySeamMiddleware``: the shared typed
  503), except listing, header validation, update (disabling only disconnects;
  a reconnect it triggers is deferred by ``connect``) and removal
  (``EXEMPT_ROUTES``): none of them contacts a server;
* the agent and specialist tool lists (``agent.factory``, ``agent.specialists``);
* the admission points above.

Never gated: listing, status, updating, disabling and removing servers, and shutdown.

Authority still comes only from ``seraph-trust``: consent, grants, approvals,
the at-most-once job ledger and the audit trail are unchanged. The boot cutover
moves this domain only on that boot's proof (``cutover.PROOF_GATED_DOMAINS``, #1211).

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType
from typing import Any

from .capability_seams import CapabilitySeam, CapabilityUnavailable, SeamBlock, register_seam
from .ownership import EXTERNAL_ADAPTERS_DOMAIN

DOMAIN = EXTERNAL_ADAPTERS_DOMAIN
# The one typed code every refusal carries.
UNAVAILABLE_CODE = "mcp_capability_unavailable"
# Service definition: provider role -> the Python entry point that performs it.
PROVIDER_ROLES = MappingProxyType({
    "connect": "src.tools.mcp_manager:MCPManager.connect",
    "call": "src.tools.approval:ApprovalTool.__call__",
})
# A general-task native child whose tool identity starts with this is an MCP step.
TASK_TOOL_PREFIX = "mcp:"

ROUTE_PREFIXES = ("/api/mcp/",)
# None of these contacts an MCP server: listing, validating headers against the
# vault, updating a server (disabling only disconnects it; any reconnect an edit
# triggers goes through ``MCPManager.connect``'s own admission and is deferred),
# and removing a server (which only disconnects it).
EXEMPT_ROUTES = (
    ("GET", r"/api/mcp/.+"),
    ("POST", r"/api/mcp/servers/validate"),
    ("POST", r"/api/mcp/plugins-config/validate"),
    ("POST", r"/api/mcp/serve-tokens"),
    ("PUT", r"/api/mcp/plugins-config"),
    ("PUT", r"/api/mcp/servers/[^/]+"),
    ("DELETE", r"/api/mcp/servers/[^/]+"),
    ("DELETE", r"/api/mcp/serve-tokens/[^/]+"),
)

# Set only by the WorkBoard native owner around a step its claim admitted.
_admitted_task_call: ContextVar[bool] = ContextVar("mcp_admitted_task_call", default=False)


class MCPCapabilityUnavailable(PermissionError):
    """An MCP connection or call refused before any contact; carries the typed block.

    A ``PermissionError`` so the tool wrappers' existing error paths render it.
    """

    def __init__(self, block: SeamBlock):
        super().__init__(f"MCP capability is unavailable ({block.reason}). {block.recovery}")
        self.code = UNAVAILABLE_CODE
        self.block = block
        self.reason = block.reason


class MCPPreclaimHeld(Exception):
    """A fresh MCP native child the seam did not admit; raised inside the claim writer, so nothing changed."""

    def __init__(self, job_id: str, reason: str):
        super().__init__(UNAVAILABLE_CODE)
        self.job_id = job_id
        self.code = UNAVAILABLE_CODE
        self.reason = reason


class ExternalAdaptersSeam(CapabilitySeam):
    """The shared seam, plus connecting the MCP servers it deferred once it serves again.

    Deferred servers are retried on two events, never on a timer: a refresh or
    attach that leaves the seam active (connected before it returns), and any
    later ``evaluate`` that finds the seam open while servers are still deferred
    (a Cordis owner's proof that comes back without a refresh). The second
    schedules one drain on the event loop the seam attached on, so the
    handshake never runs inside the evaluating caller's own frame, transaction
    or worker thread; like any loop callback it may run while another
    coroutine's transaction is open.

    The handshakes are synchronous and run on the event loop, as the composition's
    ``load_config`` and the ``/api/mcp`` add, update and token routes already
    do: ``MCPManager`` state is loop-owned and has no lock, so moving them to a
    thread would race those routes.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._loop: Any = None
        self._drain_scheduled = False

    async def attach(self, host: Any, *, bundles: tuple[str, ...] | None, audit: bool = True) -> dict[str, Any]:
        import asyncio
        self._loop = asyncio.get_running_loop()
        # A drain scheduled on an earlier attach's loop never runs here; never let it block this one.
        self._drain_scheduled = False
        return await super().attach(host, bundles=bundles, audit=audit)

    async def refresh(self, *, attaching: bool = False) -> dict[str, Any]:
        status = await super().refresh(attaching=attaching)
        if self.evaluate() is None:
            # Published active first, so each deferred connect passes the ordinary gate.
            from src.tools.mcp_manager import mcp_manager
            mcp_manager.connect_deferred()
            status = self.status()
        return status

    async def detach(self) -> None:
        await super().detach()
        self._loop = None
        self._drain_scheduled = False

    def peek_block(self) -> SeamBlock | None:
        """Read-only seam check without scheduling deferred MCP connects."""
        return super().evaluate()

    def evaluate(self) -> SeamBlock | None:
        block = super().evaluate()
        if block is None and self.phase == "attached" and not self._drain_scheduled:
            from src.tools.mcp_manager import mcp_manager
            loop = self._loop
            if mcp_manager.has_seam_deferred() and loop is not None and not loop.is_closed():
                self._drain_scheduled = True
                try:
                    loop.call_soon_threadsafe(self._drain)
                except RuntimeError:  # the loop closed in between: nothing to drain on
                    self._drain_scheduled = False
        return block

    def _drain(self) -> None:
        """On the event loop: connect what is still deferred if the seam is still open."""
        self._drain_scheduled = False
        if super().evaluate() is None:
            from src.tools.mcp_manager import mcp_manager
            mcp_manager.connect_deferred()


def _details() -> dict[str, Any]:
    from src.tools.mcp_manager import mcp_manager
    return {"roles": sorted(PROVIDER_ROLES), "providers": mcp_manager.seam_details()}


external_adapters_seam = ExternalAdaptersSeam(
    DOMAIN, capability="MCP capability", route_prefixes=ROUTE_PREFIXES, exempt_routes=EXEMPT_ROUTES,
    details=_details)
register_seam(external_adapters_seam)


def evaluate() -> SeamBlock | None:
    """``None`` when a new MCP connection or call may be admitted now (synchronous, in memory)."""
    return external_adapters_seam.evaluate()


def agent_tools_available() -> bool:
    """Whether the agent and specialist tool lists may offer MCP tools now."""
    return external_adapters_seam.evaluate() is None


def require() -> None:
    """Raise ``MCPCapabilityUnavailable`` unless a new MCP connection or call may be admitted now."""
    block = external_adapters_seam.evaluate()
    if block is not None:
        raise MCPCapabilityUnavailable(block)


def require_call() -> None:
    """The admission check of one MCP tool call; a step its WorkBoard claim admitted is not checked again."""
    if not _admitted_task_call.get():
        require()


def require_http() -> None:
    """``require`` for a route handler: the typed 503 body of the shared seam middleware."""
    block = external_adapters_seam.evaluate()
    if block is not None:
        from fastapi import HTTPException
        from .capability_seams import blocked_body
        raise HTTPException(status_code=503, detail=blocked_body(block, authenticated=True)["detail"])


@contextmanager
def admitted_task_call():
    """Mark the MCP call of a WorkBoard step whose claim the seam already admitted."""
    token = _admitted_task_call.set(True)
    try:
        yield
    finally:
        _admitted_task_call.reset(token)


def hold_native_claim(run: Any) -> None:
    """Inside the claim writer, after its last await: hold a fresh MCP native child the seam does not admit."""
    import json
    try:
        tool_id = json.loads(run.arguments_json).get("tool_id")
    except (TypeError, ValueError, AttributeError):
        return
    if not isinstance(tool_id, str) or not tool_id.startswith(TASK_TOOL_PREFIX):
        return
    block = external_adapters_seam.evaluate()
    if block is not None:
        raise MCPPreclaimHeld(str(run.run_identity), block.reason)


async def queued_wait_result(jobs: Any, binding: Any, error: BaseException) -> dict[str, Any] | None:
    """The no-contact queued wait of a held MCP child, or ``None`` unless the child is provably untouched."""
    if type(error) is not MCPPreclaimHeld or error.job_id != binding.invocation_id:
        return None
    import json
    from src.workflows.general_task_guard import assert_general_task_child_phase_current
    async with jobs._session() as db:
        child = await jobs._fetch(db, binding.invocation_id)
        if (child.status != "queued" or child.attempt_count or child.fencing_token or child.lease_owner
                or child.lease_expires_at or json.loads(child.effect_receipts_json or "[]")
                or not str(json.loads(child.arguments_json).get("tool_id") or "").startswith(TASK_TOOL_PREFIX)):
            return None
        await assert_general_task_child_phase_current(db, child)
    return {"verified": False, "status": "queued", "reason": UNAVAILABLE_CODE, "seam_reason": error.reason,
            "unknown_effect": False, "no_learning": True, "native_execution": True}


__all__ = ["DOMAIN", "EXEMPT_ROUTES", "PROVIDER_ROLES", "ROUTE_PREFIXES", "TASK_TOOL_PREFIX", "UNAVAILABLE_CODE",
           "CapabilityUnavailable", "ExternalAdaptersSeam", "MCPCapabilityUnavailable", "MCPPreclaimHeld",
           "admitted_task_call", "agent_tools_available", "evaluate", "external_adapters_seam", "hold_native_claim",
           "queued_wait_result", "require", "require_call", "require_http"]

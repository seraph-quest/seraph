"""The browser capability seam (#1327, ADR-036 §5): ``seraph.browser.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.browser.v1`` (its owner decides
whether browser capability serves) and the readiness-only Cordis plugin of the
same id (``runtime/cordis/src/plugins/browser``), optional in the reviewed
profile. It has no service method, timer, queue or store.

Provider: the retained Python browser runtime. Its lifecycle owner is the
profiled-interaction session registry (``ProfiledInteractionSessions``), which
this seam activates and deactivates in place of the former lifespan steps; the
pinned transport and the DOM/page-state execution in ``src.browser`` run only
through the consumers below.

**Admission, not interruption** (as the repository, mail and GitHub seams).
The seam decides once, as the last step before the commit that admits browser
work, inside that commit's transaction where it has one. Admitted work runs to
its own end even if the seam closes later: nothing asks the seam between
admission and the Chromium launch, so a refusal is never an unknown external
effect and never strands a lease, a lane or an approval.

* WorkBoard public browser tasks and v2 routine browser leaves
  (``BrowserTaskRunner._admit``): inside the ``browser_public_task`` admission
  insert (``admit_job``'s ``admission_authority_check``). A refusal leaves no
  root; the dispatcher discards the pending board claim as proved absent and
  blocks the task with ``browser_capability_unavailable`` (retryable); a
  routine leaf is settled as an admission denial, never as an unknown effect.
  A read-only pre-claim fast-fail (``_capability_preflight``) blocks a board
  task before any attempt is spent; the in-insert check stays the decision.
* profiled interactions (``ProfiledInteractionSessions.open``): inside the
  ``browser_interact_v2`` admission insert; the staged lane witness is
  confirmed clean and the lane released, no root exists.
* public downloads (``run_download_request``): inside the quarantine's
  locked request-record write (``DownloadQuarantine.begin_job``); no record,
  no launch.
* Forgejo: ``prepare`` inside its admission insert (the native guard's last
  step); ``execute`` inside the writer that journals the original execution
  request, before the queue, the claim and the approval's consumption. A
  refusal leaves the job accepted and replayable and the approval approved.
* Moltbook private Home read: ``prepare`` inside the writer that binds the
  connection's active job; ``execute`` inside its one-attempt claim
  (``claim_authority_check``), so a refusal spends no attempt.
* the ``browse_webpage`` and ``browser_session`` tools: the tool's
  ``get_capability_admission`` hook, which ``ApprovalTool`` runs inside the
  approval's consuming transaction (a refusal leaves the approval approved and
  unconsumed) and the authority wrapper runs as the last step before the call.
  An admitted call is marked in its own admission scope; an unwrapped call
  (``source_operations`` evidence collection, a direct call) is checked right
  before the browser starts. A refusal raises the typed
  ``BrowserCapabilityUnavailable`` (or returns the typed error string when
  unwrapped); outside a transaction it also writes a ``blocked`` integration
  audit event (nothing else is written inside an approval's consuming writer).

Configuration that admits nothing (Moltbook private consent, Forgejo form
profile activation) keeps its write-free entry check; the routes keep the
shared typed 503 (``CapabilitySeamMiddleware``) for ``/api/browser/*``,
``/api/capabilities/browser-interactions/*`` and
``/api/operator/browser-computer-use-control*``, except the data-management and
recovery routes in ``EXEMPT_ROUTES``. Exact replays, inspection, cleanup,
reconcile and close stay open while the seam is down.

Authority still comes only from ``seraph-trust``: consent, grants, the durable
job ledger (at-most-once claims and fencing) and the audit trail are unchanged.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from .capability_seams import CapabilitySeam, CapabilityUnavailable, SeamBlock, register_seam
from .ownership import BROWSER_DOMAIN

DOMAIN = BROWSER_DOMAIN

ROUTE_PREFIXES = ("/api/browser/", "/api/capabilities/browser-interactions/",
                  "/api/operator/browser-computer-use-control")
# Data management and recovery keep serving while the seam is down: reading or
# revoking a quarantined download, and finding, reconciling or closing a
# profiled interaction (closing never launches a browser).
_JOB = r"/api/capabilities/browser-interactions/jobs/[^/]+"
EXEMPT_ROUTES = (
    ("GET", r"/api/browser/downloads/[^/]+"),
    ("DELETE", r"/api/browser/downloads/[^/]+"),
    ("GET", r"/api/capabilities/browser-interactions/jobs/cleanup-candidates"),
    ("POST", _JOB + "/cleanup"),
    ("POST", _JOB + "/close"),
)
UNAVAILABLE_CODE = "browser_capability_unavailable"


async def _activate() -> None:
    from src.browser import sessions
    await sessions.profiled_interaction_sessions.start()


async def _deactivate() -> None:
    from src.browser import sessions
    await sessions.profiled_interaction_sessions.stop()


browser_seam = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability", route_prefixes=ROUTE_PREFIXES,
                              exempt_routes=EXEMPT_ROUTES, activate=_activate, deactivate=_deactivate)
register_seam(browser_seam)


class BrowserCapabilityUnavailable(CapabilityUnavailable):
    """New browser work refused because the seam is not active; nothing was admitted or launched."""

    def __init__(self, block: SeamBlock):
        super().__init__(block)
        self.code = UNAVAILABLE_CODE
        self.reason = block.reason
        self.status_code = 503


ErrorFactory = Callable[[SeamBlock], BaseException]


def available() -> bool:
    """Whether new browser work may be admitted now (synchronous, in memory).

    Decided through this module's own ``CapabilitySeam``, never the shared
    registry, so the decision never depends on registry state (#1390).
    """
    return browser_seam.evaluate() is None


def require(error: ErrorFactory | None = None) -> None:
    """Raise before new browser work is admitted: ``error(block)``, else ``BrowserCapabilityUnavailable``."""
    block = browser_seam.evaluate()
    if block is not None:
        raise error(block) if error is not None else BrowserCapabilityUnavailable(block)


def admission_check(error: ErrorFactory | None = None) -> Callable[[Any, Any], Awaitable[None]]:
    """The in-transaction form of ``require`` (``admit_job``/``claim_job`` checks): the last step before the commit."""
    async def check(_db: Any, _run: Any) -> None:
        require(error)
    return check


__all__ = ["DOMAIN", "EXEMPT_ROUTES", "ROUTE_PREFIXES", "UNAVAILABLE_CODE", "BrowserCapabilityUnavailable",
           "admission_check", "available", "browser_seam", "require"]

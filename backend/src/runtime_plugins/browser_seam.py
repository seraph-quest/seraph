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

Consumers, each gated on the seam (a never-attached seam serves as before):

* the ``/api/browser/*``, ``/api/capabilities/browser-interactions/*`` and
  ``/api/operator/browser-computer-use-control*`` routes
  (``CapabilitySeamMiddleware``: the shared typed 503), except the
  data-management and recovery routes in ``EXEMPT_ROUTES``;
* Forgejo and Moltbook admission (``require_available``), so no authenticated
  provider read runs while the seam is down;
* the ``browse_webpage`` tool (and ``browser_session`` capture through it):
  a typed error string plus a ``blocked`` integration audit event;
* every Chromium launch (``BrowserTaskRunner._launch_session``), the one
  chokepoint of WorkBoard browser tasks, downloads, Forgejo, Moltbook and
  profiled interactions: refused with ``browser_capability_unavailable``
  before ``launch_attempted``, so a refusal is a proven pre-child failure and
  never an unknown external effect.

Authority still comes only from ``seraph-trust``: consent, grants, the durable
job ledger (at-most-once claims and fencing) and the audit trail are unchanged.
"""
from __future__ import annotations

from .capability_seams import CapabilitySeam, register_seam
from .ownership import BROWSER_DOMAIN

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


__all__ = ["EXEMPT_ROUTES", "ROUTE_PREFIXES", "UNAVAILABLE_CODE", "browser_seam"]

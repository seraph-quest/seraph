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

* the ``/api/browser/*`` and ``/api/capabilities/browser-interactions/*``
  routes (``CapabilitySeamMiddleware``: the shared typed 503);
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

ROUTE_PREFIXES = ("/api/browser/", "/api/capabilities/browser-interactions/")
UNAVAILABLE_CODE = "browser_capability_unavailable"


async def _activate() -> None:
    from src.browser import sessions
    await sessions.profiled_interaction_sessions.start()


async def _deactivate() -> None:
    from src.browser import sessions
    await sessions.profiled_interaction_sessions.stop()


browser_seam = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability", route_prefixes=ROUTE_PREFIXES,
                              activate=_activate, deactivate=_deactivate)
register_seam(browser_seam)


__all__ = ["ROUTE_PREFIXES", "UNAVAILABLE_CODE", "browser_seam"]

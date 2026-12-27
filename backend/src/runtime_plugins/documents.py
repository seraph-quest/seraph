"""The documents capability seam (#1330, ADR-036 §5): ``seraph.documents.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.documents.v1`` (its owner decides
whether a new document child may launch) and the readiness-only Cordis plugin
of the same id (``runtime/cordis/src/plugins/documents``), optional in the
reviewed profile. It has no service method, timer, queue or store.

Providers: the retained Python document runtime, unchanged under either owner,
in three roles (``PROVIDER_ROLES``): ``read`` (``DocumentService.parse`` and
its confined read child), ``compare`` (``document_compare_native.execute``, its
supervisor and compare child) and ``render`` (``document_build_native.invoke``,
the build child under the same supervisor). The read provider's lifecycle
owner stays ``api.documents.document_service_lifecycle`` (entered by the
application's composition, #1211), not this seam: stopping it would
reap children that already run, and recovery, reap, cleanup, readback and stop
must never depend on the seam. So the seam has no activate/deactivate hook;
``DocumentService`` registers itself while started (``provide``/``withdraw``),
for status only. Its startup upload-profile probe
(``document_pairs.probe_upload_profile``) belongs to that provider lifecycle and
runs whatever the seam says: it reads no document and launches no document
child, it only reports ``upload_profile`` readiness.

**Admission semantics** (as the repository seam, #1328): the seam decides
once, as the last step before the commit that admits the work (a claim, a
reservation, a retry allowance); where that commit runs in a transaction the
check is inside it, after its last await. Every refusal therefore comes before
any spend and is never recorded as unknown. Work past its admitting commit runs
to the end even if the seam closes later.

Consumers, each gated on the seam (a never-attached seam serves as before):

* the ``/api/documents/*`` routes (``CapabilitySeamMiddleware``: the shared
  typed 503), except the reads, retirements and reconcile routes in
  ``EXEMPT_ROUTES``;
* ``DocumentService.read``: inside its admitting writer, after
  ``assert_capacity`` and before the parser attempt, execution deadline, request
  digest, parser writer or channel reader slot are spent (``require``, a 503
  ``BoardError``);
* ``document_compare_native.execute``: a fresh compare child, before it is
  queued and again inside the claim writer before the capacity checkpoint;
  admission-only and already-succeeded roots answer as before;
* ``document_compare_control.retry``: before any read or write and again in its
  writer before the update, so a closed seam never spends the single retry
  allowance;
* the ``document_build`` render child: inside the claim writer
  (``DocumentBuildClaim``), after its last await and before any reservation,
  so a queued child stays queued as a no-contact wait
  (``DocumentBuildPreclaimHeld``); an admitted claim launches its renderer.

The task descriptors (``document_prepare``, ``document_build``) stay stable
whatever the seam says, so the general tasks' tool-set digest never changes;
``document_prepare`` is a private readback that launches nothing. The boot
cutover moves this domain only on that boot's proof (``cutover.PROOF_GATED_DOMAINS``, #1211).

Authority still comes only from ``seraph-trust``: consent, grants, fencing and
the audit trail stay with it and the existing document owners.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from types import MappingProxyType
from typing import Any

from .capability_seams import CapabilitySeam, CapabilityUnavailable, register_seam
from .ownership import DOCUMENTS_DOMAIN

DOMAIN = DOCUMENTS_DOMAIN
# The one typed code a blocked launch raises (HTTP 503 through BoardError).
UNAVAILABLE_CODE = "documents_capability_unavailable"
# Service definition: provider role -> the Python entry point that launches it.
PROVIDER_ROLES = MappingProxyType({
    "read": "src.work_board.documents:DocumentService.parse",
    "compare": "src.work_board.document_compare_native:execute",
    "render": "src.work_board.document_build_native:invoke",
})
# The document task tools; their descriptors stay stable whatever the seam says.
TASK_TOOLS = frozenset({"document_prepare", "document_build"})

ROUTE_PREFIXES = ("/api/documents/",)
# Data management and recovery keep serving while the seam is down: every read
# (sources, builds, outputs, previews, citations, preparations), retiring a
# build or deleting a source, and reconciling a reader or upload. None of them
# launches a document child.
_SOURCE = r"/api/documents/sources/[^/]+"
_COEDIT = r"/api/documents/coedit"
EXEMPT_ROUTES = (
    ("GET", r"/api/documents/.+"),
    ("POST", _COEDIT),
    ("POST", _COEDIT + r"/.+"),
    ("PUT", _COEDIT + r"/.+"),
    ("DELETE", r"/api/documents/builds/[^/]+"),
    ("DELETE", _SOURCE),
    ("POST", _SOURCE + "/reconcile"),
    ("POST", _SOURCE + "/reconcile-upload"),
)

_read_provider: Any = None


def provide(service: Any) -> None:
    """The read provider (``DocumentService``) is started; status only, never a lookup."""
    global _read_provider
    _read_provider = service


def withdraw(service: Any) -> None:
    global _read_provider
    if _read_provider is service:
        _read_provider = None


def _details() -> dict[str, Any]:
    service = _read_provider
    return {"roles": sorted(PROVIDER_ROLES),
            "providers": {"read": "ready" if service is not None and getattr(service, "_started", False)
                          else "unavailable",
                          "upload_profile": "ready" if service is not None
                          and getattr(service, "_upload_profile", None) is not None else "unavailable"}}


documents_seam = CapabilitySeam(DOMAIN, capability="Documents capability", route_prefixes=ROUTE_PREFIXES,
                                exempt_routes=EXEMPT_ROUTES, details=_details)
register_seam(documents_seam)


def available() -> bool:
    """Whether a new document child may launch now (synchronous, in memory)."""
    return documents_seam.evaluate() is None


def require() -> None:
    """Raise the typed 503 ``BoardError`` before a new document child launches; nothing has started yet."""
    try:
        documents_seam.require()
    except CapabilityUnavailable as exc:
        from src.work_board.repository import BoardError
        block = exc.block
        raise BoardError(UNAVAILABLE_CODE, block.recovery, status_code=503, domain=block.domain, state=block.state,
                         reason=block.reason, recovery_action=block.recovery_action) from None


__all__ = ["DOMAIN", "EXEMPT_ROUTES", "PROVIDER_ROLES", "ROUTE_PREFIXES", "TASK_TOOLS", "UNAVAILABLE_CODE",
           "available", "documents_seam", "provide", "require", "withdraw"]

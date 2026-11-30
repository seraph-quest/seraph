"""The repository-work capability seam (#1328, ADR-036 §5): ``seraph.repository.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.repository.v1`` (its owner decides
whether repository work runs) and the readiness-only Cordis plugin of the same
id (``runtime/cordis/src/plugins/repository``), optional in the reviewed
profile. It has no service method, timer, queue or store.

Provider: the retained Python repository runtime: the repo supervisor and the
sandbox executors (``src.execution.repo_*``), repository iteration execution
(``src.workflows.repo_repair_source``), repair proposals
(``src.workflows.repo_repair``), source publication
(``src.workflows.repo_publication``) and their recovery. None of it has a
process-lifetime start or stop step, so the seam has no activate or deactivate
hook: activation decides only whether new repository work may start.

**Admission, not interruption.** The seam decides whether new repository
work is admitted. Each owner decides it at entry and again as the last step
before the admitting commit, inside its transaction where it has one: the
iteration's approval compare-and-set and the consent commit check inside
their writer; the resumes, publication ``execute`` and WorkBoard
link-and-claim and recovery check immediately before an awaited
``resume_approved_job``, ``queue_job`` or ``claim_job``, not inside it. An
already-running repair root whose lease expired is re-entered by recovery as
admitted work. A refusal therefore comes before any
claim, reservation, approval use, provider contact, process or remote write:
a proven pre-effect failure that leaves the work resumable. Work past its
admitting commit is admitted (a sandbox job carries
``repository_seam_admitted``) and runs to its own end even if the seam closes
later, so a lost seam never spends an approval, quarantines a lane, holds
capacity or leaves an unknown effect.

Consumers (a never-attached seam serves as before):

* the ``/api/workflows/repo-repair/*``, ``/api/workflows/repo-change/*`` and
  ``/api/capabilities/github/repo-publication/*`` routes
  (``CapabilitySeamMiddleware``: the shared typed 503), except the
  inspection, data-management and recovery routes in ``EXEMPT_ROUTES``;
* repository Task admission: the ``repository_work`` tool's availability, a
  General Task's creation and planning, and a native repository child before
  its claim (``repository_work_block``, beside the #1184 route block);
* WorkBoard ``engineering.repo-repair.v1``: admission returns blocked with no
  root; a linked root is decided right before each claim (the link-and-claim
  step and linked-attempt recovery) and waits queued, untouched, while the
  seam is down. ``engineering.repo-change.v1``: blocked before its preview
  admits a job;
* repository iteration consent (inside the consent writer) and execution (at
  entry, before the child wait is woken, before the lane is reserved, and
  inside the approval compare-and-set's writer);
* a repo-change resume and the legacy repair resume, right before
  ``resume_approved_job`` consumes the approval;
* publication ``prepare``, and ``execute`` at entry, right before the approval
  is consumed and right before the claim;
* the native software engineering fixture before its workspace;
* every sandbox launch (``RootlessDockerRepoSandbox.execute_job``, inherited by
  the rootful executor, and the local and Node overrides) refuses a job
  without ``repository_seam_admitted`` with the typed
  ``RepositoryCapabilityRefused`` (blocked terminal status, before any
  container, stage or supervisor). Every current owner admits its jobs, so
  this guards only a future caller that skips admission.

Inspection, cancel, retry bookkeeping, reconcile, capacity close and restart
recovery stay exempt, so the operator can always inspect, cancel or clean up.
Authority still comes only from ``seraph-trust``: consent, grants, approvals,
the durable job ledger (at-most-once claims and fencing) and the audit trail
are unchanged.
"""
from __future__ import annotations

from .capability_seams import CapabilitySeam, register_seam
from .ownership import REPOSITORY_DOMAIN

ROUTE_PREFIXES = ("/api/workflows/repo-repair/", "/api/workflows/repo-change/",
                  "/api/capabilities/github/repo-publication/")
_ID = r"[^/]+"
_REPAIR = "/api/workflows/repo-repair/" + _ID
_CHANGE = "/api/workflows/repo-change/" + _ID
_PUBLICATION = "/api/capabilities/github/repo-publication"
# Inspection, data management and recovery keep serving while the seam is
# down: reading a job, its source preview or patch; cancelling; recording
# that a retry needs a fresh approval; recovering after a restart; and
# reconciling or closing a publication's capacity. None starts new work.
EXEMPT_ROUTES = (
    ("GET", _REPAIR),
    ("GET", _REPAIR + "/source-preview"),
    ("POST", _REPAIR + "/source-recovery"),
    ("GET", _CHANGE),
    ("POST", _CHANGE + "/cancel"),
    ("POST", _CHANGE + "/retry"),
    ("POST", _CHANGE + "/recover"),
    ("GET", _PUBLICATION + "/jobs/" + _ID),
    ("GET", _PUBLICATION + "/jobs/" + _ID + "/patch"),
    ("GET", _PUBLICATION + "/repairs/" + _ID + "/jobs"),
    ("POST", _PUBLICATION + "/jobs/" + _ID + "/cancel"),
    ("POST", _PUBLICATION + "/jobs/" + _ID + "/reconcile"),
    ("POST", _PUBLICATION + "/jobs/" + _ID + "/close-capacity"),
)
UNAVAILABLE_CODE = "repository_capability_unavailable"
UNAVAILABLE_LABEL = "Repository work is unavailable: its capability seam is not active (see /api/runtime/status)"

repository_seam = CapabilitySeam(REPOSITORY_DOMAIN, capability="Repository work", route_prefixes=ROUTE_PREFIXES,
                                 exempt_routes=EXEMPT_ROUTES)
register_seam(repository_seam)


def repository_unavailable() -> bool:
    """True while the seam refuses new repository work (a never-attached seam admits)."""
    return repository_seam.evaluate() is not None


def repository_work_block() -> str | None:
    """Why repository work cannot start, or None: this seam first, then the #1184 model route."""
    if repository_unavailable():
        return UNAVAILABLE_CODE
    from src.model_fabric.near_tee_vertical import repository_repair_route_block
    return repository_repair_route_block()


__all__ = ["EXEMPT_ROUTES", "ROUTE_PREFIXES", "UNAVAILABLE_CODE", "UNAVAILABLE_LABEL", "repository_seam",
           "repository_unavailable", "repository_work_block"]

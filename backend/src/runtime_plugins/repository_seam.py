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

Consumers, each gated on the seam (a never-attached seam serves as before),
every refusal raised before any claim, approval consumption, process launch,
provider contact or remote write, so it is a proven pre-effect failure:

* the ``/api/workflows/repo-repair/*``, ``/api/workflows/repo-change/*`` and
  ``/api/capabilities/github/repo-publication/*`` routes
  (``CapabilitySeamMiddleware``: the shared typed 503), except the
  inspection, data-management and recovery routes in ``EXEMPT_ROUTES``;
* repository Task admission: the ``repository_work`` tool's availability, a
  General Task's creation and planning, and a native repository child before
  its claim (``repository_work_block``, beside the #1184 route block);
* WorkBoard dispatch of ``engineering.repo-repair.v1`` (admission returns
  blocked with no job; a claimed root moves to ``blocked`` before its
  preflight, proposal or process) and ``engineering.repo-change.v1`` (blocked
  before its preview admits a job);
* repository iteration consent and execution
  (``grant_repository_iteration_consent``, ``execute_repository_iteration``,
  before any approval is consumed) and native source preparation;
* a repair proposal before provider contact
  (``RepoRepairService.generate_proposal``);
* a repo-change resume before the approval is consumed
  (``_run_repo_change_after_approval``);
* publication ``prepare`` and ``execute`` before any job, approval or GitHub
  write (``RepoPublicationService``);
* the native software engineering fixture before its workspace;
* every sandbox process launch (``RootlessDockerRepoSandbox.execute_job``,
  inherited by the rootful executor, and the local and Node overrides):
  ``RepoSandboxError`` with the blocked terminal status, before any
  container, volume or supervisor exists.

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

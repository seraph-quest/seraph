"""The GitHub execution capability seam (#1335, ADR-036 §5): ``seraph.github.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.github.v1`` (its owner decides
whether new GitHub work is admitted) and the readiness-only Cordis plugin of
the same id (``runtime/cordis/src/plugins/github``), optional in the reviewed
profile. It has no service method, timer, queue or store.

**Boundary.** "GitHub execution" is Seraph's own GitHub API and CLI work that
is not repository work. Three provider roles (``PROVIDER_ROLES``), unchanged
under either owner:

* ``activity``: the operator's local ``gh`` reader (``github_cli.GhCliReader``,
  #1264), behind the GitHub activity source's login check, enable and daily
  collection (operator, manual-report and scheduled end-of-day triggers);
* ``source``: the bounded read-only GitHub issue/PR source
  (``project_source.ProjectSourceService``: ``sync`` and the item re-read of
  ``prepare_response``), read through the follow-through connection;
* ``publication``: the follow-through issue and comment writes
  (``github_followthrough.GitHubFollowthroughService``: ``prepare`` and the
  approved ``execute``), whatever asks for them: the cockpit route, a WorkBoard
  ``work.github-followthrough.v1`` task, a guardian routine's publication child
  or a project-source response.

Not this seam (no double gate):

* repository publication (``/api/capabilities/github/repo-publication/*``:
  branch, git objects and the ready PR) is repository work owned by
  ``seraph.repository.v1``; it reaches GitHub through the same follow-through
  transport (``request_repo_publication``) and the project-source re-read
  (``project_source_publication_binding``) but is admitted only at the
  repository seam's own points, never here;
* MCP GitHub servers are external adapters (``seraph.external-adapters.v1``);
* the GitHub connection, its finite consent and its revocation stay with the
  trust and connections owners: none of them contacts GitHub;
* there is no GitHub webhook receiver and no GitHub sync service in Seraph.

**Admission, not interruption** (as the repository and mail seams). The seam
decides once, as the last step before the commit that admits the work, inside
that commit's transaction where it has one:

* activity collection: inside the run-row insert of ``collect_day`` (no await
  between the check and the insert's commit); a refusal leaves no run row and
  starts no ``gh``. The login check and the enable read only ``GET /user``
  and admit nothing durable: they are refused at entry, before any ``gh``
  starts (the enable before its consent row is written);
* source sync and a response's item re-read: at entry, before the first
  GitHub read; they have no admitting commit before their reads;
* publication ``prepare``: inside the durable job's admission insert
  (``admit_job``'s ``admission_authority_check``); an exact replay is answered
  before it. A refusal leaves no job, payload, approval or reservation;
* publication ``execute``: inside the approval-consuming awaiting_approval ->
  queued transition (``resume_approved_job``'s ``queue_authority_check``, in
  the same writer that consumes the approval). A refusal rolls that writer
  back: the job still awaits its approval, the approval is still approved and
  unspent, and there is no lease, reservation, intent or GitHub contact. Once
  queued, the claim, reservation, intent, POST and readback run to the end
  whatever the seam says; nothing asks the seam between admission and the
  external call.

Write-free fast-fails come first where a caller would otherwise admit its own
work around a refused publication: a WorkBoard GitHub task's first admission
(blocked with no root) and a guardian routine's publication step (decided
read-only before the parent is reclaimed, so no attempt is spent; adopting an
already-admitted publication is never refused).

The approval is consumed only through that seam-admitted transition:
``transition_job`` refuses any other awaiting_approval -> queued transition of
a ``github_followthrough_v1`` job (no ``queue_authority_check``), and the
generic workflow controls refuse the kind outright.

Work past its admitting commit runs to its own end even if the seam closes
later. A refusal therefore never spends an approval, holds a reservation,
quarantines anything or leaves an unknown external effect. Inspection,
cancel, capacity close and reconcile (a readback of an already-recorded
effect) stay exempt, so the operator can always inspect and clean up.

Consumers (a never-attached seam serves as before):

* the GitHub activity, project-source and follow-through routes
  (``CapabilitySeamMiddleware``: the shared typed 503), except the routes in
  ``EXEMPT_ROUTES``;
* the admission points above, through ``require`` (``GitHubFollowthroughError``),
  ``require_activity`` (``GitHubActivityError``), ``admission_check`` (the
  in-transaction form of ``require``) and ``available``.

Authority still comes only from ``seraph-trust``: consent, grants, exact
approvals, the durable job ledger (at-most-once intent and fencing) and the
audit trail are unchanged. The boot cutover moves this domain only
on that boot's proof (``cutover.PROOF_GATED_DOMAINS``, #1211).

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from types import MappingProxyType
from typing import Any

from .capability_seams import CapabilitySeam, CapabilityUnavailable, SeamBlock, register_seam
from .ownership import GITHUB_DOMAIN

DOMAIN = GITHUB_DOMAIN
# The one typed code a refused admission carries (HTTP 503, a board or routine reason).
UNAVAILABLE_CODE = "github_capability_unavailable"
RECOVERY_ACTION = "restore_github_capability"
# Service definition: provider role -> the Python entry points that admit its work.
PROVIDER_ROLES = MappingProxyType({
    "activity": ("src.integrations.github_activity:GitHubActivityService.check_gh_login",
                 "src.integrations.github_activity:GitHubActivityService.enable_source",
                 "src.integrations.github_activity:GitHubActivityService.collect_day"),
    "source": ("src.integrations.project_source:ProjectSourceService.sync",
               "src.integrations.project_source:ProjectSourceService.prepare_response"),
    "publication": ("src.extensions.github_followthrough:GitHubFollowthroughService.prepare",
                    "src.extensions.github_followthrough:GitHubFollowthroughService.execute"),
})

_G = "/api/capabilities/github"
_ID = r"[^/]+"
# Exact subtrees, never the bare ``/api/capabilities/github/`` prefix: the
# repository seam owns ``/api/capabilities/github/repo-publication/``.
ROUTE_PREFIXES = (_G + "/activity", _G + "/project-source", _G + "/prepare", _G + "/jobs/")
# Inspection, the activity source's revocation and stop, cancellation, capacity close and
# reconcile keep serving while the seam is down; none admits new GitHub work.
# The connection routes (``/connection``) are not this seam's: they never contact GitHub.
# Project-source findings and watch views only read stored snapshots.
EXEMPT_ROUTES = (
    ("GET", _G + r"/activity(?:/.*)?"),
    ("POST", _G + "/activity/revoke"),
    ("POST", _G + "/activity/other-identity-sources/" + _ID + "/stop"),
    ("GET", _G + r"/project-source(?:/.*)?"),
    ("POST", _G + "/project-source/findings"),
    ("POST", _G + "/project-source/watch-view"),
    ("GET", _G + "/jobs/" + _ID),
    ("POST", _G + "/jobs/" + _ID + "/cancel"),
    ("POST", _G + "/jobs/" + _ID + "/close-capacity"),
    ("POST", _G + "/jobs/" + _ID + "/reconcile"),
)


def _details() -> dict[str, Any]:
    return {"roles": sorted(PROVIDER_ROLES)}


github_seam = CapabilitySeam(DOMAIN, capability="GitHub execution", route_prefixes=ROUTE_PREFIXES,
                             exempt_routes=EXEMPT_ROUTES, details=_details)
register_seam(github_seam)


def available() -> bool:
    """Whether new GitHub work may be admitted now (synchronous, in memory)."""
    return github_seam.evaluate() is None


def _extra(block: SeamBlock) -> dict[str, Any]:
    return {"domain": block.domain, "state": block.state, "reason": block.reason,
            "recovery_action": block.recovery_action}


def require() -> None:
    """Raise the typed 503 ``GitHubFollowthroughError`` before new GitHub work is admitted."""
    try:
        github_seam.require()
    except CapabilityUnavailable as exc:
        from src.extensions.github_followthrough import GitHubFollowthroughError
        error = GitHubFollowthroughError(UNAVAILABLE_CODE, exc.block.recovery, status_code=503)
        error.extra = _extra(exc.block)
        raise error from None


def require_activity() -> None:
    """The GitHub activity form: the typed 503 ``GitHubActivityError``."""
    try:
        github_seam.require()
    except CapabilityUnavailable as exc:
        from src.integrations.github_activity import GitHubActivityError
        error = GitHubActivityError(UNAVAILABLE_CODE, status_code=503)
        error.extra = _extra(exc.block)
        raise error from None


async def admission_check(_db: Any, _run: Any) -> None:
    """The in-transaction admission check (``admit_job``/``transition_job``): the last step before the commit."""
    require()


__all__ = ["DOMAIN", "EXEMPT_ROUTES", "PROVIDER_ROLES", "RECOVERY_ACTION", "ROUTE_PREFIXES", "UNAVAILABLE_CODE",
           "admission_check", "available", "github_seam", "require", "require_activity"]

"""The calendar capability seam (#1334, ADR-036 §5): ``seraph.calendar.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.calendar.v1`` (its owner decides
whether new Calendar work is admitted) and the readiness-only Cordis plugin of
the same id (``runtime/cordis/src/plugins/calendar``), optional in the reviewed
profile. It has no service method, timer, queue or store.

Providers: the retained Python Calendar runtime, unchanged under either owner,
in three roles (``PROVIDER_ROLES``): ``control`` (the durable connection
verification, ``calendar_controls.run_control`` with ``calendar_connection_verify``),
``read`` (the consented, field-masked event-list read
``api.calendar.read_consented_events`` and the calendar provider of the
connected-source sync ``ConnectionSyncService.synchronize``) and ``reschedule``
(the exact owned-event reschedule runtime ``calendar_reschedule_runtime``: pair
identity verification, preview, the conditional write and read-only
observation). None has a process-lifetime start or stop step, so the seam has
no activate or deactivate hook. ``seraph.connections.v1`` keeps only the
connection and credential references.

**Admission, not interruption** (as the mail, repository and documents seams).
The seam decides once, as the last step before the commit that admits the
work, inside that commit's transaction:

* a connection verification, a calendar connection sync, an identity
  verification, a preview or an observation: inside the durable job's
  admission insert (``admit_job``'s ``admission_authority_check``), so a
  refusal leaves no job, lease, intent or contact; an exact replay of already
  admitted work is answered before the check, as before;
* the reschedule write: inside its paused -> queued transition
  (``transition_job``'s ``queue_authority_check``, after the writer's last
  await), the commit that starts ``execute``. A refusal leaves the operation
  paused with its approval unspent, no lease and no contact. Once queued, the
  pre-write reads, the write-once intent (``claim_intent``, which consumes the
  approval) and the conditional Google PATCH run to the end whatever the seam
  says: nothing asks the seam between the admission and the PATCH. ``execute``
  also fast-fails at entry, before it writes anything;
* a consented event-list read (``GET /calendar/connections/{id}/events``): it
  has no admitting commit (a bounded read with no job, approval or lease), so
  the route gate is its one check, before any provider contact;
* a Cordis bound adapter operation (``calendar.read_events``): inside the
  governed job's admission insert (``admit_service_job`` -> ``admit_job``),
  with a write-free fast-fail at entry. Past that insert the governed job is
  admitted work and the inner read is never asked again.

Work past its admitting commit runs to its own end even if the seam closes
later. A refusal therefore never spends an approval, holds capacity,
quarantines anything or leaves an unknown external effect. A read-only
observation of an in-doubt write is new work too: it waits until the seam is
active again, and the unknown effect stays recorded meanwhile.

Consumers (a never-attached seam serves as before):

* the ``/api/calendar/*`` and ``/api/capabilities/calendar/*`` routes
  (``CapabilitySeamMiddleware``: the shared typed 503), except the inspection,
  setup, consent, approval decision, cancel and revocation routes and the
  routes owned by other domains (meeting-prep tasks and reschedule tasks:
  dispatch; governed schedules: scheduler; sync status, item reads and
  reconciliation: connections), listed in ``EXEMPT_ROUTES``;
* the admission points above, through ``admission_check`` (a 503
  ``CalendarCapabilityUnavailable`` with ``calendar_capability_unavailable``)
  and the write-free fast-fails ``require`` and ``require_native``
  (``NativeServiceBlocked``).

Background owners (#1385): two owners in other domains read Calendar. Each keeps
its owner and is admitted by this seam at its own admitting commit, through
``admission_check``: the WorkBoard meeting-prep source read
(``seraph.dispatch.v1``) inside the ``calendar_meeting_prep`` job's admission
insert (on the direct board path a refusal discards the pending board claim as
proved absent and blocks the task with ``calendar_capability_unavailable``, and
a read-only pre-claim fast-fail keeps a closed seam from claiming an attempt; on
the communications path a fast-fail before publication makes it a visible
question with nothing published, and a seam that closes after publication is
refused in the guard and closes the source as ``source_preparation_failed``,
not re-run), and the governed
due-event observation (``seraph.scheduler.v1``) inside the transaction that
reserves and claims the occurrence (a refusal rolls it back; the scheduled run
ends ``blocked`` and ``background_job_status`` records the block until an
admitted occurrence clears it). ``POST /api/calendar/prep`` and
``POST /api/calendar/schedules`` only create the task or schedule, so they stay
exempt.

The observer's calendar context source (``gather_calendar``, read by the
context refresh and so by the ``calendar_scan`` job) keeps its
``seraph.observer.v1`` owner, which decides whether it runs at all, and also
contacts Google only while this seam admits it (#1360): it asks
``calendar_seam.evaluate()`` right before the fetch, returns no events on a
refusal and records the block under ``observer:calendar_context`` until an
admitted contact clears it. It has no admitting commit (a bounded read with no
job, approval or lease), so that check is its one check.

Not gated: connection revocation and consent revocation (local data
management). There are no calendar agent tools, so no tool list changes. The boot cutover moves
this domain only on that boot's proof (``cutover.PROOF_GATED_DOMAINS``, #1211).

Authority still comes only from ``seraph-trust``: consent, exact approvals, the
durable job ledger (at-most-once intent and fencing) and the audit trail are
unchanged.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from types import MappingProxyType
from typing import Any

from .capability_seams import CapabilitySeam, CapabilityUnavailable, register_seam
from .ownership import CALENDAR_DOMAIN

DOMAIN = CALENDAR_DOMAIN
# The one typed code a refused admission carries (HTTP 503 or a NativeServiceBlocked reason).
UNAVAILABLE_CODE = "calendar_capability_unavailable"
# Service definition: provider role -> the Python entry points that admit its work.
PROVIDER_ROLES = MappingProxyType({
    "control": ("src.integrations.calendar_controls:run_control",),
    "read": ("src.api.calendar:read_consented_events",
             "src.integrations.connection_sync:ConnectionSyncService.synchronize",
             # #1385: background owners of other domains, admitted here.
             "src.scheduler.scheduled_jobs:_run_governed_calendar_observation",
             "src.work_board.dispatcher:WorkBoardDispatcher._execute_direct_adapter"),
    "reschedule": ("src.integrations.calendar_reschedule_runtime:verify_pair",
                   "src.integrations.calendar_reschedule_runtime:preview",
                   "src.integrations.calendar_reschedule_runtime:execute",
                   "src.integrations.calendar_reschedule_runtime:observe"),
})
# The Cordis bound adapter operations (``bound_adapters.OPERATIONS``) this seam admits.
ADAPTER_OPERATIONS = frozenset({"calendar.read_events"})

ROUTE_PREFIXES = ("/api/calendar/", "/api/capabilities/calendar/")
# Inspection, setup, consent, decisions, cancellation and data management keep
# serving while the seam is down; none of them contacts Google or admits
# calendar work. Meeting-prep and reschedule tasks (dispatch), governed
# schedules (scheduler) and sync status/items/reconciliation (connections)
# belong to other domains and are not gated here.
_C = "/api/calendar"
_R = "/api/capabilities/calendar/reschedule"
_ID = r"[^/]+"
EXEMPT_ROUTES = (
    # Every GET except the consented event-list read, which contacts Google.
    ("GET", _C + r"/(?!connections/[^/]+/events\Z).+"),
    ("GET", _R + r"/.+"),
    ("POST", _C + "/connections"),
    ("DELETE", _C + "/connections/" + _ID),
    ("POST", _C + "/read-consents"),
    ("DELETE", _C + "/read-consents/" + _ID),
    ("POST", _C + "/prep"),
    ("POST", _C + "/schedules"),
    ("POST", _C + "/connections/" + _ID + "/sync/items/" + _ID),
    ("POST", _C + "/connections/" + _ID + "/sync/" + _ID + "/reconcile"),
    ("POST", _R + "/profiles"),
    ("POST", _R + "/profiles/" + _ID + "/revoke"),
    ("POST", _R + "/consents"),
    ("POST", _R + "/consents/" + _ID + "/revoke"),
    ("POST", _R + "/tasks"),
    ("POST", _R + "/operations/" + _ID + "/decision"),
    ("POST", _R + "/operations/" + _ID + "/cancel"),
)


def _details() -> dict[str, Any]:
    return {"roles": sorted(PROVIDER_ROLES), "adapter_operations": sorted(ADAPTER_OPERATIONS)}


calendar_seam = CapabilitySeam(DOMAIN, capability="Calendar capability", route_prefixes=ROUTE_PREFIXES,
                               exempt_routes=EXEMPT_ROUTES, details=_details)
register_seam(calendar_seam)


def available() -> bool:
    """Whether new calendar work may be admitted now (synchronous, in memory)."""
    return calendar_seam.evaluate() is None


def require() -> None:
    """Raise the typed 503 ``CalendarCapabilityUnavailable`` before new work is admitted; nothing has started."""
    try:
        calendar_seam.require()
    except CapabilityUnavailable as exc:
        from src.integrations.calendar_controls import CalendarCapabilityUnavailable
        block = exc.block
        raise CalendarCapabilityUnavailable(
            block.recovery, recovery_action=block.recovery_action,
            extra={"domain": block.domain, "state": block.state, "reason": block.reason}) from None


async def admission_check(_db: Any, _run: Any) -> None:
    """``admit_job``/``queue_job``'s in-transaction authority check: the last step before the commit."""
    require()


def require_native() -> None:
    """The Cordis bound adapter form: ``NativeServiceBlocked(calendar_capability_unavailable)``."""
    if calendar_seam.evaluate() is not None:
        from .dispatch import NativeServiceBlocked
        raise NativeServiceBlocked(UNAVAILABLE_CODE)


__all__ = ["ADAPTER_OPERATIONS", "DOMAIN", "EXEMPT_ROUTES", "PROVIDER_ROLES", "ROUTE_PREFIXES", "UNAVAILABLE_CODE",
           "admission_check", "available", "calendar_seam", "require", "require_native"]

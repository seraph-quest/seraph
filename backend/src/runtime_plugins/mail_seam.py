"""The mail capability seam (#1333, ADR-036 §5): ``seraph.mail.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.mail.v1`` (its owner decides
whether new mail work is admitted) and the readiness-only Cordis plugin of the
same id (``runtime/cordis/src/plugins/mail``), optional in the reviewed
profile. It has no service method, timer, queue or store.

Providers: the retained Python mail runtime, unchanged under either owner, in
two roles (``PROVIDER_ROLES``): ``read`` (the durable Gmail source control,
``gmail_controls.run_mail_source_control``, behind connection verification,
label refresh, message scan and bound message reads) and ``reply`` (the exact
reply runtime ``mail_reply_runtime``: pair identity verification, preview,
the send-once execution and read-only sent-mailbox observation). Neither has a
process-lifetime start or stop step, so the seam has no activate or deactivate
hook. ``seraph.connections.v1`` keeps only the connection and credential
references and its own sync service.

**Admission, not interruption** (as the repository and documents seams). The
seam decides once, as the last step before the commit that admits the work,
inside that commit's transaction:

* a source read, identity verification, preview or observation: inside the
  durable job's admission insert (``admit_job``'s ``admission_authority_check``),
  so a refusal leaves no job, lease, intent or contact; an exact replay of an
  already admitted request is answered before the check, as before;
* a send attempt: inside its paused -> queued transition (``transition_job``'s
  ``queue_authority_check``, after the writer's last await), the commit that
  starts ``execute``. A refusal leaves the reply paused with its approval
  unspent, no lease and no contact. Once queued, the pre-send reads, the
  send-once intent (``claim_intent``, which consumes the approval) and the Gmail
  POST run to the end whatever the seam says. There is no separate mail outbox:
  the send-once intent is the at-most-once record of the send, and nothing asks
  the seam between it and the POST. ``execute`` also fast-fails at entry, before
  it writes anything;
* a Cordis bound adapter operation (``gmail.read_message``,
  ``gmail.send_reviewed_reply``): inside the governed job's admission insert
  (``admit_service_job`` -> ``admit_job``'s ``admission_authority_check``),
  with a write-free fast-fail at entry. Past that insert the governed job is
  admitted work: the inner owner runs with ``seam_admitted=True`` and is never
  asked again.

Work past its admitting commit runs to its own end even if the seam closes
later. A refusal therefore never spends an approval, holds capacity,
quarantines anything or leaves an unknown external effect. A read-only
observation of an in-doubt send is new work too: it waits until the seam is
active again, and the unknown effect stays recorded meanwhile.

Consumers (a never-attached seam serves as before):

* the ``/api/capabilities/mail/*`` routes (``CapabilitySeamMiddleware``: the
  shared typed 503), except the reads, setup, consent, approval decision,
  cancel and revocation routes, and the routes owned by other domains (draft
  tasks, watches, connection sync), listed in ``EXEMPT_ROUTES``;
* the admission points above, through ``admission_check`` (a 503
  ``GmailReadError`` with ``mail_capability_unavailable``) and the
  write-free fast-fails ``require`` and ``require_native``
  (``NativeServiceBlocked``); the Cordis send route also fast-fails before it
  records the approval decision.

Not gated (owned elsewhere, unchanged): the WorkBoard reply-draft preparation
(``seraph.dispatch.v1``), the governed Gmail metadata watch scan
(``seraph.scheduler.v1``), connection sync (``seraph.connections.v1``) and the
end-of-day report email (``seraph.scheduler.v1``). There are no mail agent
tools, so no tool list changes. The boot cutover never moves this domain
(``cutover.OPERATOR_ONLY_DOMAINS``).

Authority still comes only from ``seraph-trust``: consent, exact approvals, the
durable job ledger (at-most-once intent and fencing) and the audit trail are
unchanged.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from types import MappingProxyType
from typing import Any

from .capability_seams import CapabilitySeam, CapabilityUnavailable, register_seam
from .ownership import MAIL_DOMAIN

DOMAIN = MAIL_DOMAIN
# The one typed code a refused admission carries (HTTP 503 or a NativeServiceBlocked reason).
UNAVAILABLE_CODE = "mail_capability_unavailable"
# Service definition: provider role -> the Python entry points that admit its work.
PROVIDER_ROLES = MappingProxyType({
    "read": ("src.integrations.gmail_controls:run_mail_source_control",),
    "reply": ("src.integrations.mail_reply_runtime:verify_pair", "src.integrations.mail_reply_runtime:preview",
              "src.integrations.mail_reply_runtime:execute", "src.integrations.mail_reply_runtime:observe"),
})
# The Cordis bound adapter operations (``bound_adapters.OPERATIONS``) this seam admits.
ADAPTER_OPERATIONS = frozenset({"gmail.read_message", "gmail.send_reviewed_reply"})

ROUTE_PREFIXES = ("/api/capabilities/mail/",)
# Inspection, setup, consent, decisions, cancellation and data management keep
# serving while the seam is down; none of them contacts Gmail or admits mail
# work. Draft tasks (dispatch), watches (scheduler) and connection sync
# (connections) belong to other domains and are not gated here.
_M = "/api/capabilities/mail"
_ID = r"[^/]+"
EXEMPT_ROUTES = (
    ("GET", _M + r"/.+"),
    ("POST", _M + "/connections"),
    ("DELETE", _M + "/connections/" + _ID),
    ("POST", _M + "/read-consents"),
    ("POST", _M + "/read-consents/" + _ID + "/model-consent"),
    ("POST", _M + "/read-consents/" + _ID + "/revoke"),
    ("POST", _M + "/reply-tasks"),
    ("POST", _M + "/reply-profiles"),
    ("POST", _M + "/reply-profiles/" + _ID + "/revoke"),
    ("POST", _M + "/reply-sends/" + _ID + "/decision"),
    ("POST", _M + "/reply-sends/" + _ID + "/cancel"),
    ("POST", _M + "/watches"),
    ("POST", _M + "/connections/" + _ID + "/sync"),
    ("POST", _M + "/connections/" + _ID + "/sync/items/" + _ID),
    ("POST", _M + "/connections/" + _ID + "/sync/" + _ID + "/reconcile"),
)


def _details() -> dict[str, Any]:
    return {"roles": sorted(PROVIDER_ROLES), "adapter_operations": sorted(ADAPTER_OPERATIONS)}


mail_seam = CapabilitySeam(DOMAIN, capability="Mail capability", route_prefixes=ROUTE_PREFIXES,
                           exempt_routes=EXEMPT_ROUTES, details=_details)
register_seam(mail_seam)


def available() -> bool:
    """Whether new mail work may be admitted now (synchronous, in memory)."""
    return mail_seam.evaluate() is None


def require() -> None:
    """Raise the typed 503 ``GmailReadError`` before new mail work is admitted; nothing has started yet."""
    try:
        mail_seam.require()
    except CapabilityUnavailable as exc:
        from src.integrations.gmail_read import GmailReadError
        block = exc.block
        error = GmailReadError(UNAVAILABLE_CODE, block.recovery, status_code=503,
                               recovery_action=block.recovery_action)
        error.extra = {"domain": block.domain, "state": block.state, "reason": block.reason}
        raise error from None


async def admission_check(_db: Any, _run: Any) -> None:
    """``admit_job``'s in-transaction ``admission_authority_check``: the last step before the insert commits."""
    require()


async def already_admitted(_db: Any, _run: Any) -> None:
    """The queue check of a send the Cordis governed job's commit already admitted (#1386).

    That admission is never re-decided (``seam_admitted=True``), so this admits as is.
    It exists because ``transition_job`` refuses an approved send's paused -> queued
    transition from any caller that brings no seam-aware ``queue_authority_check``."""


def require_native() -> None:
    """The Cordis bound adapter form: ``NativeServiceBlocked(mail_capability_unavailable)``."""
    if mail_seam.evaluate() is not None:
        from .dispatch import NativeServiceBlocked
        raise NativeServiceBlocked(UNAVAILABLE_CODE)


__all__ = ["ADAPTER_OPERATIONS", "DOMAIN", "EXEMPT_ROUTES", "PROVIDER_ROLES", "ROUTE_PREFIXES", "UNAVAILABLE_CODE",
           "admission_check", "already_admitted", "available", "mail_seam", "require", "require_native"]

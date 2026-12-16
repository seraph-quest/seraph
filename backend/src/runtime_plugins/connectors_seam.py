"""The connector SDK seam (#1309, ADR-036 §5): ``seraph.connectors.v1`` in ``seraph-capabilities``.

Service definition: the domain row ``seraph.connectors.v1`` and the
readiness-only Cordis plugin of the same id (``runtime/cordis/src/plugins/connectors``),
optional in the reviewed profile. Its closed config maps each composed
connector id to the sha256 of its ``seraph-connector-manifest.v1`` manifest
(``src.connectors.manifest``); ``composition.validate_profile`` refuses a
missing, invalid or changed manifest before boot, and ``profiles.compose_profile``
refuses a ``seraph.connectors.v1#provider_<id>`` patch row that names a
connector with no reviewed manifest. It has no service method, timer, queue
or store.

Providers: since #1553 M1 the closed reviewed registry ``CONNECTOR_PROVIDERS``
names four connectors (gmail, google_calendar, github, forgejo); each is
digest-pinned by the composition config, and ``composition.validate_profile``
refuses a missing, invalid or changed manifest before boot. The admission points
below gate SDK connector work (proven on fakes: tests replace
``CONNECTOR_RUNTIMES`` with fakes); the generic runtime table itself is still
empty, so no native SDK provider can connect, read or send through it yet, and
the migrated Gmail/Calendar/GitHub/Forgejo journeys run through their existing
owners and their own seams instead. Slice 2's one admission point is
``connectors.connections.finish_connect``: the check is the last step of
the writer transaction that consumes a PKCE login (before the token
request); a refusal consumes nothing and is recorded under
``connector:<connector_id>`` (source ``capability_seam``). Slice 3 adds the
second: a connector read job (``connectors.runner.run_read``) is admitted by
``admit_job``'s ``admission_authority_check``, whose last step, after the
binding, connection, grant and selector checks and inside the admitting
transaction, is ``connectors_seam.evaluate()``; a refusal leaves no job, lease
or contact and is recorded the same way. Past that commit the read runs to its
end whatever the seam says. Disconnect, grant creation and revocation and the
credential handle's per-call checks are never gated by the seam. Slice 4 adds
two more, both decided last inside their admitting transaction: a draft
(``connectors.sender.create_draft``, in ``admit_job``'s check; a refusal leaves
no job, approval or key) and a send (``connectors.sender.send_draft``, in the
accepted -> queued ``queue_authority_check`` that also consumes the exact
approval and claims the send-once intent; a refusal leaves the approval
approved and unspent, no intent, lease, attempt or contact). Past that commit a
send runs to its end whatever the seam says; its readback is new admitted read
work and asks the seam again.

Consumers: the composition dump's ``connectors`` block and capability runtime
status. Authority still comes only from ``seraph-trust``. The boot cutover
moves this domain only on that boot's proof (``cutover.PROOF_GATED_DOMAINS``, #1211).

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from typing import Any

from .capability_seams import CapabilitySeam, register_seam
from .ownership import CONNECTORS_DOMAIN

DOMAIN = CONNECTORS_DOMAIN
# The one typed code a refused admission will carry (later slices).
UNAVAILABLE_CODE = "connectors_capability_unavailable"


def _details() -> dict[str, Any]:
    from src.connectors.manifest import CONNECTOR_PROVIDERS
    return {"reviewed_providers": sorted(CONNECTOR_PROVIDERS)}


connectors_seam = CapabilitySeam(DOMAIN, capability="Connectors capability", details=_details)
register_seam(connectors_seam)


def available() -> bool:
    """Whether new connector work may be admitted now (synchronous, in memory)."""
    return connectors_seam.evaluate() is None


__all__ = ["DOMAIN", "UNAVAILABLE_CODE", "available", "connectors_seam"]

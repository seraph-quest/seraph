"""The management-only boot: Seraph without its reviewed Cordis runtime (#1210, #1026 D3 and review item 9).

The managed launcher (``manage.sh local up`` and ``manage.sh -e prod host``)
checks the reviewed Node and the built ``runtime/cordis`` package before it
starts the backend. When either is missing it passes the check's typed reason
in ``SERAPH_MANAGEMENT_ONLY`` and the backend boots **management-only**:

* the mandatory providers activate as always (state, authority, audit, tasks,
  vault), so sign-in, the vault and the audit trail are the real ones;
* status, sign-in, composition and maintenance, consent withdrawal and the
  settings, user and vault routes answer, with no provider key needed;
* every other HTTP route answers the typed 503 and every WebSocket the 1013
  close, with the reason ``management_only_<cause>`` and the exact fix. That
  includes the few settings-domain routes that run work instead of changing
  configuration (``SETTINGS_WORK_ROUTES``);
* no agent service, scheduler or dispatch lifecycle, capability seam, adapter
  or Cordis child starts. The retention jobs do run: deleting data past its
  retention never depends on a plugin (#1025).

It is not the legacy composition: a domain the operator rolled back to the
legacy owner stays recorded as such and serves again at the next full boot, but
it does not run here. The mode only ever restricts a boot, is decided once by
the launcher, and ends with a restart once the runtime is available.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

import re

from .bridge import cordis_recovery

REASON_PREFIX = "management_only_"
RECOVERY_ACTION = "restore_cordis_runtime"
# What an unusable launcher value means: still management-only, never a full boot.
UNKNOWN_CAUSE = "runtime_unavailable"
_CAUSE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")

# Routes of the settings domain that run work (inference, a report, an email, a
# WorkBoard task) instead of reading or changing configuration.
# ``tests/test_management_only_1210.py`` classifies every settings-domain route,
# so a new one fails the test until it is listed on one side.
SETTINGS_WORK_ROUTES = frozenset({
    ("POST", "/api/settings/model-fabric/canary"),
    ("POST", "/api/settings/model-fabric/near-tee/embedding-reindex"),
    ("POST", "/api/settings/end-of-day-report/manual"),
    ("POST", "/api/settings/end-of-day-report/test-email"),
    ("POST", "/api/user/onboarding/starter"),
})


def management_only_cause() -> str | None:
    """Why the launcher started this process management-only, or ``None`` for a full boot."""
    from config.settings import settings
    value = settings.seraph_management_only.strip()
    if not value:
        return None
    return value if _CAUSE.fullmatch(value) else UNKNOWN_CAUSE


def management_only_reason(cause: str) -> str:
    return REASON_PREFIX + cause


def management_only_recovery(reason: str) -> str:
    """The operator text for a ``management_only_<cause>`` reason, with the launcher's exact fix."""
    from config.settings import settings
    cause = reason.removeprefix(REASON_PREFIX)
    fix = cordis_recovery("blocked", cause, native_host=settings.seraph_host_mode.strip().lower() == "native")
    return (f"Seraph is running management-only because its Cordis runtime is not available ({cause}). Sign-in, status, "
            f"settings and the vault work; chat, scheduled work, channels and agent work are off. Fix: {fix}")


def is_settings_work(method: str, path: str) -> bool:
    return (method.upper(), path) in SETTINGS_WORK_ROUTES


def management_only_status() -> dict[str, object]:
    """The ``management_only`` block of ``/api/runtime/status``, from the attached interface gate."""
    from .interfaces import interface_gate
    cause = interface_gate.management_only
    if cause is None:
        return {"active": False, "reason": None, "recovery_action": None, "recovery": None}
    reason = management_only_reason(cause)
    return {"active": True, "reason": reason, "recovery_action": RECOVERY_ACTION,
            "recovery": management_only_recovery(reason)}


__all__ = ["REASON_PREFIX", "RECOVERY_ACTION", "SETTINGS_WORK_ROUTES", "UNKNOWN_CAUSE", "is_settings_work",
           "management_only_cause", "management_only_reason", "management_only_recovery", "management_only_status"]

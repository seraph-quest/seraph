"""The documents capability seam: ``seraph.documents.v1`` (#1330, ADR-036 §4/§5).

One optional ``seraph-capabilities`` domain owns the local document runtime:

* **Service definition.** ``DOMAIN`` and ``PROVIDER_ROLES``: the three
  provider roles and the Python entry point that launches each one. The
  Cordis plugin of the same id (``runtime/cordis/src/plugins/documents``) is
  readiness-only: it never forwards a call, starts a timer or executes work.
* **Providers.** The retained Python mechanism, unchanged under either owner:
  ``read`` (``DocumentService.parse`` and its confined read child), ``compare``
  (``document_compare_native.execute``, its supervisor and compare child) and
  ``render`` (``document_build_native.invoke``, the build child under the same
  supervisor). ``DocumentService`` registers itself while it is started
  (``provide``/``withdraw``) so status can say whether the read provider and
  its upload profile are up.
* **Consumers.** Every launch of a new document child asks ``require`` (read,
  compare) or ``available`` (the ``document_prepare``/``document_build`` task
  tools are not offered) first. The check sits before any admission side
  effect that could leave a child, capacity checkpoint or Unknown effect, so a
  blocked seam yields the existing not-launched/pre-contact outcome.
  Recovery, reap, cleanup, readback and stop paths never ask: losing the seam
  never strands a child that already runs.

Authority never comes from here. Consent, grants, fencing and the audit trail
stay with ``seraph-trust`` and the existing document owners; this seam only
decides whether a new document child may launch at all.

Activation follows the interface gate (#1208): the seam is **activated**
when the booted profile selects ``seraph-capabilities`` and the domain's
owner row is ``ready`` (an entirely unseeded inventory counts as its legacy
owner); a ``cordis`` owner additionally needs the running child to prove the
reviewed plugin digest on every check. An unattached seam (host CLIs, a bare
``create_app()`` without its lifespan) lets every launch through, as before.
The boot cutover never moves this domain (``cutover.OPERATOR_ONLY_DOMAINS``).

Optional: a blocked seam degrades only documents. Nothing else asks it.

Convergence with the shared capability-seam helper (#1327,
``runtime_plugins.capability_seams.CapabilitySeam``): this seam already uses its
block-reason vocabulary (``capability_owner_<state>``,
``capability_bundle_not_selected``, ``capability_not_activated``,
``cordis_boot_proof_missing``) and its attach/refresh/detach/evaluate shape;
once that helper is on ``develop`` this class becomes
``CapabilitySeam(DOMAIN, capability="documents")`` plus the read-provider
status and the ``BoardError`` wrapper below.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
from types import MappingProxyType
from typing import Any

from .ownership import DOCUMENTS_DOMAIN

logger = logging.getLogger(__name__)

DOMAIN = DOCUMENTS_DOMAIN
BUNDLE = "seraph-capabilities"
ACTIVATED_EVENT = "runtime_documents_activated"
# The one typed code a blocked launch raises (HTTP 503 through BoardError).
UNAVAILABLE_CODE = "documents_capability_unavailable"
# Service definition: provider role -> the Python entry point that launches it.
PROVIDER_ROLES = MappingProxyType({
    "read": "src.work_board.documents:DocumentService.parse",
    "compare": "src.work_board.document_compare_native:execute",
    "render": "src.work_board.document_build_native:invoke",
})
# The task tools whose invocation launches a document provider.
TASK_TOOLS = frozenset({"document_prepare", "document_build"})


def documents_recovery(reason: str) -> tuple[str, str]:
    """(recovery_action, operator text) for one block reason; names routes and settings, never values."""
    if reason == "capability_bundle_not_selected":
        return ("select_capabilities_profile",
                "This process booted a profile without the seraph-capabilities bundle. Restart with the local or "
                "prod profile (COMPOSITION_PROFILE) to run documents.")
    if reason in {"cordis_boot_proof_missing", "cordis_plugin_not_running"}:
        return ("start_cordis_or_roll_back",
                "The documents seam is Cordis-owned and the running Cordis child does not prove its plugin. Start "
                "the Cordis runtime and restart, or roll the domain back with POST "
                "/api/runtime/composition/domains/seraph.documents.v1/owner {\"target\": \"legacy\"}; the legacy "
                "owner runs the same document providers.")
    if reason.startswith("capability_owner_"):
        return ("finish_owner_transition",
                "An owner transition of the documents seam is in progress or blocked; finish it (cutover or "
                "rollback) at a higher epoch through /api/runtime/composition, or restart Seraph.")
    if reason == "composition_dependency_missing":
        return ("restart", "The documents owner row is missing; restart Seraph to seed the runtime inventory.")
    if reason == "composition_inventory_invalid":
        return ("repair_inventory", "Repair the runtime composition inventory (a malformed owner row fails closed).")
    return ("restart", "Restart Seraph; if it stays blocked check /api/runtime/status (documents_runtime).")


@dataclass(frozen=True)
class DocumentsBlock:
    state: str
    reason: str

    @property
    def recovery_action(self) -> str:
        return documents_recovery(self.reason)[0]

    @property
    def recovery(self) -> str:
        return documents_recovery(self.reason)[1]

    def payload(self) -> dict[str, Any]:
        return {"domain": DOMAIN, "state": self.state, "reason": self.reason,
                "recovery_action": self.recovery_action, "recovery": self.recovery}


@dataclass(frozen=True)
class DocumentsActivation:
    owner_kind: str
    epoch: int
    composition_digest: str
    provider: str

    def payload(self) -> dict[str, Any]:
        return {"domain": DOMAIN, "owner_kind": self.owner_kind, "epoch": self.epoch, "provider": self.provider}


class DocumentsSeam:
    """Process-local activation record of the documents seam; one per process."""

    def __init__(self) -> None:
        self.attached = False
        self.host: Any = None
        self.bundle_selected = True
        self.activation: DocumentsActivation | None = None
        self.block: DocumentsBlock | None = None
        self.read_provider: Any = None

    # ------------------------------------------------------------ activation
    async def attach(self, host: Any, *, bundles: tuple[str, ...] | None, audit: bool = True) -> dict[str, Any]:
        """Record whether this boot activates the seam; ``bundles`` is the booted profile's (None: all).

        ``audit=False`` only for a test client that attaches per test without booting.
        """
        self.host = host
        self.bundle_selected = bundles is None or BUNDLE in bundles
        await self.refresh()
        self.attached = True
        if audit:
            await self._audit_activation()
        return self.status()

    async def refresh(self) -> dict[str, Any]:
        """Re-read the owner row (after an operator transition); never widens what the profile selects."""
        from src.db.engine import get_session
        from .ownership import DOMAIN_PROVIDERS, CompositionBindingError, _checked_row, inventory, \
            legacy_composition_digest
        # Fail closed: the prior activation is dropped before anything is awaited, so an
        # exception (cancellation included) that escapes this refresh leaves a block.
        self.activation, self.block = None, DocumentsBlock("blocked", "capability_refresh_pending")
        activation: DocumentsActivation | None = None
        block: DocumentsBlock | None = None
        try:
            async with get_session() as db:
                rows = await inventory(db)
            row = rows.get(DOMAIN)
            if not rows:
                # An entirely unseeded inventory has never been cut over: its owner is the legacy one.
                activation = DocumentsActivation("legacy", 1, legacy_composition_digest(DOMAIN),
                                                 DOMAIN_PROVIDERS[DOMAIN])
            elif row is None:
                block = DocumentsBlock("blocked", "composition_dependency_missing")
            elif row.state != "ready":
                block = DocumentsBlock(row.state, f"capability_owner_{row.state}")
            else:
                checked = _checked_row(row)
                activation = DocumentsActivation(checked.owner_kind, checked.epoch, checked.composition_digest,
                                                 getattr(row, "provider", "python"))
        except CompositionBindingError as exc:
            activation, block = None, DocumentsBlock("blocked", exc.reason_code)
        except Exception:  # noqa: BLE001 - an unreadable inventory blocks the seam, never opens it
            logger.warning("Documents owner row unavailable; document launches stay blocked", exc_info=True)
            activation, block = None, DocumentsBlock("blocked", "composition_inventory_unavailable")
        if not self.bundle_selected:
            activation, block = None, DocumentsBlock("blocked", "capability_bundle_not_selected")
        self.activation, self.block = activation, block
        return self.status()

    def detach(self) -> None:
        self.attached = False
        self.host = None
        self.activation, self.block = None, None
        self.bundle_selected = True

    # ------------------------------------------------------------ providers
    def provide(self, service: Any) -> None:
        """The read provider (``DocumentService``) is started; status only, never a lookup."""
        self.read_provider = service

    def withdraw(self, service: Any) -> None:
        if self.read_provider is service:
            self.read_provider = None

    # ------------------------------------------------------------ consumers
    def check(self) -> DocumentsBlock | None:
        """``None`` when a new document child may launch now; else the typed block."""
        if not self.attached:
            return None
        if self.block is not None:
            return self.block
        if self.activation is None:
            return DocumentsBlock("blocked", "capability_not_activated")
        if self.activation.owner_kind == "cordis":
            from .ownership import _boot_proved
            # The decision is Cordis's: the running child must prove this plugin on every launch.
            if not _boot_proved(DOMAIN, "cordis", self.activation.composition_digest, self.host):
                return DocumentsBlock("blocked", "cordis_boot_proof_missing")
        return None

    def available(self) -> bool:
        return self.check() is None

    def require(self) -> None:
        """Raise the typed 503 before a new document child launches; nothing has been started yet."""
        block = self.check()
        if block is not None:
            from src.work_board.repository import BoardError
            raise BoardError(UNAVAILABLE_CODE, block.recovery, status_code=503, domain=DOMAIN, state=block.state,
                             reason=block.reason, recovery_action=block.recovery_action)

    # ------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        service = self.read_provider
        providers = {"read": "unavailable" if service is None or not getattr(service, "_started", False)
                     else "ready",
                     "upload_profile": "ready" if service is not None
                     and getattr(service, "_upload_profile", None) is not None else "unavailable"}
        if not self.attached:
            return {"domain": DOMAIN, "state": "unmanaged", "reason": None, "recovery": None, "owner_kind": None,
                    "epoch": None, "provider": None, "providers": providers}
        block = self.check()
        if block is not None:
            activation = self.activation
            return {**block.payload(), "owner_kind": None if activation is None else activation.owner_kind,
                    "epoch": None if activation is None else activation.epoch,
                    "provider": None if activation is None else activation.provider, "providers": providers}
        return {**self.activation.payload(), "state": "active", "reason": None, "recovery": None,
                "providers": providers}

    async def _audit_activation(self) -> None:
        try:
            from src.audit.repository import audit_repository
            status = self.status()
            await audit_repository.log_event(
                event_type=ACTIVATED_EVENT, actor="system", tool_name="runtime_documents", risk_level="low",
                summary="Documents capability seam activated for this boot",
                details={"bundle_selected": self.bundle_selected,
                         **{key: status[key] for key in ("domain", "state", "reason", "owner_kind", "epoch")}})
        except Exception:  # noqa: BLE001 - activation never depends on its audit row
            logger.warning("Could not audit the documents seam activation", exc_info=True)


documents_seam = DocumentsSeam()


async def documents_runtime_status() -> dict[str, Any]:
    """The ``documents_runtime`` block of ``/api/runtime/status``."""
    return {"managed": documents_seam.attached, "bundle_selected": documents_seam.bundle_selected,
            "roles": sorted(PROVIDER_ROLES), **documents_seam.status()}


__all__ = ["ACTIVATED_EVENT", "BUNDLE", "DOMAIN", "DocumentsActivation", "DocumentsBlock", "DocumentsSeam",
           "PROVIDER_ROLES", "TASK_TOOLS", "UNAVAILABLE_CODE", "documents_recovery", "documents_runtime_status",
           "documents_seam"]

"""Capability seams: optional ``seraph-capabilities`` domains that gate one capability (ADR-036 §5).

Each capability seam (browser #1327, documents #1330; repository and the others
are their own slices) is one optional runtime domain row in ``ownership.DOMAINS``
with a readiness-only Cordis plugin and a retained Python provider. A seam
decides one thing: whether its capability may run in this process now. It never
grants authority: consent, grants, approvals, the job ledger and audit stay
with the ``seraph-trust`` services and the capability's own owners, unchanged.

**State model.** A seam is in one of four phases:

* ``unmanaged``: never attached in this process (host CLIs, an application
  that was never composed, most tests). Open: the capability
  serves exactly as before, like the unattached interface gate.
* ``attaching``: the composition or an operator transition is deciding. Closed
  (``capability_not_activated``).
* ``attached``: decided from the owner row. Active only while the booted
  profile selects the seam's bundle (``trust.DOMAIN_BUNDLES``), the owner row
  is ``ready`` (an entirely unseeded inventory counts as its legacy owner), the
  provider activated, and, for a ``cordis`` owner, the running child still
  proves the seam's reviewed plugin digest with the same boot nonce as the
  activation receipt, checked on every use.
* ``detached``: after shutdown. Closed (``runtime_stopped``).

**Fail closed.** ``refresh`` decides first, then publishes the block before it
awaits any provider hook; an activation is published only after the provider
started. Any exception on the way (an unreadable or invalid row, a provider
that fails to start or to stop) ends in a block, never in the previous
activation, so the gate can never stay open across a committed transition.

Losing a seam degrades only its capability. Its routes answer the shared typed
503 (``auth.middleware.typed_unavailable_body`` with ``domain``, ``state`` and
``recovery``; an unauthenticated request learns only ``capability_unavailable``),
except the data-management and recovery routes a seam lists as exempt; its
tools return a typed error and its executors refuse before any external
effect. Core chat, settings and management never depend on a seam.

Each activation, deactivation and block writes one audit event
(``runtime_capability_seam_activated``/``_deactivated``/``_blocked``) bound to
the owner epoch, the composition digest and, for a Cordis owner, the digest of
the host boot nonce.

To add a seam: append its domain to ``ownership.OPTIONAL_DOMAIN_INTRODUCTIONS``
(the additive introduction rule adds its row) and ``CAPABILITY_SEAM_DOMAINS``,
its bundle to ``trust.DOMAIN_BUNDLES``, add a readiness-only optional Cordis
plugin, then ``register_seam(CapabilitySeam(...))`` with its route prefixes,
exempt routes and provider hooks, attach and detach it in the composition, and
call ``evaluate``/``require`` at its executors and admission.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import re
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

ACTIVATED_EVENT = "runtime_capability_seam_activated"
DEACTIVATED_EVENT = "runtime_capability_seam_deactivated"
BLOCKED_EVENT = "runtime_capability_seam_blocked"
UNAUTHENTICATED_CODE = "capability_unavailable"
PHASES = ("unmanaged", "attaching", "attached", "detached")

Hook = Callable[[], Awaitable[Any]]


def seam_recovery(capability: str, reason: str) -> tuple[str, str]:
    """(recovery_action, operator text) for one block reason; names routes, never values."""
    if reason.startswith("management_only_"):
        from .management_only import RECOVERY_ACTION, management_only_recovery
        return RECOVERY_ACTION, management_only_recovery(reason)
    if reason == "coach_bundle_not_selected":
        return ("enable_coach", "Enable the Coach bundle in the workspace composition patch and restart Seraph.")
    if reason in {"coach_selection_mismatch", "coach_boot_proof_missing", "coach_boot_nonce_changed"}:
        return ("restart_coach", "Restart Seraph with the reviewed native or Cordis runtime and verify Coach readiness.")
    if reason == "coach_state_provider_unavailable":
        return ("restore_state_provider", "The canonical state provider is unavailable. Restore it before using Coach.")
    if reason == "coach_owner_changed":
        return ("retry_with_current_owner", "The Coach owner changed. Start again under the current composition.")
    if reason == "capability_bundle_not_selected":
        return ("select_capabilities_profile",
                f"This process booted a profile without the seraph-capabilities bundle, so {capability} is off. "
                "Restart with the local or prod profile (COMPOSITION_PROFILE).")
    if reason in {"native_boot_proof_missing", "native_boot_nonce_changed"}:
        return ("restart_native_host",
                f"{capability} is native-owned and the running NativeCompositionHost does not prove its service "
                "for this activation. Restart Seraph so boot verifies the service.")
    if reason in {"cordis_boot_proof_missing", "cordis_boot_nonce_changed"}:
        return ("start_cordis_or_roll_back",
                f"{capability} is Cordis-owned and the running Cordis child does not prove its plugin for this "
                "activation. Restart Seraph with the Cordis runtime built, or roll the domain back to the legacy "
                "owner with POST /api/runtime/composition/domains/<domain>/owner {\"target\": \"legacy\"}; the "
                "legacy owner runs the same provider. That rollback exists only until the legacy owner retirement (#1211); "
                "after it, restart so boot proves the plugin.")
    if reason in {"capability_provider_failed", "runtime_stopped"}:
        return ("restart", f"The {capability} provider is not running; restart Seraph. Chat and settings "
                           "are unaffected.")
    if reason == "capability_not_activated":
        return ("wait_for_activation", f"{capability} is still being activated; try again once it is active.")
    if reason.startswith("capability_owner_"):
        return ("finish_owner_transition",
                f"An owner transition of {capability} is in progress or blocked; finish it (cutover or rollback) "
                "through /api/runtime/composition, or restart Seraph.")
    if reason == "composition_dependency_missing":
        return ("restart", f"The {capability} owner row is missing; restart Seraph to seed the runtime inventory.")
    if reason == "composition_inventory_invalid":
        return ("repair_inventory", "Repair the runtime composition inventory (a malformed owner row fails closed).")
    return ("restart", f"Restart Seraph; if {capability} stays blocked check /api/runtime/status "
                       "(capability_runtime).")


@dataclass(frozen=True)
class SeamBlock:
    domain: str
    capability: str
    state: str
    reason: str

    @property
    def recovery_action(self) -> str:
        return seam_recovery(self.capability, self.reason)[0]

    @property
    def recovery(self) -> str:
        return seam_recovery(self.capability, self.reason)[1]

    def payload(self) -> dict[str, Any]:
        return {"domain": self.domain, "state": self.state, "reason": self.reason,
                "recovery_action": self.recovery_action, "recovery": self.recovery}


@dataclass(frozen=True)
class SeamActivation:
    """This boot's activation receipt: the exact owner it activated under."""
    domain: str
    owner_kind: str
    epoch: int
    composition_digest: str
    provider: str
    boot_nonce: str | None

    def payload(self) -> dict[str, Any]:
        return {"domain": self.domain, "owner_kind": self.owner_kind, "epoch": self.epoch,
                "provider": self.provider}

    def audit(self) -> dict[str, Any]:
        nonce = None if self.boot_nonce is None else hashlib.sha256(self.boot_nonce.encode()).hexdigest()
        return {**self.payload(), "composition_digest": self.composition_digest, "boot_nonce_digest": nonce}


class CapabilityUnavailable(RuntimeError):
    """A use of a capability whose seam is not active; carries the typed block."""

    def __init__(self, block: SeamBlock):
        super().__init__(block.reason)
        self.block = block
        self.code = block.reason


class CapabilitySeam:
    """Process-local activation record of one capability seam."""

    def __init__(self, domain: str, *, capability: str, route_prefixes: tuple[str, ...] = (),
                 exempt_routes: tuple[tuple[str, str], ...] = (), activate: Hook | None = None,
                 deactivate: Hook | None = None, details: Callable[[], dict[str, Any]] | None = None) -> None:
        from .trust import DOMAIN_BUNDLES
        self.domain = domain
        self.capability = capability
        self.bundle = DOMAIN_BUNDLES[domain]
        self.route_prefixes = tuple(route_prefixes)
        # (HTTP method, full-match path pattern): data-management and recovery
        # routes that keep serving while the seam is down.
        self.exempt_routes = tuple((method.upper(), re.compile(pattern)) for method, pattern in exempt_routes)
        self._activate, self._deactivate = activate, deactivate
        # Optional seam-specific status fields (provider readiness, roles); never decides activation.
        self._details = details
        self.phase = "unmanaged"
        self.host: Any = None
        self.bundle_selected = True
        self.activation: SeamActivation | None = None
        self.block: SeamBlock | None = None
        self.provider_active = False
        self._lock: asyncio.Lock | None = None
        self._audit = True

    @property
    def attached(self) -> bool:
        return self.phase == "attached"

    def _blocked(self, reason: str, state: str = "blocked") -> SeamBlock:
        return SeamBlock(self.domain, self.capability, state, reason)

    # ------------------------------------------------------------ lifecycle

    def begin(self, reason: str = "capability_not_activated") -> None:
        """Close the seam at the start of a composition (#1211), before anything can use it.

        A process that composes the application is managed from its first step: the
        capability stays closed (``capability_not_activated``) until ``attach``
        decides, instead of serving as unmanaged in between. A management-only
        boot (#1210) never attaches and passes its own ``reason``.
        """
        self.phase = "attaching"
        self.activation, self.block = None, self._blocked(reason)

    async def attach(self, host: Any, *, bundles: tuple[str, ...] | None, audit: bool = True) -> dict[str, Any]:
        """Activate the seam for this boot under the booted profile's ``bundles`` (None: all)."""
        self.host = host
        self.bundle_selected = bundles is None or self.bundle in bundles
        self._audit = audit
        return await self.refresh(attaching=True)

    async def refresh(self, *, attaching: bool = False) -> dict[str, Any]:
        """Re-read the owner row and start or stop the provider to match; fails closed on any error."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            prior_activation = self.activation
            # Closed while deciding: nothing serves on the previous activation from here on.
            self.phase = "attaching"
            self.activation, self.block = None, self._blocked("capability_not_activated")
            try:
                activation, block = await self._decide()
            except Exception:  # noqa: BLE001 - an undecidable owner blocks the seam, never opens it
                logger.warning("Capability seam %s could not be decided", self.domain, exc_info=True)
                activation, block = None, self._blocked("composition_inventory_invalid")
            if activation is None:
                self.block = block
                if self.provider_active:
                    await self._stop_provider(prior_activation)
            elif not self.provider_active:
                try:
                    if self._activate is not None:
                        await self._activate()
                    self.provider_active = True
                except Exception:  # noqa: BLE001 - a failing provider blocks only this capability
                    logger.exception("Capability seam %s provider failed to activate", self.domain)
                    activation, self.block = None, self._blocked("capability_provider_failed")
            if activation is not None:
                self.activation, self.block = activation, None
            self.phase = "attached"
            if activation is not None and (attaching or activation != prior_activation):
                await self._record(ACTIVATED_EVENT, {**activation.audit(), "state": "active"})
            elif activation is None and (attaching or prior_activation is not None):
                await self._record(BLOCKED_EVENT, {"domain": self.domain, "state": self.block.state,
                                                   "reason": self.block.reason})
            return self.status()

    async def detach(self) -> None:
        """Close the seam (``runtime_stopped``) and stop the provider if this boot activated it."""
        prior = self.activation
        self.phase = "detached"
        self.activation, self.block = None, self._blocked("runtime_stopped")
        self.host = None
        self.bundle_selected = True
        if self.provider_active:
            await self._stop_provider(prior)

    async def _stop_provider(self, activation: SeamActivation | None) -> None:
        """Stop the provider; the seam is already closed, and a failing stop leaves it closed."""
        failed = False
        try:
            if self._deactivate is not None:
                await self._deactivate()
        except Exception:  # noqa: BLE001 - a failing stop must never reopen or crash the transition
            failed = True
            logger.exception("Capability seam %s provider failed to stop", self.domain)
            if self.phase != "detached":
                self.block = self._blocked("capability_provider_failed")
        finally:
            self.provider_active = False
        await self._record(DEACTIVATED_EVENT, {"domain": self.domain, "clean": not failed,
                                               "activation": None if activation is None else activation.audit()})

    async def _decide(self) -> tuple[SeamActivation | None, SeamBlock | None]:
        from src.db.engine import get_session
        from .ownership import (DOMAIN_PROVIDERS, CompositionBindingError, _boot_proved, _checked_row, inventory,
                                legacy_composition_digest)
        if not self.bundle_selected:
            return None, self._blocked("capability_bundle_not_selected")
        try:
            async with get_session() as db:
                rows = await inventory(db)
            if not rows:
                # Never cut over: the owner is the legacy owner init_db seeds.
                return SeamActivation(self.domain, "legacy", 1, legacy_composition_digest(self.domain),
                                      DOMAIN_PROVIDERS[self.domain], None), None
            row = rows.get(self.domain)
            if row is None:
                return None, self._blocked("composition_dependency_missing")
            if row.state != "ready":
                return None, self._blocked(f"capability_owner_{row.state}", row.state)
            checked = _checked_row(row)
        except CompositionBindingError as exc:
            return None, self._blocked(exc.reason_code)
        except Exception:  # noqa: BLE001 - an unreadable inventory blocks the seam, never opens it
            logger.warning("Capability seam %s owner row unavailable", self.domain, exc_info=True)
            return None, self._blocked("composition_inventory_unavailable")
        nonce = None
        if checked.owner_kind in {"cordis", "native"}:
            if not _boot_proved(self.domain, checked.owner_kind, checked.composition_digest, self.host):
                reason = "native_boot_proof_missing" if checked.owner_kind == "native" else "cordis_boot_proof_missing"
                return None, self._blocked(reason)
            nonce = getattr(self.host, "boot_nonce", None)
        return SeamActivation(self.domain, checked.owner_kind, checked.epoch, checked.composition_digest,
                              getattr(row, "provider", DOMAIN_PROVIDERS[self.domain]), nonce), None

    # ------------------------------------------------------------ checks

    def evaluate(self) -> SeamBlock | None:
        """``None`` when the capability may run now; else the typed block. Sync and in-memory."""
        if self.phase == "unmanaged":
            return None
        if self.block is not None:
            return self.block
        activation = self.activation
        if self.phase != "attached" or activation is None:
            return self._blocked("capability_not_activated")
        if activation.owner_kind in {"cordis", "native"}:
            from .ownership import _boot_proved
            prefix = "native" if activation.owner_kind == "native" else "cordis"
            if not _boot_proved(self.domain, activation.owner_kind, activation.composition_digest, self.host):
                return self._blocked(f"{prefix}_boot_proof_missing")
            if getattr(self.host, "boot_nonce", None) != activation.boot_nonce:
                # The child or native host restarted since this activation: its receipt no longer binds.
                return self._blocked(f"{prefix}_boot_nonce_changed")
        return None

    def require(self) -> None:
        block = self.evaluate()
        if block is not None:
            raise CapabilityUnavailable(block)

    def serves(self, path: str) -> bool:
        """A prefix ending in ``/`` covers its subtree; any other names one route and its subtree."""
        return any(path.startswith(prefix) if prefix.endswith("/") else (path == prefix or path.startswith(prefix + "/"))
                   for prefix in self.route_prefixes)

    def exempt(self, method: str, path: str) -> bool:
        """A data-management or recovery route that keeps serving while the seam is down."""
        return any(method.upper() == verb and pattern.fullmatch(path) for verb, pattern in self.exempt_routes)

    def status(self) -> dict[str, Any]:
        base = {"domain": self.domain, "capability": self.capability, "bundle": self.bundle, "phase": self.phase,
                **self._safe_details()}
        if self.phase == "unmanaged":
            return {**base, "state": "unmanaged", "reason": None, "recovery": None, "owner_kind": None,
                    "epoch": None, "provider": None}
        block = self.evaluate()
        activation = self.activation
        owner = {"owner_kind": None if activation is None else activation.owner_kind,
                 "epoch": None if activation is None else activation.epoch,
                 "provider": None if activation is None else activation.provider}
        if block is not None:
            return {**base, **block.payload(), **owner}
        return {**base, **owner, "state": "active", "reason": None, "recovery": None}

    def _safe_details(self) -> dict[str, Any]:
        """Seam-specific status fields; a failing ``details`` never breaks any seam's status."""
        if self._details is None:
            return {}
        try:
            return dict(self._details())
        except Exception:  # noqa: BLE001 - status only; activation never reads it
            logger.warning("Capability seam %s status details unavailable", self.domain, exc_info=True)
            return {"details_unavailable": True}

    async def _record(self, event_type: str, details: dict[str, Any]) -> None:
        if not self._audit:
            return
        try:
            from src.audit.repository import audit_repository
            await audit_repository.log_event(
                event_type=event_type, actor="system", tool_name="runtime_capability_seams", risk_level="low",
                summary=f"Capability seam {self.domain}: {event_type.rsplit('_', 1)[-1]}", details=details)
        except Exception:  # noqa: BLE001 - activation never depends on its audit row
            logger.warning("Could not audit capability seam %s", self.domain, exc_info=True)


# ------------------------------------------------------------ registry

_SEAMS: dict[str, CapabilitySeam] = {}


def register_seam(seam: CapabilitySeam) -> CapabilitySeam:
    """Register one seam by its domain; looked up by domain or path, never by position."""
    from .ownership import CAPABILITY_SEAM_DOMAINS
    if seam.domain not in CAPABILITY_SEAM_DOMAINS or _SEAMS.get(seam.domain, seam) is not seam:
        raise ValueError("capability_seam_invalid")
    _SEAMS[seam.domain] = seam
    return seam


def seam(domain: str) -> CapabilitySeam:
    return _SEAMS[domain]


def seam_for_path(path: str) -> CapabilitySeam | None:
    return next((item for item in _SEAMS.values() if item.serves(path)), None)


async def refresh_seam(domain: str) -> None:
    """After an operator transition of ``domain``: the seam follows the new owner and epoch at once."""
    item = _SEAMS.get(domain)
    if item is not None and item.phase == "attached":
        await item.refresh()


async def capability_runtime_status() -> dict[str, Any]:
    """The ``capability_runtime`` block of ``/api/runtime/status``."""
    return {"seams": [item.status() for item in _SEAMS.values()]}


def _authenticated(scope) -> bool:
    state = scope.get("state")
    return isinstance(state, dict) and state.get("operator") is not None


def blocked_body(block: SeamBlock, *, authenticated: bool) -> dict[str, Any]:
    from src.auth.middleware import typed_unavailable_body
    if not authenticated:
        return typed_unavailable_body(UNAUTHENTICATED_CODE, "sign_in_for_details")
    return typed_unavailable_body(block.reason, block.recovery_action, domain=block.domain, state=block.state,
                                  recovery=block.recovery)


class CapabilitySeamMiddleware:
    """Pure ASGI gate: a route of an inactive seam answers its typed 503; nothing is unmounted."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        item = seam_for_path(path)
        block = None if item is None or item.exempt(scope.get("method", "GET"), path) else item.evaluate()
        if block is None:
            return await self.app(scope, receive, send)
        body = json.dumps(blocked_body(block, authenticated=_authenticated(scope)), separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
        return None


__all__ = ["ACTIVATED_EVENT", "BLOCKED_EVENT", "DEACTIVATED_EVENT", "PHASES", "UNAUTHENTICATED_CODE",
           "CapabilitySeam", "CapabilitySeamMiddleware", "CapabilityUnavailable", "SeamActivation", "SeamBlock",
           "blocked_body", "capability_runtime_status", "refresh_seam", "register_seam", "seam", "seam_for_path",
           "seam_recovery"]

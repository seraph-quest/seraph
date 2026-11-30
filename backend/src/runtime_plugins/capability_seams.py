"""Capability seams: optional ``seraph-capabilities`` domains that gate one capability (ADR-036 §5).

Each capability seam (browser #1327; documents, repository and the others are
their own slices) is one runtime domain row in ``ownership.DOMAINS`` with a
readiness-only Cordis plugin and a retained Python provider. A seam decides
one thing: whether its capability may run in this process now. It never grants
authority: consent, grants, approvals, the job ledger and audit stay with the
``seraph-trust`` services and the capability's own owners, unchanged.

A seam is **active** only while:

* the process booted a profile whose bundles include the seam's bundle
  (``trust.DOMAIN_BUNDLES``; no profile today drops ``seraph-capabilities``);
* the seam's owner row is ``ready`` (an entirely unseeded inventory counts as
  its legacy owners, as for the interface domains; a missing row in a seeded
  inventory blocks);
* its provider activated (``activate`` returned); a provider that raises
  blocks only this seam with ``capability_provider_failed``; and
* for a ``cordis`` owner, the running child still proves exactly the seam's
  reviewed plugin digest and has the same boot nonce as the activation
  receipt, checked on every use. A restarted or lost child blocks the seam at
  once; there is no cache of an older proof and no timer.

Losing a seam degrades only its capability. Its routes answer the shared typed
503 (``auth.middleware.typed_unavailable_body`` with ``domain``, ``state`` and
``recovery``; an unauthenticated request learns only ``capability_unavailable``),
its tools return a typed error and its executors refuse before any external
effect. Core chat, settings and management never depend on a seam.

Activation and deactivation each write one audit event bound to the owner
epoch, the composition digest and (for a Cordis owner) the host boot nonce.

A process that never attaches a seam (host CLIs, a bare ``create_app()``
without its lifespan, most tests) serves the capability exactly as before,
like the unattached interface gate.

To add a seam: give it a domain row (``ownership.CAPABILITY_SEAM_DOMAINS``, an
exact-prefix introduction step with ``introduce_onto_exact_inventory_sync``),
its bundle in ``trust.DOMAIN_BUNDLES``, a readiness-only Cordis plugin, then
``register_seam(CapabilitySeam(...))`` with its route prefixes and provider
hooks, and call ``require``/``evaluate`` at its executors.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

ACTIVATED_EVENT = "runtime_capability_seam_activated"
DEACTIVATED_EVENT = "runtime_capability_seam_deactivated"
UNAUTHENTICATED_CODE = "capability_unavailable"

Hook = Callable[[], Awaitable[Any]]


def seam_recovery(capability: str, reason: str) -> tuple[str, str]:
    """(recovery_action, operator text) for one block reason; names routes, never values."""
    if reason == "capability_bundle_not_selected":
        return ("select_capabilities_profile",
                f"This process booted a profile without the seraph-capabilities bundle, so {capability} is off. "
                "Restart with the local or prod profile (COMPOSITION_PROFILE).")
    if reason in {"cordis_boot_proof_missing", "cordis_boot_nonce_changed"}:
        return ("start_cordis_or_roll_back",
                f"{capability} is Cordis-owned and the running Cordis child does not prove its plugin for this "
                "activation. Restart Seraph with the Cordis runtime built, or roll the domain back to the legacy "
                "owner with POST /api/runtime/composition/domains/<domain>/owner {\"target\": \"legacy\"}; the "
                "legacy owner runs the same provider.")
    if reason == "capability_provider_failed":
        return ("restart", f"The {capability} provider failed to activate; restart Seraph. Chat and settings "
                           "are unaffected.")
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
        return {**self.payload(), "composition_digest": self.composition_digest,
                "boot_nonce_bound": self.boot_nonce is not None}


class CapabilityUnavailable(RuntimeError):
    """A use of a capability whose seam is not active; carries the typed block."""

    def __init__(self, block: SeamBlock):
        super().__init__(block.reason)
        self.block = block
        self.code = block.reason


class CapabilitySeam:
    """Process-local activation record of one capability seam."""

    def __init__(self, domain: str, *, capability: str, route_prefixes: tuple[str, ...] = (),
                 activate: Hook | None = None, deactivate: Hook | None = None) -> None:
        from .trust import DOMAIN_BUNDLES
        self.domain = domain
        self.capability = capability
        self.bundle = DOMAIN_BUNDLES[domain]
        self.route_prefixes = tuple(route_prefixes)
        self._activate, self._deactivate = activate, deactivate
        self.attached = False
        self.host: Any = None
        self.bundle_selected = True
        self.activation: SeamActivation | None = None
        self.block: SeamBlock | None = None
        self.provider_active = False
        self._last_block: SeamBlock | None = None
        self._lock: asyncio.Lock | None = None
        self._audit = True

    # ------------------------------------------------------------ lifecycle

    async def attach(self, host: Any, *, bundles: tuple[str, ...] | None, audit: bool = True) -> dict[str, Any]:
        """Activate the seam for this boot under the booted profile's ``bundles`` (None: all)."""
        self.host = host
        self.bundle_selected = bundles is None or self.bundle in bundles
        self._audit = audit
        self.attached = True
        return await self.refresh()

    async def refresh(self) -> dict[str, Any]:
        """Re-read the owner row (after an operator transition) and start or stop the provider to match."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            activation, block = await self._decide()
            if activation is not None and not self.provider_active:
                try:
                    if self._activate is not None:
                        await self._activate()
                    self.provider_active = True
                except Exception:  # noqa: BLE001 - a failing provider blocks only this capability
                    logger.exception("Capability seam %s provider failed to activate", self.domain)
                    activation, block = None, SeamBlock(self.domain, self.capability, "blocked",
                                                        "capability_provider_failed")
            elif activation is None and self.provider_active:
                await self._stop_provider()
            changed = activation != self.activation
            self.activation, self.block = activation, block
            if changed and activation is not None:
                await self._record(ACTIVATED_EVENT, {**activation.audit(), "state": "active"})
            elif block is not None and block != self._last_block:
                await self._record(ACTIVATED_EVENT, {"domain": self.domain, "state": block.state,
                                                     "reason": block.reason})
            self._last_block = block
            return self.status()

    async def detach(self) -> None:
        """Stop the provider (if this boot activated it) and forget the activation."""
        try:
            if self.provider_active:
                await self._stop_provider()
        finally:
            self.attached = False
            self.host = None
            self.activation, self.block = None, None
            self._last_block = None
            self.bundle_selected = True

    async def _stop_provider(self) -> None:
        receipt = None if self.activation is None else self.activation.audit()
        try:
            if self._deactivate is not None:
                await self._deactivate()
        finally:
            self.provider_active = False
            await self._record(DEACTIVATED_EVENT, {"domain": self.domain, "activation": receipt})

    async def _decide(self) -> tuple[SeamActivation | None, SeamBlock | None]:
        from src.db.engine import get_session
        from .ownership import (DOMAIN_PROVIDERS, CompositionBindingError, _boot_proved, _checked_row, inventory,
                                legacy_composition_digest)

        def blocked(state: str, reason: str):
            return None, SeamBlock(self.domain, self.capability, state, reason)

        if not self.bundle_selected:
            return blocked("blocked", "capability_bundle_not_selected")
        try:
            async with get_session() as db:
                rows = await inventory(db)
        except CompositionBindingError as exc:
            return blocked("blocked", exc.reason_code)
        except Exception:  # noqa: BLE001 - an unreadable inventory blocks the seam, never opens it
            logger.warning("Capability seam %s owner row unavailable", self.domain, exc_info=True)
            return blocked("blocked", "composition_inventory_unavailable")
        if not rows:
            # Never cut over: the owner is the legacy owner init_db seeds.
            return SeamActivation(self.domain, "legacy", 1, legacy_composition_digest(self.domain),
                                  DOMAIN_PROVIDERS[self.domain], None), None
        row = rows.get(self.domain)
        if row is None:
            return blocked("blocked", "composition_dependency_missing")
        if row.state != "ready":
            return blocked(row.state, f"capability_owner_{row.state}")
        checked = _checked_row(row)
        nonce = None
        if checked.owner_kind == "cordis":
            if not _boot_proved(self.domain, "cordis", checked.composition_digest, self.host):
                return blocked("blocked", "cordis_boot_proof_missing")
            nonce = getattr(self.host, "boot_nonce", None)
        return SeamActivation(self.domain, checked.owner_kind, checked.epoch, checked.composition_digest,
                              getattr(row, "provider", DOMAIN_PROVIDERS[self.domain]), nonce), None

    # ------------------------------------------------------------ checks

    def evaluate(self) -> SeamBlock | None:
        """``None`` when the capability may run now; else the typed block. Sync and in-memory."""
        if not self.attached:
            return None
        if self.block is not None:
            return self.block
        activation = self.activation
        if activation is None:
            return SeamBlock(self.domain, self.capability, "blocked", "capability_not_activated")
        if activation.owner_kind == "cordis":
            from .ownership import _boot_proved
            if not _boot_proved(self.domain, "cordis", activation.composition_digest, self.host):
                return SeamBlock(self.domain, self.capability, "blocked", "cordis_boot_proof_missing")
            if getattr(self.host, "boot_nonce", None) != activation.boot_nonce:
                # The child restarted since this activation: its receipt no longer binds.
                return SeamBlock(self.domain, self.capability, "blocked", "cordis_boot_nonce_changed")
        return None

    def require(self) -> None:
        block = self.evaluate()
        if block is not None:
            raise CapabilityUnavailable(block)

    def serves(self, path: str) -> bool:
        return any(path.startswith(prefix) for prefix in self.route_prefixes)

    def status(self) -> dict[str, Any]:
        base = {"domain": self.domain, "capability": self.capability, "bundle": self.bundle}
        if not self.attached:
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
    if item is not None and item.attached:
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
        item = seam_for_path(scope.get("path", ""))
        block = None if item is None else item.evaluate()
        if block is None:
            return await self.app(scope, receive, send)
        body = json.dumps(blocked_body(block, authenticated=_authenticated(scope)), separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
        return None


__all__ = ["ACTIVATED_EVENT", "DEACTIVATED_EVENT", "UNAUTHENTICATED_CODE", "CapabilitySeam",
           "CapabilitySeamMiddleware", "CapabilityUnavailable", "SeamActivation", "SeamBlock", "blocked_body",
           "capability_runtime_status", "refresh_seam", "register_seam", "seam", "seam_for_path", "seam_recovery"]

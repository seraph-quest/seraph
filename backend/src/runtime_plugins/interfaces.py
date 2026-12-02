"""Interface domains: which ``create_app`` routes are served, and why not (#1208, A3.3-5).

Design #1026 §2 and §3, decisions D3 and D4. The cockpit's three interface
domains each own a set of routes:

* ``seraph.settings.v1``: ``/api/settings/*``, ``/api/user/*`` and ``/api/vault/*``;
* ``seraph.websocket.v1``: every ``/ws/*`` endpoint;
* ``seraph.http.v1``: every other route ``create_app`` mounts.

A route is served only while its domain is **activated**:

* the process booted a profile that selects ``seraph-cockpit`` (``headless``
  does not, so its cockpit surfaces stay inactive);
* the domain's owner row is ``ready`` at epoch E (an entirely unseeded
  inventory has never been cut over and counts as its legacy owners, as for
  chat and guardian status; a missing row in a seeded inventory blocks); and
* for a ``cordis`` owner, the running child still proves exactly that
  domain's reviewed plugin digest (``ownership._boot_proved``), checked on
  every request. Losing the child blocks the routes at once; there is no
  cache of an older proof and no timer.

The boot cutover never moves an interface domain (``cutover.OPERATOR_ONLY_DOMAINS``):
they stay on the legacy Python owner unless an operator moves one explicitly.

**The settings interface is never closed by its owner row (D3).** Every
``/api/settings/*``, ``/api/user/*`` and ``/api/vault/*`` route, the
effectful ones included (settings writes, onboarding, vault key writes), is
served whatever that row says (draining, blocked, Cordis-owned and unproven,
or an unreadable inventory); ``interface_runtime`` reports it ``degraded``
with the reason and fix. Only a profile that does not select
``seraph-cockpit`` (``headless``) closes them, and that check wins over every
owner-row reason.

The legacy owner activates the same routers by the same code path with no
Cordis precondition: "who decides" is the only difference. The routes, ports,
auth, schemas and handlers are unchanged.

A route whose domain is not active answers the shared typed 503
(``auth.middleware.typed_unavailable_body``) with ``domain``, ``state`` and
``recovery`` added; ``code`` is the reason. That detail goes only to an
authenticated request (one ``OperatorAuthMiddleware`` gave an operator): a
non-``/api`` path or paired-edge ingress reaches the gate unauthenticated and
gets the same 503 without the domain, state, reason or fix. A WebSocket
handshake is accepted and then closed with 1013 and the generic reason
``interface_blocked`` (the endpoint authenticates later, so the reason names no
composition state; a close before accept would reach the browser as a bare
HTTP 403). Nothing is unmounted, so clients see a typed block, never a 404.

**Withdrawing consent stays reachable (#1209).** ``is_consent_withdrawal``
paths (Telegram and paired-device revocation, expiry and clearing, and turning
screen analysis off) are never gated by any interface domain, ``headless``
included: withdrawing consent never depends on a plugin.

**Management stays reachable (D3).** ``/health``, ``/api/auth/*`` (except the
ownership-recovery ``fresh-work`` route, see ``route_domain``),
``/api/runtime/status`` and the composition and maintenance routes under
``/api/runtime/`` are never gated: status, sign-in, owner rollback and repair
need no interface domain and no provider key.

The gate is process-local and attached by the lifespan after the boot cutover
(``attach``), refreshed after an operator transition of an interface domain
(``refresh``) and detached at shutdown. A process that never attaches it
(host CLIs, a bare ``create_app()`` without its lifespan) serves every route,
as before, exactly like the unattached #1024 state gate.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
from typing import Any

from .ownership import HTTP_DOMAIN, INTERFACE_DOMAINS, PYTHON_HOST_DOMAIN, SETTINGS_DOMAIN, WEBSOCKET_DOMAIN

logger = logging.getLogger(__name__)

COCKPIT_BUNDLE = "seraph-cockpit"
ACTIVATED_EVENT = "runtime_interface_activated"
# Never gated: status, sign-in and composition/maintenance repair (D3).
MANAGEMENT_PATHS = frozenset({"/health", "/api/runtime/status", "/api/runtime/maintenance"})
MANAGEMENT_PREFIXES = ("/api/auth/", "/api/runtime/composition/", "/api/runtime/maintenance/")
SETTINGS_PREFIXES = ("/api/settings/", "/api/user/", "/api/vault/")
WEBSOCKET_PREFIX = "/ws/"
# WebSocket close code for a blocked interface: 1013 "try again later", the
# code the handshake already uses for a retryable refusal.
WEBSOCKET_BLOCKED_CODE = 1013
WEBSOCKET_BLOCKED_REASON = "interface_blocked"
# What an unauthenticated request learns: that the route is unavailable, nothing more.
UNAUTHENTICATED_CODE = "interface_unavailable"
# Withdrawing consent never depends on a plugin (#1209 review): these routes only
# revoke, expire or clear a pairing or consent, or turn screen analysis off, and
# are served whatever an interface or adapter domain says. Granting is never here.
CONSENT_WITHDRAWAL_PATHS = frozenset({
    "/api/telegram/revoke", "/api/nodes/pairings/revoke", "/api/nodes/pairings/clear",
    "/api/nodes/pairings/expire", "/api/settings/screen-analysis/disable"})
_CONSENT_REVOKE = re.compile(r"/api/telegram/consent/[^/]+/revoke\Z")


def is_consent_withdrawal(path: str) -> bool:
    """Whether ``path`` only withdraws consent (revoke, expire, clear, turn off): never gated."""
    return path in CONSENT_WITHDRAWAL_PATHS or _CONSENT_REVOKE.fullmatch(path) is not None


def route_domain(path: str, *, websocket: bool = False) -> str | None:
    """The interface domain that serves ``path``, or ``None`` for a management route."""
    if path.startswith("/api/auth/ownership/recovery/") and path.endswith("/fresh-work"):
        # Ownership recovery creates new WorkBoard triage intent here: cockpit work, not repair.
        return HTTP_DOMAIN
    if is_consent_withdrawal(path):
        # Withdrawing consent never depends on the interface that serves the rest of the API.
        return None
    if path in MANAGEMENT_PATHS or path.startswith(MANAGEMENT_PREFIXES):
        # Intended: sign-in, session refresh and ownership enrolment/recovery/revocation stay
        # reachable, because a stable ownership continuity is what the composition API requires
        # before any owner rollback (``runtime_composition._operator``), so gating them could lock
        # the operator out of the repair itself.
        return None
    if websocket or path.startswith(WEBSOCKET_PREFIX):
        return WEBSOCKET_DOMAIN
    if path.startswith(SETTINGS_PREFIXES):
        return SETTINGS_DOMAIN
    return HTTP_DOMAIN


def interface_recovery(reason: str) -> tuple[str, str]:
    """(recovery_action, operator text) for one block reason; names settings and routes, never values."""
    if reason == "interface_bundle_not_selected":
        return ("select_cockpit_profile",
                "This process booted a profile without the seraph-cockpit bundle (headless). Restart with the "
                "local or prod profile (COMPOSITION_PROFILE) to serve the cockpit; status, sign-in and "
                "composition repair stay reachable.")
    if reason in {"cordis_boot_proof_missing", "cordis_plugin_not_running"}:
        return ("start_cordis_or_roll_back",
                "This interface is Cordis-owned and the running Cordis child does not prove its plugin. Start the "
                "Cordis runtime (npm ci --prefix runtime/cordis --ignore-scripts, ./manage.sh -e dev cordis build, "
                "then restart), or roll the domain back to the legacy owner with POST "
                "/api/runtime/composition/domains/<domain>/owner {\"target\": \"legacy\"} (websocket before http "
                "before settings); the legacy owner serves the same routes.")
    if reason.startswith("interface_owner_"):
        return ("finish_owner_transition",
                "An owner transition of this interface is in progress or blocked; finish it (cutover or rollback) "
                "at a higher epoch through /api/runtime/composition, or restart Seraph.")
    if reason == "composition_dependency_missing":
        return ("restart", "The interface owner row is missing; restart Seraph to seed the runtime inventory.")
    if reason == "composition_inventory_invalid":
        return ("repair_inventory", "Repair the runtime composition inventory (a malformed owner row fails closed).")
    return ("restart", "Restart Seraph; if it stays blocked check /api/runtime/status (interface_runtime).")


@dataclass(frozen=True)
class InterfaceBlock:
    domain: str
    state: str
    reason: str

    @property
    def recovery_action(self) -> str:
        return interface_recovery(self.reason)[0]

    @property
    def recovery(self) -> str:
        return interface_recovery(self.reason)[1]

    def payload(self) -> dict[str, Any]:
        return {"domain": self.domain, "state": self.state, "reason": self.reason,
                "recovery_action": self.recovery_action, "recovery": self.recovery}


@dataclass(frozen=True)
class InterfaceActivation:
    domain: str
    owner_kind: str
    epoch: int
    composition_digest: str
    provider: str

    def payload(self) -> dict[str, Any]:
        return {"domain": self.domain, "owner_kind": self.owner_kind, "epoch": self.epoch, "provider": self.provider}


class InterfaceGate:
    """Process-local activation record of the interface domains; one per process."""

    def __init__(self) -> None:
        self.attached = False
        self.host: Any = None
        self.cockpit_selected = True
        self.activations: dict[str, InterfaceActivation] = {}
        self.blocks: dict[str, InterfaceBlock] = {}
        self.python_host: dict[str, Any] | None = None

    async def attach(self, host: Any, *, bundles: tuple[str, ...] | None, audit: bool = True) -> list[dict[str, Any]]:
        """Record which interface domains this boot activates; ``bundles`` is the booted profile's (None: all).

        ``audit=False`` only for a test client that attaches the gate per test
        without booting (its audit trail is the test's own subject).
        """
        self.host = host
        self.cockpit_selected = bundles is None or COCKPIT_BUNDLE in bundles
        await self.refresh()
        self.attached = True
        if audit:
            await self._audit_activation()
        return self.status()

    async def refresh(self) -> list[dict[str, Any]]:
        """Re-read the owner rows (after an operator transition); never widens what the profile selects."""
        from src.db.engine import get_session
        from .ownership import (DOMAIN_PROVIDERS, CompositionBindingError, _checked_row, inventory,
                                legacy_composition_digest)
        activations: dict[str, InterfaceActivation] = {}
        blocks: dict[str, InterfaceBlock] = {}
        try:
            async with get_session() as db:
                rows = await inventory(db)
            host_row = rows.get(PYTHON_HOST_DOMAIN)
            self.python_host = None if host_row is None else {
                "domain": PYTHON_HOST_DOMAIN, "owner_kind": host_row.owner_kind, "epoch": host_row.epoch,
                "state": host_row.state, "provider": getattr(host_row, "provider", "python")}
            for domain in INTERFACE_DOMAINS:
                row = rows.get(domain)
                if not self.cockpit_selected:
                    blocks[domain] = InterfaceBlock(domain, "blocked", "interface_bundle_not_selected")
                elif not rows:
                    # An entirely unseeded inventory has never been cut over: its owners are the
                    # legacy owners init_db seeds (the chat and guardian status rule, #1019/#1020).
                    activations[domain] = InterfaceActivation(domain, "legacy", 1, legacy_composition_digest(domain),
                                                              DOMAIN_PROVIDERS[domain])
                elif row is None:
                    blocks[domain] = InterfaceBlock(domain, "blocked", "composition_dependency_missing")
                elif row.state != "ready":
                    blocks[domain] = InterfaceBlock(domain, row.state, f"interface_owner_{row.state}")
                else:
                    checked = _checked_row(row)
                    activations[domain] = InterfaceActivation(domain, checked.owner_kind, checked.epoch,
                                                              checked.composition_digest,
                                                              getattr(row, "provider", "python"))
        except CompositionBindingError as exc:
            activations = {}
            blocks = {domain: InterfaceBlock(domain, "blocked", exc.reason_code) for domain in INTERFACE_DOMAINS}
        except Exception:  # noqa: BLE001 - an unreadable inventory blocks the interfaces, never opens them
            logger.warning("Interface owner rows unavailable; the interfaces stay blocked", exc_info=True)
            activations = {}
            blocks = {domain: InterfaceBlock(domain, "blocked", "composition_inventory_unavailable")
                      for domain in INTERFACE_DOMAINS}
        if not self.cockpit_selected:
            # The profile's bundle choice wins over every owner-row reason, so the settings
            # floor never serves a cockpit surface under headless, whatever the inventory says.
            activations = {}
            blocks = {domain: InterfaceBlock(domain, "blocked", "interface_bundle_not_selected")
                      for domain in INTERFACE_DOMAINS}
        self.activations, self.blocks = activations, blocks
        return self.status()

    def detach(self) -> None:
        self.attached = False
        self.host = None
        self.activations, self.blocks = {}, {}
        self.python_host = None
        self.cockpit_selected = True

    def check(self, domain: str) -> InterfaceBlock | None:
        """``None`` when ``domain`` may serve this request now; else the typed block."""
        block = self.evaluate(domain)
        if block is not None and domain == SETTINGS_DOMAIN and block.reason != "interface_bundle_not_selected":
            # Settings are never closed by their owner row (D3): every settings route, effectful ones
            # included, keeps answering, reported degraded.
            return None
        return block

    def evaluate(self, domain: str) -> InterfaceBlock | None:
        """Why ``domain`` is not active now, or ``None``; before the settings exception."""
        if not self.attached:
            return None
        if domain in self.blocks:
            return self.blocks[domain]
        activation = self.activations.get(domain)
        if activation is None:
            return InterfaceBlock(domain, "blocked", "interface_not_activated")
        if activation.owner_kind == "cordis":
            from .ownership import _boot_proved
            # The decision is Cordis's: the running child must prove this plugin on every request.
            if not _boot_proved(domain, "cordis", activation.composition_digest, self.host):
                return InterfaceBlock(domain, "blocked", "cordis_boot_proof_missing")
        return None

    def status(self) -> list[dict[str, Any]]:
        """Per interface domain: active (owner, epoch, provider) or blocked (state, reason, recovery)."""
        result = []
        for domain in INTERFACE_DOMAINS:
            block = self.evaluate(domain) if self.attached else None
            activation = self.activations.get(domain)
            if not self.attached:
                result.append({"domain": domain, "state": "unmanaged", "reason": None, "recovery": None,
                               "owner_kind": None, "epoch": None, "provider": None})
            elif block is not None:
                served = self.check(domain) is None
                result.append({**block.payload(), **({"state": "degraded"} if served else {}),
                               "owner_kind": None if activation is None else activation.owner_kind,
                               "epoch": None if activation is None else activation.epoch,
                               "provider": None if activation is None else activation.provider})
            else:
                result.append({**activation.payload(), "state": "active", "reason": None, "recovery": None})
        return result

    async def _audit_activation(self) -> None:
        try:
            from src.audit.repository import audit_repository
            await audit_repository.log_event(
                event_type=ACTIVATED_EVENT, actor="system", tool_name="runtime_interfaces", risk_level="low",
                summary="Interface domains activated for this boot",
                details={"cockpit_selected": self.cockpit_selected,
                         "domains": [{key: item[key] for key in ("domain", "state", "reason", "owner_kind", "epoch")}
                                     for item in self.status()]})
        except Exception:  # noqa: BLE001 - activation never depends on its audit row
            logger.warning("Could not audit the interface activation", exc_info=True)


interface_gate = InterfaceGate()


async def interface_runtime_status() -> dict[str, Any]:
    """The ``interface_runtime`` block of ``/api/runtime/status``."""
    return {"managed": interface_gate.attached, "cockpit_selected": interface_gate.cockpit_selected,
            "python_host": interface_gate.python_host, "domains": interface_gate.status()}


def _block_body(block: InterfaceBlock, *, authenticated: bool) -> dict[str, Any]:
    from src.auth.middleware import typed_unavailable_body
    if not authenticated:
        return typed_unavailable_body(UNAUTHENTICATED_CODE, "sign_in_for_details")
    return typed_unavailable_body(block.reason, block.recovery_action, domain=block.domain, state=block.state,
                                  recovery=block.recovery)


def _authenticated(scope) -> bool:
    """Whether ``OperatorAuthMiddleware`` (outside this gate) admitted an operator for this request."""
    state = scope.get("state")
    return isinstance(state, dict) and state.get("operator") is not None


class InterfaceDomainMiddleware:
    """Pure ASGI gate in front of the routers: a blocked interface answers its typed 503 (D4)."""

    def __init__(self, app, gate: InterfaceGate | None = None) -> None:
        self.app = app
        self.gate = gate

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        if kind not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        gate = self.gate or interface_gate
        domain = route_domain(scope.get("path", ""), websocket=kind == "websocket")
        block = None if domain is None else gate.check(domain)
        if block is None:
            return await self.app(scope, receive, send)
        if kind == "websocket":
            # Accept, then close 1013 with the generic reason: the browser sees the code and
            # reason (a close before accept reaches it as a bare HTTP 403), and an unauthenticated
            # handshake learns no composition state. Nothing is read from or sent on the socket.
            message = await receive()
            if message.get("type") == "websocket.connect":
                await send({"type": "websocket.accept"})
                await send({"type": "websocket.close", "code": WEBSOCKET_BLOCKED_CODE,
                            "reason": WEBSOCKET_BLOCKED_REASON})
            return None
        body = json.dumps(_block_body(block, authenticated=_authenticated(scope)), separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
        return None


__all__ = ["ACTIVATED_EVENT", "COCKPIT_BUNDLE", "CONSENT_WITHDRAWAL_PATHS", "is_consent_withdrawal", "InterfaceActivation", "InterfaceBlock", "InterfaceDomainMiddleware",
           "InterfaceGate", "MANAGEMENT_PATHS", "MANAGEMENT_PREFIXES", "SETTINGS_PREFIXES", "UNAUTHENTICATED_CODE",
           "WEBSOCKET_BLOCKED_CODE", "WEBSOCKET_BLOCKED_REASON",
           "interface_gate", "interface_recovery", "interface_runtime_status", "route_domain"]

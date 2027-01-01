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

The boot cutover moves an interface domain only on that boot's proof (``cutover.PROOF_GATED_DOMAINS``, #1211):
without the running tree's proof of the plugin (or with a profile that does not compose it) the
domain stays on the legacy Python owner.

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
paths (Telegram and paired-device revocation, expiry and clearing, disconnecting
Gmail, Calendar or a connector, and turning screen analysis off) are never gated by any interface domain, ``headless``
included: withdrawing consent never depends on a plugin.

**Management stays reachable (D3).** ``/health``, ``/api/auth/*`` (except the
ownership-recovery ``fresh-work`` route, see ``route_domain``),
``/api/runtime/status`` and the composition and maintenance routes under
``/api/runtime/`` are never gated: status, sign-in, owner rollback and repair
need no interface domain and no provider key.

**Leaving ``ready`` closes the open WebSockets (#1352).** Every admitted
``/ws/*`` connection is tracked by the gate. When the WebSocket domain stops
being served (a ``refresh`` that blocks it, or a drain of its owner
transition) each open socket is closed with the same 1013
``interface_blocked`` the handshake uses, at its next receive: an idle socket
at once (its pending read is woken), a socket running a chat turn after that
turn sent its final frame. The endpoint sees an ordinary
``websocket.disconnect`` and runs its own disconnect path; frames it sends
after the close have no recipient and are not written. A lost plugin tree or
Cordis session stops the worker (#1211), so its sockets close with the process:
there is no timer.

**A live owner transition drains its domain first (#1353).**
``InterfaceGate.transition`` closes admission (new requests answer the typed
503 ``interface_owner_draining``, new handshakes 1013; the settings floor of
D3 keeps admitting), asks the domain's open sockets to close, and waits until
every request and socket admitted *before* it has finished. Only then does the
owner row move, so nothing that began under the old owner finishes after the
switch. The wait ends only on real signals: the last admitted request or
socket ending (each bounded by its own handler's bounds, a chat turn by its
turn deadline), the operator's transition request going away, or shutdown
(``detach``). The last two abort the transition before the flip
(``interface_drain_aborted``/``interface_drain_shutdown``): the row is
unchanged and admission reopens. There is no drain timer.

**A management-only boot (#1210) keeps only management and settings.** When
the launcher found no reviewed Cordis runtime, the HTTP and WebSocket domains
are blocked with ``management_only_<cause>`` whatever their owner rows say
(an owner transition or ``refresh`` never reopens them), and so are the
settings routes that run work (``management_only.SETTINGS_WORK_ROUTES``). The
management, consent-withdrawal and settings routes above answer as always.

The gate is process-local and attached by the application's composition
(``runtime_plugins.application``, #1211) after the boot cutover
(``attach``), refreshed after an operator transition of an interface domain
(``refresh``) and detached at shutdown. A process that never attaches it
(host CLIs, tests that call ``create_app()`` in process) serves every route,
as before, exactly like the unattached #1024 state gate. A server that runs
``create_app()`` without composing it answers only ``application_not_composed``.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import logging
import re
from typing import Any, Awaitable, Callable, TypeVar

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
# A live owner transition (#1353): new requests are refused with this reason while the
# requests and sockets admitted before it finish; an abort leaves the row unchanged.
DRAINING_REASON = "interface_owner_draining"
DRAIN_ABORTED_REASON = "interface_drain_aborted"
DRAIN_SHUTDOWN_REASON = "interface_drain_shutdown"
# What an unauthenticated request learns: that the route is unavailable, nothing more.
UNAUTHENTICATED_CODE = "interface_unavailable"
# Withdrawing consent never depends on a plugin (#1209 review): these routes only
# revoke, expire or clear a pairing or consent, or turn screen analysis off, and
# are served whatever an interface or adapter domain says. Granting is never here.
CONSENT_WITHDRAWAL_PATHS = frozenset({
    "/api/telegram/revoke", "/api/nodes/pairings/revoke", "/api/nodes/pairings/clear",
    "/api/nodes/pairings/expire", "/api/settings/screen-analysis/disable"})
_CONSENT_REVOKE = re.compile(r"/api/telegram/consent/[^/]+/revoke\Z")
# #1309 slice 5: Disconnect and a connector read-grant revoke only withdraw.
_CONNECTOR_WITHDRAWAL = re.compile(r"/api/connectors/(?:connections/[^/]+/disconnect|grants/[^/]+/revoke)\Z")

# Disconnecting Gmail or Calendar: DELETE is the only method these exact paths have.
_GOOGLE_DISCONNECT = re.compile(r"/api/(?:capabilities/mail|calendar)/connections/[^/]+\Z")


def is_consent_withdrawal(path: str) -> bool:
    """Whether ``path`` only withdraws consent (revoke, expire, clear, turn off): never gated."""
    return (path in CONSENT_WITHDRAWAL_PATHS or _CONSENT_REVOKE.fullmatch(path) is not None
            or _CONNECTOR_WITHDRAWAL.fullmatch(path) is not None
            or _GOOGLE_DISCONNECT.fullmatch(path) is not None)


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
    if reason.startswith("management_only_"):
        from .management_only import RECOVERY_ACTION, management_only_recovery
        return RECOVERY_ACTION, management_only_recovery(reason)
    if reason == "interface_bundle_not_selected":
        return ("select_cockpit_profile",
                "This process booted a profile without the seraph-cockpit bundle (headless). Restart with the "
                "local or prod profile (COMPOSITION_PROFILE) to serve the cockpit; status, sign-in and "
                "composition repair stay reachable.")
    if reason == "native_boot_proof_missing":
        return ("start_native_host",
                "This interface is native-owned and the running native composition host does not prove its plugin. "
                "Restart Seraph in native mode (SERAPH_RUNTIME_COMPOSITION_MODE=native).")
    if reason in {"cordis_boot_proof_missing", "cordis_plugin_not_running"}:
        return ("start_cordis_or_roll_back",
                "This interface is owned by a legacy Cordis composition row without an active boot proof. "
                "Default native Python + Rust mode (SERAPH_RUNTIME_COMPOSITION_MODE=native) does not require "
                "Node.js runtime/cordis: restart Seraph on the native host, or roll the domain back to the "
                "Python owner with POST /api/runtime/composition/domains/<domain>/owner {\"target\": \"legacy\"} "
                "(websocket before http before settings; available until legacy owner retirement #1211). "
                "If this workspace already recorded legacy retirement (PRAGMA user_version >= LEGACY_RETIRED_SCHEMA) "
                "or you explicitly opted into SERAPH_RUNTIME_COMPOSITION_MODE=cordis_legacy, rebuild and start "
                "runtime/cordis (npm ci --prefix runtime/cordis --ignore-scripts and ./manage.sh -e dev "
                "cordis build).")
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


_T = TypeVar("_T")


class _Admitted:
    """Requests and sockets of one domain admitted under one admission generation.

    A drain swaps in a fresh generation and waits for the old one to empty, so
    a request admitted later (the settings floor keeps admitting) is never
    waited for. One event loop serves the app, so the count needs no lock.
    """

    def __init__(self) -> None:
        self.count = 0
        self.sockets: set[_LiveSocket] = set()
        self._empty: asyncio.Event | None = None

    def enter(self) -> None:
        self.count += 1

    def leave(self) -> None:
        self.count -= 1
        if self.count <= 0 and self._empty is not None:
            self._empty.set()

    async def emptied(self) -> None:
        if self.count <= 0:
            return
        if self._empty is None:
            self._empty = asyncio.Event()
        await self._empty.wait()


class _LiveSocket:
    """One admitted WebSocket: closed 1013 at its next receive once its domain stops being served."""

    def __init__(self, gate: "InterfaceGate", domain: str) -> None:
        self.gate = gate
        self.domain = domain
        self.close_requested = asyncio.Event()
        self.accepted = False
        self.closed = False  # a close frame went out (the app's own, or the gate's)
        self.closed_by_gate = False

    def request_close(self) -> None:
        self.close_requested.set()

    async def _close(self, send) -> dict[str, Any]:
        # Marked first, so a concurrent send from the endpoint is never written after the close.
        self.closed_by_gate = True
        if not self.closed:
            self.closed = True
            # A client that already went away (uvicorn's ``ClientDisconnected`` is an OSError)
            # needs no close frame; the endpoint still gets its disconnect below.
            with suppress(OSError):
                await send({"type": "websocket.close", "code": WEBSOCKET_BLOCKED_CODE,
                            "reason": WEBSOCKET_BLOCKED_REASON})
        return {"type": "websocket.disconnect", "code": WEBSOCKET_BLOCKED_CODE, "reason": WEBSOCKET_BLOCKED_REASON}

    def wrap(self, receive, send):
        async def gated_send(message) -> None:
            if self.closed_by_gate:
                # The gate closed this socket: nothing the endpoint sends now has a recipient.
                return
            kind = message.get("type")
            if kind == "websocket.accept":
                self.accepted = True
            elif kind == "websocket.close":
                self.closed = True
            await send(message)

        async def gated_receive():
            if self.closed_by_gate:
                return {"type": "websocket.disconnect", "code": WEBSOCKET_BLOCKED_CODE,
                        "reason": WEBSOCKET_BLOCKED_REASON}
            if not self.accepted or self.closed:
                # The handshake itself, or a socket the endpoint closed: the server's own messages.
                return await receive()
            if self.close_requested.is_set():
                return await self._close(send)
            reading = asyncio.ensure_future(receive())
            woken = asyncio.ensure_future(self.close_requested.wait())
            try:
                await asyncio.wait({reading, woken}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiter in (reading, woken):
                    if not waiter.done():
                        waiter.cancel()
                        with suppress(asyncio.CancelledError):
                            await waiter
            if not reading.done() or reading.cancelled():
                return await self._close(send)
            message = reading.result()
            if message.get("type") == "websocket.receive" and (
                    self.close_requested.is_set() or self.gate.check(self.domain) is not None):
                # New work on a socket whose domain is no longer served (a lost Cordis child is
                # seen here, at the client's next message): refused by the typed close, never run.
                return await self._close(send)
            return message

        return gated_receive, gated_send


class InterfaceGate:
    """Process-local activation record of the interface domains; one per process."""

    def __init__(self) -> None:
        self.attached = False
        self.host: Any = None
        self.cockpit_selected = True
        # #1210: why this boot is management-only (the launcher's typed cause), or None.
        self.management_only: str | None = None
        self.activations: dict[str, InterfaceActivation] = {}
        self.blocks: dict[str, InterfaceBlock] = {}
        self.python_host: dict[str, Any] | None = None
        # #1352/#1353: what is admitted now, which domains drain for a transition, and why one stopped.
        self.admitted: dict[str, _Admitted] = {}
        self.draining: dict[str, InterfaceBlock] = {}
        self._drain_wake: dict[str, asyncio.Event] = {}
        self._drain_abort: dict[str, str] = {}
        self.last_drain: dict[str, dict[str, Any]] = {}

    async def attach(self, host: Any, *, bundles: tuple[str, ...] | None, audit: bool = True,
                     management_only: str | None = None) -> list[dict[str, Any]]:
        """Record which interface domains this boot activates; ``bundles`` is the booted profile's (None: all).

        ``management_only`` is the launcher's cause when the Cordis runtime is missing (#1210).

        ``audit=False`` only for a test client that attaches the gate per test
        without booting (its audit trail is the test's own subject).
        """
        self.host = host
        self.cockpit_selected = bundles is None or COCKPIT_BUNDLE in bundles
        self.management_only = management_only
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
        if self.management_only is not None:
            # #1210: this boot runs no agent surface, whatever the owner rows say.
            for domain in (HTTP_DOMAIN, WEBSOCKET_DOMAIN):
                activations.pop(domain, None)
                blocks[domain] = self._management_block(domain)
        if not self.cockpit_selected:
            # The profile's bundle choice wins over every owner-row reason, so the settings
            # floor never serves a cockpit surface under headless, whatever the inventory says.
            activations = {}
            blocks = {domain: InterfaceBlock(domain, "blocked", "interface_bundle_not_selected")
                      for domain in INTERFACE_DOMAINS}
        self.activations, self.blocks = activations, blocks
        self._close_unserved_sockets()
        return self.status()

    def _management_block(self, domain: str) -> InterfaceBlock:
        from .management_only import management_only_reason
        return InterfaceBlock(domain, "blocked", management_only_reason(str(self.management_only)))

    def check_request(self, domain: str, method: str, path: str) -> InterfaceBlock | None:
        """``check``, plus the settings routes that run work in a management-only boot (#1210)."""
        block = self.check(domain)
        if block is None and self.management_only is not None and domain == SETTINGS_DOMAIN:
            from .management_only import is_settings_work
            if is_settings_work(method, path):
                return self._management_block(domain)
        return block

    def _close_unserved_sockets(self) -> None:
        """#1352: every open socket of a domain that is no longer served closes at its next receive."""
        if not self.attached:
            return
        for domain, admitted in self.admitted.items():
            if admitted.sockets and self.check(domain) is not None:
                for live in list(admitted.sockets):
                    live.request_close()

    def detach(self) -> None:
        # Shutdown: a drain still waiting is woken and aborts before its flip.
        for domain, wake in list(self._drain_wake.items()):
            self._drain_abort.setdefault(domain, DRAIN_SHUTDOWN_REASON)
            wake.set()
        self.attached = False
        self.host = None
        self.activations, self.blocks = {}, {}
        self.python_host = None
        self.cockpit_selected = True
        self.management_only = None
        self.admitted = {}

    def admit(self, domain: str) -> _Admitted | None:
        """Count one request or socket that ``check`` just let through (same step, no await between)."""
        if not self.attached:
            return None
        admitted = self.admitted.get(domain)
        if admitted is None:
            admitted = self.admitted[domain] = _Admitted()
        admitted.enter()
        return admitted

    async def transition(self, domain: str, flip: Callable[[], Awaitable[_T]], *,
                         until_cancelled: Callable[[], Awaitable[Any]] | None = None) -> _T:
        """Drain ``domain``, then run ``flip`` (the owner move), then serve under the new row (#1353).

        Admission closes first (typed 503 ``interface_owner_draining``; the
        settings floor keeps admitting, D3), the domain's open sockets are asked
        to close, and the wait lasts until every request and socket admitted
        before this call has ended. ``until_cancelled`` (the operator's own
        request going away) and shutdown (``detach``) end the wait early and
        abort before ``flip``, with the row unchanged. An unattached gate (host
        CLIs, a bare app) has nothing to drain and runs ``flip`` directly.
        """
        from .ownership import CompositionBindingError
        if domain not in INTERFACE_DOMAINS:
            raise ValueError(f"not an interface domain: {domain}")
        if not self.attached:
            return await flip()
        if domain in self.draining:
            raise CompositionBindingError("composition_transition_in_progress")
        # Claimed and closed in one synchronous step: nothing is admitted to the old generation after this.
        self.draining[domain] = InterfaceBlock(domain, "draining", DRAINING_REASON)
        previous = self.admitted.pop(domain, None)
        wake = self._drain_wake[domain] = asyncio.Event()
        waited = 0 if previous is None else previous.count
        outcome: dict[str, Any] = {"outcome": "aborted", "reason": None, "drained": waited}
        try:
            if previous is not None:
                for live in list(previous.sockets):
                    live.request_close()
                await self._wait_drained(domain, previous, wake, until_cancelled)
            abort = self._drain_abort.get(domain)
            if abort is not None:
                outcome["reason"] = abort
                logger.warning("Interface %s owner transition aborted while draining (%s)", domain, abort)
                raise CompositionBindingError(abort)
            outcome["outcome"] = "flipping"
            result = await flip()
            outcome["outcome"] = "transitioned"
            return result
        except CompositionBindingError as exc:
            if outcome["outcome"] == "flipping":
                outcome.update(outcome="refused", reason=exc.reason_code)
            raise
        except BaseException:
            if outcome["outcome"] == "flipping":
                outcome.update(outcome="failed", reason="transition_failed")
            raise
        finally:
            self._drain_abort.pop(domain, None)
            if self._drain_wake.get(domain) is wake:
                self._drain_wake.pop(domain, None)
            self.last_drain[domain] = outcome
            try:
                if self.attached:
                    # Serve (or block) under whatever the row says now: moved, or unchanged after an
                    # abort. The draining block stays until that refresh has replaced the old
                    # activation, so no request is admitted under the old owner in between.
                    await self.refresh()
            finally:
                self.draining.pop(domain, None)

    async def _wait_drained(self, domain: str, previous: _Admitted, wake: asyncio.Event,
                            until_cancelled: Callable[[], Awaitable[Any]] | None) -> None:
        """Until ``previous`` empties, shutdown wakes ``wake``, or ``until_cancelled`` returns."""
        emptied = asyncio.ensure_future(previous.emptied())
        woken = asyncio.ensure_future(wake.wait())
        waiters = {emptied, woken}
        cancelled = None
        if until_cancelled is not None:
            cancelled = asyncio.ensure_future(until_cancelled())
            waiters.add(cancelled)
        try:
            while True:
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                if cancelled is None or not cancelled.done() or cancelled.cancelled():
                    break
                if cancelled.exception() is None:
                    if previous.count > 0:
                        self._drain_abort.setdefault(domain, DRAIN_ABORTED_REASON)
                    break
                # A failed watcher is not a cancellation: its error is retrieved and logged, and the
                # drain keeps waiting on completion or shutdown.
                logger.warning("Interface %s drain cancellation watcher failed", domain,
                               exc_info=cancelled.exception())
                waiters.discard(cancelled)
                cancelled = None
                if emptied.done() or woken.done():
                    break
        finally:
            for waiter in waiters:
                if not waiter.done():
                    waiter.cancel()
                    with suppress(asyncio.CancelledError):
                        await waiter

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
        if domain in self.draining:
            return self.draining[domain]
        activation = self.activations.get(domain)
        if activation is None:
            return InterfaceBlock(domain, "blocked", "interface_not_activated")
        if activation.owner_kind in {"cordis", "native"}:
            from .ownership import _boot_proved
            # The decision is the host's: the running host must prove this plugin on every request.
            if not _boot_proved(domain, activation.owner_kind, activation.composition_digest, self.host):
                reason = "native_boot_proof_missing" if activation.owner_kind == "native" else "cordis_boot_proof_missing"
                return InterfaceBlock(domain, "blocked", reason)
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
                details={"cockpit_selected": self.cockpit_selected, "management_only": self.management_only,
                         "domains": [{key: item[key] for key in ("domain", "state", "reason", "owner_kind", "epoch")}
                                     for item in self.status()]})
        except Exception:  # noqa: BLE001 - activation never depends on its audit row
            logger.warning("Could not audit the interface activation", exc_info=True)


interface_gate = InterfaceGate()


async def interface_runtime_status() -> dict[str, Any]:
    """The ``interface_runtime`` block of ``/api/runtime/status``."""
    return {"managed": interface_gate.attached, "cockpit_selected": interface_gate.cockpit_selected,
            "python_host": interface_gate.python_host, "domains": interface_gate.status(),
            "last_drain": dict(interface_gate.last_drain)}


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
        block = None if domain is None else gate.check_request(domain, scope.get("method", ""), scope.get("path", ""))
        if block is None:
            admitted = None if domain is None else gate.admit(domain)
            if admitted is None:
                return await self.app(scope, receive, send)
            live = None
            if kind == "websocket":
                live = _LiveSocket(gate, domain)
                admitted.sockets.add(live)
                receive, send = live.wrap(receive, send)
            try:
                return await self.app(scope, receive, send)
            finally:
                if live is not None:
                    admitted.sockets.discard(live)
                admitted.leave()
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


__all__ = ["ACTIVATED_EVENT", "COCKPIT_BUNDLE", "CONSENT_WITHDRAWAL_PATHS", "DRAINING_REASON",
           "DRAIN_ABORTED_REASON", "DRAIN_SHUTDOWN_REASON", "is_consent_withdrawal", "InterfaceActivation", "InterfaceBlock", "InterfaceDomainMiddleware",
           "InterfaceGate", "MANAGEMENT_PATHS", "MANAGEMENT_PREFIXES", "SETTINGS_PREFIXES", "UNAUTHENTICATED_CODE",
           "WEBSOCKET_BLOCKED_CODE", "WEBSOCKET_BLOCKED_REASON",
           "interface_gate", "interface_recovery", "interface_runtime_status", "route_domain"]

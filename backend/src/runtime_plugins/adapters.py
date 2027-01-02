"""Optional adapter interfaces: the observer and channel plugins (#1209, A3.3-6).

Design #1026 §2 and §3. Two optional interface domains decide which edge and
channel adapters run:

* ``seraph.observer.v1`` (bundle ``seraph-edge``): native daemon ingest
  (``/api/observer/context`` from the paired daemon, ``/api/observer/captures``
  and the paired-edge capture ingest ``/api/nodes/edge/{heartbeat,upload,ingest}``)
  and the screenshot-folder ingest and analysis jobs, with the rest of
  ``/api/observer/*`` and the selected-text companion routes
  (``/api/context/selected-text/*``);
* ``seraph.channels.v1`` (bundle ``seraph-channels``): the Telegram channel
  (``/api/telegram/*``).

Both are ``required: false``. Losing one degrades only that domain's adapters:
their routes answer the shared typed 503 and their jobs skip with the reason,
``/api/runtime/status`` (``adapter_runtime``) and Settings show the fix, and
nothing else is fenced. Chat, settings, the scheduler and every core route keep
serving. Native capture, GPU/VLM, the sandbox and MCP are never a prerequisite
of either domain or of any core surface.

**A domain is active** while all of these hold, evaluated like the #1208
interface gate:

* the booted profile selects its bundle (``headless`` drops ``seraph-edge``;
  that is ``inactive``, a choice, not a fault);
* its owner row is ``ready`` (an entirely unseeded inventory counts as its
  legacy owners); and
* for a ``cordis`` owner, the running child proves exactly that plugin's
  reviewed digest, checked on every request and job. A lost child blocks only
  this domain; there is no cached proof and no timer.

The boot cutover moves these domains only on that boot's proof (``cutover.PROOF_GATED_DOMAINS``, #1211): without
the running tree's proof they stay on the legacy owner. A lost tree cannot take
a core surface down with them: the tree runs in the managed supervisor, whose
loss ends the worker too (the #1351 review lesson).

**An adapter is active** while its domain is active *and* its own durable
consent is current. Consent is only ever read here, never granted or
restored, and it is read from the adapter's own store with the adapter's own
rule, so nothing new decides it:

* ``daemon_ingest``: the native daemon's paired-edge pairing is ``paired``
  (``extensions.paired_edge``); a revoked or expired pairing leaves it
  inactive. Each request is still authenticated against that pairing.
* ``screenshot_folder``: the effective ``seraph.scheduler.v1#screenshot_folder_ingest``
  row (disable-only, ADR-036 §6; ``SCREENSHOT_FOLDER_INGEST_ENABLED`` is retired, #1339). It is
  **on by default**, so this adapter's "consent" is a default-on toggle: it is
  inactive only once the operator turns it off.
* ``telegram``: the Telegram pairing is ``active`` and its ``telegram_transit``
  consent is active, as the transport itself reports it. The transport still
  checks consent on every ingest and delivery.

Every consent lives in the database, the extension state file or the
environment, so a revocation keeps its adapter inactive across a restart.
A consent store that cannot be read makes only that adapter ``degraded``.

**Where consent is enforced.** In production only the screenshot-folder jobs
call ``admit()`` (domain *and* consent). Telegram and daemon consent are
enforced by the existing handlers on every request: daemon ingest
authenticates each post against its pairing, and the Telegram transport checks
its pairing and transit consent on every ingest and delivery. For those two,
this module gates the domain on the routes and *reports* consent in
``adapter_runtime``; it adds no second consent check.

**Always reachable.** ``/api/telegram/status`` and every consent-withdrawal
route (``interfaces.is_consent_withdrawal``: Telegram and paired-device
revocation, expiry and clearing, turning screen analysis off) are never gated:
withdrawing consent never depends on the plugin that the consent governs.

**Observer-owned runtime owners (#1360).** Three more owners of
``seraph.observer.v1`` are not consented adapters, so only the domain decides
them (``refuse_observer_owner``, through this module's own ``adapter_gate``):

* ``ContextManager.refresh`` (every caller: the composition's initial refresh, the
  guardian state, the observer route and the briefing, review, goal-check and
  calendar-scan jobs) gathers no source while the domain is not active. It
  fails closed: every stored snapshot (so every later ``get_context`` read,
  delivery included) and the returned one drop their observation-derived
  fields (time, calendar, git, active project, screen) and are marked
  ``stale`` with confidence ``degraded``; operator and policy fields stay.
  ``get_context`` reads return that neutral form while the domain is blocked
  even before a blocked refresh (a synchronous in-memory ``check``, no
  write), and the first admitted refresh after a block writes no observer
  transition episodes. It records the block under ``observer:context_refresh``;
* the calendar context source ``gather_calendar`` likewise, under
  ``observer:calendar_context``; it also contacts Google only while the
  ``seraph.calendar.v1`` seam admits Calendar contact (its own refusal is
  recorded under the same key with source ``capability_seam``);
* the composition's initial refresh runs after this gate and every capability
  seam has attached, so it is decided, never refused by a boot window.

A fault records ``blocked`` (one Activity entry per transition), a profile
without ``seraph-edge`` records ``disabled``, and the next admitted run clears
it. Deliberately not gated: the screen retention job ``screen_cleanup`` only
deletes data that already exists (observations past retention, capture files
past age or size), and deletion never depends on a plugin; and the composition's
``context_manager.update_*_mode`` steps restore the operator's persisted tool,
MCP and approval policy (and interruption and capture modes), so skipping them
would silently widen policy to the defaults.

The gate is process-local. The composition marks it ``pending`` first
(``begin``): until it is attached, ``admit`` refuses, so a scheduler tick in
the boot window can never run an adapter the gate has not yet decided. It is
attached right after the boot cutover, before the scheduler and the lifecycle
domains start (``attach``), refreshed after an operator transition of either
domain, and detached after the lifecycle stops at shutdown. A process that
never begins or attaches it (host CLIs, a bare ``create_app()``, most tests)
serves every route and runs every job as before.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import Any, Awaitable, Callable, NamedTuple

from .interfaces import UNAUTHENTICATED_CODE, is_consent_withdrawal
from .ownership import ADAPTER_DOMAINS, CHANNELS_DOMAIN, OBSERVER_DOMAIN

logger = logging.getLogger(__name__)

ACTIVATED_EVENT = "runtime_adapters_activated"
DOMAIN_BUNDLES = {OBSERVER_DOMAIN: "seraph-edge", CHANNELS_DOMAIN: "seraph-channels"}
OBSERVER_PREFIXES = ("/api/observer/", "/api/context/selected-text/")
# Paired-edge capture ingest (#1209 review): the observer's daemon_ingest, outside its prefixes.
OBSERVER_PATHS = frozenset({"/api/nodes/edge/heartbeat", "/api/nodes/edge/upload", "/api/nodes/edge/ingest"})
CHANNEL_PREFIXES = ("/api/telegram/",)
# Never gated: status, plus every consent withdrawal (``interfaces.is_consent_withdrawal``).
ALWAYS_REACHABLE_PATHS = frozenset({"/api/telegram/status"})
# An unauthenticated caller gets the #1208 stripped code, so it cannot tell which gate answered.
JOB_STATUS_SOURCE = "adapter"
# The source of a failure inside a running adapter job (``record_run``), and the jobs that record one.
RUN_STATUS_SOURCE = "adapter_run"
_ADAPTER_JOBS = {"screenshot_folder": ("screenshot_folder_ingest", "screenshot_folder_analysis")}


@dataclass(frozen=True)
class Adapter:
    adapter_id: str
    domain: str
    label: str
    # What the operator does to (re)consent; Seraph never does it for them.
    consent_fix: str


ADAPTERS: tuple[Adapter, ...] = (
    Adapter("daemon_ingest", OBSERVER_DOMAIN, "Native daemon context and capture ingest",
            "Pair the native screen daemon from Settings (paired devices); a revoked or expired pairing stays "
            "inactive until you pair it again."),
    Adapter("screenshot_folder", OBSERVER_DOMAIN, "Screenshot-folder ingest and analysis",
            "Screenshot-folder ingest is turned off by the seraph.scheduler.v1#screenshot_folder_ingest patch "
            "row. Remove that row from <workspace>/composition.patch.json and restart; a patch can only turn it "
            "off (SCREENSHOT_FOLDER_INGEST_ENABLED is retired, #1339)."),
    Adapter("telegram", CHANNELS_DOMAIN, "Telegram channel",
            "Pair Telegram and grant the telegram_transit consent from Settings (channels); a revoked pairing or "
            "consent stays inactive until you grant it again."),
)
ADAPTER_IDS = tuple(adapter.adapter_id for adapter in ADAPTERS)
_BY_ID = {adapter.adapter_id: adapter for adapter in ADAPTERS}


def route_adapter_domain(path: str) -> str | None:
    """The optional adapter domain that serves ``path``, or ``None``."""
    if path in ALWAYS_REACHABLE_PATHS or is_consent_withdrawal(path):
        return None
    if path in OBSERVER_PATHS or path.startswith(OBSERVER_PREFIXES):
        return OBSERVER_DOMAIN
    if path.startswith(CHANNEL_PREFIXES):
        return CHANNELS_DOMAIN
    return None


def adapter_recovery(reason: str, domain: str) -> tuple[str, str]:
    """(recovery_action, operator text) for one domain block reason; names settings and routes, never values."""
    if reason.startswith("management_only_"):
        from .management_only import RECOVERY_ACTION, management_only_recovery
        return RECOVERY_ACTION, management_only_recovery(reason)
    bundle = DOMAIN_BUNDLES.get(domain, "")
    if reason == "adapter_bundle_not_selected":
        return ("select_profile_with_bundle",
                f"This process booted a profile without the {bundle} bundle (headless drops seraph-edge). Restart "
                "with the local or prod profile (COMPOSITION_PROFILE) to run these adapters; core surfaces are "
                "unaffected.")
    if reason == "native_boot_proof_missing":
        return ("start_native_host",
                "This optional adapter domain is native-owned and the running native composition host does not "
                "prove its plugin, so only its adapters are off. Restart Seraph in native mode "
                "(./manage.sh -e dev local up).")
    if reason == "cordis_boot_proof_missing":
        return ("start_cordis_or_roll_back",
                "This optional adapter domain is Cordis-owned and the running Cordis child does not prove its plugin, "
                "so only its adapters are off. Start the Cordis runtime (npm ci --prefix runtime/cordis "
                "--ignore-scripts, ./manage.sh -e dev cordis build, then restart), or roll the domain back with POST "
                f"/api/runtime/composition/domains/{domain}/owner {{\"target\": \"legacy\"}}; the legacy owner runs "
                "the same adapters.")
    if reason.startswith("adapter_owner_"):
        return ("finish_owner_transition",
                "An owner transition of this adapter domain is in progress or blocked; finish it (cutover or rollback) "
                "at a higher epoch through /api/runtime/composition, or restart Seraph.")
    if reason == "composition_dependency_missing":
        return ("restart", "The adapter domain's owner row is missing; restart Seraph to seed the runtime inventory.")
    if reason == "composition_inventory_invalid":
        return ("repair_inventory", "Repair the runtime composition inventory (a malformed owner row fails closed).")
    return ("restart", "Restart Seraph; if it stays degraded check /api/runtime/status (adapter_runtime).")


@dataclass(frozen=True)
class AdapterBlock:
    domain: str
    state: str
    reason: str

    @property
    def recovery_action(self) -> str:
        return adapter_recovery(self.reason, self.domain)[0]

    @property
    def recovery(self) -> str:
        return adapter_recovery(self.reason, self.domain)[1]

    @property
    def fault(self) -> bool:
        """A choice (profile without the bundle) is inactive; everything else is a degraded fault."""
        return self.reason != "adapter_bundle_not_selected"

    def payload(self) -> dict[str, Any]:
        return {"domain": self.domain, "state": self.state, "reason": self.reason,
                "recovery_action": self.recovery_action, "recovery": self.recovery}


class Refusal(NamedTuple):
    """Why ``admit`` refused an adapter: the reason, the operator fix, and whether it is a fault."""
    reason: str
    recovery: str
    fault: bool


@dataclass(frozen=True)
class Consent:
    """One adapter's current consent, as its own store reports it."""
    consented: bool
    reason: str | None = None  # adapter_consent_missing | _revoked | _expired | _disabled | _unreadable

    @property
    def fault(self) -> bool:
        return self.reason == "adapter_consent_unreadable"


# ------------------------------------------------------------------ consent readers (read-only)

def _daemon_pairing_consent_sync() -> Consent:
    from datetime import datetime, timezone
    from fastapi import HTTPException
    from src.api.nodes import _find_adapter, _node_inventory
    from src.extensions.paired_edge import DEFAULT_NODE_EXTENSION_ID, DEFAULT_NODE_REFERENCE, current_pairing, list_pairings
    from src.extensions.state import load_extension_state_payload
    payload = load_extension_state_payload()
    try:
        adapter = _find_adapter(_node_inventory(payload), extension_id=DEFAULT_NODE_EXTENSION_ID,
                                reference=DEFAULT_NODE_REFERENCE)
    except HTTPException:
        return Consent(False, "adapter_consent_missing")
    paired_states = [
        state
        for _entry, state in list_pairings(
            payload,
            extension_id=adapter.extension_id,
            reference=adapter.reference,
            name=adapter.name,
        )
    ]
    if not paired_states:
        _, legacy_state = current_pairing(
            payload,
            extension_id=adapter.extension_id,
            reference=adapter.reference,
            name=adapter.name,
        )
        paired_states = [legacy_state]
    now = datetime.now(timezone.utc)
    saw_expired = False
    saw_revoked = False
    for state in paired_states:
        lifecycle = state.lifecycle.value
        if lifecycle == "revoked":
            saw_revoked = True
            continue
        if lifecycle != "paired":
            continue
        if state.expires_at is not None:
            # The pairing's own lifetime, exactly as daemon ingest already enforces it per request.
            expires_at = state.expires_at if state.expires_at.tzinfo else state.expires_at.replace(tzinfo=timezone.utc)
            if now >= expires_at:
                saw_expired = True
                continue
        return Consent(True)
    if saw_expired:
        return Consent(False, "adapter_consent_expired")
    if saw_revoked:
        return Consent(False, "adapter_consent_revoked")
    return Consent(False, "adapter_consent_missing")


async def _daemon_ingest_consent() -> Consent:
    import asyncio
    # The node inventory reads manifests from disk: off the event loop.
    return await asyncio.to_thread(_daemon_pairing_consent_sync)


async def _screenshot_folder_consent() -> Consent:
    from .profiles import screenshot_folder_ingest_enabled
    if screenshot_folder_ingest_enabled():
        return Consent(True)
    return Consent(False, "adapter_consent_disabled")


async def _telegram_consent() -> Consent:
    from src.extensions.telegram_transport import default_telegram_transport
    status = await default_telegram_transport.status()
    pairing = status.get("pairing_state")
    if pairing == "revoked":
        return Consent(False, "adapter_consent_revoked")
    if pairing != "active":
        return Consent(False, "adapter_consent_missing")
    transit = ((status.get("consent") or {}).get("telegram_transit") or {}).get("state")
    if transit == "active":
        return Consent(True)
    return Consent(False, "adapter_consent_expired" if transit == "expired" else "adapter_consent_missing")


CONSENT_READERS: dict[str, Callable[[], Awaitable[Consent]]] = {
    "daemon_ingest": _daemon_ingest_consent,
    "screenshot_folder": _screenshot_folder_consent,
    "telegram": _telegram_consent,
}


async def read_consent(adapter_id: str) -> Consent:
    """The adapter's consent; an unreadable store degrades only this adapter, never raises."""
    try:
        return await CONSENT_READERS[adapter_id]()
    except Exception:  # noqa: BLE001 - one adapter's store never takes the status or another adapter down
        logger.warning("Consent for adapter %s is unreadable; the adapter stays inactive", adapter_id, exc_info=True)
        return Consent(False, "adapter_consent_unreadable")


@dataclass(frozen=True)
class DomainActivation:
    domain: str
    owner_kind: str
    epoch: int
    composition_digest: str
    provider: str


async def _failed_run(adapter_id: str) -> dict[str, Any] | None:
    """The last run failure of this adapter's jobs that no later run has cleared (a fault before a missing setup)."""
    jobs = _ADAPTER_JOBS.get(adapter_id, ())
    if not jobs:
        return None
    try:
        from src.scheduler import job_status
        rows = await job_status.statuses(lambda row: row.job_id in jobs and row.source == RUN_STATUS_SOURCE
                                         and row.state in {"blocked", "disabled"})
    except Exception:  # noqa: BLE001 - status never fails because the job status is unreadable
        logger.warning("Adapter run status unavailable for %s", adapter_id, exc_info=True)
        return None
    return min(rows.values(), key=lambda row: row["state"] != "blocked", default=None)


class AdapterGate:
    """Process-local activation record of the optional adapter domains; one per process."""

    def __init__(self) -> None:
        self.attached = False
        # Begun by the composition and not yet attached: ``admit`` refuses (the boot window).
        self.pending = False
        # #1210: why this management-only boot never attaches the gate, so status does not read "pending".
        self.declined: str | None = None
        self.host: Any = None
        self.selected: dict[str, bool] = {domain: True for domain in ADAPTER_DOMAINS}
        self.activations: dict[str, DomainActivation] = {}
        self.blocks: dict[str, AdapterBlock] = {}

    async def attach(self, host: Any, *, bundles: tuple[str, ...] | None, audit: bool = True) -> dict[str, Any] | None:
        """Record which adapter domains this boot activates; ``bundles`` is the booted profile's (None: all).

        Returns the audited status at boot. ``audit=False`` (a test client that
        attaches per test) reads no consent store and returns ``None``.
        """
        self.host = host
        self.selected = {domain: bundles is None or DOMAIN_BUNDLES[domain] in bundles for domain in ADAPTER_DOMAINS}
        await self.refresh()
        self.attached = True
        self.pending = False
        if not audit:
            return None
        status = await self.status()
        await self._audit_activation(status)
        return status

    async def refresh(self) -> None:
        """Re-read the owner rows (after an operator transition); never widens what the profile selects."""
        from src.db.engine import get_session
        from .ownership import DOMAIN_PROVIDERS, CompositionBindingError, _checked_row, inventory, \
            legacy_composition_digest
        activations: dict[str, DomainActivation] = {}
        blocks: dict[str, AdapterBlock] = {}
        try:
            async with get_session() as db:
                rows = await inventory(db)
            for domain in ADAPTER_DOMAINS:
                row = rows.get(domain)
                if not rows:
                    # An entirely unseeded inventory has never been cut over: its owners are legacy.
                    activations[domain] = DomainActivation(domain, "legacy", 1, legacy_composition_digest(domain),
                                                           DOMAIN_PROVIDERS[domain])
                elif row is None:
                    blocks[domain] = AdapterBlock(domain, "blocked", "composition_dependency_missing")
                elif row.state != "ready":
                    blocks[domain] = AdapterBlock(domain, row.state, f"adapter_owner_{row.state}")
                else:
                    checked = _checked_row(row)
                    activations[domain] = DomainActivation(domain, checked.owner_kind, checked.epoch,
                                                           checked.composition_digest,
                                                           getattr(row, "provider", "python"))
        except CompositionBindingError as exc:
            activations = {}
            blocks = {domain: AdapterBlock(domain, "blocked", exc.reason_code) for domain in ADAPTER_DOMAINS}
        except Exception:  # noqa: BLE001 - an unreadable inventory leaves the adapters off, never on
            logger.warning("Adapter owner rows unavailable; the optional adapters stay inactive", exc_info=True)
            activations = {}
            blocks = {domain: AdapterBlock(domain, "blocked", "composition_inventory_unavailable")
                      for domain in ADAPTER_DOMAINS}
        for domain in ADAPTER_DOMAINS:
            if not self.selected[domain]:
                # The profile's bundle choice wins over every owner-row reason.
                activations.pop(domain, None)
                blocks[domain] = AdapterBlock(domain, "inactive", "adapter_bundle_not_selected")
        self.activations, self.blocks = activations, blocks

    def begin(self, declined: str | None = None) -> None:
        """Mark the boot window: from now until ``attach``, ``admit`` refuses in this process.

        ``declined`` is the reason of a management-only boot (#1210), which never attaches.
        """
        if not self.attached:
            self.pending = True
            self.declined = declined

    def detach(self) -> None:
        self.attached = False
        self.pending = False
        self.declined = None
        self.host = None
        self.selected = {domain: True for domain in ADAPTER_DOMAINS}
        self.activations, self.blocks = {}, {}

    def check(self, domain: str) -> AdapterBlock | None:
        """``None`` when ``domain`` is active now; else why not (a lost Cordis child blocks it at once)."""
        if not self.attached:
            return None
        if domain in self.blocks:
            return self.blocks[domain]
        activation = self.activations.get(domain)
        if activation is None:
            return AdapterBlock(domain, "blocked", "adapter_not_activated")
        if activation.owner_kind in {"cordis", "native"}:
            from .ownership import _boot_proved
            if not _boot_proved(domain, activation.owner_kind, activation.composition_digest, self.host):
                reason = "native_boot_proof_missing" if activation.owner_kind == "native" else "cordis_boot_proof_missing"
                return AdapterBlock(domain, "blocked", reason)
        return None

    async def admit(self, adapter_id: str) -> Refusal | None:
        """``None`` when the adapter may run now; else the ``Refusal``. Never begun nor attached: ``None``.

        In production only the screenshot-folder jobs call this; they have no
        request for the route gate to answer. Pending (boot window): refused.
        """
        adapter = _BY_ID[adapter_id]
        if self.pending and not self.attached:
            return Refusal("adapter_gate_pending", "Seraph is still starting; the adapter runs once its domain "
                           "is activated.", False)
        if not self.attached:
            return None
        block = self.check(adapter.domain)
        if block is not None:
            return Refusal(block.reason, block.recovery, block.fault)
        consent = await read_consent(adapter_id)
        if not consent.consented:
            return Refusal(consent.reason or "adapter_consent_missing",
                           "Seraph could not read this adapter's consent store; it stays off. Restart Seraph."
                           if consent.fault else adapter.consent_fix, consent.fault)
        return None

    async def refuse_job(self, job_id: str, adapter_id: str) -> Refusal | None:
        """Admit one scheduler tick of an adapter job, or record the visible block once.

        A refusal is persisted in the #1025 job status (``job_status``, source
        ``adapter``): a fault as ``blocked`` (its one transition writes one
        Activity entry; later ticks only refresh the time), a choice as
        ``disabled``. An admitted tick clears this source's record. Nothing is
        logged per tick. The boot window records nothing.
        """
        refusal = await self.admit(adapter_id)
        try:
            from src.scheduler import job_status
            if refusal is None:
                if self.attached:
                    await job_status.clear_source(job_id, JOB_STATUS_SOURCE)
                return None
            if refusal.reason == "adapter_gate_pending":
                return refusal
            if refusal.fault:
                # A run failure shares the row: end it first, so this block is a new transition with its own entry.
                await job_status.clear_source(job_id, RUN_STATUS_SOURCE)
                state = await job_status.record_blocked(job_id, refusal.reason, refusal.recovery,
                                                        source=JOB_STATUS_SOURCE)
                if state["notify"]:
                    from src.audit.runtime import log_scheduler_job_event
                    await log_scheduler_job_event(job_name=job_id, outcome="blocked", details={
                        "adapter": adapter_id, "reason": refusal.reason, "recovery": refusal.recovery})
            else:
                await job_status.record_disabled(job_id, refusal.reason, refusal.recovery, source=JOB_STATUS_SOURCE)
        except Exception:  # noqa: BLE001 - the refusal stands; adapter_runtime still shows it with the fix
            logger.warning("Could not record the %s adapter block for %s", adapter_id, job_id, exc_info=True)
        return refusal

    async def record_run(self, job_id: str, reason: str | None = None, recovery: str = "", *,
                         fault: bool = True, clears: str | None = None) -> None:
        """Record how an admitted adapter tick ended: ``reason`` is why it could not do its work, None that it did.

        A failure inside a running adapter is then as visible as a refusal:
        ``status`` reports the adapter with this reason and fix until a later
        run works. It has its own source, so admitting the next tick (which
        clears only refusals) does not hide it. ``fault=False`` is a setup the
        operator has not done: reported as inactive, never as degraded.
        ``clears`` names the one failure a run disproves when it proves nothing
        about the others (an analysis tick that completed with no image to analyse).
        """
        if not self.attached:
            return
        try:
            from src.scheduler import job_status
            if reason is None:
                if clears is not None:
                    row = await job_status.status_row(job_id)
                    if row is None or row["reason"] != clears:
                        return
                await job_status.clear_source(job_id, RUN_STATUS_SOURCE)
            elif fault:
                await job_status.record_blocked(job_id, reason, recovery, source=RUN_STATUS_SOURCE)
            else:
                await job_status.record_disabled(job_id, reason, recovery, source=RUN_STATUS_SOURCE)
        except Exception:  # noqa: BLE001 - the job's own audit event still records the outcome
            logger.warning("Could not record the adapter run of %s", job_id, exc_info=True)

    async def refuse_owner(self, status_key: str, domain: str = OBSERVER_DOMAIN) -> Refusal | None:
        """Admit one run of a domain-owned runtime owner that is not a consented adapter (#1360).

        The observer's context refresh and calendar context source belong to
        ``domain`` but have no consent of their own, so only the domain gate
        decides. A refusal is recorded like ``refuse_job``'s, under
        ``status_key`` and source ``adapter``: a fault as ``blocked`` (one
        Activity entry per transition), a choice (a profile without the
        bundle) as ``disabled``. An admitted run clears this source's record
        (a lock-free read first, so an unblocked owner writes nothing). The
        boot window refuses and records nothing; a never-begun gate admits
        and touches nothing.
        """
        if self.pending and not self.attached:
            return Refusal("adapter_gate_pending", "Seraph is still starting; this runs once the domain is "
                           "activated.", False)
        if not self.attached:
            return None
        block = self.check(domain)
        try:
            from src.scheduler import job_status
            if block is None:
                await job_status.clear_source(status_key, JOB_STATUS_SOURCE)
                return None
            if block.fault:
                state = await job_status.record_blocked(status_key, block.reason, block.recovery,
                                                        source=JOB_STATUS_SOURCE)
                if state["notify"]:
                    from src.audit.runtime import log_scheduler_job_event
                    await log_scheduler_job_event(job_name=status_key, outcome="blocked", details={
                        "domain": domain, "reason": block.reason, "recovery": block.recovery})
            else:
                await job_status.record_disabled(status_key, block.reason, block.recovery,
                                                 source=JOB_STATUS_SOURCE)
        except Exception:  # noqa: BLE001 - the decision stands; adapter_runtime still shows the domain block
            logger.warning("Could not record the %s block for %s", domain, status_key, exc_info=True)
        if block is None:
            return None
        return Refusal(block.reason, block.recovery, block.fault)

    async def status(self) -> dict[str, Any]:
        """Per domain and per adapter: active, inactive (a choice) or degraded (a fault), with the fix."""
        if not self.attached:
            unattached = "pending" if self.pending else "unmanaged"
            reason = recovery = None
            if self.declined is not None:
                unattached, reason = "inactive", self.declined
                recovery = adapter_recovery(reason, OBSERVER_DOMAIN)[1]
            return {"managed": False, "degraded": False,
                    "domains": [{"domain": domain, "required": False, "state": unattached, "reason": reason,
                                 "recovery": recovery, "owner_kind": None, "epoch": None, "provider": None}
                                for domain in ADAPTER_DOMAINS],
                    "adapters": [{"adapter": adapter.adapter_id, "domain": adapter.domain, "label": adapter.label,
                                  "state": unattached, "reason": reason, "recovery": recovery}
                                 for adapter in ADAPTERS]}
        domains, blocks = [], {}
        for domain in ADAPTER_DOMAINS:
            block = self.check(domain)
            blocks[domain] = block
            activation = self.activations.get(domain)
            owner = {"owner_kind": None if activation is None else activation.owner_kind,
                     "epoch": None if activation is None else activation.epoch,
                     "provider": None if activation is None else activation.provider}
            if block is None:
                domains.append({"domain": domain, "required": False, "state": "active", "reason": None,
                                "recovery": None, "recovery_action": None, **owner})
            else:
                domains.append({**block.payload(), "required": False,
                                "state": "degraded" if block.fault else "inactive", **owner})
        adapters = []
        for adapter in ADAPTERS:
            block = blocks[adapter.domain]
            if block is not None:
                adapters.append({"adapter": adapter.adapter_id, "domain": adapter.domain, "label": adapter.label,
                                 "state": "degraded" if block.fault else "inactive", "reason": block.reason,
                                 "recovery": block.recovery})
                continue
            consent = await read_consent(adapter.adapter_id)
            failed = await _failed_run(adapter.adapter_id) if consent.consented else None
            if failed is not None:
                adapters.append({"adapter": adapter.adapter_id, "domain": adapter.domain, "label": adapter.label,
                                 "state": "degraded" if failed["state"] == "blocked" else "inactive",
                                 "reason": failed["reason"], "recovery": failed["recovery"]})
            elif consent.consented:
                adapters.append({"adapter": adapter.adapter_id, "domain": adapter.domain, "label": adapter.label,
                                 "state": "active", "reason": None, "recovery": None})
            else:
                adapters.append({"adapter": adapter.adapter_id, "domain": adapter.domain, "label": adapter.label,
                                 "state": "degraded" if consent.fault else "inactive", "reason": consent.reason,
                                 "recovery": ("Seraph could not read this adapter's consent store; it stays off. "
                                              "Restart Seraph, and check its pairing or consent in Settings."
                                              if consent.fault else adapter.consent_fix)})
        return {"managed": True,
                "degraded": any(item["state"] == "degraded" for item in (*domains, *adapters)),
                "domains": domains, "adapters": adapters}

    async def _audit_activation(self, status: dict[str, Any]) -> None:
        try:
            from src.audit.repository import audit_repository
            await audit_repository.log_event(
                event_type=ACTIVATED_EVENT, actor="system", tool_name="runtime_adapters", risk_level="low",
                summary="Optional adapter domains activated for this boot",
                details={"selected": dict(self.selected),
                         "domains": [{key: item[key] for key in ("domain", "state", "reason", "owner_kind", "epoch")}
                                     for item in status["domains"]],
                         "adapters": [{key: item[key] for key in ("adapter", "state", "reason")}
                                      for item in status["adapters"]]})
        except Exception:  # noqa: BLE001 - activation never depends on its audit row
            logger.warning("Could not audit the adapter activation", exc_info=True)


adapter_gate = AdapterGate()

# #1360: the ``background_job_status`` keys of the observer-owned runtime owners
# that run only while ``seraph.observer.v1`` is active.
CONTEXT_REFRESH_STATUS_KEY = "observer:context_refresh"
CALENDAR_CONTEXT_STATUS_KEY = "observer:calendar_context"


async def refuse_observer_owner(status_key: str) -> Refusal | None:
    """``None`` when an observer-owned runtime owner may run now; else the recorded ``Refusal``.

    Decided by this module's own ``adapter_gate`` object, never a registry lookup.
    """
    return await adapter_gate.refuse_owner(status_key, OBSERVER_DOMAIN)


async def adapter_runtime_status() -> dict[str, Any]:
    """The ``adapter_runtime`` block of ``/api/runtime/status``."""
    return await adapter_gate.status()


def _block_body(block: AdapterBlock, *, authenticated: bool) -> dict[str, Any]:
    from src.auth.middleware import typed_unavailable_body
    if not authenticated:
        return typed_unavailable_body(UNAUTHENTICATED_CODE, "sign_in_for_details")
    return typed_unavailable_body(block.reason, block.recovery_action, domain=block.domain, state=block.state,
                                  recovery=block.recovery)


def _authenticated(scope) -> bool:
    state = scope.get("state")
    return isinstance(state, dict) and state.get("operator") is not None


class AdapterDomainMiddleware:
    """Pure ASGI gate in front of the adapter routes: an inactive adapter domain answers its typed 503.

    Inside the #1208 interface gate and inside authentication, like it: only an
    admitted operator learns the domain, reason and fix. The native daemon
    (paired-edge ingress, no operator session) gets the bare 503.
    """

    def __init__(self, app, gate: AdapterGate | None = None) -> None:
        self.app = app
        self.gate = gate

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        gate = self.gate or adapter_gate
        domain = route_adapter_domain(scope.get("path", ""))
        block = None if domain is None else gate.check(domain)
        if block is None:
            return await self.app(scope, receive, send)
        body = json.dumps(_block_body(block, authenticated=_authenticated(scope)), separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})
        return None


__all__ = ["ACTIVATED_EVENT", "ADAPTERS", "ADAPTER_IDS", "ALWAYS_REACHABLE_PATHS", "Adapter", "AdapterBlock",
           "AdapterDomainMiddleware", "AdapterGate", "CALENDAR_CONTEXT_STATUS_KEY", "CHANNEL_PREFIXES",
           "CONSENT_READERS", "CONTEXT_REFRESH_STATUS_KEY", "Consent",
           "DOMAIN_BUNDLES", "JOB_STATUS_SOURCE", "OBSERVER_PATHS", "OBSERVER_PREFIXES", "Refusal", "UNAUTHENTICATED_CODE", "adapter_gate", "adapter_recovery",
           "adapter_runtime_status", "read_consent", "refuse_observer_owner", "route_adapter_domain"]

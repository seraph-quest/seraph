"""Scheduler and WorkBoard dispatcher lifecycle under the domain epoch (#1025, A3.2).

Two runtime domains own a lifecycle, not a store: ``seraph.scheduler.v1`` (the
timer lifecycle of system jobs, user cron jobs and governed schedules) and
``seraph.dispatch.v1`` (the WorkBoard dispatcher loop and its live-worker
registry). "Cordis-owned" means Cordis owns the decision and Python owns the
mechanism: the retained Python provider (the one ``AsyncIOScheduler`` and
``WorkBoardDispatcher.run_pass``) is activated for a domain only while

* its owner row is ``ready`` at epoch E, and
* for an owner of kind ``cordis``: the host is admitting and the running child
  proves exactly this domain's reviewed plugin digest (``_boot_proved``).

The legacy owner activates the same provider by the same code path with no
Cordis precondition, so "who decides" is the only thing that differs. The
child never starts a timer, never executes work and stores nothing; the
existing durable stores (``ScheduledJob``/``ScheduledJobRun``, governed
occurrences, ``WorkflowRunState``, ``WorkBoardTask``/``WorkBoardAttempt``) stay
the only queues.

Mechanics:

* One ``AsyncIOScheduler`` holds every job. Its timers keep their phase; a
  gated job whose domain is not active returns at entry and records a visible
  block instead of pausing/resuming the instance (so a cutover or host loss
  never drops a cron fire through a 1 s misfire grace on resume).
* Retention and cleanup jobs (``RETENTION_JOBS``) are exempt and keep running
  while a domain is blocked or Cordis is missing (lead decision on #1025).
* Every activation records the epoch it was granted and an audit event. A tick
  carries that activation in a context variable; the durable effects of the
  tick (``ScheduledJobRun`` insert, governed reserve/claim, WorkBoard
  promote/claim/block) re-check ``domain_ready`` inside their own transaction.
  The in-memory activation only fails fast; the transaction is the guarantee.
* Deactivation closes admission first, then drains in-flight work within the
  original bounds (scheduler wrappers: ``SCHEDULER_DRAIN_SECONDS``; WorkBoard
  attempts: their own runtime bound plus settlement), then cancels what is left
  (cancellation runs the attempts' own recovery paths; nothing is forced or
  retried), then audits ``runtime_lifecycle_quiesced``.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timezone
import json
import logging
from typing import Any, Awaitable, Callable

from src.utils.clock import get_clock

from .ownership import DISPATCH_DOMAIN, SCHEDULER_DOMAIN, CompositionBindingError, domain_ready_predicate

logger = logging.getLogger(__name__)

LIFECYCLE_DOMAINS = (SCHEDULER_DOMAIN, DISPATCH_DOMAIN)
_SHORT = {SCHEDULER_DOMAIN: "scheduler", DISPATCH_DOMAIN: "dispatch"}
ACTIVATED_EVENT = "runtime_lifecycle_activated"
QUIESCED_EVENT = "runtime_lifecycle_quiesced"
DRAIN_UNKNOWN_EVENT = "runtime_lifecycle_drain_unknown"
# Bounded shutdown: an in-flight live transition is aborted and awaited at most this long.
SHUTDOWN_TRANSITION_SECONDS = 10.0

# Closed classification of every system job registered by ``init_scheduler``.
# Retention/cleanup (deletion) jobs are exempt from the Cordis gate.
# #1179 retired voice input: ``audio_ingress_cleanup`` is no longer registered,
# so it is no longer classified (an unknown job id fails closed).
RETENTION_JOBS = frozenset({"screen_cleanup", "cordis_mail_retention"})
DISPATCH_JOBS = frozenset({"work_board_dispatch"})
SCHEDULER_GATED_JOBS = frozenset({
    "programme_daily_digest", "goal_public_discovery", "memory_consolidation", "goal_check", "calendar_scan",
    "strategist_tick", "guardian_opportunity_assessment", "daily_briefing", "evening_review", "activity_digest",
    "end_of_day_goal_report", "weekly_activity_review", "screenshot_folder_ingest", "screenshot_folder_analysis",
    "screenshot_observation_digest", "inference_ledger_verification",
    "nightly_judgment_rule_drafting", "connector_triage_ingest", "standing_goal_driver",
    "research_dossier_daily", "entity_wiki_daily_rollup", "entity_wiki_weekly_rollup",
    "entity_wiki_daily_extract_proposals",
})
OPTIONAL_SCHEDULER_GATED_JOBS = frozenset({"coach_trash_retention", "coach_checkins"})
USER_CRON_PREFIX = "user_cron:"
# Original bounds (never new ones): an in-flight scheduler wrapper (at most one
# per job, ``max_instances=1``) and a WorkBoard attempt (its runtime bound plus
# the settlement window).
SCHEDULER_DRAIN_SECONDS = 120.0
SETTLEMENT_SECONDS = 30.0
# A domain that is not active is re-evaluated on a gated tick at most this often.
REACTIVATE_INTERVAL_SECONDS = 5.0


class LifecycleBlocked(RuntimeError):
    """A tick or launch refused because its lifecycle domain is not active; nothing was contacted."""

    def __init__(self, reason_code: str, recovery: str | None = None):
        self.reason_code = reason_code
        self.recovery = recovery or lifecycle_recovery(reason_code)
        super().__init__(reason_code)


class LifecycleFenced(LifecycleBlocked):
    """A durable effect saw that the activation's owner row moved (stale epoch)."""


def lifecycle_recovery(reason: str) -> str:
    if reason.startswith("management_only_"):
        from .management_only import management_only_recovery
        return management_only_recovery(reason)
    if reason.startswith("cordis_") or reason == "composition_boot_proof_missing":
        return ("Start the Cordis runtime (npm ci --prefix runtime/cordis --ignore-scripts, then "
                "./manage.sh local up); scheduled work resumes on the next tick once it reports ready. "
                "Or roll the domain back to the legacy owner in Settings or with POST "
                "/api/runtime/composition/domains/<domain>/owner {\"target\": \"legacy\"} (dispatch before "
                "scheduler); the legacy owner runs the same Python scheduler and dispatcher. That rollback exists "
                "only until the legacy owner retirement (#1211); after it, start the runtime.")
    if reason.endswith("_drain_cleanup_unknown"):
        return ("Work cancelled past its drain bound has unproven cleanup; reconcile the unknown attempts on the "
                "Work Board (their durable jobs keep their recovery text), then retry the transition.")
    if reason == "lifecycle_shutdown":
        return "Seraph is shutting down; scheduled work resumes after the restart."
    if reason.endswith("_reactivation_failed"):
        return ("The owner transition finished but its closing reactivation did not complete; the next tick "
                "re-reads the owner row and activates the domain. If it stays blocked check "
                "/api/runtime/status for the owning domain.")
    if reason.endswith("_owner_draining"):
        return "An owner transition is draining in-flight work; scheduled work resumes when it finishes."
    if reason.endswith("_owner_blocked"):
        return ("Finish the owner transition (cutover or rollback) at a higher epoch, or restart Seraph with the "
                "Cordis runtime available.")
    if reason == "composition_dependency_changed":
        return "The owner changed while this tick ran; nothing was contacted and the next tick runs under the new owner."
    if reason == "composition_dependency_missing":
        return "Restart Seraph to seed the runtime inventory."
    if reason == "composition_inventory_invalid":
        return "Repair the runtime composition inventory (a malformed owner row fails closed)."
    if reason == "lifecycle_not_started":
        return "Restart Seraph; the scheduler lifecycle did not start."
    if reason == "scheduler_disabled":
        return ("The scheduler is disabled (the seraph.scheduler.v1#enabled row in "
                "<workspace>/composition.patch.json); enable it and restart to run scheduled work.")
    return "Restart Seraph; if it stays blocked check /api/runtime/status for the owning domain."


def job_domain(job_id: str) -> str | None:
    """The lifecycle domain gating one scheduler job, or ``None`` for an exempt retention job.

    An unclassified id fails closed: a new system job must be classified here.
    """
    if job_id in RETENTION_JOBS:
        return None
    if job_id in DISPATCH_JOBS:
        return DISPATCH_DOMAIN
    if job_id in SCHEDULER_GATED_JOBS or job_id in OPTIONAL_SCHEDULER_GATED_JOBS or job_id.startswith(USER_CRON_PREFIX):
        return SCHEDULER_DOMAIN
    raise LifecycleBlocked("lifecycle_job_unclassified", "Classify the scheduler job in runtime_plugins.lifecycle.")


@dataclass(frozen=True)
class Activation:
    domain: str
    owner_kind: str
    epoch: int
    composition_digest: str
    boot_nonce: str | None
    activated_at: str

    def payload(self) -> dict[str, Any]:
        return {"domain": self.domain, "owner_kind": self.owner_kind, "epoch": self.epoch,
                "activated_at": self.activated_at}


# The activation a running tick was admitted under; durable effects fence on it.
# Context inheritance is deliberate: a task the tick spawns (``create_task``
# copies the context) keeps the tick's activation, so its later effects are
# fenced to epoch E as well and refuse once the row moves. Work started
# outside a tick (API, manual, startup recovery) carries none and is not gated.
_TICK: ContextVar[Activation | None] = ContextVar("seraph_lifecycle_tick", default=None)


def current_tick() -> Activation | None:
    return _TICK.get()


async def assert_tick_fence(db) -> None:
    """Inside the caller's transaction: the tick's owner row is still the exact ready owner.

    Outside a lifecycle tick (API or manual writes) this is a no-op.
    """
    activation = _TICK.get()
    if activation is None:
        return
    from sqlalchemy import select
    ready = await db.scalar(select(domain_ready_predicate(
        activation.domain, activation.owner_kind, activation.epoch, activation.composition_digest)))
    if not ready:
        raise LifecycleFenced("composition_dependency_changed")


def _step_guard(activation: Activation) -> Callable[[Any], None]:
    """A commit guard: a transaction that wrote commits only while the tick's owner row is still exact."""
    def guard(sync_session) -> None:
        from sqlalchemy import select
        from src.db.engine import transaction_wrote
        if not transaction_wrote(sync_session):
            return  # a read-only transaction has nothing to fence
        ready = sync_session.scalar(select(domain_ready_predicate(
            activation.domain, activation.owner_kind, activation.epoch, activation.composition_digest)))
        if not ready:
            raise LifecycleFenced("composition_dependency_changed")
    return guard


@contextmanager
def fenced_step():
    """Fence every transaction opened inside one ``run_pass`` step to the live tick epoch (#1025).

    Each session the step opens through ``get_session`` re-checks the exact
    ready owner inside its own transaction, right before it commits, when it
    wrote anything. The check runs while the transaction holds SQLite's writer
    lock, so no owner flip can commit between the check and the step's write:
    a step whose owner row moved commits nothing (``LifecycleFenced``, rolled
    back). Outside a lifecycle tick this is a no-op.
    """
    activation = _TICK.get()
    if activation is None:
        yield
        return
    from src.db.engine import commit_guard
    with commit_guard(_step_guard(activation)):
        yield


def _now() -> str:
    return get_clock().now(timezone.utc).isoformat()


class RuntimeLifecycle:
    """Process-local lifecycle owner of the scheduler and dispatch providers (single process).

    The workspace owner lock (#1024) admits one process; within it, one
    activation per domain at a time, keyed by the epoch it was granted.
    """

    def __init__(self) -> None:
        self.host: Any = None
        self.managed = False
        self.scheduler_enabled = True
        self._active: dict[str, Activation] = {}
        self._status: dict[str, dict[str, Any]] = {}
        self._inflight: dict[str, set[asyncio.Task]] = {domain: set() for domain in LIFECYCLE_DOMAINS}
        self._locks: dict[str, asyncio.Lock] = {}
        self._transitioning: dict[str, str] = {}
        self._last_attempt: dict[str, float] = {}
        self._notified: dict[str, str] = {}
        # A failed transition reactivating at E is not a recovery (no "recovered" entry).
        self._suppress_recovered: dict[str, bool] = {}
        self.worker_registry: Callable[[], dict] | None = None
        # (task_id, attempt_id, *, reason) -> outcome; the dispatcher's cleanup hook + cancel_job_tree.
        self.attempt_cleanup: Callable[..., Awaitable[dict]] | None = None
        # Set first at shutdown: nothing activates again and post-stop ticks persist nothing.
        self.closing = False
        # Tasks cancelled past their bound that are still alive: their domain never activates beside them.
        self._held: dict[str, list[asyncio.Task]] = {}
        self._transition_tasks: dict[str, asyncio.Task] = {}
        # The last live transition per domain, succeeded or failed, for the runtime status.
        self._last_transition: dict[str, dict[str, Any]] = {}
        for domain in LIFECYCLE_DOMAINS:
            self._set_status(domain, "inactive", "lifecycle_not_started")

    # ------------------------------------------------------------ status

    def _set_status(self, domain: str, state: str, reason: str | None, activation: Activation | None = None,
                    **extra: Any) -> dict[str, Any]:
        previous = self._status.get(domain) or {}
        since = previous.get("since") if (previous.get("state"), previous.get("reason")) == (state, reason) else _now()
        status = {"domain": domain, "state": state, "reason": reason,
                  "recovery": None if reason is None else lifecycle_recovery(reason),
                  "owner_kind": activation.owner_kind if activation else previous.get("owner_kind"),
                  "epoch": activation.epoch if activation else previous.get("epoch"),
                  "since": since, **extra}
        self._status[domain] = status
        return status

    def status(self, domain: str) -> dict[str, Any]:
        self.current(domain)  # host loss is reflected without a write
        status = dict(self._status[domain])
        status["inflight"] = len([task for task in self._inflight[domain] if not task.done()])
        if domain == DISPATCH_DOMAIN and self.worker_registry is not None:
            status["live_workers"] = len([task for task in self.worker_registry().values()
                                          if task is not None and not task.done()])
        if domain in self._transitioning:
            status["transition"] = self._transitioning[domain]
        if domain in self._last_transition:
            status["last_transition"] = dict(self._last_transition[domain])
        return status

    def _lock(self, domain: str) -> asyncio.Lock:
        lock = self._locks.get(domain)
        if lock is None:
            lock = self._locks[domain] = asyncio.Lock()
        return lock

    # ------------------------------------------------------------ activation

    def current(self, domain: str) -> Activation | None:
        """The live activation, or ``None``; a lost Cordis or native host deactivates it at once."""
        activation = self._active.get(domain)
        if activation is None or activation.owner_kind not in {"cordis", "native"}:
            return activation
        host = self.host
        if host is None or not getattr(host, "admitting", False) or getattr(host, "boot_nonce", None) != activation.boot_nonce:
            # Close admission now; in-flight ticks finish and their effects keep their fences.
            self._active.pop(domain, None)
            snapshot = host.snapshot() if host is not None and hasattr(host, "snapshot") else {}
            prefix = "native" if activation.owner_kind == "native" else "cordis"
            reason = f"{prefix}_" + str(snapshot.get("reason") or "host_unavailable")
            self._set_status(domain, "blocked", reason, activation)
            logger.warning("Lifecycle %s deactivated: the %s host stopped admitting (%s)",
                           domain, activation.owner_kind, reason)
            return None
        return activation

    async def _evaluate(self, domain: str):
        """Read the owner row; return (activation_candidate, None) or (None, reason)."""
        from src.db.engine import get_session
        from .ownership import _boot_proved, inventory
        try:
            async with get_session() as db:
                rows = await inventory(db)
        except CompositionBindingError:
            return None, "composition_inventory_invalid"
        row = rows.get(domain)
        if row is None:
            return None, "composition_dependency_missing"
        if row.state != "ready":
            return None, f"{_SHORT[domain]}_owner_{row.state}"
        boot_nonce = None
        if row.owner_kind in {"cordis", "native"}:
            host = self.host
            if host is None or not getattr(host, "admitting", False) or getattr(host, "reviewed", None) is None:
                snapshot = host.snapshot() if host is not None and hasattr(host, "snapshot") else {}
                prefix = "native" if row.owner_kind == "native" else "cordis"
                return None, f"{prefix}_" + str(snapshot.get("reason") or "host_unavailable")
            if not _boot_proved(domain, row.owner_kind, row.composition_digest, host):
                return None, "composition_boot_proof_missing"
            boot_nonce = host.boot_nonce
        return Activation(domain, row.owner_kind, row.epoch, row.composition_digest, boot_nonce, _now()), None

    def _is_transition_reactivation(self, domain: str) -> bool:
        """True only inside the live transition's own task, once it reached its closing reactivation.

        The claim is derived from state, never asserted by a caller (#1269), so
        no other activation can pass a live transition.
        """
        task = asyncio.current_task()
        return (task is not None and self._transition_tasks.get(domain) is task
                and self._transitioning.get(domain) == "reactivating")

    async def activate(self, domain: str) -> dict[str, Any]:
        """Activate one domain's provider at its current ready epoch; a second call is a no-op.

        While a live transition holds the domain nothing activates it, except
        the transition's own closing reactivation (run by the transition task
        in its ``reactivating`` phase): the domain stays claimed until that
        reactivation settles, so no reader sees the transition finished while
        the domain is still blocked at E.
        """
        if domain not in LIFECYCLE_DOMAINS:
            raise CompositionBindingError("composition_domain_unknown")
        if not self.managed or self.closing:
            # Shutdown began (or never started): nothing reactivates after admission closed.
            return self.status(domain)
        if domain == SCHEDULER_DOMAIN and not self.scheduler_enabled:
            if (self._status.get(domain) or {}).get("state") != "disabled":
                await self._record_domain_state(domain, "disabled", None)
            self._set_status(domain, "disabled", "scheduler_disabled")
            return self.status(domain)
        async with self._lock(domain):
            if (self.closing or (domain in self._transitioning and not self._is_transition_reactivation(domain))
                    or self.current(domain) is not None):
                return self.status(domain)
            self._last_attempt[domain] = get_clock().monotonic()
            held = [task for task in self._held.get(domain, ()) if not task.done()]
            if held:
                # Work cancelled past its bound is still alive: never admit beside it.
                await self._enter_blocked(domain, f"{_SHORT[domain]}_drain_cleanup_unknown")
                return self.status(domain)
            self._held.pop(domain, None)
            candidate, reason = await self._evaluate(domain)
            if candidate is None:
                await self._enter_blocked(domain, reason)
                return self.status(domain)
            # Re-check the exact ready owner and audit the activation in one transaction.
            from sqlalchemy import select
            from src.db.engine import get_session
            from src.db.models import AuditEvent
            async with get_session() as db:
                ready = await db.scalar(select(domain_ready_predicate(
                    domain, candidate.owner_kind, candidate.epoch, candidate.composition_digest)))
                if not ready:
                    await db.rollback()
                    await self._enter_blocked(domain, "composition_dependency_changed")
                    return self.status(domain)
                db.add(AuditEvent(session_id=None, actor="runtime", event_type=ACTIVATED_EVENT,
                                  summary=f"Runtime lifecycle {domain} activated",
                                  details_json=json.dumps({**candidate.payload(), "boot_nonce_present":
                                                           candidate.boot_nonce is not None}, sort_keys=True)))
            if self.closing:
                return self.status(domain)
            self._active[domain] = candidate
            was_blocked = self._notified.pop(domain, None) is not None
            self._set_status(domain, "active", None, candidate)
            logger.info("Lifecycle %s active under %s@%d", domain, candidate.owner_kind, candidate.epoch)
            cleared = await self._record_domain_state(domain, "ok", candidate.epoch)
            if was_blocked or (cleared and not self._suppress_recovered.pop(domain, False)):
                # A block persisted by an earlier process is cleared once, with its one recovered entry.
                await self._activity(domain, "recovered", None)
            self._suppress_recovered.pop(domain, None)
            return self.status(domain)

    async def ensure(self, domain: str) -> Activation | None:
        """The live activation, re-evaluating a non-active domain at most every few seconds."""
        activation = self.current(domain)
        if activation is not None or not self.managed or self.closing or domain in self._transitioning:
            return activation
        if get_clock().monotonic() - self._last_attempt.get(domain, 0.0) < REACTIVATE_INTERVAL_SECONDS:
            return None
        await self.activate(domain)
        return self.current(domain)

    # ------------------------------------------------------------ deactivation

    async def deactivate(self, domain: str, reason: str, *, drain_seconds: float | None = None,
                         mark_jobs: bool = True, stop_leftovers: bool = True) -> dict[str, Any]:
        """Close admission, drain within the original bounds, stop leftovers through their cleanup, audit.

        ``runtime_lifecycle_quiesced`` is written only when nothing is left
        alive and every leftover attempt's cleanup was proven; otherwise a
        ``runtime_lifecycle_drain_unknown`` event names what is unknown, the
        domain stays blocked while a cancelled task lives, and
        ``LifecycleBlocked`` is raised so no owner flip follows.
        """
        if domain not in LIFECYCLE_DOMAINS:
            raise CompositionBindingError("composition_domain_unknown")
        async with self._lock(domain):
            activation = self._active.pop(domain, None)
            self._set_status(domain, "draining", reason, activation)
            bound = drain_seconds
            if bound is None:
                bound = SCHEDULER_DRAIN_SECONDS if domain == SCHEDULER_DOMAIN else _dispatch_drain_seconds()
            result = await self._drain(domain, bound, stop_leftovers=stop_leftovers)
            settled = not result["alive"] and not result["unknown"]
            if activation is not None:
                await self._audit_drain(activation, reason, result, quiesced=settled)
            if result["alive"]:
                self._held[domain] = list(result["alive"])
            if not settled:
                blocked = f"{_SHORT[domain]}_drain_cleanup_unknown"
                await self._enter_blocked(domain, blocked, activation=activation, mark_jobs=mark_jobs)
                if stop_leftovers:
                    raise LifecycleBlocked(blocked)
                return self.status(domain)
            await self._enter_blocked(domain, reason, activation=activation, mark_jobs=mark_jobs)
            return self.status(domain)

    async def _drain(self, domain: str, bound: float, *, stop_leftovers: bool) -> dict[str, Any]:
        current = asyncio.current_task()

        def registry() -> dict:
            if domain != DISPATCH_DOMAIN or self.worker_registry is None:
                return {}
            return {key: task for key, task in list(self.worker_registry().items())
                    if task is not None and not task.done() and task is not current}

        def pending() -> list[asyncio.Task]:
            tasks = {task for task in self._inflight[domain] if not task.done() and task is not current}
            tasks.update(registry().values())
            return list(tasks)

        deadline = get_clock().monotonic() + max(bound, 0.0)
        while pending() and get_clock().monotonic() < deadline:
            await get_clock().wait(pending(), timeout=min(0.5, max(deadline - get_clock().monotonic(), 0.01)))
        result: dict[str, Any] = {"cancelled": [], "unknown": [], "alive": []}
        if not pending():
            return result
        if not stop_leftovers:
            # Shutdown keeps today's behaviour: nothing is cancelled here, restart
            # recovery owns the leases. Nothing is claimed quiesced while work lives.
            result["alive"] = pending()
            result["unknown"] = [{"reason": "shutdown_with_live_work", "count": len(result["alive"])}]
            return result
        # Past the original bound. Each live attempt goes through its own
        # capability cleanup hook and cancel_job_tree (never a bare cancel).
        for (task_id, attempt_id), _task in registry().items():
            if self.attempt_cleanup is None:
                outcome = {"task_id": task_id, "attempt_id": attempt_id, "status": "unknown",
                           "cleanup_proven": False, "worker_alive": True}
            else:
                outcome = await self.attempt_cleanup(task_id, attempt_id,
                                                     reason=f"{_SHORT[domain]}_drain_timeout")
            (result["cancelled"] if outcome.get("cleanup_proven") else result["unknown"]).append(outcome)
        # Remaining wrappers own no attempt (a scheduler job; its durable work keeps
        # its lease and stale-lease recovery). Cancel them and wait, bounded.
        leftovers = [task for task in pending() if task in self._inflight[domain]]
        for task in leftovers:
            task.cancel()
        if leftovers:
            await get_clock().wait(leftovers, timeout=5.0)
            result["cancelled"].extend({"wrapper": task.get_name()} for task in leftovers if task.done())
        result["alive"] = pending()
        if result["alive"]:
            logger.warning("Lifecycle %s drain left %d task(s) alive past cleanup", domain, len(result["alive"]))
        return result

    async def _audit_drain(self, activation: Activation, reason: str, result: dict[str, Any], *,
                           quiesced: bool) -> None:
        from src.db.engine import get_session
        from src.db.models import AuditEvent
        details = {**activation.payload(), "reason": reason, "cancelled": len(result["cancelled"]),
                   "unknown": [{key: item.get(key) for key in ("task_id", "attempt_id", "job_id", "status", "reason",
                                                               "count") if key in item}
                               for item in result["unknown"]],
                   "alive": len(result["alive"])}
        try:
            async with get_session() as db:
                db.add(AuditEvent(session_id=None, actor="runtime",
                                  event_type=QUIESCED_EVENT if quiesced else DRAIN_UNKNOWN_EVENT,
                                  summary=f"Runtime lifecycle {activation.domain} "
                                          + ("quiesced" if quiesced else "drain left unknown work"),
                                  details_json=json.dumps(details, sort_keys=True, default=str)))
        except Exception:  # noqa: BLE001 - shutdown with a closed state gate
            logger.warning("Lifecycle %s drain audit unavailable", activation.domain, exc_info=True)

    async def _enter_blocked(self, domain: str, reason: str, *, activation: Activation | None = None,
                             mark_jobs: bool = True) -> None:
        status = self._set_status(domain, "blocked", reason, activation)
        if not mark_jobs:
            return
        epoch = status.get("epoch")
        if self._notified.get(domain) is None:
            # One notification and one Activity entry per domain transition into
            # blocked. The transition is claimed durably in background_job_status
            # (``notified_for``), so a block that outlives a restart is not announced twice.
            self._notified[domain] = reason
            if await self._claim_domain_block(domain, reason, epoch):
                await self._activity(domain, "blocked", reason)
                await self._notify(domain, reason)
        for job_id in self.gated_job_ids(domain):
            await record_job_blocked(job_id, reason, epoch=epoch)

    async def _claim_domain_block(self, domain: str, reason: str, epoch: int | None) -> bool:
        from src.scheduler import job_status
        try:
            state = await job_status.record_blocked(job_status.domain_key(_SHORT[domain]), reason,
                                                    lifecycle_recovery(reason), source=job_status.SOURCE_LIFECYCLE,
                                                    epoch=epoch)
        except Exception:  # noqa: BLE001 - at most once: losing one notification beats repeating it
            # An unclaimed transition is not announced: after a restart it could be announced
            # again. The in-memory status still shows the block with its fix.
            logger.warning("Could not persist the %s domain block; it is not announced", domain, exc_info=True)
            return False
        return state["notify"]

    async def _record_domain_state(self, domain: str, state: str, epoch: int | None) -> bool:
        """Persist an active (``ok``) or ``disabled`` domain; return whether a stored block was cleared."""
        from src.scheduler import job_status
        key = job_status.domain_key(_SHORT[domain])
        try:
            if state == "disabled":
                await job_status.record_disabled(key, "scheduler_disabled", lifecycle_recovery("scheduler_disabled"),
                                                 epoch=epoch)
                return False
            return await job_status.record_ok(key, epoch=epoch)
        except Exception:  # noqa: BLE001 - the in-memory status stays visible
            logger.warning("Could not persist the %s domain status", domain, exc_info=True)
            return False

    def gated_job_ids(self, domain: str) -> list[str]:
        from src.scheduler.engine import get_scheduler
        scheduler = get_scheduler()
        if scheduler is None:
            return []
        result = []
        for job in scheduler.get_jobs():
            try:
                if job_domain(job.id) == domain:
                    result.append(job.id)
            except LifecycleBlocked:
                continue
        return result

    async def _activity(self, domain: str, outcome: str, reason: str | None) -> None:
        try:
            from src.audit.runtime import log_scheduler_job_event
            await log_scheduler_job_event(job_name=f"lifecycle:{_SHORT[domain]}", outcome=outcome, details={
                "runtime_domain": domain, **({"reason": reason, "recovery": lifecycle_recovery(reason)}
                                             if reason else {})})
        except Exception:  # noqa: BLE001 - the status stays the visible record
            logger.warning("Lifecycle %s Activity entry unavailable", domain, exc_info=True)

    async def _notify(self, domain: str, reason: str) -> None:
        if reason in {"lifecycle_shutdown", "scheduler_disabled"}:
            return
        try:
            from src.models.schemas import WSResponse
            from src.observer.delivery import deliver_or_queue
            label = "Scheduled work" if domain == SCHEDULER_DOMAIN else "Work Board dispatch"
            await deliver_or_queue(WSResponse(type="proactive",
                                              content=f"{label} is blocked: {lifecycle_recovery(reason)}",
                                              intervention_type="advisory", urgency=3,
                                              reasoning=f"Runtime lifecycle {domain} blocked ({reason})"),
                                   is_scheduled=True)
        except Exception:  # noqa: BLE001
            logger.warning("Could not announce the %s block", domain, exc_info=True)

    # ------------------------------------------------------------ ticks and launches

    async def run_gated(self, job_id: str, run: Callable[[], Awaitable[Any]]) -> Any:
        """Run one scheduler tick under its domain's activation, or record a visible block."""
        domain = job_domain(job_id)
        if domain is None:
            return await run()
        if self.closing:
            return None  # shutdown: no tick runs and no block is persisted for a closing process
        if not self.managed:
            await record_job_blocked(job_id, "lifecycle_not_started")
            return None
        activation = await self.ensure(domain)
        if activation is None:
            status = self._status.get(domain) or {}
            if status.get("state") != "disabled":
                await record_job_blocked(job_id, str(status.get("reason") or "lifecycle_not_started"),
                                         epoch=status.get("epoch"))
            return None
        task = asyncio.current_task()
        token = _TICK.set(activation)
        if task is not None:
            self._inflight[domain].add(task)
        try:
            result = await run()
        except LifecycleBlocked as exc:
            _TICK.reset(token)
            token = None
            await record_job_blocked(job_id, exc.reason_code, epoch=activation.epoch)
            logger.warning("Scheduled job %s blocked by its lifecycle: %s", job_id, exc.reason_code)
            return None
        finally:
            if token is not None:
                _TICK.reset(token)
            if task is not None:
                self._inflight[domain].discard(task)
        if self.current(domain) is activation:
            # Only a tick that finished under the still-live activation clears a block: one that
            # ends after its domain was deactivated (a fresh block at the same epoch) keeps it.
            await record_job_ok(job_id, epoch=activation.epoch)
        return result

    def require_dispatch_active(self) -> None:
        """API-launched workers enter the live-worker registry only while dispatch is active."""
        if self.closing:
            raise LifecycleBlocked("dispatch_owner_not_active", lifecycle_recovery("lifecycle_shutdown"))
        if not self.managed:
            return  # a process that never composed the application (tests, host CLIs) has no lifecycle
        if self.current(DISPATCH_DOMAIN) is None:
            raise LifecycleBlocked("dispatch_owner_not_active",
                                   (self._status.get(DISPATCH_DOMAIN) or {}).get("recovery")
                                   or lifecycle_recovery("dispatch_owner_blocked"))

    @asynccontextmanager
    async def dispatch_launch(self):
        """Bind an API-launched WorkBoard worker to the live dispatch activation."""
        self.require_dispatch_active()
        activation = self.current(DISPATCH_DOMAIN)
        token = _TICK.set(activation) if activation is not None else None
        try:
            yield activation
        finally:
            if token is not None:
                _TICK.reset(token)

    # ------------------------------------------------------------ process lifecycle

    async def start(self, host, *, scheduler_enabled: bool) -> list[dict[str, Any]]:
        """Called once by the application's composition after the host started and the boot cutover ran."""
        self.host = host
        self.closing = False
        self.managed = True
        self.scheduler_enabled = scheduler_enabled
        if self.worker_registry is None:
            from src.work_board.dispatcher import _ACTIVE_WORKER_TASKS
            self.worker_registry = lambda: _ACTIVE_WORKER_TASKS
        if self.attempt_cleanup is None:
            from src.work_board.dispatcher import _dispatcher
            self.attempt_cleanup = _dispatcher.drain_attempt_past_bound
        return [await self.activate(domain) for domain in LIFECYCLE_DOMAINS]

    def decline(self, reason: str | None) -> None:
        """Report why a management-only boot (#1210) never starts this lifecycle; ``None`` ends that boot."""
        for domain in LIFECYCLE_DOMAINS:
            if reason is None:
                self._set_status(domain, "inactive", "lifecycle_not_started")
            else:
                self._set_status(domain, "blocked", reason)

    async def stop(self) -> None:
        """Shutdown, bounded: close admission first, abort a live transition, keep today's teardown.

        ``closing`` is set before any await, so no tick can reactivate a domain
        after its drain. A live transition is cancelled (its flip is one
        writer transaction: it either committed or rolled back) and awaited at
        most ``SHUTDOWN_TRANSITION_SECONDS``. No attempt is cancelled here:
        restart recovery owns the leases, as before #1025.
        """
        self.closing = True
        for domain in LIFECYCLE_DOMAINS:
            self._active.pop(domain, None)
        try:
            moving = [task for task in self._transition_tasks.values() if not task.done()]
            for task in moving:
                task.cancel()
            if moving:
                await get_clock().wait(moving, timeout=SHUTDOWN_TRANSITION_SECONDS)
            for domain in reversed(LIFECYCLE_DOMAINS):
                lock = self._lock(domain)
                try:
                    await get_clock().wait_for(lock.acquire(), timeout=SHUTDOWN_TRANSITION_SECONDS)
                except asyncio.TimeoutError:
                    self._set_status(domain, "blocked", "lifecycle_shutdown")
                    continue
                lock.release()
                await self.deactivate(domain, "lifecycle_shutdown",
                                      drain_seconds=0.0 if domain == DISPATCH_DOMAIN else 5.0,
                                      mark_jobs=False, stop_leftovers=False)
        finally:
            self.managed = False
            self.host = None

    def claim_transition(self, domain: str) -> None:
        """Synchronously reserve the one live transition of a domain (no await in between)."""
        if domain not in LIFECYCLE_DOMAINS:
            raise CompositionBindingError("composition_domain_unknown")
        if self.closing:
            raise CompositionBindingError("composition_transition_in_progress")
        if domain in self._transitioning:
            raise CompositionBindingError("composition_transition_in_progress")
        self._transitioning[domain] = "queued"

    async def transition(self, domain: str, target: str, *, actor: str, expected_epoch: int | None,
                         reason: str, claimed: bool = False) -> dict[str, Any]:
        """Live owner transition of a lifecycle domain: drain at E, flip, reactivate at E+1.

        Drain-before-flip (review item 1): admission closes and in-flight work
        settles while the row is still ready at E; only then does the fenced
        writer move it, so no heartbeat or settle interleaves with ``draining``.
        A drain that leaves unknown or live work raises before the flip. The
        flip itself is one writer transaction, so an interruption (shutdown
        cancel or crash) leaves the row at E ready or at E+1, never between.
        """
        from .bridge import cordis_host, select_composition_host
        from .cutover import transition_domain
        if not claimed:
            self.claim_transition(domain)
        task = asyncio.current_task()
        if task is not None:
            self._transition_tasks[domain] = task
        self._transitioning[domain] = "draining"
        try:
            await self.deactivate(domain, f"{_SHORT[domain]}_owner_draining", mark_jobs=False)
            self._transitioning[domain] = "transitioning"
            receipt = await transition_domain(domain, target, host=self.host or select_composition_host(override=cordis_host), actor=actor,
                                              expected_epoch=expected_epoch, reason=reason)
        except BaseException as exc:
            failure = (exc.reason_code if isinstance(exc, (LifecycleBlocked, CompositionBindingError))
                       else "transition_cancelled" if isinstance(exc, asyncio.CancelledError)
                       else "transition_failed")
            self._last_transition[domain] = {"status": "failed", "target": target, "reason": failure,
                                             "recovery": lifecycle_recovery(failure), "at": _now()}
            # A failed transition is not a recovery: no "recovered" entry when the
            # unchanged row reactivates at E.
            self._notified.pop(domain, None)
            self._suppress_recovered[domain] = True
            # Whatever happened, the row decides: reactivate if it is still ready (never while closing).
            self._last_attempt.pop(domain, None)
            try:
                if not self.closing:
                    self._transitioning[domain] = "reactivating"
                    await self._reactivate(domain, epoch=None, owner_kind=None)
            finally:
                self._release_transition(domain, task)
            raise
        self._last_attempt.pop(domain, None)
        self._last_transition[domain] = {"status": "succeeded", "target": target, "epoch": receipt.get("epoch"),
                                         "owner_kind": receipt.get("owner_kind"), "state": receipt.get("state"),
                                         "at": _now()}
        # The transition ends only once the reactivation at E+1 settled: the
        # domain stays claimed until then, so a reader that sees it released
        # also sees the new activation (or the reason it is blocked).
        self._transitioning[domain] = "reactivating"
        try:
            await self._reactivate(domain, epoch=receipt.get("epoch"), owner_kind=receipt.get("owner_kind"))
        finally:
            self._release_transition(domain, task)
        return receipt

    async def _reactivate(self, domain: str, *, epoch: int | None, owner_kind: str | None) -> None:
        """The transition's closing reactivation; a failure leaves an honest blocked status (#1269).

        If it raises (a database or audit error) or is cancelled outside
        shutdown, the status must not keep the drain's ``*_owner_draining`` at
        the old epoch beside a succeeded ``last_transition``: it says the
        reactivation failed, and the next tick re-evaluates at once.
        """
        try:
            await self.activate(domain)
        except BaseException:
            if not self.closing and self.current(domain) is None:
                self._set_status(domain, "blocked", f"{_SHORT[domain]}_reactivation_failed")
                if epoch is not None:
                    # The row moved: report the epoch and owner it moved to.
                    self._status[domain].update(epoch=epoch, owner_kind=owner_kind)
                self._last_attempt.pop(domain, None)
            raise

    def _release_transition(self, domain: str, task: asyncio.Task | None) -> None:
        self._transitioning.pop(domain, None)
        if self._transition_tasks.get(domain) is task:
            self._transition_tasks.pop(domain, None)


def _dispatch_drain_seconds() -> float:
    from src.work_board.dispatcher import MAX_RUNTIME_SECONDS
    return float(MAX_RUNTIME_SECONDS) + SETTLEMENT_SECONDS


async def record_job_blocked(job_id: str, reason: str, *, epoch: int | None = None) -> None:
    """Persist one job's lifecycle block in ``background_job_status`` (monotonic in ``epoch``)."""
    from src.scheduler.background_inference import record_scheduler_job_blocked
    try:
        await record_scheduler_job_blocked(job_id, reason, lifecycle_recovery(reason), epoch=epoch)
    except Exception:  # noqa: BLE001 - the domain status stays the visible record
        logger.warning("Could not record the %s block", job_id, exc_info=True)


async def record_job_ok(job_id: str, *, epoch: int | None = None) -> None:
    from src.scheduler.background_inference import record_scheduler_job_ok
    try:
        await record_scheduler_job_ok(job_id, epoch=epoch)
    except Exception:  # noqa: BLE001
        logger.warning("Could not clear the %s block", job_id, exc_info=True)


runtime_lifecycle = RuntimeLifecycle()


async def lifecycle_runtime_status(domain: str) -> dict[str, Any]:
    """``{owner, epoch, state, reason, recovery}`` for one lifecycle domain, from the row and the activation."""
    from src.db.engine import get_session
    from .ownership import inventory
    status = runtime_lifecycle.status(domain)
    row_payload: dict[str, Any] = {"owner": None, "owner_epoch": None, "owner_state": None}
    try:
        async with get_session() as db:
            row = (await inventory(db)).get(domain)
        if row is not None:
            row_payload = {"owner": row.owner_kind, "owner_epoch": row.epoch, "owner_state": row.state}
    except CompositionBindingError:
        row_payload["owner_state"] = "invalid"
    result = {**status, **row_payload}
    if domain == SCHEDULER_DOMAIN:
        from src.scheduler.background_inference import scheduler_job_blocks
        # A disabled scheduler runs no gated tick, so stored per-job blocks are history, not
        # current blocks: they are not listed next to "disabled" (#1025).
        result["blocked_jobs"] = [] if status.get("state") == "disabled" else await scheduler_job_blocks()
    return result


__all__ = ["ACTIVATED_EVENT", "Activation", "DRAIN_UNKNOWN_EVENT", "DISPATCH_JOBS", "LIFECYCLE_DOMAINS", "LifecycleBlocked",
           "LifecycleFenced", "QUIESCED_EVENT", "RETENTION_JOBS", "SCHEDULER_GATED_JOBS", "assert_tick_fence",
           "current_tick", "job_domain", "lifecycle_recovery", "lifecycle_runtime_status", "runtime_lifecycle"]

"""ContextManager — singleton that maintains and refreshes CurrentContext."""

import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from src.coach.evidence import EvidenceFact, EvidenceReadGrant, SourceEvidence, require_evidence_read

from src.audit.runtime import log_background_task_event
from src.observer.context import SOURCE_LEFT_OUT, CurrentContext
from src.observer.salience import derive_observer_assessment
from src.observer.user_state import (
    InterruptionMode, UserState, is_deep_work_window, is_recent_activity, user_state_machine,
)
from src.utils.background import track_task
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

# States considered "blocked" for transition detection
_BLOCKED_STATES = {UserState.deep_work.value, UserState.in_meeting.value, UserState.away.value}
_UNBLOCKED_STATES = {UserState.available.value, UserState.transitioning.value}


async def _gather_time_source() -> dict:
    from src.observer.sources.time_source import gather_time

    return gather_time()


async def _gather_calendar_source() -> dict:
    from src.observer.sources.calendar_source import gather_calendar

    return await gather_calendar()


async def _gather_git_source() -> dict:
    from src.observer.sources.git_source import gather_git

    result = gather_git()
    return result or {}


async def _gather_goal_source(
    *,
    owner_principal_id: str | None = None,
    owner_session_id: str | None = None,
    service_id: str | None = None,
) -> dict:
    from src.observer.sources.goal_source import gather_goals

    return await gather_goals(
        owner_principal_id=owner_principal_id,
        owner_session_id=owner_session_id,
        service_id=service_id,
    )


_OBSERVER_SOURCE_RUNNERS: dict[str, Callable[[], Awaitable[dict]]] = {
    "time": _gather_time_source,
    "calendar": _gather_calendar_source,
    "git": _gather_git_source,
    "goals": _gather_goal_source,
}


def _active_observer_definitions() -> list[tuple[str, str]]:
    from config.settings import settings
    from src.extensions.observers import select_active_observer_definitions
    from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
    from src.extensions.state import connector_enabled_overrides, load_extension_state_payload

    snapshot = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
    contributions = snapshot.list_contributions("observer_definitions")
    state_payload = load_extension_state_payload()
    state_by_id = state_payload.get("extensions")
    active_definitions = select_active_observer_definitions(
        contributions,
        enabled_overrides=connector_enabled_overrides(state_by_id),
    )
    if active_definitions:
        return [(item.source_type, item.name) for item in active_definitions]
    if contributions:
        return []
    return [
        ("time", "time"),
        ("calendar", "calendar"),
        ("git", "git"),
        ("goals", "goals"),
    ]


_INACTIVE_PREFIX = "observer_inactive:"


def _observer_inactive(context: CurrentContext, reason: str) -> CurrentContext:
    """``context`` with every observation-derived field neutralised while the observer is blocked (#1360).

    Time, calendar, git, the active project and screen content are cleared to
    their unknown or empty values, and the assessment is re-derived from those
    cleared inputs with ``data_quality: stale`` (so confidence is ``degraded``,
    the lowest). Operator and policy fields (the policy, interruption and
    capture modes, the attention budget, the last interaction), the user state
    and the scope's goals summary are kept. Nothing is fetched.
    """
    cleared = replace(
        context,
        time_of_day="unknown",
        day_of_week="unknown",
        is_working_hours=False,
        upcoming_events=[],
        current_event=None,
        recent_git_activity=None,
        active_project=None,
        active_window=None,
        screen_context=None,
        data_quality="stale",
        data_quality_reason=reason,
        only_calendar_unavailable=False,
    )
    assessment = derive_observer_assessment(
        current_event=None,
        upcoming_events=[],
        recent_git_activity=None,
        active_goals_summary=cleared.active_goals_summary,
        active_window=None,
        screen_context=None,
        data_quality="stale",
        user_state=cleared.user_state,
        interruption_mode=cleared.interruption_mode,
        attention_budget_remaining=cleared.attention_budget_remaining,
    )
    return replace(
        cleared,
        observer_confidence=assessment.observer_confidence,
        salience_level=assessment.salience_level,
        salience_reason=assessment.salience_reason,
        interruption_cost=assessment.interruption_cost,
    )


# Set by the operator, the daemon or delivery, not observed by a refresh. ``ContextManager._context``
# is their only source: every other snapshot takes them from there when it is read or stored.
_SHARED_FIELDS = (
    "approval_mode", "tool_policy_mode", "mcp_policy_mode", "capture_mode", "interruption_mode",
    "attention_budget_remaining", "attention_budget_last_reset", "last_interaction",
    "active_window", "screen_context", "last_daemon_post",
    "last_native_notification_at", "last_native_notification_title", "last_native_notification_outcome",
)


# In force for every mode whose saved value could not be read at startup. ``on_switch`` is the
# capture mode without periodic screenshots.
_STRICTEST_MODES = {
    "tool_policy_mode": "safe", "mcp_policy_mode": "disabled", "approval_mode": "high_risk",
    "interruption_mode": "focus", "capture_mode": "on_switch",
}
UNREAD_MODE_REASON = (
    "Your saved settings could not be read when Seraph started, so the strictest value is used for now. "
    "Your saved choice comes back by itself once the settings can be read."
)


class ContextManager:
    def __init__(self) -> None:
        self._context = CurrentContext()
        self._scoped_contexts: dict[tuple[str, ...], CurrentContext] = {}
        self._lock = asyncio.Lock()
        self._transition_epoch = 0  # guards against duplicate bundle deliveries
        self._bundle_lock = asyncio.Lock()  # one delivery at a time, so none sends what another is sending
        self.broadcast_insight_ids: set[str] = set()  # sent, but not yet deleted from the queue
        self._last_desktop_input: datetime | None = None  # when the daemon last saw the user at the desktop
        self._coach_paired_inputs: dict[tuple[str, str, str], datetime] = {}
        self._release_due = False  # held messages still have to go out
        self._release_tried: tuple[int, bool] | None = None  # the connections at the last try
        self._unread_modes: set[str] = set()  # modes at their strictest value until the profile is read

    def _with_shared_fields(self, context: CurrentContext) -> CurrentContext:
        return replace(context, **{name: getattr(self._context, name) for name in _SHARED_FIELDS})

    @staticmethod
    def _scope_key(
        *,
        owner_principal_id: str | None = None,
        owner_session_id: str | None = None,
        service_id: str | None = None,
    ) -> tuple[str, ...] | None:
        owner = str(owner_principal_id or "").strip() or None
        session = str(owner_session_id or "").strip() or None
        service = str(service_id or "").strip() or None
        if owner is not None and session is not None:
            return ("owner", owner, session)
        if owner is not None or session is not None:
            return ("invalid",)
        if service is not None:
            from src.observer.sources.goal_source import is_scheduled_strategist

            # That snapshot holds every owner's goals, so naming the service is not enough to reach it.
            return ("service", service) if is_scheduled_strategist(service) else ("invalid",)
        return None

    def get_context(
        self,
        *,
        owner_principal_id: str | None = None,
        owner_session_id: str | None = None,
        service_id: str | None = None,
    ) -> CurrentContext:
        """Return a snapshot without allowing an unscoped caller to see goals.

        While ``seraph.observer.v1`` is blocked (#1360) the snapshot read is the
        neutral one (``_observer_inactive``) even before a blocked refresh has
        run, so chat turns that only read never see pre-block observations. The
        check is synchronous and in memory (the adapters module's own gate
        object, no registry), and this read stores and writes nothing.
        """
        key = self._scope_key(
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            service_id=service_id,
        )
        if key is None:
            context = self._context
        else:
            scoped = self._scoped_contexts.get(key)
            if scoped is not None:
                context = self._with_shared_fields(scoped)
                if (context.data_quality_reason or "").startswith(_INACTIVE_PREFIX):
                    # Still blocked when stored: the shared screen content stays out.
                    context = _observer_inactive(context, context.data_quality_reason)
            else:
                # A scoped refresh may not have completed yet. Preserve harmless
                # operator state, but never carry an unrelated goal summary forward.
                context = replace(
                    self._context,
                    active_goals_summary="",
                    data_quality="degraded",
                    data_quality_reason="unscoped_fallback",
                    only_calendar_unavailable=False,
                )
        if (context.data_quality_reason or "").startswith(_INACTIVE_PREFIX):
            return context
        from src.runtime_plugins.adapters import adapter_gate
        from src.runtime_plugins.ownership import OBSERVER_DOMAIN

        block = adapter_gate.check(OBSERVER_DOMAIN)
        if block is None:
            return context
        return _observer_inactive(context, f"{_INACTIVE_PREFIX}{block.reason}")

    async def coach_calendar_evidence(self, db: AsyncSession, grant: EvidenceReadGrant) -> SourceEvidence | None:
        """Summarize already observed busy intervals without contacting Calendar."""
        from src.observer.salience import event_start_utc
        from src.runtime_plugins.calendar_seam import calendar_seam

        if not await require_evidence_read(db, grant, source="calendar", owner_domain="seraph.observer.v1"):
            return None
        if not calendar_seam.attached or calendar_seam.evaluate() is not None:
            return None
        if not any(source == "calendar" for source, _ in _active_observer_definitions()):
            return None

        owner = grant.operator
        context = self.get_context(
            owner_principal_id=owner.principal.principal_id, owner_session_id=owner.session_id,
        )
        if context.calendar_unavailable or context.data_quality_reason == "unscoped_fallback":
            return None
        now = get_clock().now(timezone.utc)
        until = now + timedelta(hours=24)
        intervals = []
        for event in context.upcoming_events[:3]:
            start = event_start_utc(event.get("start"))
            end = event_start_utc(event.get("end"))
            if start is not None and end is not None and max(start, now) < min(end, until):
                intervals.append((max(start, now), min(end, until)))
        # An empty bounded cache does not establish that the operator is free.
        if not intervals:
            return None
        busy_seconds = 0.0
        covered_until = now
        for start, end in sorted(intervals):
            if end > covered_until:
                busy_seconds += (end - max(start, covered_until)).total_seconds()
                covered_until = end
        return SourceEvidence(source="calendar", facts=(
            EvidenceFact(label="Recorded calendar busy minutes", count=int(busy_seconds // 60)),
        ))

    def is_daemon_connected(
        self,
        max_age_seconds: float = 30,
        *,
        owner_principal_id: str | None = None,
        owner_session_id: str | None = None,
        service_id: str | None = None,
    ) -> bool:
        """Return whether the native daemon has posted recently."""
        last_post = self.get_context(
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            service_id=service_id,
        ).last_daemon_post
        if last_post is None:
            return False
        return (get_clock().time() - last_post) < max_age_seconds

    async def refresh(
        self,
        *,
        owner_principal_id: str | None = None,
        owner_session_id: str | None = None,
        service_id: str | None = None,
    ) -> CurrentContext:
        """Gather all sources and merge into a new context snapshot.

        Preserves externally-managed fields (screen_context, last_interaction).
        Each source is wrapped in try/except so one failure doesn't block others.
        After gathering sources, derives user state and checks for transitions.

        Runs only while ``seraph.observer.v1`` is active (#1360). Otherwise it
        gathers nothing, records the visible block and fails closed: every
        stored snapshot is neutralised (``_observer_inactive``) and the
        caller's scope is returned, so no caller or later ``get_context`` read
        sees source-derived data from before the block.
        """
        from src.runtime_plugins.adapters import CONTEXT_REFRESH_STATUS_KEY, refuse_observer_owner

        refusal = await refuse_observer_owner(CONTEXT_REFRESH_STATUS_KEY)
        if refusal is not None:
            async with self._lock:
                reason = f"{_INACTIVE_PREFIX}{refusal.reason}"
                self._context = _observer_inactive(self._context, reason)
                self._scoped_contexts = {
                    key: _observer_inactive(scoped, reason) for key, scoped in self._scoped_contexts.items()
                }
                scope_key = self._scope_key(
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    service_id=service_id,
                )
                if scope_key is not None and scope_key not in self._scoped_contexts:
                    # Like an admitted scoped refresh, this scope now holds its own (neutral) snapshot;
                    # the unscoped fallback already drops another scope's goals.
                    self._scoped_contexts[scope_key] = _observer_inactive(self.get_context(
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                        service_id=service_id,
                    ), reason)
                return self.get_context(
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    service_id=service_id,
                )
        try:
            async with self._lock:
                scope_key = self._scope_key(
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    service_id=service_id,
                )
                # Only a refresh replaces ``_context`` and this one holds the lock, so ``shared`` stays
                # the object the setters change while this refresh awaits.
                shared = self._context
                old = self._scoped_contexts.get(scope_key) if scope_key else None
                old = shared if old is None else self._with_shared_fields(old)

                active_sources = _active_observer_definitions()
                source_results: dict[str, dict] = {}
                sources_ok = 0
                source_degraded = False
                sources_total = len(active_sources)
                sources_left_out: list[str] = []
                quality_reasons: list[str] = []
                unread_sources: set[str] = set()

                for source_type, source_name in active_sources:
                    runner = _OBSERVER_SOURCE_RUNNERS.get(source_type)
                    if runner is None:
                        logger.warning("Observer source '%s' has no runtime runner", source_type)
                        quality_reasons.append(f"source_error:{source_type}")
                        unread_sources.add(source_type)
                        continue
                    try:
                        if source_type == "goals":
                            source_results[source_type] = await runner(
                                owner_principal_id=owner_principal_id,
                                owner_session_id=owner_session_id,
                                service_id=service_id,
                            )
                        else:
                            source_results[source_type] = await runner()
                        if source_results[source_type].get("observer_source_status") == SOURCE_LEFT_OUT:
                            sources_total -= 1
                            sources_left_out.append(source_type)
                            continue
                        sources_ok += 1
                        if source_results[source_type].get("observer_source_status") == "degraded":
                            source_degraded = True
                            quality_reasons.append(f"source_degraded:{source_type}")
                            unread_sources.add(source_type)
                    except Exception:
                        logger.exception("Observer source '%s' (%s) failed during refresh", source_type, source_name)
                        source_results[source_type] = {}
                        quality_reasons.append(f"source_error:{source_type}")
                        unread_sources.add(source_type)

                time_data = source_results.get("time", {})
                calendar_data = source_results.get("calendar", {})
                git_data = source_results.get("git", {})
                goal_data = source_results.get("goals", {})

                # Derive data quality
                if sources_total == 0:
                    data_quality = "stale"
                    quality_reasons = ["no_active_sources"]
                elif sources_ok == sources_total and not source_degraded:
                    data_quality = "good"
                elif sources_ok == 0:
                    data_quality = "stale"
                else:
                    data_quality = "degraded"

                # Optional, so it never mutes Seraph on its own; a blocked observer is not just the calendar.
                only_calendar_unavailable = (
                    data_quality == "degraded" and unread_sources == {"calendar"}
                    and not calendar_data.get("observer_inactive", False)
                )

                # Derive user state from gathered sources
                new_user_state = user_state_machine.derive_state(
                    current_event=calendar_data.get("current_event"),
                    previous_state=old.user_state,
                    time_of_day=time_data.get("time_of_day", "unknown"),
                    is_working_hours=time_data.get("is_working_hours", False),
                    last_interaction=self._last_activity(),
                    active_window=shared.active_window,
                )

                if scope_key is None and old.user_state in _BLOCKED_STATES and new_user_state not in _BLOCKED_STATES:
                    # While the state is still blocked, so no reader drops what expired meanwhile.
                    try:
                        from src.observer.insight_queue import insight_queue

                        await insight_queue.restart_expiry(only_expired=True)
                    except Exception:
                        logger.warning("Held messages could not be renewed; trying again later", exc_info=True)
                        new_user_state = old.user_state

                # Check for daily budget reset
                shared.attention_budget_remaining, shared.attention_budget_last_reset = self._maybe_reset_budget(
                    shared.interruption_mode, shared.attention_budget_remaining, shared.attention_budget_last_reset,
                )

                assessment = derive_observer_assessment(
                    current_event=calendar_data.get("current_event"),
                    upcoming_events=calendar_data.get("upcoming_events", []),
                    recent_git_activity=git_data.get("recent_git_activity"),
                    active_goals_summary=goal_data.get("active_goals_summary", ""),
                    active_window=shared.active_window,
                    screen_context=shared.screen_context,
                    data_quality="good" if only_calendar_unavailable else data_quality,
                    user_state=new_user_state,
                    interruption_mode=shared.interruption_mode,
                    attention_budget_remaining=shared.attention_budget_remaining,
                )
                try:
                    from src.observer.screen_repository import screen_observation_repo

                    recent_projects = await screen_observation_repo.get_recent_projects(limit=1)
                    active_project = recent_projects[0] if recent_projects else None
                except Exception:
                    logger.debug("Failed to load active project during observer refresh", exc_info=True)
                    active_project = old.active_project

                new_context = self._with_shared_fields(CurrentContext(
                    time_of_day=time_data.get("time_of_day", "unknown"),
                    day_of_week=time_data.get("day_of_week", "unknown"),
                    is_working_hours=time_data.get("is_working_hours", False),
                    upcoming_events=calendar_data.get("upcoming_events", []),
                    current_event=calendar_data.get("current_event"),
                    recent_git_activity=git_data.get("recent_git_activity"),
                    active_goals_summary=goal_data.get("active_goals_summary", ""),
                    active_project=active_project,
                    user_state=new_user_state,
                    # Phase 3.3 tracking
                    previous_user_state=old.user_state,
                    data_quality=data_quality,
                    data_quality_reason=None if data_quality == "good" else ",".join(quality_reasons) or None,
                    only_calendar_unavailable=only_calendar_unavailable,
                    observer_confidence=assessment.observer_confidence,
                    salience_level=assessment.salience_level,
                    salience_reason=assessment.salience_reason,
                    interruption_cost=assessment.interruption_cost,
                ))
                observer_transition_count = 0
                # #1360 review B2: the first admitted refresh after a block compares against the
                # neutral snapshot, so every difference is the block itself, not an observed change.
                # No transition episode is written for it; the next admitted refresh compares live data.
                if not (old.data_quality_reason or "").startswith(_INACTIVE_PREFIX):
                    try:
                        from src.memory.observer_episodes import record_observer_transition_episodes

                        # Every owner can recall these episodes, so a scope's goals stay out of them.
                        hidden = {"active_goals_summary": ""} if scope_key else {}
                        observer_transition_count = await record_observer_transition_episodes(
                            old_context=replace(old, **hidden),
                            new_context=replace(new_context, **hidden),
                            active_project=active_project,
                        )
                    except Exception:
                        logger.debug("Failed to persist observer transition episodes", exc_info=True)

                # Again, with no await before the store: a change made since is never overwritten.
                new_context = self._with_shared_fields(new_context)
                if scope_key:
                    self._scoped_contexts[scope_key] = new_context
                else:
                    self._context = new_context

                # Detect blocked → unblocked transition and deliver queued bundle. Decided in the same step
                # as the store: focus that ends later sees the new state and delivers by itself.
                triggered_bundle_delivery = (
                    (scope_key is None or scope_key[0] == "service")
                    and old.user_state in _BLOCKED_STATES
                    and new_user_state in _UNBLOCKED_STATES
                    and new_context.interruption_mode != InterruptionMode.focus.value
                )
                if triggered_bundle_delivery:
                    # What cannot be sent now, with no transport connected, stays owed.
                    self._release_due, self._release_tried = True, self._transports()
                    self._start_bundle_delivery(f"state transition {old.user_state} → {new_user_state}")
                elif scope_key is None:
                    triggered_bundle_delivery = self._release_held_messages()

                await log_background_task_event(
                    task_name="observer_context_refresh",
                    outcome="succeeded",
                    details={
                        "sources_ok": sources_ok,
                        "sources_total": sources_total,
                        "sources_left_out": sources_left_out,
                        "active_source_types": [source_type for source_type, _ in active_sources],
                        "data_quality": data_quality,
                        "data_quality_reason": None if data_quality == "good" else ",".join(quality_reasons) or None,
                        "observer_confidence": assessment.observer_confidence,
                        "salience_level": assessment.salience_level,
                        "salience_reason": assessment.salience_reason,
                        "interruption_cost": assessment.interruption_cost,
                        "active_project": active_project,
                        "previous_user_state": old.user_state,
                        "new_user_state": new_user_state,
                        "observer_transition_count": observer_transition_count,
                        "triggered_bundle_delivery": triggered_bundle_delivery,
                    },
                )

                await self._read_unread_modes()
                # A scoped snapshot is a copy: a change made since the store reaches the caller too.
                return self._with_shared_fields(new_context) if scope_key else new_context
        except Exception as exc:
            await log_background_task_event(
                task_name="observer_context_refresh",
                outcome="failed",
                details={"error": str(exc)},
            )
            raise

    def _last_activity(self) -> datetime | None:
        """When the user last did something: a message or setting in Seraph, or input at the desktop."""
        return max(filter(None, (self._context.last_interaction, self._last_desktop_input)), default=None)

    def _transports(self) -> tuple[int, bool] | None:
        """The connections a message can go out on, or ``None`` without any."""
        from src.scheduler.connection_manager import ws_manager

        transports = (ws_manager.connects if ws_manager.active_count else 0, self.is_daemon_connected())
        return transports if any(transports) else None

    def release_held_messages(self) -> None:
        """Focus is over: send what it held now, or at the first refresh that finds it possible."""
        self._release_due, self._release_tried = True, None
        self._release_held_messages()

    def held_presence_available(self) -> bool:
        """Shared interruptibility gate; callers still bind their own local surface."""
        context = self.get_context()
        return (
            context.interruption_mode != InterruptionMode.focus.value
            and context.user_state in _UNBLOCKED_STATES
            and is_recent_activity(self._last_activity())
            and not is_deep_work_window(context.active_window)
            and not (context.data_quality_reason or "").startswith(_INACTIVE_PREFIX)
        )

    def _release_held_messages(self) -> bool:
        """Start the delivery still owed, if the user is present and free and a transport is connected.

        After a try that left messages behind, only a new or lost connection starts another from here.
        """
        if not self._release_due:
            return False
        transports = self._transports()
        if transports is None:
            self._release_tried = None
        if not self.held_presence_available() or transports is None or transports == self._release_tried:
            return False
        self._release_tried = transports
        self._start_bundle_delivery("messages were held")
        return True

    def _start_bundle_delivery(self, cause: str) -> None:
        self._transition_epoch += 1
        epoch = self._transition_epoch
        logger.info("Delivering queued bundle after %s (epoch=%d)", cause, epoch)
        track_task(self._deliver_bundle(epoch), name=f"observer:deliver-bundle:{epoch}")

    async def _deliver_bundle(self, epoch: int) -> None:
        """Background task to deliver queued bundle after a state transition or the end of focus.

        Uses epoch to skip delivery if another transition happened in the meantime.
        """
        if epoch != self._transition_epoch:
            logger.info("Skipping bundle delivery — epoch %d superseded by %d", epoch, self._transition_epoch)
            await log_background_task_event(
                task_name="observer_queued_bundle_delivery",
                outcome="skipped",
                details={
                    "requested_epoch": epoch,
                    "current_epoch": self._transition_epoch,
                },
            )
            return
        try:
            from src.observer.delivery import deliver_queued_bundle
            from src.observer.insight_queue import insight_queue

            async with self._bundle_lock:
                # Cleared first: a release asked for while this one runs stays owed.
                still_due, self._release_due = self._release_due, False
                try:
                    delivered_count = await deliver_queued_bundle()
                    still_due = still_due and await insight_queue.count() > 0
                except Exception:
                    self._release_tried = None  # nothing was decided: the next refresh may try again
                    raise
                finally:
                    self._release_due = self._release_due or still_due
            await log_background_task_event(
                task_name="observer_queued_bundle_delivery",
                outcome="succeeded",
                details={
                    "requested_epoch": epoch,
                    "delivered_count": delivered_count,
                },
            )
        except Exception as exc:
            await log_background_task_event(
                task_name="observer_queued_bundle_delivery",
                outcome="failed",
                details={
                    "requested_epoch": epoch,
                    "error": str(exc),
                },
            )
            logger.exception("Failed to deliver queued bundle")

    def _maybe_reset_budget(
        self,
        mode: str,
        current_budget: int,
        last_reset: datetime | None,
    ) -> tuple[int, datetime | None]:
        """Reset attention budget at morning_briefing_hour if not yet reset today.

        Uses date-based comparison to be immune to NTP clock skew.
        """
        from config.settings import settings

        now = get_clock().now(timezone.utc)
        reset_hour = settings.morning_briefing_hour

        if last_reset is None:
            default = user_state_machine.get_default_budget(mode)
            return default, now

        last_date = last_reset.date()
        today = now.date()

        # New day and past the reset hour
        if today > last_date and now.hour >= reset_hour:
            default = user_state_machine.get_default_budget(mode)
            return default, now

        # Same day but crossed the reset hour since last reset
        if today == last_date and last_reset.hour < reset_hour <= now.hour:
            default = user_state_machine.get_default_budget(mode)
            return default, now

        return current_budget, last_reset

    def update_last_interaction(self) -> None:
        """Stamp the current time as last user interaction."""
        self._context.last_interaction = get_clock().now(timezone.utc)

    def update_screen_context(
        self, active_window: str | None, screen_context: str | None, *, user_present: bool = True,
    ) -> None:
        """Update screen context from native daemon POST.

        Supports partial updates — only overwrites fields that are non-None,
        so the window loop and OCR loop don't clobber each other's data.
        Records timestamp for daemon heartbeat tracking. The daemon sends a window only
        after recent input, so a window shows that the user is at the desktop, unless the
        daemon could not check for input and says so (``user_present=False``).
        """
        if active_window is not None:
            self._context.active_window = active_window
            if user_present:
                self._last_desktop_input = get_clock().now(timezone.utc)
        if screen_context is not None:
            self._context.screen_context = screen_context
        self._context.last_daemon_post = get_clock().time()
        if active_window is not None:
            self._release_held_messages()  # the daemon counts as connected only shortly after a post

    def record_coach_paired_input(
        self, owner: str, device: str, pairing: str, *, active_window: str, present: bool,
    ) -> None:
        """Record authenticated reports separately from ambient observer state."""
        key = (owner, device, pairing)
        self._coach_paired_inputs.pop(key, None)
        if present and not is_deep_work_window(active_window):
            self._coach_paired_inputs[key] = get_clock().now(timezone.utc)
            if len(self._coach_paired_inputs) > 32:
                self._coach_paired_inputs.pop(next(iter(self._coach_paired_inputs)))

    def coach_paired_input_is_current(self, owner: str, device: str, pairing: str) -> bool:
        return is_recent_activity(self._coach_paired_inputs.get((owner, device, pairing)))

    def record_native_notification(
        self,
        *,
        title: str | None,
        outcome: str,
        recorded_at: datetime | None = None,
    ) -> None:
        """Record the latest native-notification state for operator surfaces."""
        self._context.last_native_notification_title = title
        self._context.last_native_notification_outcome = outcome
        self._context.last_native_notification_at = recorded_at or get_clock().now(timezone.utc)

    def decrement_attention_budget(self) -> None:
        """Reduce attention budget by 1 (minimum 0)."""
        self._context.attention_budget_remaining = max(
            0, self._context.attention_budget_remaining - 1
        )

    def update_capture_mode(self, mode: str) -> None:
        """Change capture mode setting."""
        self._unread_modes.discard("capture_mode")
        self._context.capture_mode = mode
        logger.info("Capture mode set to %s", mode)

    def update_tool_policy_mode(self, mode: str) -> None:
        """Change the tool policy mode."""
        self._unread_modes.discard("tool_policy_mode")
        self._context.tool_policy_mode = mode
        logger.info("Tool policy mode set to %s", mode)

    def update_mcp_policy_mode(self, mode: str) -> None:
        """Change the MCP tool policy mode."""
        self._unread_modes.discard("mcp_policy_mode")
        self._context.mcp_policy_mode = mode
        logger.info("MCP policy mode set to %s", mode)

    def update_approval_mode(self, mode: str) -> None:
        """Change the high-risk approval mode."""
        self._unread_modes.discard("approval_mode")
        self._context.approval_mode = mode
        logger.info("Approval mode set to %s", mode)

    def update_interruption_mode(self, mode: str) -> None:
        """Change interruption mode and reset budget to mode default.

        Focus holds queued messages. When it ends they go out at once if the user is free and
        reachable, otherwise as soon as that is so.
        """
        focus = InterruptionMode.focus.value
        focus_ended = self._context.interruption_mode == focus and mode != focus
        self._unread_modes.discard("interruption_mode")
        self._context.interruption_mode = mode
        self._context.attention_budget_remaining = user_state_machine.get_default_budget(mode)
        self._context.attention_budget_last_reset = get_clock().now(timezone.utc)
        logger.info("Interruption mode set to %s (budget=%d)", mode, self._context.attention_budget_remaining)
        if focus_ended:
            self.release_held_messages()

    def _wait_for_the_user(self) -> None:
        """A start is not a return: what the last run left queued goes out at the first activity."""
        self._context.user_state = UserState.away.value
        self._release_due = True

    def use_strictest_modes(self) -> None:
        """Startup could not read the saved modes: never run looser than the operator may have chosen."""
        self._wait_for_the_user()
        self._apply_modes(_STRICTEST_MODES)
        self._unread_modes = set(_STRICTEST_MODES)

    def use_saved_modes(self, profile) -> None:
        """Apply every mode saved in ``profile`` at startup."""
        self._wait_for_the_user()
        self._apply_modes({name: getattr(profile, name) for name in _STRICTEST_MODES})

    async def restore_saved_modes(self, profile) -> None:
        """Apply the saved modes startup could not read; a mode changed since then keeps the change."""
        if "interruption_mode" in self._unread_modes and profile.interruption_mode != InterruptionMode.focus.value:
            from src.observer.insight_queue import insight_queue

            await insight_queue.restart_expiry()
        self._apply_modes({name: getattr(profile, name) for name in tuple(self._unread_modes)})

    def _apply_modes(self, modes: dict[str, str]) -> None:
        for name, mode in modes.items():
            if mode:
                getattr(self, f"update_{name}")(mode)

    async def _read_unread_modes(self) -> None:
        if self._unread_modes:
            try:
                from src.profile.service import get_or_create_profile

                await get_or_create_profile()  # restores them
            except Exception:
                logger.warning("The saved modes still cannot be read", exc_info=True)

    async def unread_mode_notice(self, name: str) -> dict[str, str]:
        """Read the profile again if needed; ``{"reason": ...}`` while mode ``name`` is still unread."""
        await self._read_unread_modes()
        return {"reason": UNREAD_MODE_REASON} if name in self._unread_modes else {}


context_manager = ContextManager()

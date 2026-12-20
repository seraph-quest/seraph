"""CurrentContext dataclass — unified snapshot of all context sources."""

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional

# ``observer_source_status`` of a source this refresh did not read by design (goals without a
# scope). It is neither a success nor a fault: quality and confidence are those of the other sources.
SOURCE_LEFT_OUT = "left_out"


@dataclass
class CurrentContext:
    # Time source
    time_of_day: str = "unknown"  # morning / afternoon / evening / night
    day_of_week: str = "unknown"  # Monday, Tuesday, ...
    is_working_hours: bool = False

    # Calendar source
    upcoming_events: list[dict] = field(default_factory=list)
    current_event: Optional[str] = None

    # Git source
    recent_git_activity: Optional[list[dict]] = None

    # Goal source
    active_goals_summary: str = ""
    active_project: Optional[str] = None

    # Interaction tracking
    last_interaction: Optional[datetime] = None

    # User state (externally managed)
    user_state: str = "available"
    interruption_mode: str = "balanced"
    attention_budget_remaining: int = 5

    # Screen context (from native daemon, Phase 3.4)
    active_window: Optional[str] = None
    screen_context: Optional[str] = None

    # Daemon heartbeat — Unix timestamp of last POST from daemon
    last_daemon_post: Optional[float] = None
    last_native_notification_at: Optional[datetime] = None
    last_native_notification_title: Optional[str] = None
    last_native_notification_outcome: Optional[str] = None

    # Capture mode — controls screenshot frequency (on_switch | balanced | detailed)
    capture_mode: str = "on_switch"
    tool_policy_mode: str = "full"
    mcp_policy_mode: str = "full"
    approval_mode: str = "high_risk"

    # Phase 3.3 — State machine tracking
    previous_user_state: str = "available"
    attention_budget_last_reset: Optional[datetime] = None

    # Data quality — "good" if all sources succeeded, "degraded" if some failed, "stale" if all failed
    data_quality: str = "good"
    # Why data_quality is not "good", so operator surfaces can tell an
    # expected state from a fault (#1172). None when good. Otherwise a
    # comma-separated list of: "unscoped_fallback" (this operator scope has
    # not been refreshed yet), "no_active_sources", "source_error:<type>"
    # (the source raised or has no runner) or "source_degraded:<type>" (it
    # reported degraded).
    data_quality_reason: Optional[str] = None
    # The calendar is the only source this refresh could not read; every other source is good.
    only_calendar_unavailable: bool = False
    observer_confidence: str = "grounded"
    salience_level: str = "low"
    salience_reason: str = "background"
    interruption_cost: str = "low"

    def to_dict(self) -> dict:
        """Serialize for API responses."""
        data = asdict(self)
        if data["last_interaction"]:
            data["last_interaction"] = data["last_interaction"].isoformat()
        if data["attention_budget_last_reset"]:
            data["attention_budget_last_reset"] = data["attention_budget_last_reset"].isoformat()
        if data["last_native_notification_at"]:
            data["last_native_notification_at"] = data["last_native_notification_at"].isoformat()
        return data

    @property
    def decision_quality(self) -> str:
        """``data_quality`` for deciding whether to act or speak (#1361).

        The calendar is optional: failing to read it alone (an expired Google
        login, say) is shown as degraded but never holds messages back.
        """
        if self.data_quality == "degraded" and self.only_calendar_unavailable:
            return "good"
        return self.data_quality

    @property
    def calendar_unavailable(self) -> bool:
        """The calendar could not be read: no events here does not mean an empty calendar."""
        reason = self.data_quality_reason or ""
        return reason.startswith("observer_inactive:") or bool(
            {"source_degraded:calendar", "source_error:calendar"} & set(reason.split(",")))

    def external_snapshot(self) -> dict:
        """The parts of this snapshot Seraph did not write (#1111).

        Calendar event text, the active window title and the screen text come
        from outside Seraph; a model request that carries them records them as
        external, untrusted content. Empty when none is present.
        """
        snapshot: dict = {}
        if self.current_event:
            snapshot["current_event"] = self.current_event
        if self.upcoming_events:
            snapshot["upcoming_events"] = [
                {"summary": e.get("summary", "?"), "start": str(e.get("start", "?"))} for e in self.upcoming_events[:3]
            ]
        if self.active_window:
            snapshot["active_window"] = self.active_window
        if self.screen_context:
            snapshot["screen_context"] = self.screen_context[:500]
        return snapshot

    def to_prompt_block(self) -> str:
        """Format as a text block for agent context injection."""
        lines = [
            f"Time: {self.time_of_day} ({self.day_of_week})",
            f"Working hours: {'yes' if self.is_working_hours else 'no'}",
        ]
        if (self.data_quality_reason or "").startswith("observer_inactive:"):
            # #1360: the observer is blocked, so there is no live time, calendar, git or screen context.
            lines.append(
                "Observer: inactive "
                f"({self.data_quality_reason.split(':', 1)[1]}); no live time, calendar, git or screen context"
            )

        if self.current_event:
            lines.append(f"Current event: {self.current_event}")

        if self.upcoming_events:
            event_strs = []
            for e in self.upcoming_events[:3]:
                event_strs.append(f"  - {e.get('summary', '?')} at {e.get('start', '?')}")
            lines.append("Upcoming events:\n" + "\n".join(event_strs))

        if self.recent_git_activity:
            lines.append(f"Recent git activity: {len(self.recent_git_activity)} commits in last hour")

        if self.active_goals_summary:
            lines.append(f"Active goals: {self.active_goals_summary}")

        if self.active_project:
            lines.append(f"Active project: {self.active_project}")

        if self.active_window:
            lines.append(f"User is in: {self.active_window}")

        if self.screen_context:
            sc = self.screen_context[:500] + "..." if len(self.screen_context) > 500 else self.screen_context
            lines.append(f"Screen content: {sc}")

        if self.last_interaction:
            delta = datetime.now(timezone.utc) - self.last_interaction
            minutes_ago = int(delta.total_seconds() / 60)
            lines.append(f"Last interaction: {minutes_ago}m ago")

        lines.append(
            "User state: "
            f"{self.user_state} | Mode: {self.interruption_mode} | "
            f"Budget: {self.attention_budget_remaining} | Tools: {self.tool_policy_mode} | "
            f"MCP: {self.mcp_policy_mode} | Approvals: {self.approval_mode}"
        )
        lines.append(
            "Observer model: "
            f"confidence={self.observer_confidence} | salience={self.salience_level} ({self.salience_reason}) | "
            f"interruption_cost={self.interruption_cost}"
        )

        return "\n".join(lines)

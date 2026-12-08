"""User state machine and delivery gate for proactive message filtering."""

import enum
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional

from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

# Apps that indicate focused/deep work when in the foreground
_DEFAULT_DEEP_WORK_APPS = (
    "vs code", "visual studio code", "code",
    "xcode", "intellij", "pycharm", "webstorm", "goland", "rider",
    "neovim", "vim", "emacs",
    "terminal", "iterm", "warp", "alacritty",
    "cursor",
)


def _get_deep_work_apps() -> tuple[str, ...]:
    """Return deep work app keywords, extended by user config if set."""
    try:
        from config.settings import settings
        extra = settings.deep_work_apps.strip()
        if extra:
            custom = tuple(kw.strip().lower() for kw in extra.split(",") if kw.strip())
            return _DEFAULT_DEEP_WORK_APPS + custom
    except Exception:
        pass
    return _DEFAULT_DEEP_WORK_APPS


def is_deep_work_window(active_window: Optional[str]) -> bool:
    """Whether the window in front belongs to an app for focused work."""
    return bool(active_window) and any(app in active_window.lower() for app in _get_deep_work_apps())


# The user counts as away once their last activity is older than this.
_AWAY_AFTER = timedelta(minutes=30)


def is_recent_activity(last_activity: Optional[datetime]) -> bool:
    """Whether the user is known to have been active recently enough to be present."""
    return last_activity is not None and get_clock().now(timezone.utc) - last_activity <= _AWAY_AFTER


# ─── Enums ────────────────────────────────────────────────

class UserState(str, enum.Enum):
    deep_work = "deep_work"
    in_meeting = "in_meeting"
    transitioning = "transitioning"
    available = "available"
    away = "away"
    winding_down = "winding_down"


class InterruptionMode(str, enum.Enum):
    focus = "focus"
    balanced = "balanced"
    active = "active"


class DeliveryDecision(str, enum.Enum):
    deliver = "deliver"
    queue = "queue"
    drop = "drop"


# States where messages should be blocked (queued or dropped)
_BLOCKED_STATES = {UserState.deep_work, UserState.in_meeting, UserState.away}

# States considered "unblocked" for transition detection
_UNBLOCKED_STATES = {UserState.available, UserState.transitioning}


class UserStateMachine:
    """Derives user state from context signals and gates proactive deliveries."""

    def derive_state(
        self,
        current_event: Optional[str],
        previous_state: str,
        time_of_day: str,
        is_working_hours: bool,
        last_interaction: Optional[datetime],
        active_window: Optional[str] = None,
    ) -> str:
        """Derive user state from context signals.

        ``last_interaction`` is the last thing the user did: a message to Seraph or input at the desktop.
        Only that ends ``away``; time passing, a refresh or the end of a calendar event does not.

        Priority order:
        1. Calendar focus block (event contains "focus" or "deep work")
        2. In meeting (any current calendar event)
        2.5 Deep work (an IDE or terminal is in front, and the user has not left it idle)
        3. Away (no activity for 30+ minutes, or a blocked state ended and none is known)
        4. Transition detection (previous was blocked, the user is active)
        5. Winding down (evening hours)
        6. Available (default)
        """
        # 1. Calendar focus block
        if current_event and any(
            kw in current_event.lower() for kw in ("focus", "deep work", "do not disturb")
        ):
            return UserState.deep_work

        # 2. In meeting
        if current_event:
            return UserState.in_meeting

        # 2.5 Active window — IDE/terminal detected → deep work (if no calendar event)
        idle = last_interaction is not None and not is_recent_activity(last_interaction)
        if is_deep_work_window(active_window) and not idle:
            return UserState.deep_work

        # 3. Away — before the transition, so that a blocked state never ends without the user
        was_blocked = previous_state in {s.value for s in _BLOCKED_STATES}
        if idle or (was_blocked and last_interaction is None):
            return UserState.away

        # 4. Transition detection — previous state was blocked, now cleared
        if was_blocked:
            return UserState.transitioning

        # 5. Winding down — evening/night
        if time_of_day in ("evening", "night"):
            return UserState.winding_down

        # 6. Default
        return UserState.available

    def should_deliver(
        self,
        user_state: str,
        interruption_mode: str,
        attention_budget_remaining: int,
        urgency: int,
        intervention_type: str,
        is_scheduled: bool = False,
    ) -> DeliveryDecision:
        """Central decision gate for proactive message delivery.

        Returns DeliveryDecision indicating whether to deliver, queue, or drop.
        """
        # Urgent messages (urgency >= 5) always deliver
        if urgency >= 5:
            return DeliveryDecision.deliver

        # Scheduled messages (like morning briefing) always deliver
        if is_scheduled:
            return DeliveryDecision.deliver

        # Blocked states → queue
        if user_state in {s.value for s in _BLOCKED_STATES}:
            return DeliveryDecision.queue

        # Focus mode blocks everything except urgent/scheduled (handled above)
        if interruption_mode == InterruptionMode.focus:
            return DeliveryDecision.queue

        # Winding down — only allow alerts, queue the rest
        if user_state == UserState.winding_down:
            if intervention_type == "alert":
                return DeliveryDecision.deliver
            return DeliveryDecision.queue

        # Budget check for costly deliveries
        if self.should_cost_budget(intervention_type, is_scheduled, urgency):
            if attention_budget_remaining <= 0:
                return DeliveryDecision.queue

        return DeliveryDecision.deliver

    def get_default_budget(self, interruption_mode: str) -> int:
        """Return the default attention budget for a given mode."""
        budgets = {
            InterruptionMode.focus: 0,
            InterruptionMode.balanced: 5,
            InterruptionMode.active: 15,
        }
        return budgets.get(interruption_mode, 5)

    def should_cost_budget(
        self,
        intervention_type: str,
        is_scheduled: bool,
        urgency: int,
    ) -> bool:
        """Determine if a delivery should cost budget.

        Free (no budget cost): ambient, scheduled, urgent (>=5), bundle.
        Everything else costs 1.
        """
        if intervention_type in ("ambient", "proactive_bundle"):
            return False
        if is_scheduled:
            return False
        if urgency >= 5:
            return False
        return True


# Singleton
user_state_machine = UserStateMachine()

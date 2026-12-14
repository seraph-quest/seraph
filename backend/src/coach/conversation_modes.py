"""Pure Coach approach selection, ported from Keel's modes.ts."""

from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Final


class CoachMode(StrEnum):
    AUTO = "auto"
    CAPTURE = "capture"
    REFLECT = "reflect"
    DIAGNOSE = "diagnose"
    DECIDE = "decide"
    PRINCIPLE = "principle"
    REVIEW = "review"
    WEEKLY = "weekly"
    REHEARSE = "rehearse"
    MORNING = "morning"
    EVENING = "evening"
    GUIDE = "guide"
    QUIET_ROOM = "quiet_room"
    DRY_RUN = "dry_run"
    PAUSE = "pause"
    FORGIVE = "forgive"
    HAPPINESS = "happiness"


class RequiredOpeningTool(StrEnum):
    SAVE_PAIN = "save_pain"
    SAVE_PRINCIPLE = "save_principle"


@dataclass(frozen=True)
class ModeSelection:
    sticky: CoachMode
    turn: CoachMode


PAIN_TAG: Final = re.compile(r"^pain \(intensity ([0-9]+)/10\):\s*", re.IGNORECASE)
IF_THEN: Final = re.compile(r"^if\s+(.+?),?\s+then\s+(.+?)\.?$", re.IGNORECASE)

# Order is observable when an opening mentions more than one approach.
_OPENINGS: Final = (
    (CoachMode.CAPTURE, PAIN_TAG),
    (CoachMode.WEEKLY, re.compile(r"\bweekly review\b", re.ASCII)),
    (CoachMode.PRINCIPLE, IF_THEN),
    (
        CoachMode.DECIDE,
        re.compile(
            r"^(should i|do i|whether to)\b|"
            r"\b(torn between|can't decide|cannot decide|trying to decide|decide between|"
            r"decision to make|deciding whether)\b",
            re.ASCII,
        ),
    ),
    (CoachMode.PRINCIPLE, re.compile(r"\b(into a principle|as a principle|new principle)\b", re.ASCII)),
    (
        CoachMode.REHEARSE,
        re.compile(
            r"^(let's |let me |help me |i want to )?"
            r"(rehearse|visuali[sz]e|picture myself|practi[sc]e in my head)\b",
            re.ASCII,
        ),
    ),
    (CoachMode.GUIDE, re.compile(r"^where am i\b", re.ASCII)),
    (CoachMode.QUIET_ROOM, re.compile(r"^quiet room\b", re.ASCII)),
    (CoachMode.DRY_RUN, re.compile(r"^dry run\b", re.ASCII)),
    (CoachMode.PAUSE, re.compile(r"^delayed reaction\b", re.ASCII)),
    (CoachMode.FORGIVE, re.compile(r"^i want to let an old hurt go\b", re.ASCII)),
    (CoachMode.HAPPINESS, re.compile(r"^one good thing on purpose\b", re.ASCII)),
    (CoachMode.MORNING, re.compile(r"^morning check-?in\b", re.ASCII)),
    (CoachMode.EVENING, re.compile(r"^evening check-?in\b", re.ASCII)),
)


def infer_mode(text: str) -> CoachMode | None:
    opening = text.strip().lower()
    return next((mode for mode, pattern in _OPENINGS if pattern.search(opening)), None)


def resolve_mode(
    text: str, stored: CoachMode | None = None, explicit: CoachMode | None = None,
) -> ModeSelection:
    """Choose the conversation mode and the mode for this particular turn."""
    if explicit is not None:
        sticky = explicit
    elif stored is not None and stored != CoachMode.AUTO:
        sticky = stored
    else:
        sticky = infer_mode(text) or CoachMode.AUTO
    turn = CoachMode.CAPTURE if PAIN_TAG.match(text.strip()) else sticky
    return ModeSelection(sticky, turn)


def record_opening_mode(kind: str, status: str) -> CoachMode:
    """Choose the explicit approach for an authorized record action."""
    match kind, status:
        case "pain", "unreflected":
            return CoachMode.REFLECT
        case ("issue", _) | ("principle", "revise"):
            return CoachMode.DIAGNOSE
        case "decision", "open":
            return CoachMode.REVIEW
        case ("principle", _) | ("self_image", _):
            return CoachMode.REHEARSE
        case _:
            return CoachMode.AUTO


def required_opening_tool(text: str, mode: CoachMode) -> RequiredOpeningTool | None:
    """Identify a deterministic first-step tool for an explicit pain or rule."""
    text = text.strip()
    if PAIN_TAG.match(text):
        return RequiredOpeningTool.SAVE_PAIN
    if mode == CoachMode.PRINCIPLE and IF_THEN.match(text):
        return RequiredOpeningTool.SAVE_PRINCIPLE
    return None

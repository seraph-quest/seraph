"""Finite provider tool schemas for new private Coach record proposals.

One Coach conversation turn offers the model the record tools in ``_TOOLS`` and
at most one of them per turn; every proposal is guarded and needs the
operator's confirmation before it is saved. The preset's remaining eight Keel
tools are deliberately not offered in a conversation. Each is recorded in
``NOT_OFFERED_TOOLS`` with its reason (#1543): they act on one existing record
and need its id (which a conversation turn never carries), act on a setting or
Goal instead of a journal record, or are read tools that need a tool-result
loop this single-call turn does not have. Their owning surfaces (journal
routes, the cockpit and Seraph Goals) remain.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.coach.journal_contracts import RecordInput


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True, str_strip_whitespace=True)


_Phrase = Annotated[str, Field(min_length=1, max_length=2048)]


class EventInput(_Input):
    what_happened: _Phrase


class IssueInput(_Input):
    title: _Phrase


class PrincipleInput(_Input):
    if_trigger: _Phrase
    then_action: _Phrase


class DecisionInput(_Input):
    prediction: _Phrase
    confidence_pct: int = Field(ge=0, le=100)


class SelfImageInput(_Input):
    statement: _Phrase


_ToolKind = Literal["pain", "issue", "principle", "decision", "self_image", "win"]
SEARCH_RECORDS_TOOL_NAME: Final[str] = "search_records"


class SearchRecordsInput(_Input):
    query: Annotated[str, Field(min_length=1, max_length=256)]
    kind: _ToolKind | None = None
    limit: int = Field(default=5, ge=1, le=10)
_TOOLS: Final[tuple[tuple[str, _ToolKind, str, type[_Input], str], ...]] = (
    ("save_pain", "pain", "unreflected", EventInput, "Propose a new pain using the operator's own words."),
    ("save_issue", "issue", "open", IssueInput, "Propose a new issue the operator stated."),
    ("save_principle", "principle", "active", PrincipleInput, "Propose the operator's own if-then rule."),
    ("save_decision", "decision", "open", DecisionInput, "Propose a decision with the operator's prediction and confidence."),
    ("save_self_image", "self_image", "forming", SelfImageInput, "Propose the operator's own self-image statement."),
    ("save_win", "win", "logged", EventInput, "Propose a success the operator described in their own words."),
)

# The reviewed preset vocabulary (preset.TOOL_NAMES) minus the offered record
# tools. Each name is deliberately not offered in a conversation, with the
# reason it stays on its owning surface (#1543). A name recorded here never
# runs from a tool call: record_from_tool only matches _TOOLS.
NOT_OFFERED_TOOLS: Final[tuple[tuple[str, str], ...]] = (
    (
        "record_principle_outcome",
        "Needs the id of a kept principle record; a conversation turn never carries record ids. "
        "The journal already records an outcome on an open record through "
        "POST /api/coach/journal/records/{record_id}/outcome, which is how the cockpit does it.",
    ),
    (
        "review_decision",
        "Needs the id of an open decision record; a conversation turn never carries record ids. "
        "The journal already reviews a decision through the record update the cockpit record editor uses.",
    ),
    (
        "save_goal",
        "Goals are ordinary Seraph Goals owned by the Goals service, not journal records (#1473). "
        "Goal creation already exists in the cockpit's Goals surface; "
        "conversation proposals confirm into the journal only.",
    ),
    (
        "log_practice",
        "Attaches a rehearsal or evidence note to a kept principle or self-image record; "
        "a conversation turn never carries record ids. The journal already accepts practice through "
        "POST /api/coach/journal/records/{record_id}/practice.",
    ),
    (
        "log_exercise",
        "The cockpit already logs a completed exercise with the operator's explicit I-did-it action "
        "(POST /api/coach/journal/activity). A model-proposed exercise log would need an effect "
        "proposal the record-shaped conversation pipeline does not have.",
    ),
    (
        "set_rhythm",
        "Rhythm is an operator setting in the journal settings store, not a record. Changing it from "
        "a conversation would need an effect proposal the pipeline does not have; the journal already "
        "accepts it through PUT /api/coach/journal/rhythm.",
    ),
    (
        "complete_weekly_review",
        "No Seraph surface marks a weekly review complete. "
        "Offering it would invent a new weekly-completion surface instead of wiring an "
        "existing one.",
    ),
)


def search_records_tool_schema() -> dict:
    """Return the provider tool schema for read-only Coach journal search."""
    return {
        "type": "function",
        "function": {
            "name": SEARCH_RECORDS_TOOL_NAME,
            "description": (
                "Search the operator's private Coach journal records by keywords and optional record kind."
            ),
            "parameters": SearchRecordsInput.model_json_schema(),
        },
    }


def record_tool_schemas() -> list[dict]:
    return [
        {"type": "function", "function": {
            "name": name, "description": description, "parameters": model.model_json_schema(),
        }}
        for name, _, _, model, description in _TOOLS
    ]


def conversation_tool_schemas(*, allow_search: bool = True) -> list[dict]:
    """Return the Coach conversation tool surface for a turn step."""
    proposals = record_tool_schemas()
    return [search_records_tool_schema(), *proposals] if allow_search else proposals


def parse_search_records_args(arguments: dict) -> SearchRecordsInput:
    """Validate and parse strict arguments for ``search_records``."""
    return SearchRecordsInput.model_validate(arguments)


def record_from_tool(name: str, arguments: dict) -> RecordInput | None:
    for tool, kind, status, model, _ in _TOOLS:
        if name != tool:
            continue
        data = model.model_validate(arguments).model_dump()
        title = next(iter(data.values()))
        if kind == "issue":
            data = {}
        return RecordInput(type=kind, status=status, title=title, data=data)
    return None


def _one_deletion_apart(longer: str, shorter: str) -> bool:
    """True when ``shorter`` equals ``longer`` with exactly one character removed."""
    index = 0
    while index < len(shorter) and longer[index] == shorter[index]:
        index += 1
    return longer[index + 1:] == shorter[index:]


def _obvious_misspelling(candidate: str, target: str) -> bool:
    """True for a single substitution, insertion, deletion or adjacent transposition."""
    if candidate == target:
        return True
    left, right = len(candidate), len(target)
    if left == right:
        differing = [index for index in range(left) if candidate[index] != target[index]]
        if len(differing) <= 1:
            return True
        return (
            len(differing) == 2
            and differing[1] == differing[0] + 1
            and candidate[differing[0]] == target[differing[1]]
            and candidate[differing[1]] == target[differing[0]]
        )
    if abs(left - right) == 1:
        longer, shorter = (candidate, target) if left > right else (target, candidate)
        return _one_deletion_apart(longer, shorter)
    return False


def repair_tool_name(name: str, allowed: Sequence[str]) -> str | None:
    """Repair one obvious misspelling to a single unambiguous registered tool.

    An exactly registered name is returned unchanged. Otherwise the name is
    repaired only when exactly one allowed tool is a single-character edit
    away; an ambiguous or non-obvious misspelling returns ``None`` so no tool
    runs. This never returns a name outside ``allowed`` and never widens
    authorization, so a repair cannot change which tool is authorized to run.
    """
    if name in allowed:
        return name
    matches = [tool for tool in allowed if _obvious_misspelling(name, tool)]
    return matches[0] if len(matches) == 1 else None

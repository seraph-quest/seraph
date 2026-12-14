"""Finite provider tool schemas for new private Coach record proposals."""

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
_TOOLS: Final[tuple[tuple[str, _ToolKind, str, type[_Input], str], ...]] = (
    ("save_pain", "pain", "unreflected", EventInput, "Propose a new pain using the operator's own words."),
    ("save_issue", "issue", "open", IssueInput, "Propose a new issue the operator stated."),
    ("save_principle", "principle", "active", PrincipleInput, "Propose the operator's own if-then rule."),
    ("save_decision", "decision", "open", DecisionInput, "Propose a decision with the operator's prediction and confidence."),
    ("save_self_image", "self_image", "forming", SelfImageInput, "Propose the operator's own self-image statement."),
    ("save_win", "win", "logged", EventInput, "Propose a success the operator described in their own words."),
)


def record_tool_schemas() -> list[dict]:
    return [
        {"type": "function", "function": {
            "name": name, "description": description, "parameters": model.model_json_schema(),
        }}
        for name, _, _, model, description in _TOOLS
    ]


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

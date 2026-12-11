"""Finite provider tool schemas for new private Coach record proposals."""

from __future__ import annotations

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

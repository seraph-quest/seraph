"""The seven Keel tools a Coach conversation deliberately does not offer (#1543, #1617).

Every name the reviewed preset declares is either offered to the model as a
guarded record proposal or bounded read tool (``search_records``), or recorded in
``record_tools.NOT_OFFERED_TOOLS`` with its reason. A recorded name never runs
from a tool call, ``record_from_tool`` matches only the six write proposals, and
``search_records`` can never produce a write proposal.
"""

import pytest

from src.coach.preset import TOOL_NAMES
from src.coach.record_tools import (
    NOT_OFFERED_TOOLS,
    SEARCH_RECORDS_TOOL_NAME,
    conversation_tool_schemas,
    record_from_tool,
    record_tool_schemas,
    search_records_tool_schema,
)


_OFFERED_RECORD_TOOLS = {
    "save_pain", "save_issue", "save_principle", "save_decision", "save_self_image", "save_win",
}

_NOT_OFFERED_ARGUMENTS: dict[str, dict] = {
    "record_principle_outcome": {"worked": True, "note": "it helped"},
    "review_decision": {"record_id": "coach_abc123", "prediction_came_true": True},
    "save_goal": {"title": "Ship the release"},
    "log_practice": {"kind": "rehearsal", "note": "rehearsed the meeting"},
    "log_exercise": {"exercise": "quiet_room"},
    "set_rhythm": {"rules": {"morning": {"per": "day"}}, "rest_days": []},
    "complete_weekly_review": {},
}


def _offered_names() -> set[str]:
    return {schema["function"]["name"] for schema in record_tool_schemas()}


def test_every_preset_tool_is_offered_or_recorded_as_not_offered_with_a_reason() -> None:
    offered_write = _offered_names()
    offered_all = {schema["function"]["name"] for schema in conversation_tool_schemas(allow_search=True)}
    recorded = {name: reason for name, reason in NOT_OFFERED_TOOLS}
    assert len(TOOL_NAMES) == 14
    assert len(NOT_OFFERED_TOOLS) == 7
    assert offered_write == _OFFERED_RECORD_TOOLS
    assert offered_all == _OFFERED_RECORD_TOOLS | {SEARCH_RECORDS_TOOL_NAME}
    assert not offered_all & set(recorded)
    assert offered_all | set(recorded) == set(TOOL_NAMES)
    for name, reason in NOT_OFFERED_TOOLS:
        assert name in _NOT_OFFERED_ARGUMENTS
        assert reason.strip()


def test_the_conversation_offers_six_write_proposals_and_search_records() -> None:
    assert _offered_names() == _OFFERED_RECORD_TOOLS
    assert {schema["function"]["name"] for schema in conversation_tool_schemas(allow_search=False)} == _OFFERED_RECORD_TOOLS
    assert set(dict(NOT_OFFERED_TOOLS)) == set(_NOT_OFFERED_ARGUMENTS)
    for schema in [*record_tool_schemas(), search_records_tool_schema()]:
        parameters = schema["function"]["parameters"]
        assert parameters["additionalProperties"] is False


def test_search_records_never_produces_a_write_proposal() -> None:
    assert record_from_tool("search_records", {"query": "missed the train"}) is None


@pytest.mark.parametrize("name", sorted(_NOT_OFFERED_ARGUMENTS))
def test_a_not_offered_tool_never_runs_from_a_tool_call(name: str) -> None:
    assert name in dict(NOT_OFFERED_TOOLS)
    assert record_from_tool(name, _NOT_OFFERED_ARGUMENTS[name]) is None
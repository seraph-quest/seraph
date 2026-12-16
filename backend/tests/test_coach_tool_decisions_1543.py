"""The eight Keel tools a Coach conversation deliberately does not offer (#1543).

Every name the reviewed preset declares is either offered to the model as a
guarded record proposal or recorded in ``record_tools.NOT_OFFERED_TOOLS`` with
its reason. A recorded name never runs from a tool call, and the offered set
stays the six closed record schemas.
"""

import pytest

from src.coach.preset import TOOL_NAMES
from src.coach.record_tools import NOT_OFFERED_TOOLS, record_from_tool, record_tool_schemas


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
    "search_records": {"query": "missed the train"},
    "complete_weekly_review": {},
}


def _offered_names() -> set[str]:
    return {schema["function"]["name"] for schema in record_tool_schemas()}


def test_every_preset_tool_is_offered_or_recorded_as_not_offered_with_a_reason() -> None:
    offered = _offered_names()
    recorded = {name: reason for name, reason in NOT_OFFERED_TOOLS}
    assert len(TOOL_NAMES) == 14
    assert not offered & set(recorded)
    assert offered | set(recorded) == set(TOOL_NAMES)
    for name, reason in NOT_OFFERED_TOOLS:
        assert name in _NOT_OFFERED_ARGUMENTS
        assert reason.strip()


def test_the_conversation_offers_exactly_the_six_record_proposals() -> None:
    assert _offered_names() == _OFFERED_RECORD_TOOLS
    assert set(dict(NOT_OFFERED_TOOLS)) == set(_NOT_OFFERED_ARGUMENTS)
    for schema in record_tool_schemas():
        parameters = schema["function"]["parameters"]
        assert not parameters["additionalProperties"]


@pytest.mark.parametrize("name", sorted(_NOT_OFFERED_ARGUMENTS))
def test_a_not_offered_tool_never_runs_from_a_tool_call(name: str) -> None:
    assert name in dict(NOT_OFFERED_TOOLS)
    assert record_from_tool(name, _NOT_OFFERED_ARGUMENTS[name]) is None
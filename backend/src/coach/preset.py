"""Reviewed Coach role mirrored by the optional Cordis Coach service."""

from src.coach.conversation_contracts import canonical_digest

PRESET_ID = "coach.conversation"
MAX_STEPS = 4
RUNTIME_PATH = "chat_agent"
# The reviewed Coach tool vocabulary. A conversation turn offers only the
# record tools registered in record_tools._TOOLS; the other eight are
# deliberately not offered in a conversation, each with its recorded reason in
# record_tools.NOT_OFFERED_TOOLS (#1543).
TOOL_NAMES = (
    "save_pain", "save_issue", "save_principle", "record_principle_outcome",
    "save_decision", "review_decision", "save_goal", "save_self_image",
    "save_win", "log_practice", "log_exercise", "set_rhythm",
    "search_records", "complete_weekly_review",
)


def preset_digest() -> str:
    return canonical_digest({
        "schema_version": 1,
        "preset_id": PRESET_ID,
        "kind": "coach",
        "context_purpose": "coach_conversation",
        "runtime_path": RUNTIME_PATH,
        "temperature": "0.3",
        "max_tokens": "min(settings,1000)",
        "max_steps": MAX_STEPS,
        "tools": TOOL_NAMES,
        "prompt_sections": ["coach_approach", "coach_conversation"],
        "output_contract": "coach_validated_question",
    })

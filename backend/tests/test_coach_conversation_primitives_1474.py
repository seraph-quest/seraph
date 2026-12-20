from collections.abc import Callable

import pytest

from src.coach.conversation_guards import (
    GuardCode,
    PracticeKind,
    Refusal,
    TurnContext,
    grounding,
    may_change_rhythm,
    may_draft_decision,
    may_draft_principle,
    may_draft_self_image,
    may_log_exercise,
    may_log_pain,
    may_log_practice,
    may_log_win,
    may_record_reflection,
)
from src.coach.conversation_modes import (
    CoachMode,
    ModeSelection,
    RequiredOpeningTool,
    infer_mode,
    record_opening_mode,
    required_opening_tool,
    resolve_mode,
)
from src.coach.reply_limits import ReplyLimiter
from src.coach.record_tools import repair_tool_name


pytestmark = pytest.mark.usefixtures("real_process_sandbox_gate")



@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("Pain (intensity 5/10): I missed the train", CoachMode.CAPTURE),
        ("Can we do a weekly review?", CoachMode.WEEKLY),
        ("If I have three meetings, then protect one hour.", CoachMode.PRINCIPLE),
        ("Should I quit?", CoachMode.DECIDE),
        ("Turn this into a principle.", CoachMode.PRINCIPLE),
        ("Let's rehearse the meeting.", CoachMode.REHEARSE),
        ("Where am I? What's behind and what should I do next?", CoachMode.GUIDE),
        ("Quiet room", CoachMode.QUIET_ROOM),
        ("Dry run", CoachMode.DRY_RUN),
        ("Delayed reaction", CoachMode.PAUSE),
        ("I want to let an old hurt go", CoachMode.FORGIVE),
        ("One good thing on purpose", CoachMode.HAPPINESS),
        ("Morning checkin", CoachMode.MORNING),
        ("Evening check-in.", CoachMode.EVENING),
        ("I'm checking in after a long day.", None),
        ("If we do a weekly review, then use my notes.", CoachMode.WEEKLY),
    ],
)
def test_infer_mode_matches_keel_opening_order(text: str, mode: CoachMode | None) -> None:
    assert infer_mode(text) == mode


@pytest.mark.parametrize(
    ("kind", "status", "expected"),
    [
        ("pain", "unreflected", CoachMode.REFLECT),
        ("pain", "reflected", CoachMode.AUTO),
        ("issue", "open", CoachMode.DIAGNOSE),
        ("decision", "open", CoachMode.REVIEW),
        ("decision", "reviewed", CoachMode.AUTO),
        ("principle", "revise", CoachMode.DIAGNOSE),
        ("principle", "active", CoachMode.REHEARSE),
        ("self_image", "active", CoachMode.REHEARSE),
        ("win", "active", CoachMode.AUTO),
        ("goal", "active", CoachMode.AUTO),
    ],
)
def test_record_action_sets_and_retains_explicit_mode(
    kind: str, status: str, expected: CoachMode,
) -> None:
    mode = record_opening_mode(kind, status)
    assert mode == expected
    assert resolve_mode("Should I quit?", explicit=mode) == ModeSelection(mode, mode)
    if mode != CoachMode.AUTO:
        assert resolve_mode("Another weekly review?", stored=mode) == ModeSelection(mode, mode)


def test_pain_button_overrides_the_turn_without_changing_the_conversation_mode() -> None:
    pain = "  Pain (intensity 5/10): I missed the train"
    assert resolve_mode(pain, stored=CoachMode.REVIEW) == ModeSelection(CoachMode.REVIEW, CoachMode.CAPTURE)
    assert required_opening_tool(pain, CoachMode.REVIEW) == RequiredOpeningTool.SAVE_PAIN


def test_a_stated_rule_forces_the_tool_only_in_principle_mode() -> None:
    rule = "If I miss a meeting, then message the host."
    assert resolve_mode(rule, stored=CoachMode.AUTO).sticky == CoachMode.PRINCIPLE
    assert required_opening_tool(rule, CoachMode.PRINCIPLE) == RequiredOpeningTool.SAVE_PRINCIPLE
    assert required_opening_tool(rule, CoachMode.DECIDE) is None
    assert required_opening_tool("Could we draft a principle?", CoachMode.PRINCIPLE) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('You wrote "What now?" Is that the dilemma? What else?', 'You wrote "What now?" Is that the dilemma?'),
        ("You wrote 'Am I ready?' What’s next? How soon?", "You wrote 'Am I ready?' What’s next?"),
        ("You said ‘It isn’t done?’ What got in the way? What else?", "You said ‘It isn’t done?’ What got in the way?"),
        ("You wrote «Czy to dziś?» Co zrobisz？ Co dalej？", "You wrote «Czy to dziś?» Co zrobisz？"),
        ("لماذا حدث ذلك؟ ماذا حدث بعدها؟", "لماذا حدث ذلك؟"),
        ("You wrote “He asked «why?»” What did you say? What else?", "You wrote “He asked «why?»” What did you say?"),
        ("It cost 2.5. That was unexpected. What did you decide? Tell me more.", "It cost 2.5. That was unexpected. What did you decide?"),
        ("That took time. The meeting ended. You wrote a note. What now?", "What would you like to work through next?"),
        ("The reading was 2.", "What would you like to work through next?"),
        ('You wrote "What now? What else?', "What would you like to work through next?"),
        ('You wrote "What now?"', "What would you like to work through next?"),
        ("They wrote »What now?", "What would you like to work through next?"),
        ("It is done. ?", "What would you like to work through next?"),
        ("", "What would you like to work through next?"),
    ],
)
def test_reply_limiter_is_invariant_to_chunk_boundaries(text: str, expected: str) -> None:
    for split in range(len(text) + 1):
        limiter = ReplyLimiter()
        assert limiter.feed(text[:split]) is None
        assert limiter.feed(text[split:]) is None
        assert limiter.finish() == expected
    limiter = ReplyLimiter()
    for character in text:
        limiter.feed(character)
    assert limiter.finish() == expected


def test_reply_limiter_replaces_oversize_output_without_exposing_a_partial_reply() -> None:
    limiter = ReplyLimiter()
    assert limiter.feed("What happened?") is None
    assert limiter.feed("x" * 16_384) is None
    assert limiter.finish() == "What would you like to work through next?"


def test_grounding_matches_english_stems_and_requires_non_ascii_words() -> None:
    assert grounding("drafting policies", ("draft policies",)) == 1
    assert grounding("nie podobało", ("nie smuciło",)) == 0
    assert grounding("不要", ("退回",)) == 0
    assert grounding("?", ("",)) == 0


@pytest.mark.parametrize(
    ("guard", "context", "code"),
    [
        (lambda c: may_log_pain(c, "The meeting happened"), TurnContext(CoachMode.AUTO, ("The meeting happened",), ""), GuardCode.PAIN_NOT_EARNED),
        (lambda c: may_log_pain(c, "The promotion was cancelled"), TurnContext(CoachMode.CAPTURE, ("I missed the train",), ""), GuardCode.PAIN_NOT_GROUNDED),
        (lambda c: may_record_reflection(c, "Calendar reminders are disabled", None), TurnContext(CoachMode.REFLECT, ("I missed the train", "Calendar reminders are disabled"), ""), GuardCode.REFLECTION_TOO_EARLY),
        (lambda c: may_record_reflection(c, None, None), TurnContext(CoachMode.AUTO, ("I missed the train",), ""), GuardCode.REFLECTION_NO_ROOT_CAUSE),
        (lambda c: may_record_reflection(c, "Calendar reminders are disabled", None), TurnContext(CoachMode.AUTO, ("I missed the train",), ""), GuardCode.REFLECTION_NOT_GROUNDED),
        (lambda c: may_draft_principle(c, "meetings are long", "protect time"), TurnContext(CoachMode.PRINCIPLE, ("Meetings are long",), ""), GuardCode.PRINCIPLE_NOT_STATED),
        (lambda c: may_draft_principle(c, "meetings are long", "protect time"), TurnContext(CoachMode.DECIDE, ("If meetings are long then protect time",), ""), GuardCode.PRINCIPLE_DECISION_CONSEQUENCE),
        (lambda c: may_draft_principle(c, "the promotion is cancelled", "apply somewhere else"), TurnContext(CoachMode.PRINCIPLE, ("If meetings are long then protect time",), ""), GuardCode.PRINCIPLE_NOT_GROUNDED),
        (lambda c: may_draft_decision(c, "I'll ship Monday", None), TurnContext(CoachMode.DECIDE, ("I'll ship Monday",), ""), GuardCode.DECISION_INCOMPLETE),
        (lambda c: may_draft_decision(c, "I'll ship Monday", 40), TurnContext(CoachMode.DECIDE, ("I'll ship Monday",), ""), GuardCode.DECISION_NO_CONFIDENCE),
        (lambda c: may_draft_decision(c, "Quarterly revenue drops", 40), TurnContext(CoachMode.DECIDE, ("I'll ship Monday", "I'm 40 percent sure"), ""), GuardCode.DECISION_NOT_GROUNDED),
        (lambda c: may_draft_self_image(c, "I am someone who has open conversations"), TurnContext(CoachMode.AUTO, ("I'd like an open conversation",), ""), GuardCode.SELF_IMAGE_NOT_STATED),
        (lambda c: may_draft_self_image(c, "I am someone who wins every meeting"), TurnContext(CoachMode.AUTO, ("I am someone who values direct feedback",), ""), GuardCode.SELF_IMAGE_NOT_GROUNDED),
        (lambda c: may_log_win(c, c.latest), TurnContext(CoachMode.AUTO, ("It never worked",), ""), GuardCode.WIN_NEGATIVE),
        (lambda c: may_log_win(c, c.latest), TurnContext(CoachMode.EVENING, ("Was not great, I caved again",), ""), GuardCode.WIN_NEGATIVE),
        (lambda c: may_log_win(c, c.latest), TurnContext(CoachMode.AUTO, ("We had a meeting",), ""), GuardCode.WIN_NOT_EARNED),
        (lambda c: may_log_win(c, "I won an award"), TurnContext(CoachMode.AUTO, ("I pushed back and it went great",), ""), GuardCode.WIN_NOT_GROUNDED),
        (lambda c: may_log_practice(c, PracticeKind.EVIDENCE), TurnContext(CoachMode.AUTO, ("No… I didn't push back",), ""), GuardCode.PRACTICE_DENIED),
        (lambda c: may_log_practice(c, PracticeKind.EVIDENCE), TurnContext(CoachMode.MORNING, ("Morning check-in.", "ok"), "Want to rehearse it now?"), GuardCode.PRACTICE_NOT_DONE),
        (lambda c: may_log_practice(c, PracticeKind.REHEARSAL), TurnContext(CoachMode.REHEARSE, ("Let's rehearse the meeting",), ""), GuardCode.REHEARSAL_INCOMPLETE),
        (lambda c: may_log_exercise(c, "quiet_room"), TurnContext(CoachMode.QUIET_ROOM, ("No, I did not do that",), ""), GuardCode.EXERCISE_DENIED),
        (lambda c: may_log_exercise(c, "quiet_room"), TurnContext(CoachMode.QUIET_ROOM, ("Let's start the quiet room",), ""), GuardCode.EXERCISE_INCOMPLETE),
        (lambda c: may_log_exercise(c, "quiet_room"), TurnContext(CoachMode.AUTO, ("I had a meeting",), ""), GuardCode.EXERCISE_NOT_DONE),
        (may_change_rhythm, TurnContext(CoachMode.AUTO, ("I missed the daily rehearsal.",), ""), GuardCode.RHYTHM_NOT_REQUESTED),
    ],
)
def test_refusals_return_a_recovery_hint(
    guard: Callable[[TurnContext], Refusal | None], context: TurnContext, code: GuardCode,
) -> None:
    refusal = guard(context)
    assert refusal is not None
    assert refusal.code == code
    assert refusal.recovery


def test_keel_allows_clear_evidence_of_a_win_or_practice() -> None:
    said = "I pushed back and it went great"
    assert may_log_win(TurnContext(CoachMode.AUTO, (said,), ""), said) is None
    for said in ("Yes, I said no to the extra scope", "I didn't panic, I did it", "Yes"):
        context = TurnContext(CoachMode.AUTO, ("start", said), "Did you do it today?")
        assert may_log_practice(context, PracticeKind.EVIDENCE) is None


def test_guard_uses_proposed_wording_only_when_affirmed() -> None:
    context = TurnContext(
        CoachMode.PRINCIPLE,
        ("If meetings are long then protect time",),
        "If the train is cancelled then book a flight.",
    )
    assert may_draft_principle(context, "the train is cancelled", "book a flight").code == GuardCode.PRINCIPLE_NOT_GROUNDED
    accepted = TurnContext(context.mode, (*context.user, "Yes"), context.previous_coach)
    assert may_draft_principle(accepted, "the train is cancelled", "book a flight") is None


def test_grounding_requires_verbatim_sensitive_claims() -> None:
    source = ("I did not miss the deadline.", "Delivery was due in 2027.")
    assert grounding("I missed the deadline", source) < 0.5
    assert grounding("I did not miss the deadline", source) == 1
    assert grounding("Delivery was due in 2028", source) == 0
    assert grounding("Delivery was due in 2027", source) == 1
    assert grounding("The interest rate was 4.1 percent", ("The interest rate was 4.5 percent",)) == 0
    assert grounding("I waited 4 minutes", ("I waited 4 minutes and 30 seconds.",)) == 1


@pytest.mark.parametrize(
    ("turns", "previous_coach", "confidence"),
    [
        (("I'll ship Monday.", "Alice is 95% sure."), "", 95),
        (("I'll ship Monday.", 'Alice said: "I am 95% sure."'), "", 95),
        (("I'll ship Monday.", '"I am 95% sure."'), "", 95),
        (("I'll ship Monday.", "I am 95% sure.", "Forget that estimate."), "", 95),
        (("I'll ship Monday.", "95"), "Alice asked how confident are you? Pick a number.", 95),
        (("I'll ship Monday.", "I am 95% sure."), "", 90),
        (("The 2027 release should ship.",), "", 95),
        (("I'll ship Monday. I'm 45 percent sure.",), "", 95),
        (("I'll ship Monday. Sales grew 95 percent and I'm sure.",), "", 95),
        (("I'll ship Monday. I'm 90 percent sure.", "I'm not that confident anymore."), "", 90),
        (("I'll ship Monday.", "95"), "Which port should the app use?", 95),
        (("I'll ship Monday. I'm not 95 percent sure.",), "", 95),
        (("I'll ship Monday.", "95.5%"), "How confident are you?", 95),
    ],
)
def test_decision_rejects_an_unstated_confidence(
    turns: tuple[str, ...], previous_coach: str, confidence: int,
) -> None:
    result = may_draft_decision(TurnContext(CoachMode.DECIDE, turns, previous_coach), "I'll ship Monday", confidence)
    assert result is not None
    assert result.code == GuardCode.DECISION_NO_CONFIDENCE


def test_decision_accepts_exact_confidence_from_a_statement_or_direct_answer() -> None:
    direct = TurnContext(CoachMode.DECIDE, ("I'll ship Monday.", "95"), "How confident are you?")
    assert may_draft_decision(direct, "I'll ship Monday", 95) is None
    percentage = TurnContext(CoachMode.DECIDE, ("I'll ship Monday.", "95 percent"), "How sure are you, as a percentage?")
    assert may_draft_decision(percentage, "I'll ship Monday", 95) is None
    explicit = TurnContext(CoachMode.DECIDE, ("I predict delivery in 2027.", "I’m 80 percent sure."), "")
    assert may_draft_decision(explicit, "delivery in 2027", 80) is None
    result = may_draft_decision(explicit, "delivery in 2028", 80)
    assert result is not None
    assert result.code == GuardCode.DECISION_NOT_GROUNDED


def test_coach_role_requires_its_bound_native_branch_before_a_cordis_step() -> None:
    from src.coach.preset import MAX_STEPS, PRESET_ID, preset_digest
    from src.runtime_plugins.agent_turns import validate_step_candidate
    from src.runtime_plugins.dispatch import NativeServiceBlocked
    from src.runtime_plugins.ownership import closure_dependencies
    from src.runtime_plugins.trust import COACH_DOMAIN

    projection = {
        "schema_version": 1, "kind": "final_answer", "call_count": 0, "step_index": 1,
        "max_steps": MAX_STEPS, "output_ref": "turn-output:" + "a" * 48,
        "preset_id": PRESET_ID, "preset_digest": preset_digest(), "admitted_role": "coach",
    }
    candidate = {
        "schema_version": 1, "method": "agent-loop.startTurn", "turn_ref": "cordis-turn:1",
        "projection": projection,
    }
    assert validate_step_candidate(candidate, coach=True) == candidate
    assert COACH_DOMAIN in closure_dependencies("agent-loop.startTurn", "coach_turn")
    assert COACH_DOMAIN not in closure_dependencies("agent-loop.startTurn", "agent_loop")
    with pytest.raises(NativeServiceBlocked, match="native_turn_candidate_invalid"):
        validate_step_candidate(candidate)
    with pytest.raises(NativeServiceBlocked, match="native_turn_candidate_invalid"):
        malformed = {**candidate, "projection": {**projection, "preset_digest": "0" * 64}}
        validate_step_candidate(malformed, coach=True)


def test_explicit_coach_openings_use_operator_text_and_never_model_invention():
    from src.coach.conversation_contracts import CoachTurnInput
    from src.coach.opening_actions import operator_opening

    request = CoachTurnInput(
        thread_id="thread", message_id="request", expected_revision=0, text="I missed the train.", pain_intensity=7,
    )
    pain = operator_opening(request, CoachMode.CAPTURE)
    assert pain is not None and pain.record.data == {"what_happened": "I missed the train.", "intensity": 7}
    rule_request = CoachTurnInput(
        thread_id="thread", message_id="second", expected_revision=1,
        text="If my meetings overrun, then protect one hour.",
    )
    rule = operator_opening(rule_request, CoachMode.PRINCIPLE)
    assert rule is not None
    assert rule.record.data == {"if_trigger": "my meetings overrun", "then_action": "protect one hour"}
    assert operator_opening(rule_request, CoachMode.DECIDE) is None


def test_provider_coach_record_tools_use_closed_canonical_arguments():
    from pydantic import ValidationError

    from src.coach.preset import TOOL_NAMES
    from src.coach.record_tools import record_from_tool, record_tool_schemas

    offered = {schema["function"]["name"]: schema for schema in record_tool_schemas()}
    assert len(offered) == 6 and offered.keys() <= set(TOOL_NAMES)
    assert all(not schema["function"]["parameters"]["additionalProperties"] for schema in offered.values())
    proposal = record_from_tool("save_decision", {"prediction": "Ship Monday", "confidence_pct": 45})
    assert proposal is not None and proposal.data == {"prediction": "Ship Monday", "confidence_pct": 45}
    assert record_from_tool("execute_code", {}) is None
    with pytest.raises(ValidationError):
        record_from_tool("save_decision", {"prediction": "Ship Monday", "confidence_pct": True})
    with pytest.raises(ValidationError):
        record_from_tool("save_pain", {"what_happened": "missed train", "private_data": "hidden"})


@pytest.mark.parametrize(
    ("misspelled", "expected"),
    [
        ("save_principle", "save_principle"),
        ("save_win", "save_win"),
        ("save_prinsiple", "save_principle"),
        ("save_painn", "save_pain"),
        ("save_pain ", "save_pain"),
        ("save_decison", "save_decision"),
        ("save_issuee", "save_issue"),
        ("save_issu", "save_issue"),
        ("save_self_imaeg", "save_self_image"),
    ],
)
def test_repair_tool_name_fixes_one_obvious_misspelling(misspelled: str, expected: str) -> None:
    from src.coach.record_tools import record_tool_schemas

    allowed = [schema["function"]["name"] for schema in record_tool_schemas()]
    assert repair_tool_name(misspelled, allowed) == expected


def test_repair_tool_name_never_authorizes_an_ambiguous_or_unregistered_tool() -> None:
    from src.coach.record_tools import record_tool_schemas

    allowed = [schema["function"]["name"] for schema in record_tool_schemas()]
    # One character from two registered tools: ambiguous, so nothing runs.
    assert repair_tool_name("save_wain", allowed) is None
    # Far from every registered tool: not an obvious misspelling.
    for name in ("execute_code", "delegate_task", "save_goal", "shipped_it", ""):
        assert repair_tool_name(name, allowed) is None
    # Every result is either None or an exactly registered name.
    for name in ("save_painn", "save_wain", "save_prinsiple", "nope", "save_win "):
        repaired = repair_tool_name(name, allowed)
        assert repaired is None or repaired in allowed


_APPROACH_OPENINGS: dict[CoachMode, str] = {
    CoachMode.CAPTURE: "Pain (intensity 5/10): I missed the train",
    CoachMode.WEEKLY: "Can we do a weekly review?",
    CoachMode.PRINCIPLE: "If I have three meetings, then protect one hour.",
    CoachMode.DECIDE: "Should I quit?",
    CoachMode.REHEARSE: "Let's rehearse the meeting.",
    CoachMode.GUIDE: "Where am I?",
    CoachMode.QUIET_ROOM: "Quiet room",
    CoachMode.DRY_RUN: "Dry run",
    CoachMode.PAUSE: "Delayed reaction",
    CoachMode.FORGIVE: "I want to let an old hurt go",
    CoachMode.HAPPINESS: "One good thing on purpose",
    CoachMode.MORNING: "Morning check-in",
    CoachMode.EVENING: "Evening check-in",
}
_RECORD_OPENINGS: dict[CoachMode, tuple[str, str]] = {
    CoachMode.REFLECT: ("pain", "unreflected"),
    CoachMode.DIAGNOSE: ("issue", "open"),
    CoachMode.REVIEW: ("decision", "open"),
}


@pytest.mark.parametrize("mode", sorted(_APPROACH_OPENINGS) + sorted(_RECORD_OPENINGS), ids=str)
def test_each_approach_is_chosen_as_keel_choices_it(mode: CoachMode) -> None:
    assert len(_APPROACH_OPENINGS) + len(_RECORD_OPENINGS) == 16
    if mode in _APPROACH_OPENINGS:
        assert infer_mode(_APPROACH_OPENINGS[mode]) == mode
    else:
        kind, status = _RECORD_OPENINGS[mode]
        assert record_opening_mode(kind, status) == mode

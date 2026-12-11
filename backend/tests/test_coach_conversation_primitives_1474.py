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
        ("You wrote «Czy to dziś?» Co zrobisz？ Co dalej？", "You wrote «Czy to dziś?» Co zrobisz？"),
        ("لماذا حدث ذلك؟ ماذا حدث بعدها؟", "لماذا حدث ذلك؟"),
        ("You wrote “He asked «why?»” What did you say? What else?", "You wrote “He asked «why?»” What did you say?"),
        ("It cost 2.5. That was unexpected. What did you decide? Tell me more.", "It cost 2.5. That was unexpected. What did you decide?"),
        ("That took time. The meeting ended. You wrote a note. What now?", "That took time. The meeting ended. You wrote a note."),
        ("The reading was 2.", "The reading was 2."),
    ],
)
def test_reply_limiter_is_invariant_to_chunk_boundaries(text: str, expected: str) -> None:
    for split in range(len(text) + 1):
        limiter = ReplyLimiter()
        actual = limiter.feed(text[:split]) + limiter.feed(text[split:]) + limiter.finish()
        assert actual == expected
    limiter = ReplyLimiter()
    assert "".join(map(limiter.feed, text)) + limiter.finish() == expected


def test_grounding_matches_english_stems_and_requires_non_ascii_words() -> None:
    assert grounding("drafting policies", ("draft policies",)) == 1
    assert grounding("nie podobało", ("nie smuciło",)) == 0
    assert grounding("不要", ("退回",)) == 0
    assert grounding("?", ("",)) == 1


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
        (lambda c: may_draft_decision(c, "Quarterly revenue drops", 40), TurnContext(CoachMode.DECIDE, ("I'm 40 percent sure I'll ship Monday",), ""), GuardCode.DECISION_NOT_GROUNDED),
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

"""Pure Coach safeguards for saving statements from the current conversation."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Final

from src.coach.conversation_modes import CoachMode, IF_THEN, PAIN_TAG


@dataclass(frozen=True)
class TurnContext:
    mode: CoachMode
    user: tuple[str, ...]
    previous_coach: str

    @property
    def latest(self) -> str:
        return self.user[-1] if self.user else ""

    @property
    def affirmed(self) -> bool:
        return bool(_YES.match(self.latest.strip().translate(_APOSTROPHE)))


class GuardCode(StrEnum):
    PAIN_NOT_EARNED = "pain_not_earned"
    PAIN_NOT_GROUNDED = "pain_not_grounded"
    REFLECTION_TOO_EARLY = "reflection_too_early"
    REFLECTION_NO_ROOT_CAUSE = "reflection_no_root_cause"
    REFLECTION_NOT_GROUNDED = "reflection_not_grounded"
    PRINCIPLE_NOT_STATED = "principle_not_stated"
    PRINCIPLE_DECISION_CONSEQUENCE = "principle_decision_consequence"
    PRINCIPLE_NOT_GROUNDED = "principle_not_grounded"
    DECISION_INCOMPLETE = "decision_incomplete"
    DECISION_NO_CONFIDENCE = "decision_no_confidence"
    DECISION_NOT_GROUNDED = "decision_not_grounded"
    SELF_IMAGE_NOT_STATED = "self_image_not_stated"
    SELF_IMAGE_NOT_GROUNDED = "self_image_not_grounded"
    WIN_NEGATIVE = "win_negative"
    WIN_NOT_EARNED = "win_not_earned"
    WIN_NOT_GROUNDED = "win_not_grounded"
    REHEARSAL_INCOMPLETE = "rehearsal_incomplete"
    PRACTICE_DENIED = "practice_denied"
    PRACTICE_NOT_DONE = "practice_not_done"
    EXERCISE_DENIED = "exercise_denied"
    EXERCISE_INCOMPLETE = "exercise_incomplete"
    EXERCISE_NOT_DONE = "exercise_not_done"
    RHYTHM_NOT_REQUESTED = "rhythm_not_requested"


@dataclass(frozen=True)
class Refusal:
    code: GuardCode
    recovery: str


_YES: Final = re.compile(
    r"^(yes|yeah|yep|yup|sure|ok|okay|please|do it|go ahead|let's|log it|save it|"
    r"that's it|that's right|exactly|sounds right|keep it)\b",
    re.IGNORECASE | re.ASCII,
)
_PAIN_WORDS: Final = re.compile(
    r"\b(frustrat|annoy|angry|furious|upset|stress|hurt|missed|failed|embarrass|argument|"
    r"fight|snapped|ashamed|anxious|overwhelm|disappoint|awful|terrible|screwed up|messed up|"
    r"dread|humiliat|gutted|stung|sting)",
    re.IGNORECASE | re.ASCII,
)
_ASKS_TO_LOG: Final = re.compile(
    r"\b(log|save|record|capture|write down|note)\b[^.?!]*\b(it|this|that|pain)\b|\bpain button\b",
    re.IGNORECASE | re.ASCII,
)
_RULE_ALT: Final = re.compile(
    r"^(?:when|whenever|next time|if)\s+(.+?),\s*(?:then\s+)?"
    r"(?:i(?:'ll| will| should| need to| must)\s+)?(.+?)\.?$",
    re.IGNORECASE,
)
_RULE_LOOSE: Final = re.compile(
    r"\b(when|whenever|next time|every time|from now on|before i|after i)\b[^.?!]*"
    r"\b(i'll|i will|i should|i need to|i must|i'm going to|always|never)\b",
    re.IGNORECASE | re.ASCII,
)
_SELF_IMAGE: Final = re.compile(
    r"\b(i am|i'm|i want to be|i'd like to be|i'm becoming|i am becoming)\s+"
    r"(someone|somebody|a person|the (kind|sort|type) of person)\b",
    re.IGNORECASE,
)
_WIN_WORDS: Final = re.compile(
    r"\b(went well|proud|finally|nailed|managed to|pulled (it )?off|worked|it helped|"
    r"felt (good|great|right|strong|calm)|great|good day|win|won|did it|stood my ground|"
    r"held (the line|firm)|kept my word|pushed back)\b",
    re.IGNORECASE | re.ASCII,
)
_WENT_BADLY: Final = re.compile(
    r"\b(not|never|didn'?t|wasn'?t|isn'?t|hardly)\s+(\w+\s+)?"
    r"(great|good|well|work(ed|s)?|go(ne)? well|help(ed)?)\b|"
    r"\b(caved|failed|gave in|blew it|messed (it )?up|fell apart)\b",
    re.IGNORECASE | re.ASCII,
)
_DID_NOT: Final = re.compile(
    r"^\W*(no|nope|not really|not yet)\b|"
    r"\b(didn'?t|did not|couldn'?t|could not|forgot to|never)\b",
    re.IGNORECASE | re.ASCII,
)
_WORD: Final = re.compile(r"[^\W_]+(?:'[^\W_]+)*", re.UNICODE)
_ENGLISH_ENDING: Final = re.compile(r"(ing|ed|es|s)$")
_APOSTROPHE: Final = str.maketrans({"’": "'", "‘": "'"})


def _words(text: str) -> Iterable[str]:
    for word in _WORD.findall(text.lower().translate(_APOSTROPHE)):
        if not word.isascii():
            # Do not let unsupported writing systems count as no evidence.
            yield word
        elif len(word) >= 4:
            yield _ENGLISH_ENDING.sub("", word.replace("'", ""))


_NEGATION: Final = re.compile(
    r"\b(?:no|not|never|neither|nor|cannot|without|[\w]+n't)\b",
    re.IGNORECASE,
)
_NUMBER: Final = re.compile(r"(?<![\d.,])[+-]?\d+(?:[.,]\d+)*(?![\d.,]\d)")
_SIGNIFICANT_TOKEN: Final = re.compile(r"[^\W_]+(?:'[^\W_]+)*|[.,+\-%]", re.UNICODE)


def _literal_tokens(text: str) -> tuple[str, ...]:
    return tuple(_SIGNIFICANT_TOKEN.findall(text.lower().translate(_APOSTROPHE)))


def _sensitive_terms(text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    text = text.lower().translate(_APOSTROPHE)
    return tuple(_NUMBER.findall(text)), tuple(_NEGATION.findall(text))


def grounding(text: str, sources: Iterable[str]) -> float:
    """Compare wording conservatively when numeric claims or negation occur.

    Ordinary English wording can overlap. An assertion involving quantities or
    negation needs one literal source with the same modifiers, so unrelated
    turns and negated phrases cannot be combined into affirmative evidence.
    """
    wanted = tuple(_words(text))
    literal = _literal_tokens(text)
    if not literal or not any(token[0].isalnum() for token in literal):
        return 0.0
    numbers, negations = _sensitive_terms(text)
    ordinary = set()
    for source in sources:
        source_numbers, source_negations = _sensitive_terms(source)
        if numbers or negations or source_negations:
            if set(numbers).issubset(source_numbers) and source_negations == negations:
                tokens = _literal_tokens(source)
                if any(tokens[index:index + len(literal)] == literal for index in range(len(tokens))):
                    return 1.0
        else:
            ordinary.update(_words(source))
            if not wanted and literal == _literal_tokens(source):
                return 1.0
    return sum(word in ordinary for word in wanted) / len(wanted) if wanted else 0.0


_PERCENTAGE: Final = r"(?<![\d.,+-])([0-9]{1,3})\s*(?:%|percent\b|per cent\b)(?!\d)"
_MARKED_CONFIDENCE: Final = re.compile(
    rf"{_PERCENTAGE}\s+(?:confident|sure|certain)\b|"
    rf"\b(?:confidence|confident|sure|certain)(?:\s+(?:is|of|at))?\s*[:(]?\s*{_PERCENTAGE}",
    re.IGNORECASE,
)
_CONFIDENCE_CONTEXT: Final = re.compile(r"\b(?:confidence|confident|sure|certain)\b", re.IGNORECASE)
_CONFIDENCE_QUESTION: Final = re.compile(r"\bhow (?:confident|sure|certain)\b|\bconfidence (?:as|in)\b", re.IGNORECASE)
_CONFIDENCE_ANSWER: Final = re.compile(r"\s*([0-9]{1,3})\s*(?:%|percent|per cent)?[.!]?\s*", re.IGNORECASE)


def _stated_confidence(context: TurnContext) -> int | None:
    if _CONFIDENCE_QUESTION.search(context.previous_coach):
        answer = _CONFIDENCE_ANSWER.fullmatch(context.latest)
        if answer:
            return int(answer[1])
    for turn in reversed(context.user):
        if not _CONFIDENCE_CONTEXT.search(turn):
            continue
        values = [first or second for first, second in _MARKED_CONFIDENCE.findall(turn)]
        if len(values) != 1 or _NEGATION.search(turn.lower().translate(_APOSTROPHE)):
            return None
        return int(values[0])
    return None


def may_log_pain(context: TurnContext, what_happened: str) -> Refusal | None:
    said = context.latest.translate(_APOSTROPHE)
    coach = context.previous_coach
    earned = (
        context.mode == CoachMode.CAPTURE
        or any(PAIN_TAG.match(turn) for turn in context.user[-2:])
        or _PAIN_WORDS.search(said)
        or _ASKS_TO_LOG.search(said)
        or (context.affirmed and re.search(r"\b(log|save|capture|record|pain)\b", coach, re.I))
        or (re.search(r"\bwhat happened\b", coach, re.I) and len(said.split()) >= 4)
    )
    if not earned:
        return Refusal(GuardCode.PAIN_NOT_EARNED, "Ask what part of this hurt or whether they want to log it.")
    if grounding(what_happened, context.user) < 0.5:
        return Refusal(GuardCode.PAIN_NOT_GROUNDED, "Use what happened in their own words, or ask what happened.")
    return None


def may_record_reflection(
    context: TurnContext, root_cause: str | None, reflection: str | None,
) -> Refusal | None:
    answers = max(0, len(context.user) - 1)
    if context.mode == CoachMode.REFLECT and answers < 3:
        return Refusal(
            GuardCode.REFLECTION_TOO_EARLY,
            f"They have answered {answers} why questions. Ask one more about the habit or setup underneath.",
        )
    if not root_cause or not root_cause.strip():
        return Refusal(GuardCode.REFLECTION_NO_ROOT_CAUSE, "Ask why until they name a habit, skill gap or setup they can change.")
    if grounding(root_cause, context.user) < 0.5 or (
        reflection and grounding(reflection, context.user) < 0.4
    ):
        return Refusal(GuardCode.REFLECTION_NOT_GROUNDED, "Use their own cause and reflection, or ask one more why question.")
    return None


def _states_rule(turn: str) -> bool:
    text = turn.strip().translate(_APOSTROPHE)
    return bool(
        IF_THEN.match(text) or _RULE_ALT.match(text) or _RULE_LOOSE.search(text)
        or re.search(r"\bif\b[^.?!]*\bthen\b", text, re.I)
    )


def may_draft_principle(context: TurnContext, if_trigger: str, then_action: str) -> Refusal | None:
    coach = context.previous_coach
    stated = any(_states_rule(turn) for turn in context.user)
    agreed = context.affirmed and "___" not in coach and re.search(r"\bif\b[^?!]*\bthen\b", coach, re.I)
    if not stated and not agreed:
        return Refusal(GuardCode.PRINCIPLE_NOT_STATED, "Ask how they would put the lesson in their own if-then rule.")
    if context.mode == CoachMode.DECIDE and "___" not in coach and not re.search(
        r"\b(principle|rule)\b", f"{context.latest} {coach}", re.I,
    ):
        return Refusal(GuardCode.PRINCIPLE_DECISION_CONSEQUENCE, "Carry on with the decision. The if-then statement describes a consequence.")
    sources = (*context.user, coach) if agreed else context.user
    if grounding(f"{if_trigger} {then_action}", sources) < 0.5:
        return Refusal(GuardCode.PRINCIPLE_NOT_GROUNDED, "Use the wording they supplied or affirmed.")
    return None


def may_draft_decision(
    context: TurnContext, prediction: str | None, confidence_pct: int | None,
) -> Refusal | None:
    missing = []
    if not prediction or not prediction.strip():
        missing.append("what they predict will be true and by when")
    if confidence_pct is None:
        missing.append("how confident they are as a percentage")
    if missing:
        return Refusal(GuardCode.DECISION_INCOMPLETE, f"Ask one question about {' and '.join(missing)}.")
    if type(confidence_pct) is not int or not 0 <= confidence_pct <= 100 or _stated_confidence(context) != confidence_pct:
        return Refusal(GuardCode.DECISION_NO_CONFIDENCE, "Ask for the exact confidence percentage they want recorded.")
    if grounding(prediction or "", context.user) < 0.4:
        return Refusal(GuardCode.DECISION_NOT_GROUNDED, "Ask for their own prediction or use the wording they supplied.")
    return None


def may_draft_self_image(context: TurnContext, statement: str) -> Refusal | None:
    coach = context.previous_coach.translate(_APOSTROPHE)
    stated = any(_SELF_IMAGE.search(turn.translate(_APOSTROPHE)) for turn in context.user)
    agreed = context.affirmed and "___" not in coach and _SELF_IMAGE.search(coach)
    if not stated and not agreed:
        return Refusal(GuardCode.SELF_IMAGE_NOT_STATED, "Ask how they would finish 'I am someone who ___'.")
    sources = (*context.user, coach) if agreed else context.user
    if grounding(statement, sources) < 0.5:
        return Refusal(GuardCode.SELF_IMAGE_NOT_GROUNDED, "Use the statement they supplied or affirmed.")
    return None


def may_log_win(context: TurnContext, what_happened: str) -> Refusal | None:
    said = context.latest.translate(_APOSTROPHE)
    if _WENT_BADLY.search(said):
        return Refusal(GuardCode.WIN_NEGATIVE, "Ask what stung or whether they want to log a pain.")
    earned = (
        context.mode == CoachMode.EVENING
        or _WIN_WORDS.search(said)
        or _ASKS_TO_LOG.search(said)
        or (context.affirmed and re.search(r"\b(win|success|went well|keep (it|that))\b", context.previous_coach, re.I))
    )
    if not earned:
        return Refusal(GuardCode.WIN_NOT_EARNED, "Ask how it went or whether they want to keep it as a win.")
    if grounding(what_happened, context.user) < 0.5:
        return Refusal(GuardCode.WIN_NOT_GROUNDED, "Use their words about what went well.")
    return None


class PracticeKind(StrEnum):
    REHEARSAL = "rehearsal"
    EVIDENCE = "evidence"


def _denied_completion(said: str) -> bool:
    return bool(_DID_NOT.search(said) and not re.search(r"\bi did\b(?!\s+not\b)|\bdid it\b", said, re.I))


def may_log_practice(context: TurnContext, kind: PracticeKind) -> Refusal | None:
    if kind == PracticeKind.REHEARSAL:
        answers = sum(len(turn.split()) >= 4 for turn in context.user[1:])
        if answers < 2:
            return Refusal(GuardCode.REHEARSAL_INCOMPLETE, "Ask one question that moves the imagined scene forward.")
        return None
    if _denied_completion(context.latest.translate(_APOSTROPHE)):
        return Refusal(GuardCode.PRACTICE_DENIED, "Ask what got in the way without judging them.")
    asked_if_done = re.search(r"\b(did you|have you|were you able|did it|managed to)\b", context.previous_coach, re.I)
    lived = any(
        (asked_if_done and _YES.match(turn.strip().translate(_APOSTROPHE)))
        or _WIN_WORDS.search(turn)
        or re.search(r"\b(i did|did it|i managed|i held|i kept|i said|i stopped|i waited|i confirmed|i asked)\b", turn, re.I)
        for turn in context.user[-2:]
    )
    if not lived:
        return Refusal(GuardCode.PRACTICE_NOT_DONE, "Ask whether they actually did it.")
    return None


_DID_EXERCISE: Final = {
    CoachMode.QUIET_ROOM: re.compile(r"\b(quiet room|calm place|my (calm|quiet) (room|place)|sat quietly|meditat)", re.I),
    CoachMode.DRY_RUN: re.compile(r"\b(dry run|ran through|walked (myself )?through|rehears|practi[sc]ed (it|the)|pictured)", re.I),
    CoachMode.PAUSE: re.compile(r"\b(paused|i waited before|held back|held my tongue|didn'?t react|didn'?t snap|took a breath|counted to)", re.I),
    CoachMode.FORGIVE: re.compile(r"\b(forg[ia]ve|let (it|him|her|them|that) go|stopped holding|let go of)", re.I),
    CoachMode.HAPPINESS: re.compile(r"\b(enjoyed|appreciated|savou?red|one good thing|on purpose)", re.I),
}


def may_log_exercise(context: TurnContext, exercise: str) -> Refusal | None:
    said = context.latest.translate(_APOSTROPHE)
    if _denied_completion(said):
        return Refusal(GuardCode.EXERCISE_DENIED, "Ask what got in the way without judging them.")
    pattern = _DID_EXERCISE.get(exercise)
    if context.mode == exercise:
        if not any(len(turn.split()) >= 2 for turn in context.user[1:]):
            return Refusal(GuardCode.EXERCISE_INCOMPLETE, "Take the next step of the exercise with one question.")
        return None
    if pattern is None or not pattern.search(said):
        return Refusal(GuardCode.EXERCISE_NOT_DONE, "Ask whether they did that exercise.")
    return None


_ACTION: Final = re.compile(
    r"\b(make|set|change|switch|move|turn|stop|pause|skip|drop|cut|reduce|increase|bump|only|just|"
    r"no more|put|give me|i'?d like|let'?s have|can you|could you|please)\b",
    re.I,
)
_RHYTHM: Final = re.compile(
    r"\b(daily|every ?day|each day|weekly|a week|per week|times|twice|once|weekdays?|weekends?|"
    r"mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|sundays?|off|rest days?|"
    r"rhythm|schedule|how often)\b",
    re.I,
)
_REPORT: Final = re.compile(
    r"^\s*(i|i've|i have|we)\s+(did|done|rehearsed|went|had|was|kept|missed|skipped|forgot)\b|"
    r"^\s*(why|how come|what|when|which|is|are|do|does|did|am)\b",
    re.I,
)
_OFF_DAYS: Final = re.compile(
    r"\b(weekends?|weekdays?|mondays?|tuesdays?|wednesdays?|thursdays?|fridays?|saturdays?|"
    r"sundays?)\s+off\b|\boff on (weekends?|\w+days?)\b",
    re.I,
)


def may_change_rhythm(context: TurnContext) -> Refusal | None:
    said = context.latest.strip().translate(_APOSTROPHE)
    report = _REPORT.search(said)
    stop_one = (
        not report
        and re.search(r"\b(stop|drop|no more|pause|turn off|switch off)\b", said, re.I)
        and re.search(r"\b(quiet room|rehears\w*|check-?ins?|weekly review|dry runs?|self-image)\b", said, re.I)
    )
    asked = (
        _OFF_DAYS.search(said)
        or stop_one
        or (not report and _ACTION.search(said) and _RHYTHM.search(said))
        or (re.match(r"(can|could) you\b", said, re.I) and _RHYTHM.search(said))
    )
    agreed = context.affirmed and re.search(
        r"\b(shall i|should i|want me to|do you want me to|i can)\b[^?]*"
        r"\b(make|change|set|move|switch|turn|drop|stop)\b",
        context.previous_coach,
        re.I,
    )
    if not asked and not agreed:
        return Refusal(GuardCode.RHYTHM_NOT_REQUESTED, "Ask how often they want to do it before changing the rhythm.")
    return None

"""Exact operator-originated opening writes; no model proposal is accepted here."""

from dataclasses import dataclass

from src.coach.conversation_contracts import CoachTurnInput
from src.coach.conversation_modes import CoachMode, IF_THEN, PAIN_TAG
from src.coach.journal_contracts import RecordInput


@dataclass(frozen=True)
class OpeningAction:
    record: RecordInput
    reply: str


def operator_opening(request: CoachTurnInput, mode: CoachMode) -> OpeningAction | None:
    text = request.text.strip()
    tag = PAIN_TAG.match(text)
    intensity = request.pain_intensity
    if tag is not None:
        text = text[tag.end():].strip()
        if intensity is None and len(tag[1]) <= 2 and 1 <= int(tag[1]) <= 10:
            intensity = int(tag[1])
    if intensity is not None and text:
        return OpeningAction(
            RecordInput(
                type="pain", title=text[:2048], status="unreflected",
                data={"what_happened": text, "intensity": intensity},
            ),
            "What part of that stayed with you?",
        )
    if mode == CoachMode.PRINCIPLE and (rule := IF_THEN.fullmatch(text)):
        return OpeningAction(
            RecordInput(
                type="principle", title=text[:2048], status="active",
                data={"if_trigger": rule[1].strip(), "then_action": rule[2].strip()},
            ),
            "When could you try applying that rule?",
        )
    return None

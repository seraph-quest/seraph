"""Validate the complete bounded Coach reply before displaying or saving it."""

from typing import Final


_QUOTE_END: Final = {
    '"': '"',
    "'": "'",
    "‘": "’",
    "“": "”",
    "«": "»",
    "‹": "›",
    "「": "」",
    "『": "』",
    "„": "“",
    "《": "》",
}
_QUOTE_CLOSERS: Final = frozenset(_QUOTE_END.values()) - _QUOTE_END.keys()
_QUESTIONS: Final = frozenset("?？؟;")
_SENTENCE_ENDS: Final = frozenset(".!。！…") | _QUESTIONS
_FALLBACK: Final = "What would you like to work through next?"
_MAX_REPLY_CHARS: Final = 16_384


class ReplyLimiter:
    """Buffer text deltas until one complete reply has passed validation.

    Return the prefix ending in the first unquoted question, with at most two
    preceding sentences. Replace incomplete or invalid replies with a fixed
    question. Raw provider deltas are not suitable for display or persistence.
    """

    def __init__(self) -> None:
        self._deltas: list[str] = []
        self._size = 0

    def feed(self, text: str) -> None:
        if not text or self._size > _MAX_REPLY_CHARS:
            return
        self._size += len(text)
        if self._size > _MAX_REPLY_CHARS:
            self._deltas.clear()
        else:
            self._deltas.append(text)

    def finish(self) -> str:
        return _validated_question("".join(self._deltas).strip())


def _validated_question(text: str) -> str:
    quote_ends: list[str] = []
    sentences = 0
    in_delimiter = False
    sentence_has_content = False
    for index, character in enumerate(text):
        if character in {"'", "’"} and index > 0 and text[index - 1].isalnum():
            between_letters = index + 1 < len(text) and text[index + 1].isalnum()
            if between_letters or not quote_ends or character != quote_ends[-1]:
                continue
        if quote_ends and character == quote_ends[-1]:
            quote_ends.pop()
        elif character in _QUOTE_END:
            quote_ends.append(_QUOTE_END[character])
        elif character in _QUOTE_CLOSERS:
            break
        elif quote_ends:
            continue
        elif character in _QUESTIONS:
            if sentence_has_content:
                return text[:index + 1]
            break
        elif character in _SENTENCE_ENDS:
            if (
                character == "." and 0 < index < len(text) - 1
                and text[index - 1].isdecimal() and text[index + 1].isdecimal()
            ):
                continue
            if not in_delimiter:
                sentences += 1
                sentence_has_content = False
                in_delimiter = True
                if sentences == 3:
                    break
        elif character.isalnum():
            in_delimiter = False
            sentence_has_content = True
    return _FALLBACK

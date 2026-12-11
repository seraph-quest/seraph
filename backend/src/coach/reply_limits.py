"""Apply the Coach reply limit consistently across text-delta boundaries."""

from typing import Final


_QUOTE_END: Final = {
    '"': '"',
    "“": "”",
    "«": "»",
    "‹": "›",
    "「": "」",
    "『": "』",
    "„": "“",
    "《": "》",
}
_QUESTIONS: Final = frozenset("?？؟;")
_SENTENCE_ENDS: Final = frozenset(".!。！…") | _QUESTIONS


class ReplyLimiter:
    """Keep up to three sentences, stopping at the first unquoted question.

    Adjacent sentence marks count as one delimiter. An ASCII period between
    digits is a decimal separator. Text following a terminal delimiter is
    discarded, even if it arrives during a later step in the same reply.
    """

    def __init__(self) -> None:
        self._quote_ends: list[str] = []
        self._sentences = 0
        self._in_delimiter = False
        self._pending_delimiter: str | None = None
        self._previous = ""
        self._stopped = False

    def feed(self, text: str) -> str:
        kept: list[str] = []
        for character in text:
            if self._stopped:
                break
            if self._pending_delimiter is not None:
                kept.append(self._pending_delimiter)
                self._pending_delimiter = None
                if not character.isdecimal():
                    self._count_delimiter(".")
                    if self._stopped:
                        break
                self._previous = "."
            if self._quote_ends and character == self._quote_ends[-1]:
                self._quote_ends.pop()
            elif character in _QUOTE_END:
                self._quote_ends.append(_QUOTE_END[character])
            elif not self._quote_ends and character in _SENTENCE_ENDS:
                if character == "." and self._previous.isdecimal():
                    self._pending_delimiter = character
                    continue
                self._count_delimiter(character)
            else:
                self._in_delimiter = False
            kept.append(character)
            self._previous = character
        return "".join(kept)

    def finish(self) -> str:
        """Flush a period held across a chunk boundary for decimal detection."""
        pending = self._pending_delimiter or ""
        self._pending_delimiter = None
        if pending:
            self._count_delimiter(pending)
        return pending

    def _count_delimiter(self, character: str) -> None:
        if not self._in_delimiter:
            self._sentences += 1
            self._in_delimiter = True
        self._stopped = character in _QUESTIONS or self._sentences == 3

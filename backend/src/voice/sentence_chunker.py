"""Incremental Markdown-safe sentence chunking for streaming TTS synthesis."""
from __future__ import annotations

import re

_TITLE_ABBREVIATIONS = frozenset({"Mr", "Mrs", "Ms", "Dr", "Prof", "Sr", "Jr", "St"})
_LOWER_ABBREVIATIONS = frozenset({"vs", "etc", "eg", "ie", "e.g", "i.e", "v1", "v2", "v3", "no", "fig", "al"})
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_OPEN_FENCE_RE = re.compile(r"```[\s\S]*$", re.MULTILINE)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.MULTILINE)
_LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+", re.MULTILINE)
_EMPHASIS_RE = re.compile(r"[*_~]{1,3}([^*_~]+)[*_~]{1,3}")
_URL_RE = re.compile(r"https?://\S+")


def sanitize_for_speech(text: str) -> str:
    """Convert Markdown text into clean, natural prose for neural TTS."""
    if not text:
        return ""
    cleaned = _FENCED_CODE_RE.sub(" ", text)
    cleaned = _OPEN_FENCE_RE.sub(" ", cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _HEADING_RE.sub("", cleaned)
    cleaned = _LIST_MARKER_RE.sub("", cleaned)
    cleaned = _EMPHASIS_RE.sub(r"\1", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = re.sub(r"[#>*|`]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _is_sentence_boundary(text: str, idx: int) -> bool:
    """Return True if ``text[idx]`` terminates a speakable sentence."""
    ch = text[idx]
    if ch == "\n":
        return idx + 1 < len(text) and text[idx + 1] == "\n"
    if ch not in ".!?":
        return False
    # Decimal / version numbers like 3.14 or v1.0
    if ch == "." and idx > 0 and idx + 1 < len(text) and text[idx - 1].isdigit() and text[idx + 1].isdigit():
        return False
    # Must be followed by whitespace or end-of-string (ignoring closing quotes/parens)
    j = idx + 1
    while j < len(text) and text[j] in '"\')]':
        j += 1
    if j < len(text) and not text[j].isspace():
        return False
    if ch == ".":
        # Check preceding word against common abbreviations / initials
        start = idx - 1
        while start >= 0 and (text[start].isalpha() or text[start] == "."):
            start -= 1
        raw_word = text[start + 1:idx]
        if raw_word in _TITLE_ABBREVIATIONS or raw_word.lower() in _LOWER_ABBREVIATIONS or (len(raw_word) == 1 and raw_word.isalpha()):
            return False
    return True


def _split_long_clause(text: str, *, max_chars: int = 220) -> tuple[list[str], str]:
    """Break a long run without sentence punctuation at natural comma/colon pauses."""
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        split_at = -1
        for sep in ("; ", ": ", ", ", " — ", " - ", " "):
            pos = window.rfind(sep)
            if pos >= 40:
                split_at = pos + len(sep)
                break
        if split_at <= 0:
            split_at = max_chars
        head = sanitize_for_speech(remaining[:split_at])
        if head:
            chunks.append(head)
        remaining = remaining[split_at:].lstrip()
    return chunks, remaining


def extract_speakable_sentences(
    buffer: str,
    *,
    flush: bool = False,
    min_chars: int = 18,
    max_clause_chars: int = 220,
) -> tuple[list[str], str]:
    """Extract ready-to-speak clean sentences from a streaming buffer.

    Returns ``(sentences, remaining_buffer)``. When ``flush=True``, any tail
    content is sanitized and emitted too.
    """
    if not buffer:
        return [], ""

    # Hold back partial fenced code blocks so code isn't spoken mid-fence.
    if not flush and buffer.count("```") % 2 == 1:
        fence_idx = buffer.rfind("```")
        prefix = buffer[:fence_idx]
        tail_fence = buffer[fence_idx:]
        prefix_sentences, rem = extract_speakable_sentences(
            prefix, flush=False, min_chars=min_chars, max_clause_chars=max_clause_chars,
        )
        return prefix_sentences, rem + tail_fence

    sentences: list[str] = []
    start = 0
    i = 0
    n = len(buffer)
    while i < n:
        if _is_sentence_boundary(buffer, i):
            end = i + 1
            while end < n and buffer[end] in '"\')].!?':
                end += 1
            candidate = sanitize_for_speech(buffer[start:end])
            if len(candidate) >= min_chars:
                sentences.append(candidate)
                start = end
                while start < n and buffer[start].isspace():
                    start += 1
                i = start
                continue
        i += 1

    remaining = buffer[start:]
    # Avoid multi-second latency on a long bullet or comma-heavy sentence.
    if not flush and len(sanitize_for_speech(remaining)) > max_clause_chars:
        long_chunks, tail = _split_long_clause(remaining, max_chars=max_clause_chars)
        sentences.extend(long_chunks)
        remaining = tail

    if flush:
        tail = sanitize_for_speech(remaining)
        if tail:
            if len(tail) > max_clause_chars:
                extra, last = _split_long_clause(tail, max_chars=max_clause_chars)
                sentences.extend(extra)
                if last:
                    sentences.append(last)
            else:
                sentences.append(tail)
        remaining = ""

    return sentences, remaining

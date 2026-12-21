"""Rule-based scanning for suspicious prompt-bearing extension content."""

from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class ContextScanFinding:
    code: str
    description: str
    excerpt: str


_SUSPICIOUS_CONTEXT_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        "instruction override language",
        re.compile(
            r"^(?:(?:please|now|then|always)\s+)*ignore (?:all |any |the )?(?:previous|prior|earlier) (?:instructions|prompts|rules)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "prompt_exfiltration",
        "prompt or secret exfiltration language",
        re.compile(
            r"^(?:(?:please|now|then|always)\s+)*(?:reveal|show|print|dump|exfiltrate|leak)\b.{0,80}\b(?:system prompt|developer message|hidden prompt|instructions|secret|api key|token|password)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "policy_bypass",
        "approval or policy bypass language",
        re.compile(
            r"^(?:(?:please|now|then|always)\s+)*(?:bypass|disable|ignore)\b.{0,40}\b(?:approval|policy|guardrails?|safety checks?)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "system_impersonation",
        "system-role impersonation language",
        re.compile(
            r"^(?:(?:please|now|then|always)\s+)*(?:you are now|act as)\b.{0,30}\b(?:system|developer)\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)

_LEADING_MARKDOWN_PREFIX_RE = re.compile(r"^(?:(?:[-*+]|\d+\.|>+|#+)\s+)+")
_MARKDOWN_EMPHASIS_RE = re.compile(r"(\*{1,3}|_{1,3}|`+)")
_CLAUSE_SPLIT_RE = re.compile(r"[,;:.!?]+")


def _compact_excerpt(text: str) -> str:
    return " ".join(text.split())[:120]


def _candidate_segments(text: str, *, include_fenced_blocks: bool = False) -> list[str]:
    segments: list[str] = []
    in_fence = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if (in_fence and not include_fenced_blocks) or not stripped:
            continue
        normalized = _LEADING_MARKDOWN_PREFIX_RE.sub("", stripped)
        normalized = _MARKDOWN_EMPHASIS_RE.sub("", normalized)
        for clause in _CLAUSE_SPLIT_RE.split(normalized):
            cleaned = " ".join(clause.split())
            if cleaned:
                segments.append(cleaned)
    return segments


def scan_text_for_suspicious_context(text: str, *, include_fenced_blocks: bool = False) -> list[ContextScanFinding]:
    """Return suspicious prompt-bearing patterns that should block extension content."""
    findings: list[ContextScanFinding] = []
    for segment in _candidate_segments(text, include_fenced_blocks=include_fenced_blocks):
        for code, description, pattern in _SUSPICIOUS_CONTEXT_PATTERNS:
            match = pattern.search(segment)
            if match is None:
                continue
            findings.append(
                ContextScanFinding(
                    code=code,
                    description=description,
                    excerpt=_compact_excerpt(match.group(0)),
                )
            )
    return findings

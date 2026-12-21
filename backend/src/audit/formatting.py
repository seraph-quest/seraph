"""Helpers for safe audit formatting and redaction."""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlparse, urlunparse

_URL_RE = re.compile(r"(?i)\b(?:https?|wss?|postgres(?:ql)?|rediss?|ftp|socks5)://[^\s'\"<>]+")
_BEARER_RE = re.compile(
    r"(?i)\b(bearer)\s+(?=[A-Za-z0-9._~+/=:-]*[0-9._~+/=:-])[A-Za-z0-9._~+/=:-]{6,}"
)
_BASIC_RE = re.compile(
    r"(?i)\b(basic)\s+(?=[A-Za-z0-9+/=]*(?:[0-9+/=]|(?-i:[a-z][A-Z])))[A-Za-z0-9+/=]{8,}"
)
_API_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(sk-|ghp_|gho_|xox[baprs]-)[A-Za-z0-9._-]{8,}")


def _sanitize_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        if not parsed.scheme or not hostname:
            return "[redacted-url]"
        netloc = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
        try:
            port = parsed.port
        except ValueError:
            return "[redacted-url]"
        if port is not None:
            netloc = f"{netloc}:{port}"
        query = "redacted" if parsed.query else ""
        return urlunparse((parsed.scheme, netloc, parsed.path or "", "", query, ""))
    except ValueError:
        return "[redacted-url]"


def sanitize_inline_secrets(text: str) -> str:
    """Scrub URL credentials/queries, Bearer/Basic auth headers, and common API token prefixes."""
    cleaned = _URL_RE.sub(lambda match: _sanitize_url(match.group(0)), text)
    cleaned = _BEARER_RE.sub(r"\1 [redacted]", cleaned)
    cleaned = _BASIC_RE.sub(r"\1 [redacted]", cleaned)
    cleaned = _API_TOKEN_RE.sub(r"\1[redacted]", cleaned)
    return cleaned

_SENSITIVE_TOKENS = (
    "secret",
    "token",
    "password",
    "passphrase",
    "authorization",
    "auth",
    "cookie",
    "credential",
    "api_key",
    "apikey",
    "header",
    "key",
    "value",
)


def _is_sensitive_key(key: str) -> bool:
    normalized = key.lower()
    return any(token in normalized for token in _SENSITIVE_TOKENS)


def redact_for_audit(value: Any, key_hint: str | None = None) -> Any:
    """Recursively redact sensitive fields before audit persistence."""
    if key_hint and _is_sensitive_key(key_hint):
        return "[redacted]"

    if isinstance(value, Mapping):
        return {str(key): redact_for_audit(inner, str(key)) for key, inner in value.items()}

    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [redact_for_audit(item, key_hint) for item in value]

    if isinstance(value, (bytes, bytearray)):
        return f"[binary:{len(value)} bytes]"

    if isinstance(value, str):
        cleaned = sanitize_inline_secrets(value)
        if len(cleaned) > 200:
            return f"{cleaned[:197]}..."
        return cleaned

    return value


def format_tool_call_summary(tool_name: str, arguments: Any, specialist_names: set[str]) -> str:
    """Create a safe summary string for tool calls."""
    from src.tools.sensitive_arguments import withheld_paths
    safe_args = redact_for_audit(arguments)
    # #1096: name the arguments whose secret value is withheld, so an approval shows what is hidden.
    withheld = withheld_paths(arguments)
    suffix = f" [withheld secret: {', '.join(withheld)}]" if withheld else ""
    if tool_name in specialist_names:
        task = ""
        if isinstance(safe_args, Mapping):
            task = str(safe_args.get("task", ""))
        return f"Delegating to {tool_name}: {task}{suffix}"
    return f"Calling tool: {tool_name}({json.dumps(safe_args)}){suffix}"


def summarize_tool_result(tool_name: str | None, observations: str) -> tuple[str, dict[str, Any]]:
    """Return a safe audit summary/details pair for tool results."""
    label = tool_name or "tool"
    return (
        f"{label} returned output ({len(observations)} chars)",
        {
            "output_length": len(observations),
            "content_redacted": True,
        },
    )

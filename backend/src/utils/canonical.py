"""Shared canonicalization, digest and UTC helpers (#1587).

Durable receipts, job digests and evidence dependencies all canonicalize the
same way, so the generic helpers live here instead of inside one workflow
owner.  ``src.workflows.job_runtime`` imports these functions and keeps its
historical private names as aliases, so every existing import site keeps
working and the digest bytes are unchanged: ``digest`` is the same SHA-256
over the same canonical JSON text.  ``utc_now`` reads wall time through the
process clock seam (#1225), never directly.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from src.utils.clock import get_clock


def utc_now() -> datetime:
    """The current wall-clock datetime in UTC, through the process clock seam."""
    return get_clock().now(timezone.utc)


def as_utc(value: datetime | str | None) -> datetime | None:
    """Normalize a datetime or ISO-8601 string to a timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("deadline_at must be an ISO timestamp") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def canonical(value: Any) -> str:
    """Deterministic JSON text: sorted keys, tight separators, ASCII-safe, ``str`` fallback."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True, default=str)


def digest(value: Any) -> str:
    """SHA-256 hex of the canonical JSON bytes.  Durable receipts depend on these bytes (#1587)."""
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()
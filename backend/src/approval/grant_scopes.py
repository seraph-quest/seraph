"""ADR-044 session low-risk write grants and canonical write risk classification (#1683).

Implements the closed grant-scoping model accepted in
``docs/implementation/decisions/044-session-low-risk-write-grants.md``:

* ``GrantScope``: ``EXACT_PAYLOAD_ONCE`` (default, mandatory for all external
  mutations and destructive writes) vs ``SESSION_LOW_RISK`` (opt-in,
  process-local, session-scoped).
* ``WriteRiskTier``: ``LOW_RISK_REVERSIBLE``, ``EXTERNAL_MUTATION``,
  ``DESTRUCTIVE``.
* ``LowRiskActionKind``: closed two-item allowlist containing ONLY
  ``LOCAL_UNSENT_DRAFT`` (never remote provider draft APIs) and
  ``BOUNDED_LOCAL_NOTE_APPEND`` (bounded UTF-8 append strictly inside an
  explicit operator-configured ``note_vault_root``).

All non-relaxation exclusions fail closed to ``EXACT_PAYLOAD_ONCE``. Grants
require explicit operator opt-in and expire automatically on explicit revoke,
session end, or process restart (in-memory store only).
"""

from __future__ import annotations

import os
import stat
import threading
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.utils.clock import get_clock

MAX_LOW_RISK_APPEND_BYTES = 64 * 1024
DEFAULT_LOW_RISK_APPEND_BYTES = 8 * 1024


class GrantScope(str, Enum):
    """Execution grant scope for governed write operations (ADR-044)."""

    EXACT_PAYLOAD_ONCE = "exact_payload_once"
    SESSION_LOW_RISK = "session_low_risk"


class WriteRiskTier(str, Enum):
    """Risk classification for governed write actions (ADR-044)."""

    LOW_RISK_REVERSIBLE = "low_risk_reversible"
    EXTERNAL_MUTATION = "external_mutation"
    DESTRUCTIVE = "destructive"


class LowRiskActionKind(str, Enum):
    """Closed 2-item allowlist eligible for ``SESSION_LOW_RISK`` grants (ADR-044).

    Expanding this enum requires an amending ADR and independent review.
    Remote provider drafts (Gmail/M365/Slack API drafts) are intentionally
    excluded because they perform external egress and remote mutation.
    """

    LOCAL_UNSENT_DRAFT = "local_unsent_draft"
    BOUNDED_LOCAL_NOTE_APPEND = "bounded_local_note_append"


CLOSED_SESSION_LOW_RISK_ACTIONS: frozenset[LowRiskActionKind] = frozenset(
    {
        LowRiskActionKind.LOCAL_UNSENT_DRAFT,
        LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND,
    }
)

# Canonical non-relaxation exclusion identifiers (ADR-044 §3). Every item here
# (and any unknown action not in CLOSED_SESSION_LOW_RISK_ACTIONS) fails closed
# to GrantScope.EXACT_PAYLOAD_ONCE.
NON_RELAXABLE_WRITE_ACTIONS: frozenset[str] = frozenset(
    {
        "external_send",
        "remote_provider_draft",
        "remote_provider_mutation",
        "delete",
        "repo_edit",
        "repo_commit",
        "repo_push",
        "calendar_mutation",
        "github_mutation",
        "forgejo_mutation",
        "slack_mutation",
        "m365_mutation",
        "vault_write",
        "secret_write",
        "consent_change",
        "policy_change",
        "settings_change",
        "allow_outdated_tcb_change",
        "shell_exec",
        "subprocess_exec",
        "unbounded_overwrite",
        "canonical_memory_mutation",
        "procedure_mutation",
    }
)

_DESTRUCTIVE_KEYWORDS: tuple[str, ...] = (
    "delete",
    "destroy",
    "purge",
    "drop",
    "truncate",
    "force_push",
    "wipe",
    "unbounded_overwrite",
    "vault_write",
    "secret_write",
    "allow_outdated_tcb",
    "policy_change",
    "consent_change",
    "settings_change",
    "shell_exec",
    "subprocess",
)


class GrantScopeError(ValueError):
    """Typed fail-closed error raised when a grant request violates ADR-044."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SessionLowRiskGrant(BaseModel):
    """Process-local, session-bound opt-in grant for the closed low-risk allowlist."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    grant_id: str = Field(min_length=1, max_length=128)
    owner_principal_id: str = Field(min_length=1, max_length=256)
    operator_session_id: str = Field(min_length=1, max_length=256)
    allowed_actions: tuple[LowRiskActionKind, ...] = Field(min_length=1, max_length=2)
    note_vault_root: str | None = None
    max_append_bytes: int = Field(
        default=DEFAULT_LOW_RISK_APPEND_BYTES,
        ge=1,
        le=MAX_LOW_RISK_APPEND_BYTES,
    )
    granted_at: datetime
    revoked_at: datetime | None = None


class SessionLowRiskGrantDecision(BaseModel):
    """Outcome of evaluating an action against ADR-044 grant scoping."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allowed: bool
    grant_scope: GrantScope
    risk_tier: WriteRiskTier
    reason: str
    grant_id: str | None = None


def coerce_low_risk_action(action_kind: str | LowRiskActionKind) -> LowRiskActionKind | None:
    """Return the ``LowRiskActionKind`` member when strictly inside the closed allowlist, else ``None``."""
    if isinstance(action_kind, LowRiskActionKind):
        return action_kind if action_kind in CLOSED_SESSION_LOW_RISK_ACTIONS else None
    if not isinstance(action_kind, str):
        return None
    normalized = action_kind.strip()
    try:
        member = LowRiskActionKind(normalized)
    except ValueError:
        return None
    return member if member in CLOSED_SESSION_LOW_RISK_ACTIONS else None


def classify_write_risk_tier(action_kind: str | LowRiskActionKind) -> WriteRiskTier:
    """Classify a write action into its ADR-044 ``WriteRiskTier`` (fail-closed default: external mutation)."""
    if coerce_low_risk_action(action_kind) is not None:
        return WriteRiskTier.LOW_RISK_REVERSIBLE
    raw = action_kind.value if isinstance(action_kind, Enum) else str(action_kind or "").strip().lower()
    if any(keyword in raw for keyword in _DESTRUCTIVE_KEYWORDS):
        return WriteRiskTier.DESTRUCTIVE
    return WriteRiskTier.EXTERNAL_MUTATION


def required_grant_scope(
    risk_tier: WriteRiskTier,
    action_kind: str | LowRiskActionKind,
) -> GrantScope:
    """Return the minimum ``GrantScope`` allowed for ``(risk_tier, action_kind)``."""
    if (
        risk_tier is WriteRiskTier.LOW_RISK_REVERSIBLE
        and coerce_low_risk_action(action_kind) is not None
    ):
        return GrantScope.SESSION_LOW_RISK
    return GrantScope.EXACT_PAYLOAD_ONCE


def _canonical_note_vault_root(raw_root: str | Path | None) -> str:
    if raw_root is None:
        raise GrantScopeError(
            "session_grant_note_root_required",
            "BOUNDED_LOCAL_NOTE_APPEND requires an explicit operator-configured note_vault_root.",
        )
    text = str(raw_root).strip()
    if not text or "\x00" in text:
        raise GrantScopeError(
            "session_grant_note_root_invalid",
            "note_vault_root must be a valid non-empty absolute directory path.",
        )
    candidate = Path(text)
    if not candidate.is_absolute():
        raise GrantScopeError(
            "session_grant_note_root_not_absolute",
            "note_vault_root must be an absolute directory path.",
        )
    if not candidate.exists() or not candidate.is_dir():
        raise GrantScopeError(
            "session_grant_note_root_missing",
            "note_vault_root must reference an existing directory.",
        )
    return os.path.realpath(str(candidate))


def _is_path_within_vault_root(note_vault_root: str, target_path: str | Path) -> bool:
    raw = str(target_path).strip()
    if not raw or "\x00" in raw:
        return False
    root = Path(os.path.realpath(note_vault_root))
    target = Path(raw)
    if not target.is_absolute():
        target = root / target
    # Reject explicit symlink leaves before resolution so a symlink inside the
    # vault cannot redirect appends to an outside path.
    if target.is_symlink():
        return False
    resolved_target = Path(os.path.realpath(str(target)))
    # Reject writing directly to the directory itself.
    if resolved_target == root:
        return False
    return resolved_target.is_relative_to(root)


def validate_session_grant_params(
    *,
    allowed_actions: Sequence[LowRiskActionKind | str],
    note_vault_root: str | Path | None = None,
    max_append_bytes: int = DEFAULT_LOW_RISK_APPEND_BYTES,
    explicit_operator_opt_in: bool = False,
) -> tuple[tuple[LowRiskActionKind, ...], str | None, int]:
    """Validate ADR-044 session grant parameters without mutating store state."""
    if explicit_operator_opt_in is not True:
        raise GrantScopeError(
            "session_grant_opt_in_required",
            "SESSION_LOW_RISK grants require explicit operator opt-in.",
        )
    if not allowed_actions:
        raise GrantScopeError(
            "session_grant_actions_empty",
            "At least one closed LowRiskActionKind must be selected.",
        )
    if type(max_append_bytes) is not int or not 1 <= max_append_bytes <= MAX_LOW_RISK_APPEND_BYTES:
        raise GrantScopeError(
            "session_grant_append_limit_invalid",
            f"max_append_bytes must be an int between 1 and {MAX_LOW_RISK_APPEND_BYTES}.",
        )

    normalized_actions: list[LowRiskActionKind] = []
    for raw_action in allowed_actions:
        coerced = coerce_low_risk_action(raw_action)
        if coerced is None:
            raise GrantScopeError(
                "session_grant_not_allowed",
                f"Action {raw_action!r} is outside the closed ADR-044 SESSION_LOW_RISK allowlist "
                "and requires EXACT_PAYLOAD_ONCE approval.",
            )
        if coerced not in normalized_actions:
            normalized_actions.append(coerced)

    canonical_root: str | None = None
    if LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND in normalized_actions:
        canonical_root = _canonical_note_vault_root(note_vault_root)
    elif note_vault_root is not None:
        canonical_root = _canonical_note_vault_root(note_vault_root)

    return tuple(normalized_actions), canonical_root, int(max_append_bytes)


class SessionLowRiskGrantStore:
    """In-memory, process-local store for ADR-044 ``SESSION_LOW_RISK`` grants.

    Grants are never persisted to disk, so any process restart automatically
    expires every active grant. Session end or explicit revocation clears the
    matching session immediately.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grants: dict[tuple[str, str], SessionLowRiskGrant] = {}

    def grant_session(
        self,
        *,
        owner_principal_id: str,
        operator_session_id: str,
        allowed_actions: Sequence[LowRiskActionKind | str],
        explicit_operator_opt_in: bool = False,
        note_vault_root: str | Path | None = None,
        max_append_bytes: int = DEFAULT_LOW_RISK_APPEND_BYTES,
    ) -> SessionLowRiskGrant:
        """Activate a session-scoped low-risk grant after explicit operator opt-in."""
        normalized_actions, canonical_root, validated_max_bytes = validate_session_grant_params(
            allowed_actions=allowed_actions,
            note_vault_root=note_vault_root,
            max_append_bytes=max_append_bytes,
            explicit_operator_opt_in=explicit_operator_opt_in,
        )
        principal = str(owner_principal_id or "").strip()
        session_id = str(operator_session_id or "").strip()
        if not principal or not session_id:
            raise GrantScopeError(
                "session_grant_invalid_session",
                "Both owner_principal_id and operator_session_id are required.",
            )

        grant = SessionLowRiskGrant(
            grant_id=f"slrg:{uuid.uuid4().hex}",
            owner_principal_id=principal,
            operator_session_id=session_id,
            allowed_actions=normalized_actions,
            note_vault_root=canonical_root,
            max_append_bytes=validated_max_bytes,
            granted_at=get_clock().now(timezone.utc),
            revoked_at=None,
        )
        with self._lock:
            self._grants[(principal, session_id)] = grant
        return grant

    def get_active_grant(
        self,
        owner_principal_id: str,
        operator_session_id: str,
    ) -> SessionLowRiskGrant | None:
        """Return the active grant for ``(owner_principal_id, operator_session_id)`` or ``None``."""
        principal = str(owner_principal_id or "").strip()
        session_id = str(operator_session_id or "").strip()
        if not principal or not session_id:
            return None
        with self._lock:
            grant = self._grants.get((principal, session_id))
            if grant is None or grant.revoked_at is not None:
                return None
            return grant

    def evaluate(
        self,
        *,
        owner_principal_id: str,
        operator_session_id: str,
        action_kind: str | LowRiskActionKind,
        target_path: str | Path | None = None,
        append_bytes: int | None = None,
    ) -> SessionLowRiskGrantDecision:
        """Fail-closed evaluation of whether an action may proceed under ``SESSION_LOW_RISK``."""
        coerced = coerce_low_risk_action(action_kind)
        if coerced is None:
            return SessionLowRiskGrantDecision(
                allowed=False,
                grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
                risk_tier=classify_write_risk_tier(action_kind),
                reason="action_requires_exact_payload_approval",
            )

        grant = self.get_active_grant(owner_principal_id, operator_session_id)
        if grant is None:
            return SessionLowRiskGrantDecision(
                allowed=False,
                grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
                risk_tier=WriteRiskTier.LOW_RISK_REVERSIBLE,
                reason="session_low_risk_grant_not_active",
            )
        if coerced not in grant.allowed_actions:
            return SessionLowRiskGrantDecision(
                allowed=False,
                grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
                risk_tier=WriteRiskTier.LOW_RISK_REVERSIBLE,
                reason="action_not_in_session_grant",
                grant_id=grant.grant_id,
            )

        if coerced is LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND:
            if not grant.note_vault_root:
                return SessionLowRiskGrantDecision(
                    allowed=False,
                    grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
                    risk_tier=WriteRiskTier.LOW_RISK_REVERSIBLE,
                    reason="session_grant_note_root_missing",
                    grant_id=grant.grant_id,
                )
            if target_path is None or not _is_path_within_vault_root(grant.note_vault_root, target_path):
                return SessionLowRiskGrantDecision(
                    allowed=False,
                    grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
                    risk_tier=WriteRiskTier.LOW_RISK_REVERSIBLE,
                    reason="session_grant_path_outside_root",
                    grant_id=grant.grant_id,
                )
            if (
                type(append_bytes) is not int
                or append_bytes < 1
                or append_bytes > grant.max_append_bytes
            ):
                return SessionLowRiskGrantDecision(
                    allowed=False,
                    grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
                    risk_tier=WriteRiskTier.LOW_RISK_REVERSIBLE,
                    reason="session_grant_append_too_large",
                    grant_id=grant.grant_id,
                )

        return SessionLowRiskGrantDecision(
            allowed=True,
            grant_scope=GrantScope.SESSION_LOW_RISK,
            risk_tier=WriteRiskTier.LOW_RISK_REVERSIBLE,
            reason="session_low_risk_grant_active",
            grant_id=grant.grant_id,
        )

    def revoke_session(self, owner_principal_id: str, operator_session_id: str) -> bool:
        """Revoke the active grant for a specific operator principal and session."""
        key = (str(owner_principal_id or "").strip(), str(operator_session_id or "").strip())
        with self._lock:
            return self._grants.pop(key, None) is not None

    def end_session(self, operator_session_id: str) -> int:
        """Expire all grants bound to an ended or revoked operator session."""
        target = str(operator_session_id or "").strip()
        if not target:
            return 0
        with self._lock:
            keys = [key for key in self._grants if key[1] == target]
            for key in keys:
                self._grants.pop(key, None)
            return len(keys)

    def revoke_all(self) -> int:
        """Clear every active process-local session grant (e.g. emergency revoke or restart)."""
        with self._lock:
            count = len(self._grants)
            self._grants.clear()
            return count


session_low_risk_grant_store = SessionLowRiskGrantStore()


def reset_session_low_risk_grant_store() -> None:
    """Reset the process-local session low-risk grant store (test isolation / restart)."""
    session_low_risk_grant_store.revoke_all()


def _parse_relative_note_parts(relative_note_path: str) -> tuple[str, ...]:
    raw = str(relative_note_path or "").strip()
    if not raw or "\x00" in raw or raw.startswith(("/", "\\")):
        raise GrantScopeError(
            "session_grant_path_outside_root",
            "relative_note_path must be a safe relative path inside note_vault_root.",
        )
    parts = [part for part in raw.replace("\\", "/").split("/") if part != ""]
    if not parts or any(part in {".", ".."} or any(ord(ch) < 32 or ord(ch) == 127 for ch in part) for part in parts):
        raise GrantScopeError(
            "session_grant_path_outside_root",
            "relative_note_path contains invalid path segments.",
        )
    return tuple(parts)


def append_bounded_local_note(
    *,
    owner_principal_id: str,
    operator_session_id: str,
    relative_note_path: str,
    content: str,
    store: SessionLowRiskGrantStore | None = None,
) -> dict[str, Any]:
    """Perform a TOCTOU-safe, symlink-rejecting bounded UTF-8 append inside ``note_vault_root``.

    Walks every directory segment with ``O_DIRECTORY | O_NOFOLLOW`` and opens the
    leaf with ``O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW``, rejecting both
    intermediate and leaf symlinks atomically at the kernel boundary.
    """
    active_store = store if store is not None else session_low_risk_grant_store
    if type(content) is not str:
        raise GrantScopeError("session_grant_append_invalid", "Note content must be a UTF-8 string.")
    encoded = content.encode("utf-8")
    parts = _parse_relative_note_parts(relative_note_path)

    grant = active_store.get_active_grant(owner_principal_id, operator_session_id)
    if grant is None or not grant.note_vault_root:
        raise GrantScopeError(
            "session_low_risk_grant_not_active",
            "Active SESSION_LOW_RISK grant with note_vault_root is required.",
        )
    candidate_path = Path(grant.note_vault_root).joinpath(*parts)
    decision = active_store.evaluate(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
        action_kind=LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND,
        target_path=candidate_path,
        append_bytes=len(encoded),
    )
    if not decision.allowed:
        raise GrantScopeError(decision.reason, f"Note append refused: {decision.reason}")

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)

    current_fd = -1
    leaf_fd = -1
    try:
        current_fd = os.open(grant.note_vault_root, dir_flags)
        for segment in parts[:-1]:
            next_fd = os.open(segment, dir_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        leaf_fd = os.open(parts[-1], leaf_flags, 0o600, dir_fd=current_fd)
        st = os.fstat(leaf_fd)
        if not stat.S_ISREG(st.st_mode):
            raise GrantScopeError("session_grant_not_regular_file", "Target note must be a regular file.")
        written = 0
        view = memoryview(encoded)
        while written < len(encoded):
            chunk = os.write(leaf_fd, view[written:])
            if chunk <= 0:
                raise GrantScopeError("session_grant_write_failed", "Short write while appending local note.")
            written += chunk
    except GrantScopeError:
        raise
    except OSError as exc:
        raise GrantScopeError(
            "session_grant_symlink_or_path_refused",
            "Refused local note append at kernel path boundary.",
        ) from exc
    finally:
        if leaf_fd >= 0:
            os.close(leaf_fd)
        if current_fd >= 0:
            os.close(current_fd)

    return {
        "grant_id": decision.grant_id,
        "relative_path": "/".join(parts),
        "bytes_appended": len(encoded),
    }


__all__ = [
    "CLOSED_SESSION_LOW_RISK_ACTIONS",
    "DEFAULT_LOW_RISK_APPEND_BYTES",
    "MAX_LOW_RISK_APPEND_BYTES",
    "NON_RELAXABLE_WRITE_ACTIONS",
    "GrantScope",
    "GrantScopeError",
    "LowRiskActionKind",
    "SessionLowRiskGrant",
    "SessionLowRiskGrantDecision",
    "SessionLowRiskGrantStore",
    "WriteRiskTier",
    "append_bounded_local_note",
    "classify_write_risk_tier",
    "coerce_low_risk_action",
    "required_grant_scope",
    "reset_session_low_risk_grant_store",
    "session_low_risk_grant_store",
    "validate_session_grant_params",
]

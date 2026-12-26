"""Dedicated, operator-owned Chrome profile management (#1316).

Enforces strict isolation from the operator's main browser profile:
- Profile directories live strictly under ``<workspace>/browser-profiles/<owner_hash>/<slug>``.
- Main Chrome/Firefox/Edge/Brave profile paths, traversal segments, and symlinks are refused.
- Cookies are never imported from any existing browser profile.
- Submits, purchases, posts, payments, and deletes always require exact approval.
- Kill switch and revoke persist fail-closed BEFORE closing any active session,
  survive restarts, and keep unclosed session IDs tracked for retry.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from config.settings import settings
from src.utils.clock import get_clock
from src.workspace import canonical_workspace_root

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_MAX_ORIGINS = 16
_META_FILENAME = "profile-meta.json"
_PROFILES_ROOT_NAME = "browser-profiles"
_MAX_META_BYTES = 16 * 1024

_FORBIDDEN_HOST_PATH_PARTS = (
    ".config/google-chrome",
    "library/application support/google/chrome",
    "google/chrome/user data",
    "chromium/default",
    ".mozilla/firefox",
    "application support/firefox",
    "microsoft/edge/user data",
    "bravesoftware/brave-browser",
)


class DedicatedBrowserProfileState(StrEnum):
    DISABLED = "disabled"
    READY = "ready"
    ACTIVE = "active"
    REVOKED = "revoked"


class BrowserApprovalActionKind(StrEnum):
    NAVIGATE = "navigate"
    EXTRACT = "extract"
    SUBMIT = "submit"
    PURCHASE = "purchase"
    POST = "post"
    PAYMENT = "payment"
    DELETE = "delete"


EXACT_APPROVAL_REQUIRED_ACTIONS: frozenset[str] = frozenset(
    {
        BrowserApprovalActionKind.SUBMIT.value,
        BrowserApprovalActionKind.PURCHASE.value,
        BrowserApprovalActionKind.POST.value,
        BrowserApprovalActionKind.PAYMENT.value,
        BrowserApprovalActionKind.DELETE.value,
    }
)


def requires_exact_approval(action_kind: str) -> bool:
    """Return True for any action requiring exact operator approval."""
    return str(action_kind or "").strip().lower() in EXACT_APPROVAL_REQUIRED_ACTIONS


def _normalize_origin_for_digest(origin_or_url: str) -> str:
    raw = str(origin_or_url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return raw.lower()
    scheme = parts.scheme.lower()
    if not scheme or not parts.hostname:
        return raw.lower()
    host = parts.hostname.lower()
    formatted_host = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    port_suffix = f":{port}" if port is not None and port != default_port else ""
    return f"{scheme}://{formatted_host}{port_suffix}"


_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def compute_browser_action_payload_digest(
    *,
    origin: str,
    action_kind: str,
    target: str,
    value: str | None = None,
    value_sha256: str | None = None,
    session_id: str = "",
    profile_id: str = "",
) -> str:
    """Compute a deterministic SHA-256 hex digest for a sensitive browser action.

    Hashes ``value`` directly when ``value_sha256`` is not provided (or empty)
    so raw form/secret values are never included in the canonical digest payload.
    """
    if value_sha256 is not None and str(value_sha256).strip() != "":
        candidate_sha = str(value_sha256).strip().lower()
        if not _HEX64_RE.fullmatch(candidate_sha):
            raise ValueError("invalid_value_sha256")
        redacted_value_sha256 = candidate_sha
    else:
        raw_value = "" if value is None else str(value)
        redacted_value_sha256 = hashlib.sha256(raw_value.encode("utf-8")).hexdigest()
    payload = {
        "origin": _normalize_origin_for_digest(origin),
        "action_kind": str(action_kind or "").strip().lower(),
        "target": str(target or "").strip(),
        "value_sha256": redacted_value_sha256,
        "session_id": str(session_id or "").strip(),
        "profile_id": str(profile_id or "").strip(),
    }
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class DedicatedProfileError(RuntimeError):
    """Typed domain error with HTTP status code."""

    def __init__(self, code: str, *, status_code: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


def _owner_key(principal_id: str, session_id: str) -> tuple[str, str]:
    return (principal_id, session_id)


def _owner_hash(principal_id: str, session_id: str) -> str:
    raw = f"{principal_id}|{session_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def _utc_iso(dt: datetime | None = None) -> str:
    now = dt if dt is not None else get_clock().now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_profile_slug(slug: str) -> str:
    if type(slug) is not str:
        raise DedicatedProfileError("browser_profile_slug_invalid", status_code=422)
    trimmed = slug.strip()
    if not _SLUG_RE.fullmatch(trimmed):
        raise DedicatedProfileError("browser_profile_slug_invalid", status_code=422)
    return trimmed


def validate_allowed_origins(origins: list[str]) -> tuple[str, ...]:
    if not isinstance(origins, list) or len(origins) > _MAX_ORIGINS:
        raise DedicatedProfileError("browser_profile_origins_invalid", status_code=422)
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in origins:
        if type(raw) is not str or len(raw) > 256 or any(ord(ch) < 33 or ord(ch) == 127 for ch in raw):
            raise DedicatedProfileError("browser_profile_origins_invalid", status_code=422)
        try:
            parts = urlsplit(raw)
            port = parts.port
        except ValueError:
            raise DedicatedProfileError("browser_profile_origins_invalid", status_code=422) from None
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
        ):
            raise DedicatedProfileError("browser_profile_origins_invalid", status_code=422)
        host = parts.hostname.lower()
        if host in {"localhost", "127.0.0.1", "::1", "169.254.169.254"}:
            raise DedicatedProfileError("browser_profile_origins_invalid", status_code=422)
        formatted_host = f"[{host}]" if ":" in host else host
        port_suffix = f":{port}" if port is not None and port != 443 else ""
        origin = f"https://{formatted_host}{port_suffix}"
        if origin not in seen:
            seen.add(origin)
            normalized.append(origin)
    return tuple(normalized)


def reject_forbidden_profile_path_hint(raw_path: str | None) -> None:
    if raw_path is None:
        return
    if type(raw_path) is not str:
        raise DedicatedProfileError("browser_profile_path_refused", status_code=422)
    stripped = raw_path.strip()
    lower = stripped.replace("\\", "/").lower()
    if (
        ".." in lower.split("/")
        or stripped.startswith("/")
        or stripped.startswith("~")
        or re.match(r"^[a-z]:/", lower) is not None
    ):
        raise DedicatedProfileError("browser_profile_path_refused", status_code=403)
    if any(part in lower for part in _FORBIDDEN_HOST_PATH_PARTS):
        raise DedicatedProfileError("browser_profile_path_refused", status_code=403)


def _check_not_symlink(path: Path) -> None:
    if path.is_symlink():
        raise DedicatedProfileError("browser_profile_symlink_refused", status_code=403)


def _ensure_private_dir(path: Path) -> None:
    _check_not_symlink(path)
    if path.exists():
        if not path.is_dir():
            raise DedicatedProfileError("browser_profile_path_refused", status_code=409)
    else:
        try:
            path.mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise DedicatedProfileError("browser_profile_storage_error", status_code=500) from exc
    _check_not_symlink(path)
    try:
        os.chmod(path, 0o700)
    except OSError as exc:
        raise DedicatedProfileError("browser_profile_storage_error", status_code=500) from exc


def _profiles_owner_dir(workspace_dir: str, owner_principal_id: str, owner_session_id: str) -> tuple[Path, Path]:
    root = canonical_workspace_root(workspace_dir)
    base = root / _PROFILES_ROOT_NAME
    owner_dir = base / _owner_hash(owner_principal_id, owner_session_id)
    _check_not_symlink(base)
    _check_not_symlink(owner_dir)
    return base, owner_dir


def _resolve_profile_dir(workspace_dir: str, owner_principal_id: str, owner_session_id: str, slug: str) -> Path:
    base, owner_dir = _profiles_owner_dir(workspace_dir, owner_principal_id, owner_session_id)
    target = owner_dir / slug
    _check_not_symlink(target)
    resolved_base = base.resolve(strict=False)
    resolved_target = target.resolve(strict=False)
    try:
        resolved_target.relative_to(resolved_base)
    except ValueError as exc:
        raise DedicatedProfileError("browser_profile_path_refused", status_code=403) from exc
    return target


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write while persisting dedicated browser profile metadata")
        view = view[written:]


def _write_meta_atomic(profile_dir: Path, payload: dict[str, Any]) -> None:
    _check_not_symlink(profile_dir)
    meta_path = profile_dir / _META_FILENAME
    _check_not_symlink(meta_path)
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True, indent=2).encode("utf-8")
    tmp_path = profile_dir / f".{_META_FILENAME}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        _write_all(fd, raw)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, meta_path)
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise DedicatedProfileError("browser_profile_storage_error", status_code=500) from exc


def _read_meta_file(meta_path: Path) -> dict[str, Any] | None:
    _check_not_symlink(meta_path)
    if not meta_path.is_file():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(meta_path, flags)
        try:
            raw = os.read(fd, _MAX_META_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return None
    if len(raw) > _MAX_META_BYTES:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass(frozen=True)
class _ProfileRecord:
    owner_hash: str
    profile_slug: str
    profile_dir: str
    state: DedicatedBrowserProfileState = DedicatedBrowserProfileState.READY
    revision: int = 1
    allowed_origins: tuple[str, ...] = ()
    kill_switch_active: bool = False
    active_session_id: str | None = None
    unclosed_session_id: str | None = None
    paused_handoff_id: str | None = None
    cookie_import_blocked: bool = True
    created_at: str = field(default_factory=_utc_iso)
    updated_at: str = field(default_factory=_utc_iso)
    revoked_at: str | None = None

    def to_meta_dict(self) -> dict[str, Any]:
        return {
            "owner_hash": self.owner_hash,
            "profile_slug": self.profile_slug,
            "profile_dir": self.profile_dir,
            "state": self.state.value,
            "revision": self.revision,
            "allowed_origins": list(self.allowed_origins),
            "kill_switch_active": self.kill_switch_active,
            "active_session_id": self.active_session_id,
            "unclosed_session_id": self.unclosed_session_id,
            "paused_handoff_id": self.paused_handoff_id,
            "cookie_import_blocked": True,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revoked_at": self.revoked_at,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "configured": True,
            "profile_slug": self.profile_slug,
            "profile_dir": self.profile_dir,
            "state": self.state.value,
            "revision": self.revision,
            "allowed_origins": list(self.allowed_origins),
            "kill_switch_active": self.kill_switch_active,
            "active_session_id": self.active_session_id,
            "unclosed_session_id": self.unclosed_session_id,
            "paused_handoff_id": self.paused_handoff_id,
            "cookie_import_blocked": True,
            "exact_approval_required_actions": sorted(EXACT_APPROVAL_REQUIRED_ACTIONS),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "revoked_at": self.revoked_at,
        }


SessionLauncher = Callable[[str, Path, tuple[str, ...]], str]
SessionCloser = Callable[[str], None]


def _default_launcher(owner_tag: str, profile_dir: Path, origins: tuple[str, ...]) -> str:
    from src.browser.live_runtime import live_browser_runtime

    return live_browser_runtime.open_dedicated_session(owner_tag, profile_dir, origins)


def _default_closer(session_id: str) -> None:
    from src.browser.live_runtime import live_browser_runtime

    live_browser_runtime.close_dedicated_session(session_id)


class DedicatedBrowserProfileService:
    """Disk-backed coordinator for operator-owned dedicated Chrome profiles."""

    def __init__(
        self,
        *,
        session_launcher: SessionLauncher | None = None,
        session_closer: SessionCloser | None = None,
    ) -> None:
        self._records: dict[tuple[str, str], _ProfileRecord] = {}
        self._launcher: SessionLauncher = session_launcher or _default_launcher
        self._closer: SessionCloser = session_closer or _default_closer

    def set_hooks(
        self,
        *,
        session_launcher: SessionLauncher | None = None,
        session_closer: SessionCloser | None = None,
    ) -> None:
        self._launcher = session_launcher or _default_launcher
        self._closer = session_closer or _default_closer

    def reset_for_tests(self) -> None:
        self._records.clear()
        self._launcher = _default_launcher
        self._closer = _default_closer

    def _workspace_dir(self) -> str:
        return str(settings.workspace_dir)

    def _load_record(self, owner_principal_id: str, owner_session_id: str) -> _ProfileRecord | None:
        key = _owner_key(owner_principal_id, owner_session_id)
        cached = self._records.get(key)
        if cached is not None:
            return cached
        expected_hash = _owner_hash(owner_principal_id, owner_session_id)
        try:
            _base, owner_dir = _profiles_owner_dir(self._workspace_dir(), owner_principal_id, owner_session_id)
        except DedicatedProfileError:
            return None
        if not owner_dir.is_dir():
            return None
        newest: _ProfileRecord | None = None
        for entry in sorted(owner_dir.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            raw = _read_meta_file(entry / _META_FILENAME)
            if not raw or raw.get("owner_hash") != expected_hash:
                continue
            try:
                state = DedicatedBrowserProfileState(str(raw.get("state") or "disabled"))
                slug = validate_profile_slug(str(raw.get("profile_slug") or entry.name))
                origins = validate_allowed_origins(list(raw.get("allowed_origins") or []))
                revision = int(raw.get("revision") or 1)
            except (DedicatedProfileError, ValueError, TypeError):
                continue
            rec = _ProfileRecord(
                owner_hash=expected_hash,
                profile_slug=slug,
                profile_dir=str(entry),
                state=state,
                revision=revision,
                allowed_origins=origins,
                kill_switch_active=bool(raw.get("kill_switch_active", False)),
                active_session_id=raw.get("active_session_id") if isinstance(raw.get("active_session_id"), str) else None,
                unclosed_session_id=raw.get("unclosed_session_id") if isinstance(raw.get("unclosed_session_id"), str) else None,
                paused_handoff_id=raw.get("paused_handoff_id") if isinstance(raw.get("paused_handoff_id"), str) else None,
                created_at=str(raw.get("created_at") or _utc_iso()),
                updated_at=str(raw.get("updated_at") or _utc_iso()),
                revoked_at=raw.get("revoked_at") if isinstance(raw.get("revoked_at"), str) else None,
            )
            if newest is None or rec.revision > newest.revision:
                newest = rec
        if newest is not None:
            self._records[key] = newest
        return newest

    def _persist_checked(self, owner_principal_id: str, owner_session_id: str, record: _ProfileRecord) -> None:
        base, owner_dir = _profiles_owner_dir(self._workspace_dir(), owner_principal_id, owner_session_id)
        target = _resolve_profile_dir(self._workspace_dir(), owner_principal_id, owner_session_id, record.profile_slug)
        _ensure_private_dir(base)
        _ensure_private_dir(owner_dir)
        _ensure_private_dir(target)
        _write_meta_atomic(target, record.to_meta_dict())

    def inspect(self, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        record = self._load_record(owner_principal_id, owner_session_id)
        if record is None:
            return {
                "configured": False,
                "profile_slug": None,
                "profile_dir": None,
                "state": DedicatedBrowserProfileState.DISABLED.value,
                "revision": 0,
                "allowed_origins": [],
                "kill_switch_active": False,
                "active_session_id": None,
                "unclosed_session_id": None,
                "paused_handoff_id": None,
                "cookie_import_blocked": True,
                "exact_approval_required_actions": sorted(EXACT_APPROVAL_REQUIRED_ACTIONS),
                "created_at": None,
                "updated_at": None,
                "revoked_at": None,
            }
        return record.to_public_dict()

    def configure(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        *,
        profile_slug: str,
        allowed_origins: list[str],
        acknowledge_dedicated_only: bool,
        profile_path_hint: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        if acknowledge_dedicated_only is not True:
            raise DedicatedProfileError("browser_profile_ack_required", status_code=422)
        reject_forbidden_profile_path_hint(profile_path_hint)
        slug = validate_profile_slug(profile_slug)
        origins = validate_allowed_origins(allowed_origins)

        key = _owner_key(owner_principal_id, owner_session_id)
        existing = self._load_record(owner_principal_id, owner_session_id)
        if existing is not None:
            if existing.state is DedicatedBrowserProfileState.REVOKED:
                raise DedicatedProfileError("browser_profile_revoked", status_code=409)
            if expected_revision is not None and existing.revision != expected_revision:
                raise DedicatedProfileError("browser_profile_revision_conflict", status_code=409)
            if existing.active_session_id is not None or existing.unclosed_session_id is not None:
                raise DedicatedProfileError("browser_profile_session_active", status_code=409)
            if existing.paused_handoff_id is not None:
                raise DedicatedProfileError("browser_profile_paused_for_handoff", status_code=409)

        profile_dir = _resolve_profile_dir(self._workspace_dir(), owner_principal_id, owner_session_id, slug)
        now_iso = _utc_iso()
        if existing is None:
            candidate = _ProfileRecord(
                owner_hash=_owner_hash(owner_principal_id, owner_session_id),
                profile_slug=slug,
                profile_dir=str(profile_dir),
                state=DedicatedBrowserProfileState.READY,
                revision=1,
                allowed_origins=origins,
                created_at=now_iso,
                updated_at=now_iso,
            )
        else:
            candidate = replace(
                existing,
                profile_slug=slug,
                profile_dir=str(profile_dir),
                allowed_origins=origins,
                revision=existing.revision + 1,
                updated_at=now_iso,
            )
        self._persist_checked(owner_principal_id, owner_session_id, candidate)
        self._records[key] = candidate
        return candidate.to_public_dict()

    def open_session(self, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        key = _owner_key(owner_principal_id, owner_session_id)
        record = self._load_record(owner_principal_id, owner_session_id)
        if record is None:
            raise DedicatedProfileError("browser_profile_not_configured", status_code=404)
        if record.state is DedicatedBrowserProfileState.REVOKED:
            raise DedicatedProfileError("browser_profile_revoked", status_code=409)
        if record.kill_switch_active:
            raise DedicatedProfileError("browser_profile_kill_switch_active", status_code=409)
        if record.unclosed_session_id is not None:
            raise DedicatedProfileError("browser_profile_session_unclosed", status_code=409)
        if record.paused_handoff_id is not None:
            raise DedicatedProfileError("browser_profile_paused_for_handoff", status_code=409)
        if record.active_session_id is not None:
            return record.to_public_dict()
        pdir = _resolve_profile_dir(
            self._workspace_dir(),
            owner_principal_id,
            owner_session_id,
            record.profile_slug,
        )
        session_id = self._launcher(record.owner_hash, pdir, record.allowed_origins)
        candidate = replace(
            record,
            active_session_id=session_id,
            state=DedicatedBrowserProfileState.ACTIVE,
            revision=record.revision + 1,
            updated_at=_utc_iso(),
        )
        try:
            self._persist_checked(owner_principal_id, owner_session_id, candidate)
        except BaseException:
            try:
                self._closer(session_id)
            except Exception:
                pass
            raise
        self._records[key] = candidate
        return candidate.to_public_dict()

    def _close_and_record(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        record: _ProfileRecord,
        session_to_close: str | None,
    ) -> _ProfileRecord:
        if not session_to_close:
            return record
        try:
            self._closer(session_to_close)
        except Exception as exc:
            raise DedicatedProfileError("browser_profile_close_failed", status_code=500) from exc
        cleared = replace(record, unclosed_session_id=None, updated_at=_utc_iso())
        self._persist_checked(owner_principal_id, owner_session_id, cleared)
        self._records[_owner_key(owner_principal_id, owner_session_id)] = cleared
        return cleared

    def pause_for_handoff(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        *,
        handoff_id: str,
    ) -> dict[str, Any]:
        """Durably pause this dedicated profile while an operator resolves 2FA/CAPTCHA on paired phone."""
        key = _owner_key(owner_principal_id, owner_session_id)
        record = self._load_record(owner_principal_id, owner_session_id)
        if record is None:
            raise DedicatedProfileError("browser_profile_not_configured", status_code=404)
        if record.state is DedicatedBrowserProfileState.REVOKED:
            raise DedicatedProfileError("browser_profile_revoked", status_code=409)
        if record.kill_switch_active:
            raise DedicatedProfileError("browser_profile_kill_switch_active", status_code=409)
        if record.unclosed_session_id is not None:
            raise DedicatedProfileError("browser_profile_session_unclosed", status_code=409)
        if record.paused_handoff_id is not None and record.paused_handoff_id != handoff_id:
            raise DedicatedProfileError("browser_profile_paused_for_handoff", status_code=409)
        candidate = replace(
            record,
            paused_handoff_id=handoff_id,
            revision=record.revision + 1,
            updated_at=_utc_iso(),
        )
        self._persist_checked(owner_principal_id, owner_session_id, candidate)
        self._records[key] = candidate
        return candidate.to_public_dict()

    def resume_from_handoff(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        *,
        handoff_id: str,
        cancelled: bool = False,
    ) -> dict[str, Any]:
        """Clear a handoff pause when operator marks cleared (resume) or cancels (abort).

        Only touches ``active_session_id`` when ``record.paused_handoff_id == handoff_id``
        so a stale expired/cancelled handoff can NEVER close an unrelated newer session.
        """
        key = _owner_key(owner_principal_id, owner_session_id)
        record = self._load_record(owner_principal_id, owner_session_id)
        if record is None:
            raise DedicatedProfileError("browser_profile_not_configured", status_code=404)
        if record.state is DedicatedBrowserProfileState.REVOKED:
            raise DedicatedProfileError("browser_profile_revoked", status_code=409)
        if not cancelled:
            if record.kill_switch_active:
                raise DedicatedProfileError("browser_profile_kill_switch_active", status_code=409)
            if record.unclosed_session_id is not None:
                raise DedicatedProfileError("browser_profile_session_unclosed", status_code=409)

        # If this handoff no longer owns the profile's pause latch, never disturb newer sessions.
        if record.paused_handoff_id != handoff_id:
            return record.to_public_dict()

        if cancelled and record.active_session_id is not None:
            session_to_close = record.active_session_id
            latched = replace(
                record,
                active_session_id=None,
                unclosed_session_id=session_to_close,
                paused_handoff_id=None,
                state=DedicatedBrowserProfileState.READY,
                revision=record.revision + 1,
                updated_at=_utc_iso(),
            )
            self._persist_checked(owner_principal_id, owner_session_id, latched)
            self._records[key] = latched
            final = self._close_and_record(owner_principal_id, owner_session_id, latched, session_to_close)
            return final.to_public_dict()

        candidate = replace(
            record,
            paused_handoff_id=None,
            revision=record.revision + 1,
            updated_at=_utc_iso(),
        )
        self._persist_checked(owner_principal_id, owner_session_id, candidate)
        self._records[key] = candidate
        return candidate.to_public_dict()

    def _cancel_owner_handoffs_safely(self, owner_principal_id: str, owner_session_id: str) -> None:
        from src.browser.phone_handoff import browser_phone_handoff_service

        browser_phone_handoff_service.cancel_pending_for_owner(owner_principal_id, owner_session_id)

    def activate_kill_switch(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        *,
        expected_revision: int,
    ) -> dict[str, Any]:
        key = _owner_key(owner_principal_id, owner_session_id)
        record = self._load_record(owner_principal_id, owner_session_id)
        if record is None:
            raise DedicatedProfileError("browser_profile_not_configured", status_code=404)
        if record.revision != expected_revision:
            raise DedicatedProfileError("browser_profile_revision_conflict", status_code=409)
        session_to_close = record.active_session_id or record.unclosed_session_id
        # Latch and persist fail-closed BEFORE attempting to close the live session.
        latched = replace(
            record,
            active_session_id=None,
            unclosed_session_id=session_to_close,
            paused_handoff_id=None,
            kill_switch_active=True,
            state=(
                DedicatedBrowserProfileState.READY
                if record.state is DedicatedBrowserProfileState.ACTIVE
                else record.state
            ),
            revision=record.revision + 1,
            updated_at=_utc_iso(),
        )
        self._persist_checked(owner_principal_id, owner_session_id, latched)
        self._records[key] = latched
        self._cancel_owner_handoffs_safely(owner_principal_id, owner_session_id)
        final = self._close_and_record(owner_principal_id, owner_session_id, latched, session_to_close)
        return final.to_public_dict()

    def reset_kill_switch(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        *,
        expected_revision: int,
    ) -> dict[str, Any]:
        key = _owner_key(owner_principal_id, owner_session_id)
        record = self._load_record(owner_principal_id, owner_session_id)
        if record is None:
            raise DedicatedProfileError("browser_profile_not_configured", status_code=404)
        if record.state is DedicatedBrowserProfileState.REVOKED:
            raise DedicatedProfileError("browser_profile_revoked", status_code=409)
        if record.revision != expected_revision:
            raise DedicatedProfileError("browser_profile_revision_conflict", status_code=409)
        if record.unclosed_session_id is not None:
            raise DedicatedProfileError("browser_profile_session_unclosed", status_code=409)
        candidate = replace(
            record,
            kill_switch_active=False,
            revision=record.revision + 1,
            updated_at=_utc_iso(),
        )
        self._persist_checked(owner_principal_id, owner_session_id, candidate)
        self._records[key] = candidate
        return candidate.to_public_dict()

    def revoke(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        *,
        expected_revision: int,
    ) -> dict[str, Any]:
        key = _owner_key(owner_principal_id, owner_session_id)
        record = self._load_record(owner_principal_id, owner_session_id)
        if record is None:
            raise DedicatedProfileError("browser_profile_not_configured", status_code=404)
        if record.revision != expected_revision:
            raise DedicatedProfileError("browser_profile_revision_conflict", status_code=409)
        if record.state is DedicatedBrowserProfileState.REVOKED and record.unclosed_session_id is None:
            return record.to_public_dict()
        session_to_close = record.active_session_id or record.unclosed_session_id
        now_iso = _utc_iso()
        # Persist REVOKED + kill switch fail-closed BEFORE attempting to close.
        latched = replace(
            record,
            active_session_id=None,
            unclosed_session_id=session_to_close,
            paused_handoff_id=None,
            state=DedicatedBrowserProfileState.REVOKED,
            kill_switch_active=True,
            revoked_at=record.revoked_at or now_iso,
            revision=record.revision + 1,
            updated_at=now_iso,
        )
        self._persist_checked(owner_principal_id, owner_session_id, latched)
        self._records[key] = latched
        self._cancel_owner_handoffs_safely(owner_principal_id, owner_session_id)
        final = self._close_and_record(owner_principal_id, owner_session_id, latched, session_to_close)
        return final.to_public_dict()


dedicated_browser_profile_service = DedicatedBrowserProfileService()


def reset_dedicated_browser_profile_service() -> None:
    dedicated_browser_profile_service.reset_for_tests()

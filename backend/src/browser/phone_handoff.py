"""Paired-phone 2FA / CAPTCHA / interactive-login handoff for dedicated browser profiles (#1316).

Security & anti-bypass invariants:
- Seraph NEVER attempts to solve, compute, click through, or bypass 2FA or CAPTCHA challenges.
- On encountering a 2FA/CAPTCHA/login block, the dedicated profile session is durably paused,
  an owner-scoped single-use challenge bound to
  ``(handoff_id, owner_principal_id, profile_slug, origin, reason, challenge_digest, phone_node_id, expires_at)``
  is persisted atomically with 0600 permissions under
  ``<workspace>/browser-profiles/<owner_hash>/phone-handoffs.json``, and a structured secret-free
  notification payload is dispatched (or honestly marked ``queued_for_phone_poll`` when no push
  transport is installed).
- Resolving a handoff fails closed on cross-operator access, revoked profile, active kill-switch
  (for resume), missing/mismatched ``expected_challenge_digest`` (required for ``cleared``),
  expired TTL, corrupt storage, or replay of an already-resolved handoff.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import os
import re
import threading
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any

from config.settings import settings
from src.auth.service import AuthenticatedOperator
from src.browser.dedicated_profile import (
    DedicatedBrowserProfileService,
    DedicatedBrowserProfileState,
    DedicatedProfileError,
    _check_not_symlink,
    _ensure_private_dir,
    _owner_hash,
    _owner_key,
    _profiles_owner_dir,
    _utc_iso,
    _write_all,
    dedicated_browser_profile_service,
    validate_allowed_origins,
)
from src.nodes.mesh import (
    DeviceMeshSnapshot,
    MeshNodeKind,
    MeshNodeStatus,
    MeshNodeSummary,
    build_device_mesh,
)
from src.utils.clock import get_clock

_HANDOFF_ID_RE = re.compile(r"^handoff-[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HANDOFFS_FILENAME = "phone-handoffs.json"
_MAX_HANDOFFS_BYTES = 128 * 1024
_MAX_STORED_HANDOFFS = 64
_MIN_TTL_SECONDS = 30
_MAX_TTL_SECONDS = 900
_DEFAULT_TTL_SECONDS = 300


class HandoffReason(StrEnum):
    TWO_FACTOR_AUTH = "two_factor_auth"
    CAPTCHA_CHALLENGE = "captcha_challenge"
    INTERACTIVE_LOGIN = "interactive_login"


class HandoffStatus(StrEnum):
    PENDING_OPERATOR = "pending_operator"
    RESUMED = "resumed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class HandoffResolution(StrEnum):
    CLEARED = "cleared"
    CANCELLED = "cancelled"


class PhoneHandoffDeliveryStatus(StrEnum):
    QUEUED_FOR_PHONE_POLL = "queued_for_phone_poll"
    DISPATCHED = "dispatched"


class BrowserPhoneHandoffError(RuntimeError):
    """Typed domain error with HTTP status code for 2FA/CAPTCHA phone handoffs."""

    def __init__(self, code: str, *, status_code: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class PhoneHandoffDeliveryReceipt:
    delivery_status: PhoneHandoffDeliveryStatus
    notification_id: str | None = None


@dataclass(frozen=True)
class PhoneHandoffNotificationPayload:
    """Structured, secret-free notification payload dispatched over the paired phone mesh."""

    handoff_id: str
    phone_node_id: str
    phone_pairing_id: str
    phone_label: str
    profile_slug: str
    origin: str
    reason: HandoffReason
    challenge_digest: str
    binding_digest: str
    title: str
    body: str
    expires_at: str
    dispatched_at: str
    auto_solve_attempted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.handoff_id,
            "phone_node_id": self.phone_node_id,
            "phone_pairing_id": self.phone_pairing_id,
            "phone_label": self.phone_label,
            "profile_slug": self.profile_slug,
            "origin": self.origin,
            "reason": self.reason.value,
            "challenge_digest": self.challenge_digest,
            "binding_digest": self.binding_digest,
            "title": self.title,
            "body": self.body,
            "expires_at": self.expires_at,
            "dispatched_at": self.dispatched_at,
            "auto_solve_attempted": False,
        }


PhoneHandoffDispatcher = Callable[
    [MeshNodeSummary, PhoneHandoffNotificationPayload],
    str | PhoneHandoffDeliveryReceipt | Awaitable[str | PhoneHandoffDeliveryReceipt],
]
MeshSnapshotProvider = Callable[[AuthenticatedOperator], DeviceMeshSnapshot]


def _parse_utc(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def compute_handoff_binding_digest(
    *,
    handoff_id: str,
    owner_principal_id: str,
    profile_slug: str,
    origin: str,
    reason: HandoffReason,
    challenge_digest: str,
    phone_node_id: str,
    expires_at: str,
) -> str:
    """Compute canonical exact binding digest for one single-use phone handoff challenge."""
    canonical = json.dumps(
        {
            "v": 2,
            "handoff_id": handoff_id,
            "owner_principal_id": owner_principal_id,
            "profile_slug": profile_slug,
            "origin": origin,
            "reason": reason.value,
            "challenge_digest": challenge_digest,
            "phone_node_id": phone_node_id,
            "expires_at": expires_at,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _reason_copy(reason: HandoffReason, *, origin: str, profile_slug: str) -> tuple[str, str]:
    if reason is HandoffReason.TWO_FACTOR_AUTH:
        return (
            "2FA required in dedicated browser",
            f"Dedicated profile '{profile_slug}' paused on {origin} for two-factor verification. Complete 2FA on your device, then mark cleared in Seraph.",
        )
    if reason is HandoffReason.CAPTCHA_CHALLENGE:
        return (
            "CAPTCHA challenge in dedicated browser",
            f"Dedicated profile '{profile_slug}' paused on {origin} for a human verification challenge. Complete it manually, then mark cleared in Seraph.",
        )
    return (
        "Sign-in required in dedicated browser",
        f"Dedicated profile '{profile_slug}' paused on {origin} for interactive sign-in. Complete login manually, then mark cleared in Seraph.",
    )


def _default_phone_dispatcher(
    _phone_node: MeshNodeSummary,
    _payload: PhoneHandoffNotificationPayload,
) -> PhoneHandoffDeliveryReceipt:
    """Honest default delivery receipt: durable handoff is queued for paired phone poll (no fake push ID)."""
    return PhoneHandoffDeliveryReceipt(
        delivery_status=PhoneHandoffDeliveryStatus.QUEUED_FOR_PHONE_POLL,
        notification_id=None,
    )


def _write_handoffs_atomic(owner_dir: Path, records: list[dict[str, Any]]) -> None:
    _check_not_symlink(owner_dir)
    target = owner_dir / _HANDOFFS_FILENAME
    _check_not_symlink(target)
    raw = json.dumps(
        {"version": 1, "handoffs": records},
        sort_keys=True,
        ensure_ascii=True,
        indent=2,
    ).encode("utf-8")
    tmp_path = owner_dir / f".{_HANDOFFS_FILENAME}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        _write_all(fd, raw)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, target)
    except OSError as exc:
        if fd >= 0:
            os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise BrowserPhoneHandoffError("browser_handoff_storage_error", status_code=500) from exc


def _read_all_bounded(fd: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, min(8192, max_bytes - total + 1))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
    return b"".join(chunks)


def _read_handoffs_file(owner_dir: Path) -> list[dict[str, Any]]:
    target = owner_dir / _HANDOFFS_FILENAME
    _check_not_symlink(target)
    if not target.exists():
        return []
    if not target.is_file():
        raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise BrowserPhoneHandoffError("browser_handoff_storage_error", status_code=500) from exc
    try:
        raw = _read_all_bounded(fd, _MAX_HANDOFFS_BYTES)
    except BrowserPhoneHandoffError:
        raise
    except OSError as exc:
        raise BrowserPhoneHandoffError("browser_handoff_storage_error", status_code=500) from exc
    finally:
        os.close(fd)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500) from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("handoffs"), list):
        raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
    items = parsed["handoffs"]
    if not all(isinstance(item, dict) for item in items):
        raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
    return items


@dataclass(frozen=True)
class BrowserPhoneHandoffRecord:
    handoff_id: str
    owner_principal_id: str
    owner_session_id: str
    owner_hash: str
    profile_slug: str
    browser_session_id: str | None
    origin: str
    reason: HandoffReason
    challenge_digest: str
    binding_digest: str
    status: HandoffStatus
    phone_node_id: str
    phone_pairing_id: str
    phone_label: str
    delivery_status: PhoneHandoffDeliveryStatus
    notification_id: str | None
    notification_payload: dict[str, Any]
    created_at: str
    expires_at: str
    resolved_at: str | None = None
    resolution: HandoffResolution | None = None
    auto_solve_attempted: bool = False

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.handoff_id,
            "owner_principal_id": self.owner_principal_id,
            "owner_session_id": self.owner_session_id,
            "owner_hash": self.owner_hash,
            "profile_slug": self.profile_slug,
            "browser_session_id": self.browser_session_id,
            "origin": self.origin,
            "reason": self.reason.value,
            "challenge_digest": self.challenge_digest,
            "binding_digest": self.binding_digest,
            "status": self.status.value,
            "phone_node_id": self.phone_node_id,
            "phone_pairing_id": self.phone_pairing_id,
            "phone_label": self.phone_label,
            "delivery_status": self.delivery_status.value,
            "notification_id": self.notification_id,
            "notification_payload": dict(self.notification_payload),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "resolved_at": self.resolved_at,
            "resolution": self.resolution.value if self.resolution is not None else None,
            "auto_solve_attempted": False,
        }

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.handoff_id,
            "profile_slug": self.profile_slug,
            "browser_session_id": self.browser_session_id,
            "origin": self.origin,
            "reason": self.reason.value,
            "challenge_digest": self.challenge_digest,
            "binding_digest": self.binding_digest,
            "status": self.status.value,
            "phone_node_id": self.phone_node_id,
            "phone_pairing_id": self.phone_pairing_id,
            "phone_label": self.phone_label,
            "delivery_status": self.delivery_status.value,
            "notification_id": self.notification_id,
            "notification_payload": dict(self.notification_payload),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "resolved_at": self.resolved_at,
            "resolution": self.resolution.value if self.resolution is not None else None,
            "auto_solve_attempted": False,
        }

    @classmethod
    def from_storage_dict(cls, raw: dict[str, Any], *, expected_owner_hash: str) -> BrowserPhoneHandoffRecord:
        if raw.get("owner_hash") != expected_owner_hash:
            raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
        handoff_id = str(raw.get("handoff_id") or "")
        if not _HANDOFF_ID_RE.fullmatch(handoff_id):
            raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
        try:
            reason = HandoffReason(str(raw.get("reason") or ""))
            status = HandoffStatus(str(raw.get("status") or ""))
            raw_res = raw.get("resolution")
            resolution = HandoffResolution(str(raw_res)) if isinstance(raw_res, str) and raw_res else None
            raw_delivery = raw.get("delivery_status")
            delivery_status = (
                PhoneHandoffDeliveryStatus(str(raw_delivery))
                if isinstance(raw_delivery, str) and raw_delivery
                else PhoneHandoffDeliveryStatus.QUEUED_FOR_PHONE_POLL
            )
        except ValueError as exc:
            raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500) from exc
        challenge_digest = str(raw.get("challenge_digest") or "")
        binding_digest = str(raw.get("binding_digest") or "")
        if not _SHA256_RE.fullmatch(challenge_digest) or not _SHA256_RE.fullmatch(binding_digest):
            raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
        owner_principal_id = str(raw.get("owner_principal_id") or "")
        owner_session_id = str(raw.get("owner_session_id") or "")
        profile_slug = str(raw.get("profile_slug") or "")
        origin = str(raw.get("origin") or "")
        if not owner_principal_id or not owner_session_id or not profile_slug or not origin:
            raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
        notif_payload = raw.get("notification_payload")
        raw_notif_id = raw.get("notification_id")
        return cls(
            handoff_id=handoff_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            owner_hash=expected_owner_hash,
            profile_slug=profile_slug,
            browser_session_id=raw.get("browser_session_id") if isinstance(raw.get("browser_session_id"), str) else None,
            origin=origin,
            reason=reason,
            challenge_digest=challenge_digest,
            binding_digest=binding_digest,
            status=status,
            phone_node_id=str(raw.get("phone_node_id") or ""),
            phone_pairing_id=str(raw.get("phone_pairing_id") or ""),
            phone_label=str(raw.get("phone_label") or "iPhone"),
            delivery_status=delivery_status,
            notification_id=raw_notif_id if isinstance(raw_notif_id, str) and raw_notif_id else None,
            notification_payload=dict(notif_payload) if isinstance(notif_payload, dict) else {},
            created_at=str(raw.get("created_at") or _utc_iso()),
            expires_at=str(raw.get("expires_at") or _utc_iso()),
            resolved_at=raw.get("resolved_at") if isinstance(raw.get("resolved_at"), str) else None,
            resolution=resolution,
            auto_solve_attempted=False,
        )


def _prune_records(records: dict[str, BrowserPhoneHandoffRecord]) -> list[BrowserPhoneHandoffRecord]:
    """Never evict PENDING_OPERATOR records; trim only terminal records to the cap."""
    pending = sorted(
        (r for r in records.values() if r.status is HandoffStatus.PENDING_OPERATOR),
        key=lambda r: r.created_at,
    )
    terminal = sorted(
        (r for r in records.values() if r.status is not HandoffStatus.PENDING_OPERATOR),
        key=lambda r: r.created_at,
    )
    remaining_slots = max(0, _MAX_STORED_HANDOFFS - len(pending))
    kept_terminal = terminal[-remaining_slots:] if remaining_slots > 0 else []
    return kept_terminal + pending


def _caller_phone_pairing_id(owner: AuthenticatedOperator) -> str | None:
    """Return the bound pairing_id for a ``CoachPhoneOperator`` (``""`` if malformed), else ``None``."""
    from src.auth.coach_phone import CoachPhoneOperator

    if not isinstance(owner, CoachPhoneOperator):
        return None
    proof = getattr(owner, "_phone_proof", None)
    pairing_id = getattr(proof, "pairing_id", None) if proof is not None else None
    return pairing_id.strip() if isinstance(pairing_id, str) and pairing_id.strip() else ""


class BrowserPhoneHandoffService:
    """Owner-scoped coordinator for pausing dedicated browser sessions and handing off 2FA/CAPTCHA to paired phone."""

    def __init__(
        self,
        *,
        profile_service: DedicatedBrowserProfileService | None = None,
        mesh_provider: MeshSnapshotProvider | None = None,
        dispatcher: PhoneHandoffDispatcher | None = None,
    ) -> None:
        self._profile_service = profile_service or dedicated_browser_profile_service
        self._mesh_provider: MeshSnapshotProvider = mesh_provider or build_device_mesh
        self._dispatcher: PhoneHandoffDispatcher = dispatcher or _default_phone_dispatcher
        self._records: dict[tuple[str, str], dict[str, BrowserPhoneHandoffRecord]] = {}
        self._locks_guard = threading.Lock()
        self._sync_locks: dict[tuple[str, str], threading.RLock] = {}
        self._async_locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _sync_lock(self, key: tuple[str, str]) -> threading.RLock:
        with self._locks_guard:
            lock = self._sync_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._sync_locks[key] = lock
            return lock

    def _async_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        with self._locks_guard:
            lock = self._async_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._async_locks[key] = lock
            return lock

    def set_hooks(
        self,
        *,
        mesh_provider: MeshSnapshotProvider | None = None,
        dispatcher: PhoneHandoffDispatcher | None = None,
    ) -> None:
        self._mesh_provider = mesh_provider or build_device_mesh
        self._dispatcher = dispatcher or _default_phone_dispatcher

    def reset_for_tests(self) -> None:
        with self._locks_guard:
            self._records.clear()
            self._sync_locks.clear()
            self._async_locks.clear()
        self._mesh_provider = build_device_mesh
        self._dispatcher = _default_phone_dispatcher

    def _workspace_dir(self) -> str:
        return str(settings.workspace_dir)

    def _load_owner_handoffs(
        self,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, BrowserPhoneHandoffRecord]:
        key = _owner_key(owner_principal_id, owner_session_id)
        cached = self._records.get(key)
        if cached is not None:
            return dict(cached)
        expected_hash = _owner_hash(owner_principal_id, owner_session_id)
        try:
            _base, owner_dir = _profiles_owner_dir(self._workspace_dir(), owner_principal_id, owner_session_id)
        except DedicatedProfileError as exc:
            raise BrowserPhoneHandoffError(exc.code, status_code=exc.status_code) from exc
        loaded: dict[str, BrowserPhoneHandoffRecord] = {}
        if owner_dir.is_dir():
            for raw in _read_handoffs_file(owner_dir):
                rec = BrowserPhoneHandoffRecord.from_storage_dict(raw, expected_owner_hash=expected_hash)
                if rec.owner_principal_id != owner_principal_id or rec.owner_session_id != owner_session_id:
                    raise BrowserPhoneHandoffError("browser_handoff_storage_corrupt", status_code=500)
                loaded[rec.handoff_id] = rec
        self._records[key] = dict(loaded)
        return loaded

    def _persist_owner_handoffs(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        records: dict[str, BrowserPhoneHandoffRecord],
    ) -> dict[str, BrowserPhoneHandoffRecord]:
        try:
            base, owner_dir = _profiles_owner_dir(self._workspace_dir(), owner_principal_id, owner_session_id)
            _ensure_private_dir(base)
            _ensure_private_dir(owner_dir)
        except DedicatedProfileError as exc:
            raise BrowserPhoneHandoffError(exc.code, status_code=exc.status_code) from exc
        ordered = _prune_records(records)
        _write_handoffs_atomic(owner_dir, [r.to_storage_dict() for r in ordered])
        committed = {r.handoff_id: r for r in ordered}
        self._records[_owner_key(owner_principal_id, owner_session_id)] = dict(committed)
        return committed

    def _expire_stale_pending(
        self,
        owner_principal_id: str,
        owner_session_id: str,
        records: dict[str, BrowserPhoneHandoffRecord],
        *,
        now: datetime,
    ) -> dict[str, BrowserPhoneHandoffRecord]:
        updated = dict(records)
        expired_ids: list[str] = []
        now_iso = _utc_iso(now)
        for hid, rec in list(updated.items()):
            if rec.status is not HandoffStatus.PENDING_OPERATOR:
                continue
            expires_dt = _parse_utc(rec.expires_at)
            if expires_dt is None or expires_dt <= now:
                updated[hid] = replace(
                    rec,
                    status=HandoffStatus.EXPIRED,
                    resolved_at=now_iso,
                )
                expired_ids.append(hid)
        if not expired_ids:
            return updated
        committed = self._persist_owner_handoffs(owner_principal_id, owner_session_id, updated)
        for hid in expired_ids:
            try:
                self._profile_service.resume_from_handoff(
                    owner_principal_id,
                    owner_session_id,
                    handoff_id=hid,
                    cancelled=True,
                )
            except DedicatedProfileError:
                pass
        return committed

    def cancel_pending_for_owner(
        self,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> int:
        """Cancel any pending handoffs when kill-switch or revoke fires on the dedicated profile."""
        key = _owner_key(owner_principal_id, owner_session_id)
        with self._sync_lock(key):
            try:
                _base, owner_dir = _profiles_owner_dir(self._workspace_dir(), owner_principal_id, owner_session_id)
            except DedicatedProfileError:
                return 0
            if key not in self._records and not (owner_dir / _HANDOFFS_FILENAME).exists():
                return 0
            try:
                records = self._load_owner_handoffs(owner_principal_id, owner_session_id)
            except BrowserPhoneHandoffError:
                return 0
            now_iso = _utc_iso(get_clock().now(timezone.utc))
            updated = dict(records)
            count = 0
            for hid, rec in list(updated.items()):
                if rec.status is HandoffStatus.PENDING_OPERATOR:
                    updated[hid] = replace(
                        rec,
                        status=HandoffStatus.CANCELLED,
                        resolution=HandoffResolution.CANCELLED,
                        resolved_at=now_iso,
                    )
                    count += 1
            if count > 0:
                self._persist_owner_handoffs(owner_principal_id, owner_session_id, updated)
            return count

    def _select_paired_phone(
        self,
        owner: AuthenticatedOperator,
        *,
        phone_node_id: str | None = None,
    ) -> MeshNodeSummary:
        snapshot = self._mesh_provider(owner)
        phones = [
            node
            for node in snapshot.nodes
            if node.kind is MeshNodeKind.COACH_PHONE and node.paired and not node.revoked
        ]
        if phone_node_id is not None:
            cleaned = phone_node_id.strip()
            matched = next((p for p in phones if p.node_id == cleaned), None)
            if matched is None:
                raise BrowserPhoneHandoffError("browser_handoff_phone_not_found", status_code=404)
            return matched
        if not phones:
            raise BrowserPhoneHandoffError("browser_handoff_phone_not_paired", status_code=409)
        online_phones = [p for p in phones if p.status is MeshNodeStatus.ONLINE]
        return online_phones[0] if online_phones else phones[0]

    async def create_handoff(
        self,
        owner: AuthenticatedOperator,
        *,
        origin: str,
        reason: HandoffReason,
        challenge_digest: str | None = None,
        challenge_context: str | None = None,
        ttl_seconds: int = _DEFAULT_TTL_SECONDS,
        phone_node_id: str | None = None,
    ) -> dict[str, Any]:
        """Durably pause the dedicated browser profile and dispatch a 2FA/CAPTCHA handoff to paired phone."""
        if (
            not isinstance(ttl_seconds, int)
            or isinstance(ttl_seconds, bool)
            or not (_MIN_TTL_SECONDS <= ttl_seconds <= _MAX_TTL_SECONDS)
        ):
            raise BrowserPhoneHandoffError("browser_handoff_ttl_invalid", status_code=422)
        try:
            normalized_origins = validate_allowed_origins([origin])
        except DedicatedProfileError as exc:
            raise BrowserPhoneHandoffError(exc.code, status_code=exc.status_code) from exc
        canonical_origin = normalized_origins[0]

        owner_principal_id = owner.principal.principal_id
        owner_session_id = owner.session_id
        key = _owner_key(owner_principal_id, owner_session_id)

        async with self._async_lock(key):
            with self._sync_lock(key):
                profile = self._profile_service.inspect(owner_principal_id, owner_session_id)
                if not profile.get("configured"):
                    raise BrowserPhoneHandoffError("browser_profile_not_configured", status_code=404)
                if profile.get("state") == DedicatedBrowserProfileState.REVOKED.value:
                    raise BrowserPhoneHandoffError("browser_profile_revoked", status_code=409)
                if profile.get("kill_switch_active"):
                    raise BrowserPhoneHandoffError("browser_profile_kill_switch_active", status_code=409)
                if profile.get("unclosed_session_id"):
                    raise BrowserPhoneHandoffError("browser_profile_session_unclosed", status_code=409)
                allowed = list(profile.get("allowed_origins") or [])
                if allowed and canonical_origin not in allowed:
                    raise BrowserPhoneHandoffError("browser_handoff_origin_not_allowed", status_code=403)

                profile_slug = str(profile["profile_slug"])
                if challenge_digest is not None:
                    if not isinstance(challenge_digest, str) or not _SHA256_RE.fullmatch(challenge_digest):
                        raise BrowserPhoneHandoffError("browser_handoff_challenge_digest_invalid", status_code=422)
                    resolved_digest = challenge_digest
                else:
                    nonce = (
                        challenge_context
                        if isinstance(challenge_context, str) and challenge_context.strip()
                        else uuid.uuid4().hex
                    )
                    resolved_digest = hashlib.sha256(
                        f"{profile_slug}|{canonical_origin}|{reason.value}|{nonce}".encode("utf-8")
                    ).hexdigest()

                now = get_clock().now(timezone.utc)
                records = self._load_owner_handoffs(owner_principal_id, owner_session_id)
                records = self._expire_stale_pending(owner_principal_id, owner_session_id, records, now=now)

                if any(r.status is HandoffStatus.PENDING_OPERATOR for r in records.values()):
                    raise BrowserPhoneHandoffError("browser_handoff_already_pending", status_code=409)

                phone_node = self._select_paired_phone(owner, phone_node_id=phone_node_id)
                handoff_id = f"handoff-{uuid.uuid4().hex}"
                created_iso = _utc_iso(now)
                expires_iso = _utc_iso(now + timedelta(seconds=ttl_seconds))
                binding_digest = compute_handoff_binding_digest(
                    handoff_id=handoff_id,
                    owner_principal_id=owner_principal_id,
                    profile_slug=profile_slug,
                    origin=canonical_origin,
                    reason=reason,
                    challenge_digest=resolved_digest,
                    phone_node_id=phone_node.node_id,
                    expires_at=expires_iso,
                )
                title, body = _reason_copy(reason, origin=canonical_origin, profile_slug=profile_slug)

                notif_payload = PhoneHandoffNotificationPayload(
                    handoff_id=handoff_id,
                    phone_node_id=phone_node.node_id,
                    phone_pairing_id=phone_node.pairing_id or "",
                    phone_label=phone_node.label,
                    profile_slug=profile_slug,
                    origin=canonical_origin,
                    reason=reason,
                    challenge_digest=resolved_digest,
                    binding_digest=binding_digest,
                    title=title,
                    body=body,
                    expires_at=expires_iso,
                    dispatched_at=created_iso,
                    auto_solve_attempted=False,
                )

                # Pause the dedicated profile BEFORE dispatching so automation cannot race past the block.
                try:
                    self._profile_service.pause_for_handoff(
                        owner_principal_id,
                        owner_session_id,
                        handoff_id=handoff_id,
                    )
                except DedicatedProfileError as exc:
                    raise BrowserPhoneHandoffError(exc.code, status_code=exc.status_code) from exc

            try:
                dispatched = self._dispatcher(phone_node, notif_payload)
                receipt_raw = await dispatched if inspect.isawaitable(dispatched) else dispatched
                if isinstance(receipt_raw, PhoneHandoffDeliveryReceipt):
                    receipt = receipt_raw
                elif isinstance(receipt_raw, str) and receipt_raw.strip():
                    receipt = PhoneHandoffDeliveryReceipt(
                        delivery_status=PhoneHandoffDeliveryStatus.DISPATCHED,
                        notification_id=receipt_raw.strip(),
                    )
                else:
                    raise RuntimeError("invalid_dispatch_receipt")
            except Exception as exc:
                with self._sync_lock(key):
                    try:
                        self._profile_service.resume_from_handoff(
                            owner_principal_id,
                            owner_session_id,
                            handoff_id=handoff_id,
                            cancelled=False,
                        )
                    except DedicatedProfileError:
                        pass
                raise BrowserPhoneHandoffError("browser_handoff_dispatch_failed", status_code=502) from exc

            # Re-check latest profile & handoffs after await so concurrent kill-switch/revoke/resolve
            # can NEVER be clobbered by a stale pre-await snapshot.
            with self._sync_lock(key):
                latest_profile = self._profile_service.inspect(owner_principal_id, owner_session_id)
                if latest_profile.get("state") == DedicatedBrowserProfileState.REVOKED.value:
                    raise BrowserPhoneHandoffError("browser_profile_revoked", status_code=409)
                if latest_profile.get("kill_switch_active"):
                    raise BrowserPhoneHandoffError("browser_profile_kill_switch_active", status_code=409)
                if latest_profile.get("paused_handoff_id") != handoff_id:
                    raise BrowserPhoneHandoffError("browser_handoff_state_changed", status_code=409)

                latest_records = self._load_owner_handoffs(owner_principal_id, owner_session_id)
                if any(r.status is HandoffStatus.PENDING_OPERATOR for r in latest_records.values()):
                    raise BrowserPhoneHandoffError("browser_handoff_already_pending", status_code=409)

                record = BrowserPhoneHandoffRecord(
                    handoff_id=handoff_id,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    owner_hash=_owner_hash(owner_principal_id, owner_session_id),
                    profile_slug=profile_slug,
                    browser_session_id=(
                        latest_profile.get("active_session_id")
                        if isinstance(latest_profile.get("active_session_id"), str)
                        else None
                    ),
                    origin=canonical_origin,
                    reason=reason,
                    challenge_digest=resolved_digest,
                    binding_digest=binding_digest,
                    status=HandoffStatus.PENDING_OPERATOR,
                    phone_node_id=phone_node.node_id,
                    phone_pairing_id=phone_node.pairing_id or "",
                    phone_label=phone_node.label,
                    delivery_status=receipt.delivery_status,
                    notification_id=receipt.notification_id,
                    notification_payload=notif_payload.to_dict(),
                    created_at=created_iso,
                    expires_at=expires_iso,
                    auto_solve_attempted=False,
                )
                updated_records = dict(latest_records)
                updated_records[handoff_id] = record
                self._persist_owner_handoffs(owner_principal_id, owner_session_id, updated_records)
                return {
                    **record.to_public_dict(),
                    "profile": latest_profile,
                }

    def list_handoffs(
        self,
        owner: AuthenticatedOperator,
        *,
        include_resolved: bool = False,
    ) -> list[dict[str, Any]]:
        """List owner-scoped handoffs, lazily expiring any stale pending challenges."""
        owner_principal_id = owner.principal.principal_id
        owner_session_id = owner.session_id
        caller_pairing_id = _caller_phone_pairing_id(owner)
        key = _owner_key(owner_principal_id, owner_session_id)
        with self._sync_lock(key):
            if caller_pairing_id == "":
                return []
            now = get_clock().now(timezone.utc)
            records = self._load_owner_handoffs(owner_principal_id, owner_session_id)
            records = self._expire_stale_pending(owner_principal_id, owner_session_id, records, now=now)
            items = [
                rec
                for rec in records.values()
                if (include_resolved or rec.status is HandoffStatus.PENDING_OPERATOR)
                and (
                    caller_pairing_id is None
                    or hmac.compare_digest(rec.phone_pairing_id, caller_pairing_id)
                )
            ]
            items.sort(key=lambda r: r.created_at, reverse=True)
            return [rec.to_public_dict() for rec in items]

    def resolve_handoff(
        self,
        owner: AuthenticatedOperator,
        handoff_id: str,
        *,
        resolution: HandoffResolution,
        expected_challenge_digest: str | None = None,
    ) -> dict[str, Any]:
        """Mark a single-use handoff cleared (resume) or cancelled (abort), failing closed on any violation."""
        if not isinstance(handoff_id, str) or not _HANDOFF_ID_RE.fullmatch(handoff_id):
            raise BrowserPhoneHandoffError("browser_handoff_not_found", status_code=404)

        if resolution is HandoffResolution.CLEARED and not expected_challenge_digest:
            raise BrowserPhoneHandoffError("browser_handoff_digest_required", status_code=422)

        owner_principal_id = owner.principal.principal_id
        owner_session_id = owner.session_id
        caller_pairing_id = _caller_phone_pairing_id(owner)
        key = _owner_key(owner_principal_id, owner_session_id)

        with self._sync_lock(key):
            if caller_pairing_id == "":
                raise BrowserPhoneHandoffError("browser_handoff_not_found", status_code=404)
            records = self._load_owner_handoffs(owner_principal_id, owner_session_id)
            record = records.get(handoff_id)
            if (
                record is None
                or record.owner_principal_id != owner_principal_id
                or record.owner_session_id != owner_session_id
                or (
                    caller_pairing_id is not None
                    and not hmac.compare_digest(record.phone_pairing_id, caller_pairing_id)
                )
            ):
                # Never disclose whether another operator or paired phone owns this handoff ID.
                raise BrowserPhoneHandoffError("browser_handoff_not_found", status_code=404)

            if record.status is HandoffStatus.EXPIRED:
                raise BrowserPhoneHandoffError("browser_handoff_expired", status_code=409)
            if record.status in (HandoffStatus.RESUMED, HandoffStatus.CANCELLED):
                raise BrowserPhoneHandoffError("browser_handoff_already_resolved", status_code=409)

            now = get_clock().now(timezone.utc)
            now_iso = _utc_iso(now)
            expires_dt = _parse_utc(record.expires_at)
            if expires_dt is None or expires_dt <= now:
                updated = dict(records)
                updated[handoff_id] = replace(record, status=HandoffStatus.EXPIRED, resolved_at=now_iso)
                self._persist_owner_handoffs(owner_principal_id, owner_session_id, updated)
                try:
                    self._profile_service.resume_from_handoff(
                        owner_principal_id,
                        owner_session_id,
                        handoff_id=handoff_id,
                        cancelled=True,
                    )
                except DedicatedProfileError:
                    pass
                raise BrowserPhoneHandoffError("browser_handoff_expired", status_code=409)

            expected_binding = compute_handoff_binding_digest(
                handoff_id=record.handoff_id,
                owner_principal_id=owner_principal_id,
                profile_slug=record.profile_slug,
                origin=record.origin,
                reason=record.reason,
                challenge_digest=record.challenge_digest,
                phone_node_id=record.phone_node_id,
                expires_at=record.expires_at,
            )
            if not hmac.compare_digest(record.binding_digest, expected_binding):
                raise BrowserPhoneHandoffError("browser_handoff_binding_mismatch", status_code=409)

            if expected_challenge_digest is not None:
                if not hmac.compare_digest(record.challenge_digest, expected_challenge_digest):
                    raise BrowserPhoneHandoffError("browser_handoff_digest_mismatch", status_code=409)

            profile = self._profile_service.inspect(owner_principal_id, owner_session_id)
            if not profile.get("configured"):
                raise BrowserPhoneHandoffError("browser_profile_not_configured", status_code=404)
            if profile.get("state") == DedicatedBrowserProfileState.REVOKED.value:
                updated = dict(records)
                updated[handoff_id] = replace(
                    record,
                    status=HandoffStatus.CANCELLED,
                    resolution=HandoffResolution.CANCELLED,
                    resolved_at=now_iso,
                )
                self._persist_owner_handoffs(owner_principal_id, owner_session_id, updated)
                raise BrowserPhoneHandoffError("browser_profile_revoked", status_code=409)
            if resolution is HandoffResolution.CLEARED and profile.get("kill_switch_active"):
                raise BrowserPhoneHandoffError("browser_profile_kill_switch_active", status_code=409)
            if resolution is HandoffResolution.CLEARED and profile.get("unclosed_session_id") is not None:
                raise BrowserPhoneHandoffError("browser_profile_session_unclosed", status_code=409)

            next_status = (
                HandoffStatus.RESUMED
                if resolution is HandoffResolution.CLEARED
                else HandoffStatus.CANCELLED
            )
            resolved = replace(
                record,
                status=next_status,
                resolution=resolution,
                resolved_at=now_iso,
            )
            # Persist single-use resolution BEFORE mutating profile so a replay can never execute twice.
            updated = dict(records)
            updated[handoff_id] = resolved
            self._persist_owner_handoffs(owner_principal_id, owner_session_id, updated)

            try:
                updated_profile = self._profile_service.resume_from_handoff(
                    owner_principal_id,
                    owner_session_id,
                    handoff_id=handoff_id,
                    cancelled=(resolution is HandoffResolution.CANCELLED),
                )
            except DedicatedProfileError as exc:
                raise BrowserPhoneHandoffError(exc.code, status_code=exc.status_code) from exc

            return {
                **resolved.to_public_dict(),
                "profile": updated_profile,
            }


browser_phone_handoff_service = BrowserPhoneHandoffService()


def reset_browser_phone_handoff_service() -> None:
    browser_phone_handoff_service.reset_for_tests()

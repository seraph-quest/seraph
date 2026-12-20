"""Governed desktop accessibility service with write-ahead ledger and exclusive input lane (#1315)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import stat
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy.exc import IntegrityError

from src.utils.background import run_in_tracked_thread, track_task
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

from .models import (
    MUTATING_ACTIONS,
    AccessibilityTreeSnapshot,
    DesktopActionKind,
    DesktopActionRequest,
    DesktopApprovalMintRequest,
    DesktopApprovalMintResponse,
    DesktopApprovalRequestPayload,
    DesktopControlErrorCode,
    DesktopControlStatus,
    DesktopDriverMode,
    DesktopGrantScope,
    DesktopLedgerEntry,
    DesktopLedgerStatus,
    InputLaneState,
)

_ACTION_VALUES = ", ".join(f"'{a.value}'" for a in DesktopActionKind)
_STATUS_VALUES = ", ".join(f"'{s.value}'" for s in DesktopLedgerStatus)

DESKTOP_CONTROL_APPROVAL_SECRET_VAULT_KEY = "desktop_control.approval_hmac_key"
DESKTOP_CONTROL_SECRET_OWNER = "system:desktop_control"
DESKTOP_APPROVAL_TOOL_NAME = "desktop_control.act"

_CANCEL_LEDGER_SQLITE_TIMEOUT_SECONDS = 0.2
_CANCEL_LEDGER_WAIT_SECONDS = 0.5
_MIN_VAULT_SECRET_BYTES = 32
_DESTRUCTIVE_ELEMENT_MARKERS = (
    "delete",
    "erase",
    "destroy",
    "wipe",
    "purge",
    "remove_permanently",
    "confirm_payment",
    "submit_purchase",
    "send_payment",
)


class DesktopControlError(Exception):
    def __init__(self, code: DesktopControlErrorCode, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class AccessibilityAdapter(Protocol):
    """Platform accessibility adapter contract (zero ambient input authority)."""

    @property
    def available(self) -> bool: ...

    async def read_tree(self, app_id: str) -> AccessibilityTreeSnapshot: ...

    async def perform_action(
        self,
        app_id: str,
        action_kind: DesktopActionKind,
        element_id: str,
        text: str,
    ) -> None: ...


class UnconfiguredDesktopAdapter:
    """Fail-closed default adapter: refuses real OS input until explicitly wired."""

    @property
    def available(self) -> bool:
        return False

    @property
    def driver_mode(self) -> DesktopDriverMode:
        return DesktopDriverMode.UNCONFIGURED

    @property
    def paired_node_id(self) -> str | None:
        return None

    @property
    def paired_node_platform(self) -> str | None:
        return None

    async def read_tree(self, app_id: str) -> AccessibilityTreeSnapshot:
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "No platform accessibility adapter is configured on this host.",
            status_code=503,
        )

    async def perform_action(
        self,
        app_id: str,
        action_kind: DesktopActionKind,
        element_id: str,
        text: str,
    ) -> None:
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "No platform accessibility adapter is configured on this host.",
            status_code=503,
        )


class FakeAccessibilityAdapter:
    """Deterministic in-memory fake accessibility tree for provider/OS-free tests."""

    def __init__(self, trees: dict[str, AccessibilityTreeSnapshot] | None = None) -> None:
        self.trees: dict[str, AccessibilityTreeSnapshot] = dict(trees or {})
        self.actions: list[tuple[str, DesktopActionKind, str, str]] = []
        self.fail_next: Exception | None = None
        self.gate: asyncio.Event | None = None
        self.entered: asyncio.Event | None = None

    @property
    def available(self) -> bool:
        return True

    @property
    def driver_mode(self) -> DesktopDriverMode:
        return DesktopDriverMode.FAKE_TEST

    @property
    def paired_node_id(self) -> str | None:
        return None

    @property
    def paired_node_platform(self) -> str | None:
        return None

    async def read_tree(self, app_id: str) -> AccessibilityTreeSnapshot:
        tree = self.trees.get(app_id)
        if tree is None:
            raise DesktopControlError(
                DesktopControlErrorCode.APP_NOT_FOUND,
                f"Application '{app_id}' is not present.",
                status_code=404,
            )
        return tree

    async def perform_action(
        self,
        app_id: str,
        action_kind: DesktopActionKind,
        element_id: str,
        text: str,
    ) -> None:
        if self.entered is not None:
            self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_next is not None:
            exc = self.fail_next
            self.fail_next = None
            raise exc
        self.actions.append((app_id, action_kind, element_id, text))


def is_destructive_action(
    *,
    action_kind: DesktopActionKind,
    element_id: str,
    destructive: bool = False,
) -> bool:
    """Return True when a desktop action is destructive and requires a verified screenshot preview."""
    if action_kind not in MUTATING_ACTIONS:
        return False
    if destructive:
        return True
    lowered = element_id.strip().lower()
    return any(marker in lowered for marker in _DESTRUCTIVE_ELEMENT_MARKERS)


def resolve_text_sha256(*, text: str = "", text_sha256: str | None = None) -> str:
    """Compute or verify the SHA-256 digest of text without persisting plaintext secrets."""
    computed = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if text_sha256 is not None:
        if text and not hmac.compare_digest(computed, text_sha256):
            raise DesktopControlError(
                DesktopControlErrorCode.ACTION_INVALID,
                "Provided text does not match text_sha256.",
                status_code=422,
            )
        return text_sha256
    return computed


def compute_desktop_approval_fingerprint(
    *,
    owner_principal_id: str,
    app_id: str,
    action_kind: DesktopActionKind,
    element_id: str,
    text_sha256: str,
    idempotency_key: str,
    destructive: bool = False,
    screenshot_preview_sha256: str | None = None,
) -> str:
    """Compute canonical exact binding fingerprint stored on the ApprovalRequest row."""
    payload: dict[str, Any] = {
        "v": 1,
        "owner": owner_principal_id,
        "app_id": app_id,
        "action": action_kind.value,
        "element_id": element_id,
        "text_sha256": text_sha256,
        "idempotency_key": idempotency_key,
    }
    if destructive or screenshot_preview_sha256 is not None:
        payload["destructive"] = bool(destructive)
        payload["screenshot_preview_sha256"] = screenshot_preview_sha256
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def compute_approval_token_for_digest(
    *,
    secret: bytes,
    owner_principal_id: str,
    app_id: str,
    action_kind: DesktopActionKind,
    element_id: str,
    text_sha256: str,
    idempotency_key: str,
    expires_at: int,
    destructive: bool = False,
    screenshot_preview_sha256: str | None = None,
) -> str:
    """Compute exact single-use HMAC-SHA256 approval binding from a pre-hashed text digest."""
    payload: dict[str, Any] = {
        "v": 1,
        "owner": owner_principal_id,
        "app_id": app_id,
        "action": action_kind.value,
        "element_id": element_id,
        "text_sha256": text_sha256,
        "idempotency_key": idempotency_key,
        "expires_at": int(expires_at),
    }
    if destructive or screenshot_preview_sha256 is not None:
        payload["destructive"] = bool(destructive)
        payload["screenshot_preview_sha256"] = screenshot_preview_sha256
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(secret, canonical.encode("ascii"), hashlib.sha256).hexdigest()


def compute_approval_token(
    *,
    secret: bytes,
    owner_principal_id: str,
    app_id: str,
    action_kind: DesktopActionKind,
    element_id: str,
    text: str,
    idempotency_key: str,
    expires_at: int,
    destructive: bool = False,
    screenshot_preview_sha256: str | None = None,
) -> str:
    """Compute exact single-use HMAC-SHA256 approval binding for one mutating desktop action."""
    text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return compute_approval_token_for_digest(
        secret=secret,
        owner_principal_id=owner_principal_id,
        app_id=app_id,
        action_kind=action_kind,
        element_id=element_id,
        text_sha256=text_sha,
        idempotency_key=idempotency_key,
        expires_at=expires_at,
        destructive=destructive,
        screenshot_preview_sha256=screenshot_preview_sha256,
    )


def _decode_vault_secret_hex(raw: str) -> bytes:
    cleaned = raw.strip()
    try:
        decoded = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise DesktopControlError(
            DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
            "Stored desktop control approval secret is malformed.",
            status_code=503,
        ) from exc
    if len(decoded) < _MIN_VAULT_SECRET_BYTES:
        raise DesktopControlError(
            DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
            "Stored desktop control approval secret is shorter than required.",
            status_code=503,
        )
    return decoded


async def load_or_create_vault_approval_secret(*, vault_repo: Any | None = None) -> bytes:
    """Resolve the vault-backed desktop control HMAC secret, create-once via CSPRNG.

    Uses ``vault_repository.create_in`` inside ``get_session`` so concurrent first-use callers
    never overwrite each other, never logs secret material, and converts every DB/vault failure
    to ``DesktopControlError(APPROVAL_SECRET_UNAVAILABLE, status_code=503)``.
    """
    from src.db.engine import get_session
    from src.vault.repository import vault_repository

    repo = vault_repo if vault_repo is not None else vault_repository
    try:
        existing = await repo.get(
            DESKTOP_CONTROL_APPROVAL_SECRET_VAULT_KEY,
            owner_principal_id=DESKTOP_CONTROL_SECRET_OWNER,
        )
    except DesktopControlError:
        raise
    except Exception as exc:
        raise DesktopControlError(
            DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
            "Vault is unavailable while loading desktop control approval secret.",
            status_code=503,
        ) from exc

    if isinstance(existing, str) and existing.strip():
        return _decode_vault_secret_hex(existing)

    generated = secrets.token_bytes(32)
    try:
        create_in = getattr(repo, "create_in", None)
        if callable(create_in):
            async with get_session() as db:
                await create_in(
                    db,
                    DESKTOP_CONTROL_APPROVAL_SECRET_VAULT_KEY,
                    generated.hex(),
                    owner_principal_id=DESKTOP_CONTROL_SECRET_OWNER,
                )
        else:
            await repo.store(
                DESKTOP_CONTROL_APPROVAL_SECRET_VAULT_KEY,
                generated.hex(),
                description="Single-use HMAC signing key for desktop accessibility control approvals",
                owner_principal_id=DESKTOP_CONTROL_SECRET_OWNER,
            )
        return generated
    except (PermissionError, IntegrityError):
        # Another concurrent caller persisted first (create_in raises PermissionError("vault_secret_exists")
        # or SQLite UNIQUE constraint raises IntegrityError); re-read the winning key fail-closed.
        try:
            reread = await repo.get(
                DESKTOP_CONTROL_APPROVAL_SECRET_VAULT_KEY,
                owner_principal_id=DESKTOP_CONTROL_SECRET_OWNER,
            )
        except DesktopControlError:
            raise
        except Exception as exc:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
                "Vault is unavailable while reloading desktop control approval secret.",
                status_code=503,
            ) from exc
        if isinstance(reread, str) and reread.strip():
            return _decode_vault_secret_hex(reread)
        raise DesktopControlError(
            DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
            "Failed to resolve desktop control approval secret after concurrent initialization.",
            status_code=503,
        ) from None
    except DesktopControlError:
        raise
    except Exception as exc:
        raise DesktopControlError(
            DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
            "Vault is unavailable while persisting desktop control approval secret.",
            status_code=503,
        ) from exc


class DesktopControlService:
    """Fail-closed desktop control owner with single input lane and write-ahead SQLite ledger."""

    def __init__(
        self,
        *,
        ledger_path: Path,
        approval_secret: bytes | None = None,
        secret_provider: Callable[[], Awaitable[bytes]] | None = None,
        adapter: AccessibilityAdapter | None = None,
        screenshot_preview_verifier: Callable[[str, str], bool] | None = None,
    ) -> None:
        if approval_secret is not None:
            if not approval_secret or len(approval_secret) < 16:
                raise ValueError("approval_secret must be at least 16 bytes")
        elif secret_provider is None:
            raise ValueError("either approval_secret or secret_provider must be provided")
        raw_path = Path(ledger_path).expanduser()
        if raw_path.is_symlink() or raw_path.parent.is_symlink():
            raise OSError("Refusing symlinked desktop control ledger path or parent directory.")
        self._ledger_path = raw_path
        self._ensure_secure_parent()
        self._approval_secret: bytes | None = approval_secret
        self._secret_provider: Callable[[], Awaitable[bytes]] | None = secret_provider
        self._secret_lock = asyncio.Lock()
        self._adapter: AccessibilityAdapter = adapter if adapter is not None else UnconfiguredDesktopAdapter()
        self._screenshot_preview_verifier = screenshot_preview_verifier
        self._registered_previews: dict[str, set[str]] = {}
        self._enabled = False
        self._lane_owner: str | None = None
        self._lane_state = InputLaneState.IDLE
        self._active_holder: str | None = None
        self._holder_owner: str | None = None
        self._revoked_by: str | None = None
        self._grants: dict[str, dict[str, frozenset[DesktopActionKind]]] = {}
        self._lane_lock = asyncio.Lock()
        self._init_db()

    @property
    def adapter(self) -> AccessibilityAdapter:
        return self._adapter

    def register_screenshot_preview(self, owner_principal_id: str, preview_sha256: str) -> None:
        """Record a server-verified screenshot preview digest for an operator's destructive action."""
        self._registered_previews.setdefault(owner_principal_id, set()).add(preview_sha256)

    async def ensure_approval_secret(self) -> bytes:
        """Resolve and cache the vault-backed HMAC approval secret fail-closed."""
        if self._approval_secret is not None:
            return self._approval_secret
        async with self._secret_lock:
            if self._approval_secret is not None:
                return self._approval_secret
            if self._secret_provider is None:
                raise DesktopControlError(
                    DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
                    "Desktop control approval secret provider is not configured.",
                    status_code=503,
                )
            resolved = await self._secret_provider()
            if not isinstance(resolved, bytes) or len(resolved) < 16:
                raise DesktopControlError(
                    DesktopControlErrorCode.APPROVAL_SECRET_UNAVAILABLE,
                    "Resolved desktop control approval secret is invalid.",
                    status_code=503,
                )
            self._approval_secret = resolved
            return resolved

    def _ensure_secure_parent(self) -> None:
        parent = self._ledger_path.parent
        if parent.is_symlink() or self._ledger_path.is_symlink():
            raise OSError("Refusing symlinked desktop control ledger directory or file.")
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        o_directory = getattr(os, "O_DIRECTORY", 0)
        dir_fd = os.open(str(parent), os.O_RDONLY | o_directory | nofollow)
        try:
            dir_st = os.fstat(dir_fd)
            if not stat.S_ISDIR(dir_st.st_mode):
                raise OSError("Desktop control ledger parent is not a directory.")
            os.fchmod(dir_fd, 0o700)
        finally:
            os.close(dir_fd)
        flags = os.O_CREAT | os.O_RDWR | nofollow
        fd = os.open(str(self._ledger_path), flags, 0o600)
        try:
            file_st = os.fstat(fd)
            if not stat.S_ISREG(file_st.st_mode):
                raise OSError("Desktop control ledger path is not a regular file.")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._tighten_file_modes()

    def _tighten_file_modes(self) -> None:
        """Tighten DB and WAL/SHM sidecar permissions via O_NOFOLLOW + fchmod (TOCTOU-safe)."""
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{self._ledger_path}{suffix}")
            try:
                fd = os.open(str(candidate), os.O_RDONLY | nofollow)
            except FileNotFoundError:
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f"Desktop control ledger artifact '{candidate.name}' is not a regular file.")
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)

    def _connect(self, *, timeout: float = 10.0) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._ledger_path), isolation_level=None, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=FULL")
        self._tighten_file_modes()
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS desktop_control_ledger (
                    owner_principal_id TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    app_id TEXT NOT NULL,
                    action_kind TEXT NOT NULL CHECK (action_kind IN ({_ACTION_VALUES})),
                    element_id TEXT NOT NULL,
                    text_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ({_STATUS_VALUES})),
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (owner_principal_id, idempotency_key)
                )
                """
            )
            # Tighten while WAL/SHM sidecars are open on disk (#1676).
            self._tighten_file_modes()
        finally:
            conn.close()
        self._tighten_file_modes()

    def _now_iso(self) -> str:
        return get_clock().now(timezone.utc).isoformat()

    def _now_epoch(self) -> int:
        return int(get_clock().now(timezone.utc).timestamp())

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> DesktopLedgerEntry:
        return DesktopLedgerEntry(
            owner_principal_id=str(row["owner_principal_id"]),
            idempotency_key=str(row["idempotency_key"]),
            app_id=str(row["app_id"]),
            action_kind=DesktopActionKind(str(row["action_kind"])),
            element_id=str(row["element_id"]),
            text_sha256=str(row["text_sha256"]),
            status=DesktopLedgerStatus(str(row["status"])),
            reason=str(row["reason"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _write_ahead_record(
        self,
        *,
        owner_principal_id: str,
        req: DesktopActionRequest,
        text_sha256: str,
        status: DesktopLedgerStatus,
        reason: str = "",
    ) -> None:
        """Atomically insert ledger row BEFORE performing any input; duplicate refuses replay."""
        now = self._now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO desktop_control_ledger (
                        owner_principal_id, idempotency_key, app_id, action_kind,
                        element_id, text_sha256, status, reason, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        owner_principal_id,
                        req.idempotency_key,
                        req.app_id,
                        req.action_kind.value,
                        req.element_id,
                        text_sha256,
                        status.value,
                        reason[:240],
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                # Tighten while WAL/SHM sidecars are actively open (#1676).
                self._tighten_file_modes()
            except sqlite3.IntegrityError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise DesktopControlError(
                    DesktopControlErrorCode.ACTION_ALREADY_RECORDED,
                    "This action idempotency key is already recorded in the ledger and will never be replayed.",
                    status_code=409,
                ) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        self._tighten_file_modes()

    def _update_ledger(
        self,
        *,
        owner_principal_id: str,
        idempotency_key: str,
        status: DesktopLedgerStatus,
        reason: str = "",
        timeout: float = 10.0,
    ) -> None:
        now = self._now_iso()
        conn = self._connect(timeout=timeout)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    UPDATE desktop_control_ledger
                    SET status = ?, reason = ?, updated_at = ?
                    WHERE owner_principal_id = ? AND idempotency_key = ?
                    """,
                    (status.value, reason[:240], now, owner_principal_id, idempotency_key),
                )
                conn.execute("COMMIT")
                # Tighten while WAL/SHM sidecars are actively open (#1676).
                self._tighten_file_modes()
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        self._tighten_file_modes()

    def _get_ledger_entry(self, owner_principal_id: str, idempotency_key: str) -> DesktopLedgerEntry | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT owner_principal_id, idempotency_key, app_id, action_kind,
                       element_id, text_sha256, status, reason, created_at, updated_at
                FROM desktop_control_ledger
                WHERE owner_principal_id = ? AND idempotency_key = ?
                """,
                (owner_principal_id, idempotency_key),
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_entry(row) if row is not None else None

    def _count_ledger(self, owner_principal_id: str) -> tuple[int, int]:
        conn = self._connect()
        try:
            total_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM desktop_control_ledger WHERE owner_principal_id = ?",
                (owner_principal_id,),
            ).fetchone()
            in_doubt_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM desktop_control_ledger
                WHERE owner_principal_id = ? AND status = ?
                """,
                (owner_principal_id, DesktopLedgerStatus.RECORDED.value),
            ).fetchone()
        finally:
            conn.close()
        return int(total_row["cnt"]), int(in_doubt_row["cnt"])

    def list_ledger(self, owner_principal_id: str, *, limit: int = 50) -> tuple[DesktopLedgerEntry, ...]:
        bounded = max(1, min(200, limit))
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT owner_principal_id, idempotency_key, app_id, action_kind,
                       element_id, text_sha256, status, reason, created_at, updated_at
                FROM desktop_control_ledger
                WHERE owner_principal_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (owner_principal_id, bounded),
            ).fetchall()
        finally:
            conn.close()
        return tuple(self._row_to_entry(r) for r in rows)

    def status(self, owner_principal_id: str) -> DesktopControlStatus:
        owner_grants = self._grants.get(owner_principal_id, {})
        scopes = tuple(
            DesktopGrantScope(app_id=app_id, allowed_actions=tuple(sorted(actions, key=lambda a: a.value)))
            for app_id, actions in sorted(owner_grants.items())
        )
        total_count, in_doubt_count = self._count_ledger(owner_principal_id)
        visible_holder = self._active_holder if self._holder_owner == owner_principal_id else None
        visible_enabled = self._enabled and self._lane_owner == owner_principal_id
        snapshot_hook = getattr(self._adapter, "adapter_status", None)
        if callable(snapshot_hook):
            adapter_available, driver_mode, paired_node_id, paired_node_platform = snapshot_hook()
        else:
            adapter_available = self._adapter.available
            raw_driver_mode = getattr(self._adapter, "driver_mode", None)
            driver_mode = (
                raw_driver_mode
                if isinstance(raw_driver_mode, DesktopDriverMode)
                else (DesktopDriverMode.FAKE_TEST if adapter_available else DesktopDriverMode.UNCONFIGURED)
            )
            raw_node_id = getattr(self._adapter, "paired_node_id", None)
            raw_platform = getattr(self._adapter, "paired_node_platform", None)
            paired_node_id = raw_node_id if isinstance(raw_node_id, str) else None
            paired_node_platform = raw_platform if isinstance(raw_platform, str) else None
        return DesktopControlStatus(
            enabled=visible_enabled,
            lane_state=self._lane_state,
            active_holder=visible_holder,
            adapter_available=adapter_available,
            driver_mode=driver_mode,
            paired_node_id=paired_node_id,
            paired_node_platform=paired_node_platform,
            grants=scopes,
            recent_ledger_count=total_count,
            in_doubt_count=in_doubt_count,
        )

    def _assert_lane_owner(self, owner_principal_id: str) -> None:
        if self._lane_owner is not None and self._lane_owner != owner_principal_id:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_OWNER_MISMATCH,
                "Another operator currently owns the desktop input lane.",
                status_code=403,
            )

    def toggle(self, owner_principal_id: str, *, enabled: bool) -> None:
        """Enable or disable the lane for the owning operator; never silently clears REVOKED or HELD."""
        if self._lane_state == InputLaneState.REVOKED:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_REVOKED,
                "Desktop control lane is revoked; call reset after in-flight actions finish.",
                status_code=409,
            )
        self._assert_lane_owner(owner_principal_id)
        if enabled:
            self._enabled = True
            self._lane_owner = owner_principal_id
        else:
            self._enabled = False
            if not self._lane_lock.locked():
                self._lane_owner = None
                self._active_holder = None
                self._holder_owner = None
                self._lane_state = InputLaneState.IDLE

    def set_grants(self, owner_principal_id: str, grants: list[DesktopGrantScope]) -> None:
        if self._lane_state == InputLaneState.REVOKED:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_REVOKED,
                "Desktop control lane is revoked; call reset before configuring grants.",
                status_code=409,
            )
        self._assert_lane_owner(owner_principal_id)
        mapping: dict[str, frozenset[DesktopActionKind]] = {}
        for g in grants:
            if g.app_id in mapping:
                raise DesktopControlError(
                    DesktopControlErrorCode.GRANT_INVALID,
                    f"Duplicate grant scope for app '{g.app_id}'.",
                    status_code=422,
                )
            mapping[g.app_id] = frozenset(g.allowed_actions)
        self._grants[owner_principal_id] = mapping

    def revoke(self, owner_principal_id: str) -> None:
        """Emergency stop: immediately halt subsequent/queued actions and clear ALL grants."""
        if self._lane_state != InputLaneState.REVOKED:
            self._revoked_by = owner_principal_id
        self._enabled = False
        self._lane_state = InputLaneState.REVOKED
        self._lane_owner = None
        self._grants.clear()
        revoke_hook = getattr(self._adapter, "revoke", None)
        if callable(revoke_hook):
            revoke_hook()

    def reset_lane(self, owner_principal_id: str) -> None:
        """Explicitly clear a REVOKED lane only after no adapter call is in flight."""
        if self._lane_lock.locked():
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_BUSY,
                "An in-flight desktop action has not finished yet; cannot reset lane.",
                status_code=409,
            )
        if self._lane_state != InputLaneState.REVOKED:
            return
        if self._revoked_by is not None and self._revoked_by != owner_principal_id:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_OWNER_MISMATCH,
                "Only the operator who revoked the lane may reset it.",
                status_code=403,
            )
        self._lane_state = InputLaneState.IDLE
        self._revoked_by = None
        self._lane_owner = None
        self._active_holder = None
        self._holder_owner = None
        self._enabled = False
        reset_hook = getattr(self._adapter, "reset", None)
        if callable(reset_hook):
            reset_hook()

    def _check_grant(self, owner_principal_id: str, app_id: str, action_kind: DesktopActionKind) -> None:
        if self._lane_state == InputLaneState.REVOKED:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_REVOKED,
                "Desktop control lane has been revoked.",
                status_code=409,
            )
        if not self._enabled or self._lane_owner != owner_principal_id:
            raise DesktopControlError(
                DesktopControlErrorCode.CONTROL_DISABLED,
                "Desktop control is turned off for this operator.",
                status_code=403,
            )
        allowed = self._grants.get(owner_principal_id, {}).get(app_id)
        if not allowed or action_kind not in allowed:
            raise DesktopControlError(
                DesktopControlErrorCode.GRANT_DENIED,
                f"Action '{action_kind.value}' is not granted for app '{app_id}'.",
                status_code=403,
            )

    def _check_destructive_preview(
        self,
        *,
        owner_principal_id: str,
        action_kind: DesktopActionKind,
        element_id: str,
        destructive: bool,
        screenshot_preview_sha256: str | None,
    ) -> None:
        if not is_destructive_action(
            action_kind=action_kind,
            element_id=element_id,
            destructive=destructive,
        ):
            return
        if not screenshot_preview_sha256:
            raise DesktopControlError(
                DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED,
                "Destructive desktop actions require a verified screenshot preview digest.",
                status_code=403,
            )
        if self._screenshot_preview_verifier is not None:
            if not self._screenshot_preview_verifier(owner_principal_id, screenshot_preview_sha256):
                raise DesktopControlError(
                    DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED,
                    "Screenshot preview digest does not match a verified recent capture for this operator.",
                    status_code=403,
                )
        else:
            known = self._registered_previews.get(owner_principal_id, set())
            if screenshot_preview_sha256 not in known:
                raise DesktopControlError(
                    DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED,
                    "Screenshot preview digest was not issued for this operator.",
                    status_code=403,
                )

    def _verify_approval(self, owner_principal_id: str, req: DesktopActionRequest, *, secret: bytes) -> None:
        if req.action_kind not in MUTATING_ACTIONS:
            return
        self._check_destructive_preview(
            owner_principal_id=owner_principal_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )
        if not req.approval_token or req.approval_expires_at is None:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_REQUIRED,
                "Mutating desktop actions require an exact operator approval token and expiry.",
                status_code=403,
            )
        if req.approval_expires_at <= self._now_epoch():
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_EXPIRED,
                "Desktop action approval token has expired.",
                status_code=403,
            )
        expected = compute_approval_token(
            secret=secret,
            owner_principal_id=owner_principal_id,
            app_id=req.app_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            text=req.text,
            idempotency_key=req.idempotency_key,
            expires_at=req.approval_expires_at,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )
        if not hmac.compare_digest(req.approval_token.encode("ascii"), expected.encode("ascii")):
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_MISMATCH,
                "Approval token does not match the exact owner, app, action, element, text, key, and expiry.",
                status_code=403,
            )

    async def request_approval(
        self,
        *,
        owner_principal_id: str,
        operator_session_id: str,
        req: DesktopApprovalRequestPayload,
        approval_repo: Any | None = None,
    ) -> dict[str, Any]:
        """Create a pending operator ApprovalRequest in src/approval/ bound to exact action parameters."""
        from src.approval.repository import approval_repository

        self._check_grant(owner_principal_id, req.app_id, req.action_kind)
        self._check_destructive_preview(
            owner_principal_id=owner_principal_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )
        text_sha256 = resolve_text_sha256(text=req.text, text_sha256=req.text_sha256)
        fingerprint = compute_desktop_approval_fingerprint(
            owner_principal_id=owner_principal_id,
            app_id=req.app_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            text_sha256=text_sha256,
            idempotency_key=req.idempotency_key,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )
        now = get_clock().now(timezone.utc)
        expires_at_dt = now + timedelta(seconds=req.ttl_seconds)
        repo = approval_repo if approval_repo is not None else approval_repository
        row = await repo.get_or_create_pending(
            session_id=operator_session_id,
            tool_name=DESKTOP_APPROVAL_TOOL_NAME,
            risk_level="high",
            summary=f"Desktop {req.action_kind.value} on {req.app_id} ({req.element_id})",
            fingerprint=fingerprint,
            details={
                "conversation_id": operator_session_id,
                "owner_principal_id": owner_principal_id,
                "operator_session_id": operator_session_id,
                "approval_owner_principal_id": owner_principal_id,
                "approval_owner_operator_session_id": operator_session_id,
                "app_id": req.app_id,
                "action_kind": req.action_kind.value,
                "element_id": req.element_id,
                "text_sha256": text_sha256,
                "idempotency_key": req.idempotency_key,
                "destructive": req.destructive,
                "screenshot_preview_sha256": req.screenshot_preview_sha256,
                "expires_at": expires_at_dt.timestamp(),
            },
        )
        row_expires = getattr(row, "expires_at", None)
        if isinstance(row_expires, datetime):
            if row_expires.tzinfo is None:
                row_expires = row_expires.replace(tzinfo=timezone.utc)
            expires_epoch = int(row_expires.timestamp())
        else:
            expires_epoch = int(expires_at_dt.timestamp())
        return {
            "approval_id": str(row.id),
            "status": str(row.status),
            "fingerprint": fingerprint,
            "app_id": req.app_id,
            "action_kind": req.action_kind.value,
            "element_id": req.element_id,
            "text_sha256": text_sha256,
            "idempotency_key": req.idempotency_key,
            "destructive": req.destructive,
            "screenshot_preview_sha256": req.screenshot_preview_sha256,
            "expires_at": expires_epoch,
        }

    async def mint_approval_token(
        self,
        *,
        owner_principal_id: str,
        operator_session_id: str,
        req: DesktopApprovalMintRequest,
        approval_repo: Any | None = None,
    ) -> DesktopApprovalMintResponse:
        """Atomically consume one operator-approved ApprovalRequest and mint a single-use HMAC token."""
        from src.approval.repository import approval_repository

        self._check_grant(owner_principal_id, req.app_id, req.action_kind)
        self._check_destructive_preview(
            owner_principal_id=owner_principal_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )
        text_sha256 = resolve_text_sha256(text=req.text, text_sha256=req.text_sha256)
        expected_fingerprint = compute_desktop_approval_fingerprint(
            owner_principal_id=owner_principal_id,
            app_id=req.app_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            text_sha256=text_sha256,
            idempotency_key=req.idempotency_key,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )
        repo = approval_repo if approval_repo is not None else approval_repository
        row = await repo.get(req.approval_id)
        if row is None:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_REQUIRED,
                "Operator approval request was not found.",
                status_code=403,
            )
        row_owner = str(getattr(row, "owner_principal_id", None) or "").strip()
        row_op_session = str(getattr(row, "operator_session_id", None) or "").strip()
        if row_owner != owner_principal_id or not row_op_session or row_op_session != operator_session_id:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_MISMATCH,
                "Approval request does not belong to the authenticated operator.",
                status_code=403,
            )
        if str(getattr(row, "tool_name", "")) != DESKTOP_APPROVAL_TOOL_NAME:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_MISMATCH,
                "Approval request is not scoped to desktop control.",
                status_code=403,
            )
        row_fingerprint = str(getattr(row, "fingerprint", "") or "")
        if not hmac.compare_digest(row_fingerprint, expected_fingerprint):
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_MISMATCH,
                "Approval request does not match the exact app, action, element, text, and idempotency key.",
                status_code=403,
            )
        row_status = str(getattr(row, "status", "") or "")
        if row_status == "consumed":
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_REPLAYED,
                "Operator approval has already been consumed.",
                status_code=403,
            )
        if row_status == "expired":
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_EXPIRED,
                "Operator approval has expired.",
                status_code=403,
            )
        if row_status != "approved":
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_REQUIRED,
                "Operator approval has not been granted.",
                status_code=403,
            )

        now = get_clock().now(timezone.utc)
        now_epoch = int(now.timestamp())
        row_expires = getattr(row, "expires_at", None)
        row_expires_epoch: int | None = None
        if isinstance(row_expires, datetime):
            aware_exp = row_expires.astimezone(timezone.utc) if row_expires.tzinfo else row_expires.replace(tzinfo=timezone.utc)
            if aware_exp <= now:
                raise DesktopControlError(
                    DesktopControlErrorCode.APPROVAL_EXPIRED,
                    "Operator approval has expired.",
                    status_code=403,
                )
            row_expires_epoch = int(aware_exp.timestamp())

        # Resolve the vault-backed HMAC secret BEFORE consuming the approval so a vault outage
        # never burns an unminted approval.
        secret = await self.ensure_approval_secret()

        consumed = await repo.consume_approved(
            session_id=getattr(row, "session_id", None) or operator_session_id,
            tool_name=DESKTOP_APPROVAL_TOOL_NAME,
            fingerprint=expected_fingerprint,
            owner_operator_session_id=operator_session_id,
            owner_principal_id=owner_principal_id,
            approval_id=req.approval_id,
        )
        if not consumed:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_REPLAYED,
                "Operator approval could not be consumed (expired, replayed, or owner mismatch).",
                status_code=403,
            )

        desired_expiry = now_epoch + req.ttl_seconds
        expires_at = min(desired_expiry, row_expires_epoch) if row_expires_epoch is not None else desired_expiry
        if expires_at <= now_epoch:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_EXPIRED,
                "Operator approval expired before token minting completed.",
                status_code=403,
            )
        token = compute_approval_token_for_digest(
            secret=secret,
            owner_principal_id=owner_principal_id,
            app_id=req.app_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            text_sha256=text_sha256,
            idempotency_key=req.idempotency_key,
            expires_at=expires_at,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )
        return DesktopApprovalMintResponse(
            approval_id=req.approval_id,
            approval_token=token,
            approval_expires_at=expires_at,
            app_id=req.app_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            text_sha256=text_sha256,
            idempotency_key=req.idempotency_key,
            destructive=req.destructive,
            screenshot_preview_sha256=req.screenshot_preview_sha256,
        )

    async def read_tree(self, owner_principal_id: str, app_id: str) -> AccessibilityTreeSnapshot:
        self._check_grant(owner_principal_id, app_id, DesktopActionKind.READ_TREE)
        snapshot = await self._adapter.read_tree(app_id)
        # Re-check grant after await in case a revoke arrived during the read.
        self._check_grant(owner_principal_id, app_id, DesktopActionKind.READ_TREE)
        return snapshot

    async def _invoke_adapter_action(self, req: DesktopActionRequest) -> None:
        metadata_hook = getattr(self._adapter, "perform_action_request", None)
        if callable(metadata_hook):
            await metadata_hook(req)
            return
        await self._adapter.perform_action(
            req.app_id,
            req.action_kind,
            req.element_id,
            req.text,
        )

    async def _record_cancelled_nonblocking(
        self,
        *,
        owner_principal_id: str,
        idempotency_key: str,
    ) -> None:
        """Offload cancelled-action ledger update via tracked task + bounded wait (#1676).

        Never blocks the asyncio event loop during SQLite contention so emergency revoke
        remains instantaneous; uses ``track_task`` with internal exception handling so
        teardown drains cleanly and never emits unretrieved task exceptions.
        """
        def _write() -> None:
            self._update_ledger(
                owner_principal_id=owner_principal_id,
                idempotency_key=idempotency_key,
                status=DesktopLedgerStatus.FAILED,
                reason="cancelled",
                timeout=_CANCEL_LEDGER_SQLITE_TIMEOUT_SECONDS,
            )

        async def _run_cleanup() -> None:
            try:
                await run_in_tracked_thread(
                    _write,
                    name=f"desktop-cancel-ledger:{idempotency_key}",
                )
            except (sqlite3.Error, OSError, asyncio.CancelledError) as exc:
                logger.warning(
                    "Desktop control cancelled-action ledger update skipped for %s (%s)",
                    idempotency_key,
                    type(exc).__name__,
                )

        cleanup_task = track_task(
            _run_cleanup(),
            name=f"desktop-cancel-cleanup:{idempotency_key}",
        )
        try:
            await asyncio.wait_for(
                asyncio.shield(cleanup_task),
                timeout=_CANCEL_LEDGER_WAIT_SECONDS,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass

    async def act(self, owner_principal_id: str, req: DesktopActionRequest) -> DesktopLedgerEntry:
        if req.action_kind == DesktopActionKind.READ_TREE:
            raise DesktopControlError(
                DesktopControlErrorCode.ACTION_INVALID,
                "Use read-tree for read-only accessibility snapshots.",
                status_code=422,
            )
        self._check_grant(owner_principal_id, req.app_id, req.action_kind)
        secret = await self.ensure_approval_secret()
        self._verify_approval(owner_principal_id, req, secret=secret)
        if not self._adapter.available:
            raise DesktopControlError(
                DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
                "No platform accessibility adapter is configured on this host.",
                status_code=503,
            )
        text_sha256 = hashlib.sha256(req.text.encode("utf-8")).hexdigest()

        async with self._lane_lock:
            # Re-check after acquiring the exclusive lane: a revoke or disable may have arrived while queued.
            if self._lane_state == InputLaneState.REVOKED:
                await asyncio.to_thread(
                    self._write_ahead_record,
                    owner_principal_id=owner_principal_id,
                    req=req,
                    text_sha256=text_sha256,
                    status=DesktopLedgerStatus.BLOCKED_REVOKED,
                    reason="revoked_before_execution",
                )
                raise DesktopControlError(
                    DesktopControlErrorCode.LANE_REVOKED,
                    "Desktop control was revoked before this action ran.",
                    status_code=409,
                )
            self._check_grant(owner_principal_id, req.app_id, req.action_kind)
            self._verify_approval(owner_principal_id, req, secret=secret)

            # Write-ahead record BEFORE calling adapter (crash never replays input).
            await asyncio.to_thread(
                self._write_ahead_record,
                owner_principal_id=owner_principal_id,
                req=req,
                text_sha256=text_sha256,
                status=DesktopLedgerStatus.RECORDED,
            )
            self._lane_state = InputLaneState.HELD
            self._active_holder = f"{req.app_id}:{req.action_kind.value}"
            self._holder_owner = owner_principal_id
            try:
                await self._invoke_adapter_action(req)
            except asyncio.CancelledError:
                await self._record_cancelled_nonblocking(
                    owner_principal_id=owner_principal_id,
                    idempotency_key=req.idempotency_key,
                )
                raise
            except Exception as exc:
                reason = exc.code.value if isinstance(exc, DesktopControlError) else type(exc).__name__
                await asyncio.to_thread(
                    self._update_ledger,
                    owner_principal_id=owner_principal_id,
                    idempotency_key=req.idempotency_key,
                    status=DesktopLedgerStatus.FAILED,
                    reason=reason,
                )
                raise
            else:
                await asyncio.to_thread(
                    self._update_ledger,
                    owner_principal_id=owner_principal_id,
                    idempotency_key=req.idempotency_key,
                    status=DesktopLedgerStatus.EXECUTED,
                )
            finally:
                self._active_holder = None
                self._holder_owner = None
                if self._lane_state != InputLaneState.REVOKED:
                    self._lane_state = InputLaneState.IDLE
                    if not self._enabled:
                        self._lane_owner = None

            entry = await asyncio.to_thread(self._get_ledger_entry, owner_principal_id, req.idempotency_key)
            if entry is None:
                raise DesktopControlError(
                    DesktopControlErrorCode.LEDGER_MISSING,
                    "Recorded ledger entry not found.",
                    status_code=500,
                )
            return entry

"""Governed desktop accessibility service with write-ahead ledger and exclusive input lane (#1315)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
from datetime import timezone
from pathlib import Path
from typing import Protocol

from src.utils.clock import get_clock

from .models import (
    MUTATING_ACTIONS,
    AccessibilityTreeSnapshot,
    DesktopActionKind,
    DesktopActionRequest,
    DesktopControlErrorCode,
    DesktopControlStatus,
    DesktopGrantScope,
    DesktopLedgerEntry,
    DesktopLedgerStatus,
    InputLaneState,
)

_ACTION_VALUES = ", ".join(f"'{a.value}'" for a in DesktopActionKind)
_STATUS_VALUES = ", ".join(f"'{s.value}'" for s in DesktopLedgerStatus)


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
) -> str:
    """Compute exact single-use HMAC-SHA256 approval binding for one mutating desktop action."""
    text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    payload = {
        "v": 1,
        "owner": owner_principal_id,
        "app_id": app_id,
        "action": action_kind.value,
        "element_id": element_id,
        "text_sha256": text_sha,
        "idempotency_key": idempotency_key,
        "expires_at": int(expires_at),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hmac.new(secret, canonical.encode("ascii"), hashlib.sha256).hexdigest()


class DesktopControlService:
    """Fail-closed desktop control owner with single input lane and write-ahead SQLite ledger."""

    def __init__(
        self,
        *,
        ledger_path: Path,
        approval_secret: bytes,
        adapter: AccessibilityAdapter | None = None,
    ) -> None:
        if not approval_secret or len(approval_secret) < 16:
            raise ValueError("approval_secret must be at least 16 bytes")
        raw_path = Path(ledger_path).expanduser()
        self._ledger_path = raw_path.parent.resolve() / raw_path.name
        self._ensure_secure_parent()
        self._approval_secret = approval_secret
        self._adapter: AccessibilityAdapter = adapter if adapter is not None else UnconfiguredDesktopAdapter()
        self._enabled = False
        self._lane_owner: str | None = None
        self._lane_state = InputLaneState.IDLE
        self._active_holder: str | None = None
        self._holder_owner: str | None = None
        self._revoked_by: str | None = None
        self._grants: dict[str, dict[str, frozenset[DesktopActionKind]]] = {}
        self._lane_lock = asyncio.Lock()
        self._init_db()

    def _ensure_secure_parent(self) -> None:
        parent = self._ledger_path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        fd = os.open(str(self._ledger_path), flags, 0o600)
        os.close(fd)
        self._tighten_file_modes()

    def _tighten_file_modes(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(f"{self._ledger_path}{suffix}")
            if candidate.exists() and not candidate.is_symlink():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._ledger_path), isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=FULL")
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
    ) -> None:
        now = self._now_iso()
        conn = self._connect()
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
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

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
        return DesktopControlStatus(
            enabled=visible_enabled,
            lane_state=self._lane_state,
            active_holder=visible_holder,
            adapter_available=self._adapter.available,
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

    def _verify_approval(self, owner_principal_id: str, req: DesktopActionRequest) -> None:
        if req.action_kind not in MUTATING_ACTIONS:
            return
        if not req.approval_token or req.approval_expires_at is None:
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_REQUIRED,
                "Mutating desktop actions require an exact operator approval token and expiry.",
                status_code=403,
            )
        if req.approval_expires_at < self._now_epoch():
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_EXPIRED,
                "Desktop action approval token has expired.",
                status_code=403,
            )
        expected = compute_approval_token(
            secret=self._approval_secret,
            owner_principal_id=owner_principal_id,
            app_id=req.app_id,
            action_kind=req.action_kind,
            element_id=req.element_id,
            text=req.text,
            idempotency_key=req.idempotency_key,
            expires_at=req.approval_expires_at,
        )
        if not hmac.compare_digest(req.approval_token.encode("ascii"), expected.encode("ascii")):
            raise DesktopControlError(
                DesktopControlErrorCode.APPROVAL_MISMATCH,
                "Approval token does not match the exact owner, app, action, element, text, key, and expiry.",
                status_code=403,
            )

    async def read_tree(self, owner_principal_id: str, app_id: str) -> AccessibilityTreeSnapshot:
        self._check_grant(owner_principal_id, app_id, DesktopActionKind.READ_TREE)
        snapshot = await self._adapter.read_tree(app_id)
        # Re-check grant after await in case a revoke arrived during the read.
        self._check_grant(owner_principal_id, app_id, DesktopActionKind.READ_TREE)
        return snapshot

    async def act(self, owner_principal_id: str, req: DesktopActionRequest) -> DesktopLedgerEntry:
        if req.action_kind == DesktopActionKind.READ_TREE:
            raise DesktopControlError(
                DesktopControlErrorCode.ACTION_INVALID,
                "Use read-tree for read-only accessibility snapshots.",
                status_code=422,
            )
        self._check_grant(owner_principal_id, req.app_id, req.action_kind)
        self._verify_approval(owner_principal_id, req)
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
            self._verify_approval(owner_principal_id, req)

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
                await self._adapter.perform_action(
                    req.app_id,
                    req.action_kind,
                    req.element_id,
                    req.text,
                )
            except asyncio.CancelledError:
                self._update_ledger(
                    owner_principal_id=owner_principal_id,
                    idempotency_key=req.idempotency_key,
                    status=DesktopLedgerStatus.FAILED,
                    reason="cancelled",
                )
                raise
            except Exception as exc:
                await asyncio.to_thread(
                    self._update_ledger,
                    owner_principal_id=owner_principal_id,
                    idempotency_key=req.idempotency_key,
                    status=DesktopLedgerStatus.FAILED,
                    reason=type(exc).__name__,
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

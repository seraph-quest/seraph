"""In-process authenticated relay for outbound paired-edge desktop RPC polling."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import tempfile
import threading
from collections import OrderedDict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from config.settings import settings
from src.utils.clock import get_clock

DEFAULT_RPC_TIMEOUT_SECONDS = 30.0
MAX_PENDING_PER_NODE = 16
MAX_POLL_WAIT_SECONDS = 25.0
MAX_WAITERS_PER_NODE = 8
MAX_COMPLETED_TRACKED = 512
MAX_RPC_ARGS_BYTES = 16 * 1024
MAX_RESULT_PAYLOAD_BYTES = 256 * 1024
_MAX_RESOLVED_LEDGER_FILES = 200
_SAFE_LEDGER_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,128}$")
_SAFE_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,128}$")


class NodeRpcMethod(StrEnum):
    DESKTOP_READ_TREE = "desktop.read_tree"
    DESKTOP_PERFORM_ACTION = "desktop.perform_action"
    DESKTOP_FRONTMOST_APP = "desktop.frontmost_app"
    EDGE_PROBE_CAPABILITIES = "edge.probe_capabilities"
    EDGE_MCP_CALL_TOOL = "edge.mcp_call_tool"


ALLOWED_NODE_RPC_METHODS: frozenset[str] = frozenset(m.value for m in NodeRpcMethod)


class NodeRpcLedgerStatus(StrEnum):
    IN_DOUBT = "in_doubt"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


def _ledger_dir(*, create: bool = False) -> Path:
    from src.workspace import canonical_workspace_root

    root = canonical_workspace_root(settings.workspace_dir)
    artifacts_dir = root / "artifacts"
    ledger_dir = artifacts_dir / "node-rpc-ledger"
    for ancestor in (artifacts_dir, ledger_dir):
        if ancestor.is_symlink():
            raise ValueError("node-rpc-ledger path must not traverse a symlink")
    if create:
        ledger_dir.mkdir(parents=True, exist_ok=True)
        for ancestor in (artifacts_dir, ledger_dir):
            if ancestor.is_symlink():
                raise ValueError("node-rpc-ledger path must not traverse a symlink")
    if ledger_dir.exists():
        resolved = ledger_dir.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("node-rpc-ledger path escapes canonical workspace root")
    return ledger_dir


def _prune_resolved_ledger_files(directory: Path) -> None:
    resolved_files: list[tuple[float, Path]] = []
    for path in directory.glob("*.json"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        if parsed.get("status") == NodeRpcLedgerStatus.IN_DOUBT.value:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        resolved_files.append((mtime, path))
    if len(resolved_files) <= _MAX_RESOLVED_LEDGER_FILES:
        return
    resolved_files.sort(key=lambda item: item[0])
    for _mtime, old_path in resolved_files[: len(resolved_files) - _MAX_RESOLVED_LEDGER_FILES]:
        try:
            if not old_path.is_symlink():
                old_path.unlink(missing_ok=True)
        except OSError:
            pass


def _write_ledger_record(request_id: str, record: dict[str, Any]) -> None:
    if not _SAFE_LEDGER_ID_RE.fullmatch(request_id):
        return
    directory = _ledger_dir(create=True)
    dir_resolved = directory.resolve()
    target = directory / f"{request_id}.json"
    if target.is_symlink():
        raise ValueError("node-rpc-ledger target must not be a symlink")
    if not target.resolve().is_relative_to(dir_resolved):
        raise ValueError("node-rpc-ledger target escapes ledger directory")
    encoded = json.dumps(record, sort_keys=True, ensure_ascii=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".nrpc-", suffix=".tmp", dir=str(directory))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if record.get("status") != NodeRpcLedgerStatus.IN_DOUBT.value:
        _prune_resolved_ledger_files(directory)


def get_node_rpc_ledger_entry(request_id: str) -> dict[str, Any] | None:
    """Read one persisted write-ahead ledger record by ``request_id``."""
    if not _SAFE_LEDGER_ID_RE.fullmatch(request_id):
        return None
    try:
        directory = _ledger_dir(create=False)
    except ValueError:
        return None
    if not directory.is_dir():
        return None
    target = directory / f"{request_id}.json"
    if not target.is_file() or target.is_symlink():
        return None
    try:
        if not target.resolve().is_relative_to(directory.resolve()):
            return None
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def list_in_doubt_node_rpc_calls(
    *,
    owner_principal_id: str,
    node_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return persisted ``in_doubt`` edge MCP calls for ``owner_principal_id`` (survives Core restart)."""
    owner = owner_principal_id.strip()
    clean_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
    if not owner:
        return []
    try:
        directory = _ledger_dir(create=False)
    except ValueError:
        return []
    if not directory.is_dir():
        return []
    dir_resolved = directory.resolve()
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if not path.resolve().is_relative_to(dir_resolved):
                continue
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        if parsed.get("status") != NodeRpcLedgerStatus.IN_DOUBT.value:
            continue
        if str(parsed.get("owner_principal_id") or "").strip() != owner:
            continue
        if clean_node is not None and str(parsed.get("node_id") or "").strip() != clean_node:
            continue
        records.append(parsed)
    return records

_ACTIVE_RPC_OWNER: ContextVar[str | None] = ContextVar(
    "desktop_rpc_relay_active_owner",
    default=None,
)


@contextmanager
def bind_desktop_rpc_owner(owner_principal_id: str | None) -> Iterator[None]:
    """Bind the authenticated operator principal for one desktop RPC dispatch."""
    token = _ACTIVE_RPC_OWNER.set(owner_principal_id)
    try:
        yield
    finally:
        _ACTIVE_RPC_OWNER.reset(token)


class DesktopRpcSubmitStatus(StrEnum):
    ACCEPTED = "accepted"
    NOT_FOUND = "not_found"
    ALREADY_COMPLETED = "already_completed"
    EXPIRED = "expired"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    INVALID_PAYLOAD = "invalid_payload"


@dataclass
class _PendingDesktopRpc:
    request_id: str
    owner_principal_id: str
    node_id: str
    method: str
    params: dict[str, Any]
    approval_token: str | None
    created_monotonic: float
    expires_monotonic: float
    expires_at: str
    future: asyncio.Future[dict[str, Any]]
    loop: asyncio.AbstractEventLoop
    delivered: bool = False
    expired: bool = False

    @property
    def node_key(self) -> tuple[str, str]:
        return (self.owner_principal_id, self.node_id)

    def to_poll_payload(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "method": self.method,
            "params": dict(self.params),
            "approval_token": self.approval_token,
            "expires_at": self.expires_at,
        }


def _resolve_future_result(
    loop: asyncio.AbstractEventLoop,
    future: asyncio.Future[dict[str, Any]],
    payload: dict[str, Any],
) -> None:
    def _complete() -> None:
        if not future.done():
            future.set_result(payload)

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        _complete()
        return
    try:
        if loop.is_closed():
            return
        loop.call_soon_threadsafe(_complete)
    except RuntimeError:
        return


def _cancel_future_threadsafe(
    loop: asyncio.AbstractEventLoop | None,
    future: asyncio.Future[Any],
) -> None:
    def _cancel() -> None:
        if not future.done():
            future.cancel()

    target_loop = loop
    if target_loop is None:
        try:
            target_loop = future.get_loop()
        except RuntimeError:
            return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is target_loop:
        _cancel()
        return
    try:
        if target_loop.is_closed():
            return
        target_loop.call_soon_threadsafe(_cancel)
    except RuntimeError:
        return


def _wake_waiter_threadsafe(waiter: asyncio.Future[None]) -> bool:
    """Wake a single poll waiter on its owning event loop; returns True if scheduled/completed."""
    if waiter.done():
        return False
    try:
        loop = waiter.get_loop()
    except RuntimeError:
        return False

    def _complete() -> None:
        if not waiter.done():
            waiter.set_result(None)

    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        if not waiter.done():
            waiter.set_result(None)
            return True
        return False
    try:
        if loop.is_closed():
            return False
        loop.call_soon_threadsafe(_complete)
        return True
    except RuntimeError:
        return False


class DesktopRpcRelay:
    """Bounded per-(owner_principal_id, node_id) command relay backed by asyncio.Future."""

    def __init__(
        self,
        *,
        default_timeout_seconds: float = DEFAULT_RPC_TIMEOUT_SECONDS,
        max_pending_per_node: int = MAX_PENDING_PER_NODE,
        max_poll_wait_seconds: float = MAX_POLL_WAIT_SECONDS,
        max_waiters_per_node: int = MAX_WAITERS_PER_NODE,
        max_completed_tracked: int = MAX_COMPLETED_TRACKED,
        max_result_payload_bytes: int = MAX_RESULT_PAYLOAD_BYTES,
    ) -> None:
        self._default_timeout_seconds = max(0.01, float(default_timeout_seconds))
        self._max_pending_per_node = max(1, int(max_pending_per_node))
        self._max_poll_wait_seconds = max(0.0, float(max_poll_wait_seconds))
        self._max_waiters_per_node = max(1, int(max_waiters_per_node))
        self._max_completed_tracked = max(1, int(max_completed_tracked))
        self._max_result_payload_bytes = max(256, int(max_result_payload_bytes))
        self._lock = threading.Lock()
        self._queues: dict[tuple[str, str], deque[str]] = {}
        self._in_flight: dict[str, _PendingDesktopRpc] = {}
        self._node_counts: dict[tuple[str, str], int] = {}
        self._waiters: dict[tuple[str, str], list[asyncio.Future[None]]] = {}
        self._completed: OrderedDict[str, tuple[str, str, float]] = OrderedDict()

    def _decrement_node_count(self, key: tuple[str, str]) -> None:
        remaining = self._node_counts.get(key, 0) - 1
        if remaining <= 0:
            self._node_counts.pop(key, None)
        else:
            self._node_counts[key] = remaining

    def _remove_from_queue(self, key: tuple[str, str], request_id: str) -> None:
        queue = self._queues.get(key)
        if queue is None:
            return
        try:
            queue.remove(request_id)
        except ValueError:
            pass
        if not queue:
            self._queues.pop(key, None)

    def _record_completed(
        self,
        request_id: str,
        owner_principal_id: str,
        node_id: str,
        expires_monotonic: float,
    ) -> None:
        self._completed[request_id] = (owner_principal_id, node_id, expires_monotonic)
        self._completed.move_to_end(request_id)
        while len(self._completed) > self._max_completed_tracked:
            self._completed.popitem(last=False)

    def _prune_expired_locked(self, now_mono: float) -> list[tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]]:
        to_cancel: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]] = []
        expired_ids = [
            rid
            for rid, entry in self._in_flight.items()
            if entry.expires_monotonic <= now_mono or entry.future.done()
        ]
        for rid in expired_ids:
            entry = self._in_flight.pop(rid, None)
            if entry is None:
                continue
            self._remove_from_queue(entry.node_key, rid)
            self._decrement_node_count(entry.node_key)
            if entry.expires_monotonic <= now_mono:
                entry.expired = True
            if not entry.future.done():
                to_cancel.append((entry.loop, entry.future))

        expired_completed = [
            rid for rid, (_owner, _node, exp) in self._completed.items() if exp <= now_mono
        ]
        for rid in expired_completed:
            self._completed.pop(rid, None)
        return to_cancel

    def _prune_expired(self, now_mono: float) -> None:
        with self._lock:
            to_cancel = self._prune_expired_locked(now_mono)
        for loop, future in to_cancel:
            _cancel_future_threadsafe(loop, future)

    def _finish_call(
        self,
        key: tuple[str, str],
        request_id: str,
        entry: _PendingDesktopRpc,
    ) -> tuple[bool, bool]:
        """Atomically detach an in-flight call and snapshot ``(delivered, expired)``."""
        with self._lock:
            removed = self._in_flight.pop(request_id, None)
            if removed is not None:
                self._remove_from_queue(key, request_id)
                self._decrement_node_count(key)
            return entry.delivered, entry.expired

    def _notify_waiters(self, key: tuple[str, str]) -> None:
        with self._lock:
            waiters = self._waiters.get(key)
            if not waiters:
                return
            snapshot = list(waiters)
        for waiter in snapshot:
            if _wake_waiter_threadsafe(waiter):
                return

    def _pop_next_undelivered_locked(
        self,
        key: tuple[str, str],
        now_mono: float,
    ) -> tuple[_PendingDesktopRpc | None, list[tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]]]:
        to_cancel: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[dict[str, Any]]]] = []
        queue = self._queues.get(key)
        if queue is None:
            return None, to_cancel
        while queue:
            rid = queue.popleft()
            entry = self._in_flight.get(rid)
            if entry is None or entry.delivered or entry.future.done():
                continue
            if entry.expires_monotonic <= now_mono:
                self._in_flight.pop(rid, None)
                self._decrement_node_count(key)
                entry.expired = True
                if not entry.future.done():
                    to_cancel.append((entry.loop, entry.future))
                continue
            entry.delivered = True
            if not queue:
                self._queues.pop(key, None)
            return entry, to_cancel
        self._queues.pop(key, None)
        return None, to_cancel

    async def call(
        self,
        node: Any,
        method: str,
        params: dict[str, Any],
        *,
        owner_principal_id: str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Enqueue one typed node RPC request for a paired node and await its response."""
        from src.nodes.mesh import MeshError

        owner = (owner_principal_id or _ACTIVE_RPC_OWNER.get() or "").strip()
        if not owner:
            raise MeshError("node_desktop_rpc_owner_required", status_code=403)
        node_id = str(getattr(node, "node_id", "") or "").strip()
        if not node_id:
            raise MeshError("node_desktop_rpc_node_required", status_code=400)
        if method not in ALLOWED_NODE_RPC_METHODS:
            raise MeshError("node_rpc_method_forbidden", status_code=403)
        if not isinstance(params, dict):
            raise MeshError("node_dispatch_args_invalid", status_code=400)
        try:
            encoded_params = json.dumps(params, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise MeshError("node_dispatch_args_invalid", status_code=400) from exc
        if len(encoded_params) > MAX_RPC_ARGS_BYTES:
            raise MeshError("node_dispatch_payload_too_large", status_code=413)

        clock = get_clock()
        now_mono = clock.monotonic()
        now_wall = clock.now(timezone.utc)
        now_iso = now_wall.isoformat().replace("+00:00", "Z")
        self._prune_expired(now_mono)

        key = (owner, node_id)
        with self._lock:
            if self._node_counts.get(key, 0) >= self._max_pending_per_node:
                raise MeshError("node_desktop_rpc_queue_full", status_code=429)

        timeout = (
            self._default_timeout_seconds
            if timeout_seconds is None
            else max(0.01, float(timeout_seconds))
        )
        request_id = f"drpc-{uuid4().hex}"
        expires_mono = now_mono + timeout
        expires_at = (now_wall + timedelta(seconds=timeout)).isoformat().replace("+00:00", "Z")
        raw_token = params.get("approval_token") if isinstance(params, dict) else None
        approval_token = raw_token if isinstance(raw_token, str) and raw_token else None

        is_edge_mcp = method == NodeRpcMethod.EDGE_MCP_CALL_TOOL.value
        ledger_record: dict[str, Any] | None = None
        if is_edge_mcp:
            raw_idem = params.get("idempotency_key")
            clean_idem: str | None = None
            if raw_idem is not None:
                if not isinstance(raw_idem, str):
                    raise MeshError("node_rpc_idempotency_key_invalid", status_code=400)
                stripped_idem = raw_idem.strip()
                if stripped_idem:
                    from src.tools.sensitive_arguments import looks_secret_bearing

                    if (
                        not _SAFE_IDEMPOTENCY_KEY_RE.fullmatch(stripped_idem)
                        or looks_secret_bearing(stripped_idem)
                    ):
                        raise MeshError("node_rpc_idempotency_key_invalid", status_code=400)
                    clean_idem = stripped_idem
            if clean_idem is not None:
                for existing in list_in_doubt_node_rpc_calls(owner_principal_id=owner, node_id=node_id):
                    if existing.get("idempotency_key") == clean_idem:
                        raise MeshError("node_rpc_in_doubt", status_code=409)
            ledger_record = {
                "request_id": request_id,
                "owner_principal_id": owner,
                "node_id": node_id,
                "method": method,
                "server_name": str(params.get("server") or "")[:64],
                "tool_name": str(params.get("tool") or "")[:128],
                "args_digest": hashlib.sha256(encoded_params).hexdigest(),
                "idempotency_key": clean_idem,
                "status": NodeRpcLedgerStatus.IN_DOUBT.value,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            _write_ledger_record(request_id, ledger_record)

        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        entry = _PendingDesktopRpc(
            request_id=request_id,
            owner_principal_id=owner,
            node_id=node_id,
            method=method,
            params=dict(params),
            approval_token=approval_token,
            created_monotonic=now_mono,
            expires_monotonic=expires_mono,
            expires_at=expires_at,
            future=future,
            loop=loop,
        )
        with self._lock:
            to_cancel = self._prune_expired_locked(clock.monotonic())
            queue_full = self._node_counts.get(key, 0) >= self._max_pending_per_node
            if not queue_full:
                self._in_flight[request_id] = entry
                self._queues.setdefault(key, deque()).append(request_id)
                self._node_counts[key] = self._node_counts.get(key, 0) + 1
        for cancel_loop, cancel_future in to_cancel:
            _cancel_future_threadsafe(cancel_loop, cancel_future)
        if queue_full:
            if ledger_record is not None:
                ledger_record["status"] = NodeRpcLedgerStatus.FAILED.value
                ledger_record["updated_at"] = (
                    get_clock().now(timezone.utc).isoformat().replace("+00:00", "Z")
                )
                _write_ledger_record(request_id, ledger_record)
            raise MeshError("node_desktop_rpc_queue_full", status_code=429)
        self._notify_waiters(key)

        finished = False
        try:
            return await clock.wait_for(future, timeout=timeout)
        except TimeoutError as exc:
            finished = True
            was_delivered, _was_expired = self._finish_call(key, request_id, entry)
            if ledger_record is not None and not was_delivered:
                # If already delivered to the daemon, keep status=in_doubt so Core
                # never silently replays an uncertain remote mutation.
                ledger_record["status"] = NodeRpcLedgerStatus.TIMED_OUT.value
                ledger_record["updated_at"] = (
                    get_clock().now(timezone.utc).isoformat().replace("+00:00", "Z")
                )
                _write_ledger_record(request_id, ledger_record)
            raise MeshError("node_dispatch_timeout", status_code=504) from exc
        except asyncio.CancelledError as exc:
            finished = True
            was_delivered, was_expired = self._finish_call(key, request_id, entry)
            if ledger_record is not None and not was_delivered:
                ledger_record["status"] = (
                    NodeRpcLedgerStatus.TIMED_OUT.value
                    if was_expired
                    else NodeRpcLedgerStatus.FAILED.value
                )
                ledger_record["updated_at"] = (
                    get_clock().now(timezone.utc).isoformat().replace("+00:00", "Z")
                )
                _write_ledger_record(request_id, ledger_record)
            if was_expired:
                raise MeshError("node_dispatch_timeout", status_code=504) from exc
            raise
        finally:
            if not finished:
                self._finish_call(key, request_id, entry)
            if not future.done():
                future.cancel()

    async def poll(
        self,
        *,
        owner_principal_id: str,
        node_id: str,
        wait_seconds: float = 0.0,
    ) -> dict[str, Any] | None:
        """Return the next undelivered RPC frame for ``(owner_principal_id, node_id)`` or ``None``."""
        owner = owner_principal_id.strip()
        clean_node_id = node_id.strip()
        if not owner or not clean_node_id:
            return None

        clock = get_clock()
        now_mono = clock.monotonic()
        key = (owner, clean_node_id)
        with self._lock:
            to_cancel = self._prune_expired_locked(now_mono)
            entry, more_cancel = self._pop_next_undelivered_locked(key, now_mono)
            to_cancel.extend(more_cancel)
        for cancel_loop, cancel_future in to_cancel:
            _cancel_future_threadsafe(cancel_loop, cancel_future)
        if entry is not None:
            return entry.to_poll_payload()

        from src.nodes.mesh import MeshError

        if not isinstance(wait_seconds, (int, float)) or isinstance(wait_seconds, bool) or not math.isfinite(wait_seconds):
            raise MeshError("node_desktop_rpc_wait_invalid", status_code=400)
        clamped_wait = min(max(float(wait_seconds), 0.0), self._max_poll_wait_seconds)
        if clamped_wait <= 0.0:
            return None

        deadline = now_mono + clamped_wait
        loop = asyncio.get_running_loop()
        while True:
            waiter: asyncio.Future[None] = loop.create_future()
            with self._lock:
                waiters = self._waiters.get(key)
                if waiters is not None and len(waiters) >= self._max_waiters_per_node:
                    raise MeshError("node_desktop_rpc_waiters_full", status_code=429)
                waiters = self._waiters.setdefault(key, [])
                waiters.append(waiter)
            consumed = False
            try:
                now_mono = clock.monotonic()
                with self._lock:
                    to_cancel = self._prune_expired_locked(now_mono)
                    entry, more_cancel = self._pop_next_undelivered_locked(key, now_mono)
                    to_cancel.extend(more_cancel)
                for cancel_loop, cancel_future in to_cancel:
                    _cancel_future_threadsafe(cancel_loop, cancel_future)
                if entry is not None:
                    consumed = True
                    return entry.to_poll_payload()
                remaining = deadline - now_mono
                if remaining <= 0.0:
                    return None
                try:
                    await clock.wait_for(waiter, timeout=remaining)
                except TimeoutError:
                    return None
            finally:
                should_renotify = False
                with self._lock:
                    current = self._waiters.get(key)
                    if current is not None:
                        try:
                            current.remove(waiter)
                        except ValueError:
                            pass
                        if not current:
                            self._waiters.pop(key, None)
                        elif not consumed and bool(self._queues.get(key)):
                            should_renotify = True
                if should_renotify:
                    self._notify_waiters(key)

            now_mono = clock.monotonic()
            with self._lock:
                to_cancel = self._prune_expired_locked(now_mono)
                entry, more_cancel = self._pop_next_undelivered_locked(key, now_mono)
                to_cancel.extend(more_cancel)
            for cancel_loop, cancel_future in to_cancel:
                _cancel_future_threadsafe(cancel_loop, cancel_future)
            if entry is not None:
                return entry.to_poll_payload()
            if now_mono >= deadline:
                return None

    def submit_result(
        self,
        *,
        owner_principal_id: str,
        node_id: str,
        request_id: str,
        response: dict[str, Any],
    ) -> DesktopRpcSubmitStatus:
        """Complete a pending RPC request once, enforcing owner and node identity."""
        owner = owner_principal_id.strip()
        clean_node_id = node_id.strip()
        clean_request_id = request_id.strip()
        if not owner or not clean_node_id or not clean_request_id:
            return DesktopRpcSubmitStatus.NOT_FOUND

        try:
            encoded = json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            return DesktopRpcSubmitStatus.INVALID_PAYLOAD
        if len(encoded) > self._max_result_payload_bytes:
            return DesktopRpcSubmitStatus.PAYLOAD_TOO_LARGE

        now_mono = get_clock().monotonic()
        accepted_entry: _PendingDesktopRpc | None = None
        status: DesktopRpcSubmitStatus | None = None
        with self._lock:
            to_cancel = self._prune_expired_locked(now_mono)
            completed = self._completed.get(clean_request_id)
            if completed is not None:
                comp_owner, comp_node, _exp = completed
                status = (
                    DesktopRpcSubmitStatus.ALREADY_COMPLETED
                    if (comp_owner == owner and comp_node == clean_node_id)
                    else DesktopRpcSubmitStatus.NOT_FOUND
                )
            else:
                entry = self._in_flight.get(clean_request_id)
                if entry is None:
                    status = DesktopRpcSubmitStatus.NOT_FOUND
                elif entry.owner_principal_id != owner or entry.node_id != clean_node_id:
                    # Do not reveal whether another owner or node owns this request_id.
                    status = DesktopRpcSubmitStatus.NOT_FOUND
                elif entry.expires_monotonic <= now_mono:
                    self._in_flight.pop(clean_request_id, None)
                    self._remove_from_queue(entry.node_key, clean_request_id)
                    self._decrement_node_count(entry.node_key)
                    entry.expired = True
                    if not entry.future.done():
                        to_cancel.append((entry.loop, entry.future))
                    status = DesktopRpcSubmitStatus.EXPIRED
                elif entry.future.done():
                    self._record_completed(
                        clean_request_id,
                        entry.owner_principal_id,
                        entry.node_id,
                        entry.expires_monotonic,
                    )
                    status = DesktopRpcSubmitStatus.ALREADY_COMPLETED
                else:
                    self._in_flight.pop(clean_request_id, None)
                    self._remove_from_queue(entry.node_key, clean_request_id)
                    self._decrement_node_count(entry.node_key)
                    self._record_completed(
                        clean_request_id,
                        entry.owner_principal_id,
                        entry.node_id,
                        entry.expires_monotonic,
                    )
                    accepted_entry = entry
                    status = DesktopRpcSubmitStatus.ACCEPTED

        for cancel_loop, cancel_future in to_cancel:
            _cancel_future_threadsafe(cancel_loop, cancel_future)

        if accepted_entry is None:
            return status or DesktopRpcSubmitStatus.NOT_FOUND

        if accepted_entry.method == NodeRpcMethod.EDGE_MCP_CALL_TOOL.value:
            existing_ledger = get_node_rpc_ledger_entry(clean_request_id)
            if existing_ledger is not None:
                existing_ledger["status"] = (
                    NodeRpcLedgerStatus.COMPLETED.value
                    if response.get("status") == "ok"
                    else NodeRpcLedgerStatus.FAILED.value
                )
                existing_ledger["updated_at"] = (
                    get_clock().now(timezone.utc).isoformat().replace("+00:00", "Z")
                )
                _write_ledger_record(clean_request_id, existing_ledger)
        _resolve_future_result(accepted_entry.loop, accepted_entry.future, dict(response))
        return DesktopRpcSubmitStatus.ACCEPTED

    def reset(self) -> None:
        """Cancel all pending waiters/futures and clear all in-memory queues (tests only)."""
        with self._lock:
            entries = list(self._in_flight.values())
            waiters = [w for ws in self._waiters.values() for w in ws]
            self._queues.clear()
            self._in_flight.clear()
            self._node_counts.clear()
            self._waiters.clear()
            self._completed.clear()
        for entry in entries:
            _cancel_future_threadsafe(entry.loop, entry.future)
        for waiter in waiters:
            _cancel_future_threadsafe(None, waiter)


desktop_rpc_relay = DesktopRpcRelay()


def reset_desktop_rpc_relay() -> None:
    """Reset the process desktop RPC relay singleton between tests."""
    desktop_rpc_relay.reset()


__all__ = [
    "ALLOWED_NODE_RPC_METHODS",
    "DEFAULT_RPC_TIMEOUT_SECONDS",
    "DesktopRpcRelay",
    "DesktopRpcSubmitStatus",
    "MAX_COMPLETED_TRACKED",
    "MAX_PENDING_PER_NODE",
    "MAX_POLL_WAIT_SECONDS",
    "MAX_RESULT_PAYLOAD_BYTES",
    "MAX_RPC_ARGS_BYTES",
    "MAX_WAITERS_PER_NODE",
    "NodeRpcLedgerStatus",
    "NodeRpcMethod",
    "bind_desktop_rpc_owner",
    "desktop_rpc_relay",
    "get_node_rpc_ledger_entry",
    "list_in_doubt_node_rpc_calls",
    "reset_desktop_rpc_relay",
]

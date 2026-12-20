"""Host-side ``127.0.0.1`` <-> Unix-socket loopback forwarder for macOS Seatbelt (#1129, #1684).

macOS Seatbelt cannot restrict an IP ``bind``/``listen`` rule to ``127.0.0.1``
(a ``localhost:*`` rule also admits ``0.0.0.0``). Instead of opening any IP
network rule inside Seatbelt, Seraph binds a governed host-side TCP listener
strictly on ``127.0.0.1:<port>`` (refusing ``RESERVED_PORTS`` and non-loopback
addresses) and bridges accepted TCP connections bidirectionally to a private
``0o600`` ``AF_UNIX`` socket inside the sandboxed process's ``0o700`` run
directory.

Security hardening against TOCTOU / socket impersonation:
- Directory ownership and ``0o700`` permissions are verified and tightened
  exclusively through ``O_RDONLY | O_DIRECTORY | O_NOFOLLOW`` descriptors
  (``fstat`` / ``fchmod``).
- Target Unix sockets are verified via ``dir_fd`` ``lstat`` (never following
  symlinks, never calling non-fd ``os.chmod`` on the socket path) and must be
  owned by ``euid`` with no group/other permission bits (``0o077 == 0``).
- On macOS, accepted Unix-socket connections optionally verify the peer PID
  via ``LOCAL_PEERPID`` against the launch's Seatbelt sandbox membership token
  (``seatbelt_supervisor.is_member``) before forwarding a single byte.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import socket
import stat
import struct
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from src.execution.agent_network_allowlist import RESERVED_PORTS, seraph_ports
from src.utils.background import start_tracked_thread, track_task

logger = logging.getLogger(__name__)

LOOPBACK_HOST = "127.0.0.1"
FORWARDED_SOCKET_ENV_VAR = "SERAPH_FORWARDED_SOCKET"
DEFAULT_SOCKET_FILENAME = "listener.sock"
MAX_UNIX_SOCKET_PATH_BYTES = 100
DEFAULT_MAX_CONCURRENT_CONNECTIONS = 16
DEFAULT_MAX_BYTES_PER_CONNECTION = 16 * 1024 * 1024
DEFAULT_IDLE_TIMEOUT_SECONDS = 30.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_CHUNK_SIZE_BYTES = 16 * 1024
_EPHEMERAL_BIND_ATTEMPTS = 8
_SYNC_THREAD_JOIN_TIMEOUT_SECONDS = 5.0
_UNREPRESENTABLE_PATH_CHARS = frozenset('"\\') | frozenset(chr(c) for c in range(32)) | {chr(127)}

# macOS <sys/un.h> constants for peer PID verification on AF_UNIX sockets.
_DARWIN_SOL_LOCAL = 0
_DARWIN_LOCAL_PEERPID = 2


class ForwarderState(StrEnum):
    """Lifecycle states of ``MacOsLoopbackSocketForwarder``."""

    CREATED = "created"
    RUNNING = "running"
    CLOSED = "closed"


class LoopbackForwarderErrorCode(StrEnum):
    """Typed fail-closed refusal codes for the loopback forwarder."""

    NON_LOOPBACK_BIND = "non_loopback_bind"
    RESERVED_PORT = "reserved_port"
    INVALID_PORT = "invalid_port"
    UNSAFE_SOCKET_DIR = "unsafe_socket_dir"
    SOCKET_PATH_TOO_LONG = "socket_path_too_long"
    INVALID_SOCKET_NAME = "invalid_socket_name"
    UNSAFE_SOCKET_FILE = "unsafe_socket_file"
    PEER_VERIFICATION_FAILED = "peer_verification_failed"
    BIND_FAILED = "bind_failed"
    ALREADY_STARTED = "already_started"


class LoopbackForwarderError(ValueError):
    """Typed error raised when a loopback forwarder configuration or bind is refused."""

    def __init__(self, code: LoopbackForwarderErrorCode, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"macos_loopback_forwarder:{code.value} ({detail})")


@dataclass(frozen=True)
class ForwarderConfig:
    """Validated configuration and safety bounds for one loopback forwarder."""

    bind_host: str = LOOPBACK_HOST
    bind_port: int = 0
    socket_filename: str = DEFAULT_SOCKET_FILENAME
    max_concurrent_connections: int = DEFAULT_MAX_CONCURRENT_CONNECTIONS
    max_bytes_per_connection: int = DEFAULT_MAX_BYTES_PER_CONNECTION
    idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    chunk_size_bytes: int = DEFAULT_CHUNK_SIZE_BYTES
    refused_ports: frozenset[int] | None = None

    def __post_init__(self) -> None:
        validate_loopback_bind(
            self.bind_host,
            self.bind_port,
            refused_ports=self.refused_ports,
        )
        _validate_socket_filename(self.socket_filename)
        if self.max_concurrent_connections < 1 or self.max_concurrent_connections > 256:
            raise ValueError("max_concurrent_connections must be between 1 and 256.")
        if self.max_bytes_per_connection < 1:
            raise ValueError("max_bytes_per_connection must be >= 1.")
        if self.idle_timeout_seconds <= 0:
            raise ValueError("idle_timeout_seconds must be > 0.")
        if self.connect_timeout_seconds <= 0:
            raise ValueError("connect_timeout_seconds must be > 0.")
        if self.chunk_size_bytes < 256 or self.chunk_size_bytes > 1024 * 1024:
            raise ValueError("chunk_size_bytes must be between 256 and 1048576.")


@dataclass(frozen=True)
class ForwardedEndpoint:
    """Active loopback-to-Unix-socket endpoint allocated for one sandboxed process."""

    host: str
    port: int
    unix_socket_path: Path
    run_dir: Path

    def as_payload(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "unix_socket_path": str(self.unix_socket_path),
        }


@dataclass(frozen=True)
class ForwarderStats:
    """Immutable snapshot of forwarder connection and safety counters."""

    accepted_connections: int
    active_connections: int
    rejected_connections: int
    bytes_client_to_sandbox: int
    bytes_sandbox_to_client: int
    byte_limit_closures: int
    idle_timeout_closures: int
    upstream_connect_failures: int
    peer_verification_failures: int = 0


def _effective_refused_ports(refused_ports: Iterable[int] | None) -> frozenset[int]:
    """Always union RESERVED_PORTS, active seraph_ports(), and any extra caller refused_ports."""
    base = RESERVED_PORTS | seraph_ports()
    if refused_ports is None:
        return base
    return base | frozenset(refused_ports)


def validate_loopback_bind(
    host: str,
    port: int,
    *,
    refused_ports: Iterable[int] | None = None,
) -> tuple[str, int]:
    """Validate that a bind request targets ``127.0.0.1`` on a non-reserved port."""
    if not isinstance(host, str) or host != LOOPBACK_HOST:
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.NON_LOOPBACK_BIND,
            f"bind host must be strictly {LOOPBACK_HOST!r}, got {host!r}",
        )
    if type(port) is not int or port < 0 or port > 65535:
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.INVALID_PORT,
            f"port must be an integer between 0 and 65535, got {port!r}",
        )
    blocked = _effective_refused_ports(refused_ports)
    if port != 0 and port in blocked:
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.RESERVED_PORT,
            f"port {port} is reserved and cannot be used by a sandbox forwarder",
        )
    return host, port


def _validate_socket_filename(filename: str) -> str:
    if (
        not isinstance(filename, str)
        or not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or any(ch in _UNREPRESENTABLE_PATH_CHARS for ch in filename)
    ):
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.INVALID_SOCKET_NAME,
            f"socket filename must be a simple safe filename, got {filename!r}",
        )
    return filename


def _open_verified_dir_fd(path: Path) -> int:
    """Open ``path`` with ``O_DIRECTORY | O_NOFOLLOW``, verify ownership, and harden via ``fchmod``."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.UNSAFE_SOCKET_DIR,
            f"socket directory is not a regular non-symlink directory: {path} ({exc})",
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise LoopbackForwarderError(
                LoopbackForwarderErrorCode.UNSAFE_SOCKET_DIR,
                f"socket directory is not owned by current user: {path}",
            )
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(fd, 0o700)
        return fd
    except BaseException:
        os.close(fd)
        raise


def prepare_private_socket_dir(run_dir: Path) -> Path:
    """Create or verify ``run_dir`` as a private ``0o700`` non-symlink directory owned by euid."""
    raw_path = Path(run_dir)
    if not raw_path.exists() and not raw_path.is_symlink():
        os.makedirs(raw_path, mode=0o700, exist_ok=True)
    raw_fd = _open_verified_dir_fd(raw_path)
    os.close(raw_fd)

    resolved = Path(os.path.realpath(raw_path))
    resolved_fd = _open_verified_dir_fd(resolved)
    os.close(resolved_fd)
    return resolved


def create_ephemeral_socket_dir(prefix: str = "sfwd-") -> Path:
    """Create a short private ``0o700`` directory under ``/tmp`` for ``AF_UNIX`` sockets."""
    base = "/tmp" if Path("/tmp").is_dir() and os.access("/tmp", os.W_OK | os.X_OK) else None
    raw = Path(tempfile.mkdtemp(prefix=prefix, dir=base))
    return prepare_private_socket_dir(raw)


def _verify_unix_socket_in_dir(run_dir: Path, socket_filename: str) -> None:
    """Verify via ``dir_fd`` ``lstat`` that ``socket_filename`` is an owned ``0o600`` Unix socket."""
    dir_fd = _open_verified_dir_fd(run_dir)
    try:
        info = os.stat(socket_filename, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.UNSAFE_SOCKET_FILE,
            f"failed to inspect Unix socket {run_dir / socket_filename}: {exc}",
        ) from exc
    finally:
        os.close(dir_fd)

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.UNSAFE_SOCKET_FILE,
            f"target is not a Unix socket owned by current user: {run_dir / socket_filename}",
        )
    if stat.S_IMODE(info.st_mode) & 0o077:
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.UNSAFE_SOCKET_FILE,
            f"Unix socket permissions are too permissive (expected 0o600): {run_dir / socket_filename}",
        )


def _safe_unlink_unix_socket(run_dir: Path, socket_filename: str) -> None:
    """Unlink ``socket_filename`` via ``dir_fd`` only if it is an owned Unix socket (never follow symlinks)."""
    try:
        dir_fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return
    try:
        dir_info = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_info.st_mode) or dir_info.st_uid != os.geteuid():
            return
        try:
            info = os.stat(socket_filename, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            return
        try:
            os.unlink(socket_filename, dir_fd=dir_fd)
        except OSError:
            logger.debug("Failed to unlink forwarded Unix socket %s", run_dir / socket_filename, exc_info=True)
    finally:
        os.close(dir_fd)


def _peer_pid_of_unix_socket(raw_sock: Any) -> int | None:
    """Query peer PID of a connected ``AF_UNIX`` socket (``LOCAL_PEERPID`` on macOS, ``SO_PEERCRED`` on Linux)."""
    if raw_sock is None or not hasattr(raw_sock, "getsockopt"):
        return None
    try:
        if sys.platform == "darwin":
            raw = raw_sock.getsockopt(_DARWIN_SOL_LOCAL, _DARWIN_LOCAL_PEERPID, 4)
            pid = int(struct.unpack("i", raw)[0])
            return pid if pid > 0 else None
        if sys.platform == "linux" and hasattr(socket, "SO_PEERCRED"):
            raw = raw_sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid, _uid, _gid = struct.unpack("3i", raw)
            return int(pid) if pid > 0 else None
    except OSError:
        return None
    return None


def _bind_loopback_tcp_socket(config: ForwarderConfig) -> tuple[socket.socket, int]:
    """Bind strictly on ``127.0.0.1`` and refuse any reserved port."""
    host, requested_port = validate_loopback_bind(
        config.bind_host,
        config.bind_port,
        refused_ports=config.refused_ports,
    )
    blocked = _effective_refused_ports(config.refused_ports)
    attempts = 1 if requested_port != 0 else _EPHEMERAL_BIND_ATTEMPTS
    held: list[socket.socket] = []
    try:
        for _ in range(attempts):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind((host, requested_port))
                sock.listen(max(16, config.max_concurrent_connections * 2))
                sock.setblocking(False)
                bound_host, bound_port = sock.getsockname()
                if bound_host != LOOPBACK_HOST:
                    sock.close()
                    raise LoopbackForwarderError(
                        LoopbackForwarderErrorCode.NON_LOOPBACK_BIND,
                        f"kernel bound unexpected host {bound_host!r}",
                    )
                if bound_port in blocked:
                    if requested_port != 0:
                        sock.close()
                        raise LoopbackForwarderError(
                            LoopbackForwarderErrorCode.RESERVED_PORT,
                            f"port {bound_port} is reserved",
                        )
                    held.append(sock)
                    continue
                return sock, int(bound_port)
            except LoopbackForwarderError:
                raise
            except OSError as exc:
                sock.close()
                raise LoopbackForwarderError(
                    LoopbackForwarderErrorCode.BIND_FAILED,
                    f"could not bind {host}:{requested_port}: {exc}",
                ) from exc
        raise LoopbackForwarderError(
            LoopbackForwarderErrorCode.RESERVED_PORT,
            "ephemeral loopback port allocation collided with reserved ports",
        )
    finally:
        for sock in held:
            try:
                sock.close()
            except OSError:
                pass


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    try:
        if not writer.is_closing():
            writer.close()
        await writer.wait_closed()
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
    except Exception:
        pass


class MacOsLoopbackSocketForwarder:
    """Asyncio host-side ``127.0.0.1:<port>`` <-> ``AF_UNIX`` bidirectional forwarder."""

    def __init__(
        self,
        sandbox_run_dir: Path,
        *,
        config: ForwarderConfig | None = None,
        peer_pid_verifier: Callable[[int], bool] | None = None,
    ) -> None:
        self._raw_run_dir = Path(sandbox_run_dir)
        self._config = config or ForwarderConfig()
        self._peer_pid_verifier = peer_pid_verifier
        self._state = ForwarderState.CREATED
        self._run_dir: Path | None = None
        self._socket_path: Path | None = None
        self._server: asyncio.AbstractServer | None = None
        self._endpoint: ForwardedEndpoint | None = None

        self._handler_tasks: set[asyncio.Task[Any]] = set()
        self._pipe_tasks: set[asyncio.Task[Any]] = set()
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._active_connections = 0

        self._accepted_connections = 0
        self._rejected_connections = 0
        self._bytes_client_to_sandbox = 0
        self._bytes_sandbox_to_client = 0
        self._byte_limit_closures = 0
        self._idle_timeout_closures = 0
        self._upstream_connect_failures = 0
        self._peer_verification_failures = 0

    @property
    def state(self) -> ForwarderState:
        return self._state

    @property
    def config(self) -> ForwarderConfig:
        return self._config

    @property
    def endpoint(self) -> ForwardedEndpoint | None:
        return self._endpoint

    def set_peer_pid_verifier(self, verifier: Callable[[int], bool] | None) -> None:
        """Bind or update the peer-PID membership check run after Unix-socket connect."""
        self._peer_pid_verifier = verifier

    @property
    def stats(self) -> ForwarderStats:
        return ForwarderStats(
            accepted_connections=self._accepted_connections,
            active_connections=self._active_connections,
            rejected_connections=self._rejected_connections,
            bytes_client_to_sandbox=self._bytes_client_to_sandbox,
            bytes_sandbox_to_client=self._bytes_sandbox_to_client,
            byte_limit_closures=self._byte_limit_closures,
            idle_timeout_closures=self._idle_timeout_closures,
            upstream_connect_failures=self._upstream_connect_failures,
            peer_verification_failures=self._peer_verification_failures,
        )

    async def start(self) -> ForwardedEndpoint:
        """Validate boundaries, bind ``127.0.0.1``, and begin accepting connections."""
        if self._state is not ForwarderState.CREATED:
            raise LoopbackForwarderError(
                LoopbackForwarderErrorCode.ALREADY_STARTED,
                f"forwarder is already in state {self._state.value}",
            )

        run_dir = prepare_private_socket_dir(self._raw_run_dir)
        socket_path = run_dir / self._config.socket_filename
        encoded_path = os.fsencode(str(socket_path))
        if len(encoded_path) > MAX_UNIX_SOCKET_PATH_BYTES:
            raise LoopbackForwarderError(
                LoopbackForwarderErrorCode.SOCKET_PATH_TOO_LONG,
                f"Unix socket path ({len(encoded_path)} bytes) exceeds {MAX_UNIX_SOCKET_PATH_BYTES} bytes",
            )
        if any(ch in _UNREPRESENTABLE_PATH_CHARS for ch in str(socket_path)):
            raise LoopbackForwarderError(
                LoopbackForwarderErrorCode.UNSAFE_SOCKET_DIR,
                f"Unix socket path contains characters unrepresentable in Seatbelt: {socket_path}",
            )
        # Refuse a pre-existing non-socket, symlink, or permissive socket at the target path.
        if socket_path.exists() or socket_path.is_symlink():
            _verify_unix_socket_in_dir(run_dir, self._config.socket_filename)

        server_sock, bound_port = _bind_loopback_tcp_socket(self._config)
        try:
            server = await asyncio.start_server(
                self._on_client_connected,
                sock=server_sock,
            )
        except BaseException:
            try:
                server_sock.close()
            except OSError:
                pass
            raise

        self._run_dir = run_dir
        self._socket_path = socket_path
        self._server = server
        self._state = ForwarderState.RUNNING
        self._endpoint = ForwardedEndpoint(
            host=LOOPBACK_HOST,
            port=bound_port,
            unix_socket_path=socket_path,
            run_dir=run_dir,
        )
        return self._endpoint

    async def close(self) -> None:
        """Deterministically close listener, cancel/drain all pipe tasks, and unlink socket."""
        if self._state is ForwarderState.CLOSED:
            return
        self._state = ForwarderState.CLOSED

        server = self._server
        self._server = None
        if server is not None:
            server.close()

        # Close active transports first so blocked reads/drains wake immediately.
        writers = list(self._active_writers)
        for writer in writers:
            try:
                if not writer.is_closing():
                    writer.close()
            except OSError:
                pass

        tasks_to_cancel = list(self._pipe_tasks | self._handler_tasks)
        for task in tasks_to_cancel:
            if not task.done():
                task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)

        for writer in list(self._active_writers):
            await _close_writer(writer)
        self._active_writers.clear()
        self._pipe_tasks.clear()
        self._handler_tasks.clear()

        if server is not None:
            await server.wait_closed()

        if self._run_dir is not None:
            _safe_unlink_unix_socket(self._run_dir, self._config.socket_filename)

    async def __aenter__(self) -> MacOsLoopbackSocketForwarder:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def _on_client_connected(
        self,
        tcp_reader: asyncio.StreamReader,
        tcp_writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handler_tasks.add(task)
        self._active_writers.add(tcp_writer)
        unix_writer: asyncio.StreamWriter | None = None
        counted = False
        try:
            if (
                self._state is not ForwarderState.RUNNING
                or self._run_dir is None
                or self._socket_path is None
                or self._active_connections >= self._config.max_concurrent_connections
            ):
                self._rejected_connections += 1
                await _close_writer(tcp_writer)
                return

            self._active_connections += 1
            self._accepted_connections += 1
            counted = True

            try:
                _verify_unix_socket_in_dir(self._run_dir, self._config.socket_filename)
                unix_reader, connected_unix_writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(str(self._socket_path)),
                    timeout=self._config.connect_timeout_seconds,
                )
            except (OSError, TimeoutError, LoopbackForwarderError):
                self._upstream_connect_failures += 1
                await _close_writer(tcp_writer)
                return

            unix_writer = connected_unix_writer
            self._active_writers.add(connected_unix_writer)

            # Fail-closed peer PID verification (LOCAL_PEERPID on macOS / SO_PEERCRED on Linux)
            # closes any TOCTOU symlink-swap or socket impersonation race before forwarding bytes.
            verifier = self._peer_pid_verifier
            if verifier is not None:
                raw_sock = connected_unix_writer.get_extra_info("socket")
                peer_pid = _peer_pid_of_unix_socket(raw_sock)
                if peer_pid is None or not verifier(peer_pid):
                    self._peer_verification_failures += 1
                    await _close_writer(connected_unix_writer)
                    await _close_writer(tcp_writer)
                    return

            bytes_budget = [0]

            c2s = track_task(
                self._pump(
                    tcp_reader,
                    connected_unix_writer,
                    direction="client_to_sandbox",
                    shared_byte_count=bytes_budget,
                ),
                name="macos-forwarder-c2s",
            )
            s2c = track_task(
                self._pump(
                    unix_reader,
                    tcp_writer,
                    direction="sandbox_to_client",
                    shared_byte_count=bytes_budget,
                ),
                name="macos-forwarder-s2c",
            )
            self._pipe_tasks.add(c2s)
            self._pipe_tasks.add(s2c)
            try:
                done, pending = await asyncio.wait(
                    {c2s, s2c},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                first_aborted = any(
                    not t.cancelled() and t.exception() is not None or (not t.cancelled() and t.result() is True)
                    for t in done
                )
                if first_aborted and pending:
                    for p in pending:
                        p.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                elif pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                await asyncio.gather(*done, return_exceptions=True)
            finally:
                for pipe_task in (c2s, s2c):
                    if not pipe_task.done():
                        pipe_task.cancel()
                await asyncio.gather(c2s, s2c, return_exceptions=True)
                self._pipe_tasks.discard(c2s)
                self._pipe_tasks.discard(s2c)
        finally:
            if counted:
                self._active_connections = max(0, self._active_connections - 1)
            await _close_writer(tcp_writer)
            self._active_writers.discard(tcp_writer)
            if unix_writer is not None:
                await _close_writer(unix_writer)
                self._active_writers.discard(unix_writer)
            if task is not None:
                self._handler_tasks.discard(task)

    async def _pump(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        direction: str,
        shared_byte_count: list[int],
    ) -> bool:
        """Pump bytes from ``reader`` to ``writer``; returns True when aborted by a safety limit."""
        chunk_size = self._config.chunk_size_bytes
        max_bytes = self._config.max_bytes_per_connection
        idle_timeout = self._config.idle_timeout_seconds
        try:
            while True:
                try:
                    data = await asyncio.wait_for(reader.read(chunk_size), timeout=idle_timeout)
                except TimeoutError:
                    self._idle_timeout_closures += 1
                    return True
                if not data:
                    try:
                        if writer.can_write_eof():
                            writer.write_eof()
                    except OSError:
                        pass
                    return False

                new_total = shared_byte_count[0] + len(data)
                if new_total > max_bytes:
                    self._byte_limit_closures += 1
                    return True
                shared_byte_count[0] = new_total
                if direction == "client_to_sandbox":
                    self._bytes_client_to_sandbox += len(data)
                else:
                    self._bytes_sandbox_to_client += len(data)

                writer.write(data)
                await asyncio.wait_for(writer.drain(), timeout=idle_timeout)
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError):
            return True


class SyncMacOsLoopbackSocketForwarder:
    """Synchronous owner for ``MacOsLoopbackSocketForwarder`` on a dedicated tracked thread.

    Used by ``ProcessRuntimeManager.start_process`` (which is synchronous) so
    the forwarder's event loop, server socket, pipe tasks, and Unix socket are
    deterministically started and torn down with bounded thread join.
    """

    def __init__(
        self,
        sandbox_run_dir: Path | None = None,
        *,
        config: ForwarderConfig | None = None,
        peer_pid_verifier: Callable[[int], bool] | None = None,
    ) -> None:
        self._owns_run_dir = sandbox_run_dir is None
        self._run_dir = create_ephemeral_socket_dir() if sandbox_run_dir is None else Path(sandbox_run_dir)
        self._config = config or ForwarderConfig()
        self._forwarder = MacOsLoopbackSocketForwarder(
            self._run_dir,
            config=self._config,
            peer_pid_verifier=peer_pid_verifier,
        )
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._endpoint: ForwardedEndpoint | None = None
        self._closed = False

    @property
    def endpoint(self) -> ForwardedEndpoint | None:
        return self._endpoint

    @property
    def stats(self) -> ForwarderStats:
        return self._forwarder.stats

    @property
    def state(self) -> ForwarderState:
        return self._forwarder.state

    def set_peer_pid_verifier(self, verifier: Callable[[int], bool] | None) -> None:
        self._forwarder.set_peer_pid_verifier(verifier)

    def start(self) -> ForwardedEndpoint:
        """Start the forwarder thread and bind the loopback TCP listener."""
        with self._lock:
            if self._closed:
                raise LoopbackForwarderError(
                    LoopbackForwarderErrorCode.ALREADY_STARTED,
                    "sync forwarder has already been closed",
                )
            if self._endpoint is not None:
                return self._endpoint

            loop = asyncio.new_event_loop()
            loop_ready = threading.Event()

            def _runner() -> None:
                asyncio.set_event_loop(loop)
                loop_ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        pending = asyncio.all_tasks(loop)
                        for task in pending:
                            task.cancel()
                        if pending:
                            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    finally:
                        loop.close()

            thread = start_tracked_thread(_runner, name="seraph-macos-loopback-forwarder")
            loop_ready.wait()
            self._loop = loop
            self._thread = thread

            started_future = asyncio.run_coroutine_threadsafe(self._forwarder.start(), loop)
            try:
                endpoint = started_future.result()
            except BaseException:
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=_SYNC_THREAD_JOIN_TIMEOUT_SECONDS)
                self._loop = None
                self._thread = None
                self._cleanup_owned_dir()
                raise

            self._endpoint = endpoint
            return endpoint

    def close(self) -> None:
        """Deterministically close the forwarder, stop its event loop, and join its thread."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None

        if loop is not None and thread is not None:
            if not loop.is_closed():
                close_future = asyncio.run_coroutine_threadsafe(self._forwarder.close(), loop)
                try:
                    close_future.result(timeout=10.0)
                except Exception:
                    logger.warning("Timed out or failed closing macOS loopback forwarder", exc_info=True)
                try:
                    loop.call_soon_threadsafe(loop.stop)
                except RuntimeError:
                    pass
            thread.join(timeout=_SYNC_THREAD_JOIN_TIMEOUT_SECONDS)
            if thread.is_alive():
                logger.warning("macOS loopback forwarder thread did not exit within %gs", _SYNC_THREAD_JOIN_TIMEOUT_SECONDS)
        self._cleanup_owned_dir()

    def _cleanup_owned_dir(self) -> None:
        if self._owns_run_dir:
            shutil.rmtree(self._run_dir, ignore_errors=True)

    def __enter__(self) -> SyncMacOsLoopbackSocketForwarder:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


__all__ = [
    "DEFAULT_CHUNK_SIZE_BYTES",
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_IDLE_TIMEOUT_SECONDS",
    "DEFAULT_MAX_BYTES_PER_CONNECTION",
    "DEFAULT_MAX_CONCURRENT_CONNECTIONS",
    "DEFAULT_SOCKET_FILENAME",
    "FORWARDED_SOCKET_ENV_VAR",
    "ForwardedEndpoint",
    "ForwarderConfig",
    "ForwarderState",
    "ForwarderStats",
    "LOOPBACK_HOST",
    "LoopbackForwarderError",
    "LoopbackForwarderErrorCode",
    "MAX_UNIX_SOCKET_PATH_BYTES",
    "MacOsLoopbackSocketForwarder",
    "SyncMacOsLoopbackSocketForwarder",
    "create_ephemeral_socket_dir",
    "prepare_private_socket_dir",
    "validate_loopback_bind",
]

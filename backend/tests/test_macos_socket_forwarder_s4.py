"""S4 tests for macOS #1129 127.0.0.1 <-> Unix-socket forwarder & Seatbelt wiring (#1684).

Verifies:
- Fail-closed bind checks (RESERVED_PORTS, env backend ports, custom refused
  ports unioned with reserved ports, non-loopback binds, unsafe dirs/symlinks,
  AF_UNIX path length cap).
- Fail-closed socket mode enforcement (0o644 refused without chmod) and
  LOCAL_PEERPID peer membership verification before forwarding any byte.
- Bidirectional 127.0.0.1 <-> 0o600 AF_UNIX forwarding, concurrent connection cap,
  per-connection byte cap with explicit EOF, idle-timeout closure, and zero-leak
  deterministic teardown.
- Narrowed Seatbelt SBPL profile rejecting workspace/denied/read-only paths and
  admitting ONLY the single private Unix socket literal (never any IP bind/listen
  rule, never generic file-read*/file-write* or network-outbound).
- Strict boolean validation on ``forward_loopback`` and fail-closed refusal of
  ``forward_loopback=True`` on non-Seatbelt platforms.
- Live macOS Seatbelt end-to-end test via ``start_process(..., forward_loopback=True)``
  proving IP bind stays EPERM inside Seatbelt, umask 0o077 produces a 0o600 Unix
  socket, LOCAL_PEERPID membership verification succeeds, host loopback bridges
  traffic to ``SERAPH_FORWARDED_SOCKET``, and teardown closes port + unlinks socket.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import stat
import sys
from pathlib import Path

import pytest

from config.settings import settings
from src.execution import process_isolation, process_seatbelt
from src.execution.agent_network_allowlist import RESERVED_PORTS
from src.execution.macos_socket_forwarder import (
    ForwarderConfig,
    ForwarderState,
    LoopbackForwarderError,
    LoopbackForwarderErrorCode,
    MacOsLoopbackSocketForwarder,
    SyncMacOsLoopbackSocketForwarder,
    create_ephemeral_socket_dir,
    validate_loopback_bind,
)
from src.tools import process_tools as process_tools_module
from src.tools.process_tools import process_runtime_manager, start_process
from tests.repo_isolation_support import isolation_unavailable
from tests.support.sync import wait_until, wait_until_blocking


# ------------------------------------------------------------------ validation

@pytest.mark.parametrize("port", sorted(RESERVED_PORTS))
def test_refuses_every_reserved_port(port: int):
    with pytest.raises(LoopbackForwarderError) as exc_info:
        validate_loopback_bind("127.0.0.1", port)
    assert exc_info.value.code is LoopbackForwarderErrorCode.RESERVED_PORT


def test_refuses_configured_env_seraph_port_even_with_custom_refused_ports(monkeypatch):
    monkeypatch.setenv("LOCAL_BACKEND_PORT", "18442")
    with pytest.raises(LoopbackForwarderError) as exc_info:
        validate_loopback_bind("127.0.0.1", 18442, refused_ports=frozenset({19999}))
    assert exc_info.value.code is LoopbackForwarderErrorCode.RESERVED_PORT

    with pytest.raises(LoopbackForwarderError) as exc_custom:
        validate_loopback_bind("127.0.0.1", 19999, refused_ports=frozenset({19999}))
    assert exc_custom.value.code is LoopbackForwarderErrorCode.RESERVED_PORT


@pytest.mark.parametrize("bad_host", ["0.0.0.0", "::", "localhost", "192.168.1.10", "", "127.0.0.2"])
def test_refuses_non_loopback_bind_hosts(bad_host: str):
    with pytest.raises(LoopbackForwarderError) as exc_info:
        validate_loopback_bind(bad_host, 0)
    assert exc_info.value.code is LoopbackForwarderErrorCode.NON_LOOPBACK_BIND


@pytest.mark.parametrize("bad_port", [-1, 65536, True, "8080"])
def test_refuses_invalid_ports(bad_port):
    with pytest.raises(LoopbackForwarderError) as exc_info:
        validate_loopback_bind("127.0.0.1", bad_port)  # type: ignore[arg-type]
    assert exc_info.value.code is LoopbackForwarderErrorCode.INVALID_PORT


async def test_refuses_symlinked_run_dir_and_overlong_socket_path(tmp_path: Path):
    real_dir = tmp_path / "real"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    fwd_link = MacOsLoopbackSocketForwarder(link_dir)
    with pytest.raises(LoopbackForwarderError) as exc_link:
        await fwd_link.start()
    assert exc_link.value.code is LoopbackForwarderErrorCode.UNSAFE_SOCKET_DIR

    deep_dir = tmp_path / ("a" * 50) / ("b" * 50)
    deep_dir.mkdir(parents=True, mode=0o700)
    fwd_long = MacOsLoopbackSocketForwarder(deep_dir)
    with pytest.raises(LoopbackForwarderError) as exc_long:
        await fwd_long.start()
    assert exc_long.value.code is LoopbackForwarderErrorCode.SOCKET_PATH_TOO_LONG


# ----------------------------------------------------------- async forwarding

async def test_bidirectional_forwarding_refuses_loose_mode_accepts_0600_and_cleans_up():
    run_dir = create_ephemeral_socket_dir()
    unix_server: asyncio.AbstractServer | None = None
    forwarder = MacOsLoopbackSocketForwarder(run_dir)
    try:
        endpoint = await forwarder.start()
        assert endpoint.host == "127.0.0.1"
        assert endpoint.port not in RESERVED_PORTS
        assert forwarder.state is ForwarderState.RUNNING
        assert stat.S_IMODE(os.lstat(endpoint.run_dir).st_mode) == 0o700

        async def handle_unix(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                data = await reader.read(4096)
                writer.write(b"echo:" + data)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        unix_server = await asyncio.start_unix_server(
            handle_unix, path=str(endpoint.unix_socket_path)
        )

        # 1. Loose permissions (0o644) MUST be refused fail-closed (never silently chmod'd).
        os.chmod(endpoint.unix_socket_path, 0o644)
        bad_reader, bad_writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        assert await asyncio.wait_for(bad_reader.read(64), timeout=5.0) == b""
        bad_writer.close()
        await bad_writer.wait_closed()
        await wait_until(
            lambda: forwarder.stats.upstream_connect_failures >= 1,
            what="upstream_connect_failures counter on loose 0o644 socket",
        )
        assert stat.S_IMODE(os.lstat(endpoint.unix_socket_path).st_mode) == 0o644

        # 2. Private 0o600 socket forwards bidirectionally.
        os.chmod(endpoint.unix_socket_path, 0o600)
        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        writer.write(b"hello-seraph")
        await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
        reply = await asyncio.wait_for(reader.read(4096), timeout=5.0)
        writer.close()
        await writer.wait_closed()

        assert reply == b"echo:hello-seraph"
        assert forwarder.stats.bytes_client_to_sandbox == len(b"hello-seraph")
        assert forwarder.stats.bytes_sandbox_to_client == len(b"echo:hello-seraph")

        await forwarder.close()
        assert forwarder.state is ForwarderState.CLOSED
        assert not endpoint.unix_socket_path.exists()
        with pytest.raises(OSError):
            await asyncio.open_connection(endpoint.host, endpoint.port)
    finally:
        await forwarder.close()
        if unix_server is not None:
            unix_server.close()
            await unix_server.wait_closed()
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)


async def test_peer_pid_verifier_blocks_unverified_peer_and_allows_verified_peer():
    run_dir = create_ephemeral_socket_dir()
    unix_server: asyncio.AbstractServer | None = None
    observed_pids: list[int] = []

    def _reject_all(pid: int) -> bool:
        observed_pids.append(pid)
        return False

    forwarder = MacOsLoopbackSocketForwarder(run_dir, peer_pid_verifier=_reject_all)
    try:
        endpoint = await forwarder.start()

        async def handle_unix(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                data = await reader.read(4096)
                writer.write(b"echo:" + data)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        unix_server = await asyncio.start_unix_server(
            handle_unix, path=str(endpoint.unix_socket_path)
        )
        os.chmod(endpoint.unix_socket_path, 0o600)

        # 1. Failing peer verifier closes immediately without forwarding any byte.
        r1, w1 = await asyncio.open_connection(endpoint.host, endpoint.port)
        w1.write(b"must-not-forward")
        try:
            await w1.drain()
        except OSError:
            pass
        assert await asyncio.wait_for(r1.read(64), timeout=5.0) == b""
        w1.close()
        await w1.wait_closed()
        await wait_until(
            lambda: forwarder.stats.peer_verification_failures >= 1,
            what="peer_verification_failures counter",
        )
        assert observed_pids == [os.getpid()]
        assert forwarder.stats.bytes_client_to_sandbox == 0

        # 2. Verifier accepting current process PID succeeds cleanly.
        forwarder.set_peer_pid_verifier(lambda pid: pid == os.getpid())
        r2, w2 = await asyncio.open_connection(endpoint.host, endpoint.port)
        w2.write(b"verified-peer")
        await w2.drain()
        if w2.can_write_eof():
            w2.write_eof()
        reply = await asyncio.wait_for(r2.read(4096), timeout=5.0)
        w2.close()
        await w2.wait_closed()
        assert reply == b"echo:verified-peer"
    finally:
        await forwarder.close()
        if unix_server is not None:
            unix_server.close()
            await unix_server.wait_closed()
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)


async def test_enforces_concurrent_connection_cap_and_drains_on_close():
    run_dir = create_ephemeral_socket_dir()
    release_gate = asyncio.Event()
    two_connected = asyncio.Event()
    connected_count = 0
    unix_server: asyncio.AbstractServer | None = None
    forwarder = MacOsLoopbackSocketForwarder(
        run_dir,
        config=ForwarderConfig(max_concurrent_connections=2, idle_timeout_seconds=15.0),
    )
    open_writers: list[asyncio.StreamWriter] = []
    try:
        endpoint = await forwarder.start()

        async def hold_unix(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            nonlocal connected_count
            connected_count += 1
            if connected_count >= 2:
                two_connected.set()
            try:
                await release_gate.wait()
            finally:
                writer.close()
                await writer.wait_closed()

        unix_server = await asyncio.start_unix_server(
            hold_unix, path=str(endpoint.unix_socket_path)
        )
        os.chmod(endpoint.unix_socket_path, 0o600)

        r1, w1 = await asyncio.open_connection(endpoint.host, endpoint.port)
        r2, w2 = await asyncio.open_connection(endpoint.host, endpoint.port)
        open_writers.extend([w1, w2])
        await asyncio.wait_for(two_connected.wait(), timeout=5.0)
        assert forwarder.stats.active_connections == 2

        # Third concurrent connection exceeds cap and is closed immediately.
        r3, w3 = await asyncio.open_connection(endpoint.host, endpoint.port)
        open_writers.append(w3)
        eof_bytes = await asyncio.wait_for(r3.read(16), timeout=5.0)
        assert eof_bytes == b""
        await wait_until(
            lambda: forwarder.stats.rejected_connections >= 1,
            what="rejected_connections counter",
        )

        # Closing forwarder while 2 connections are active cancels/drains all pipe tasks cleanly.
        release_gate.set()
        await forwarder.close()
        assert forwarder.stats.active_connections == 0
        assert not endpoint.unix_socket_path.exists()
        assert await asyncio.wait_for(r1.read(16), timeout=5.0) == b""
        assert await asyncio.wait_for(r2.read(16), timeout=5.0) == b""
    finally:
        release_gate.set()
        for writer in open_writers:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass
        await forwarder.close()
        if unix_server is not None:
            unix_server.close()
            await unix_server.wait_closed()
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)


async def test_enforces_per_connection_byte_cap():
    run_dir = create_ephemeral_socket_dir()
    unix_server: asyncio.AbstractServer | None = None
    forwarder = MacOsLoopbackSocketForwarder(
        run_dir,
        config=ForwarderConfig(max_bytes_per_connection=256, chunk_size_bytes=256),
    )
    try:
        endpoint = await forwarder.start()

        async def sink_unix(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                while await reader.read(256):
                    pass
            finally:
                writer.close()
                await writer.wait_closed()

        unix_server = await asyncio.start_unix_server(
            sink_unix, path=str(endpoint.unix_socket_path)
        )
        os.chmod(endpoint.unix_socket_path, 0o600)

        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        try:
            writer.write(b"A" * 2048)
            await writer.drain()
        except OSError:
            pass
        await wait_until(
            lambda: forwarder.stats.byte_limit_closures >= 1,
            what="byte_limit_closures counter",
        )
        # Connection must be closed by forwarder with explicit EOF after exceeding byte cap.
        assert await asyncio.wait_for(reader.read(64), timeout=5.0) == b""
        writer.close()
        await writer.wait_closed()
    finally:
        await forwarder.close()
        if unix_server is not None:
            unix_server.close()
            await unix_server.wait_closed()
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)


async def test_enforces_idle_timeout_closure():
    run_dir = create_ephemeral_socket_dir()
    release_gate = asyncio.Event()
    unix_server: asyncio.AbstractServer | None = None
    forwarder = MacOsLoopbackSocketForwarder(
        run_dir,
        config=ForwarderConfig(idle_timeout_seconds=0.2),
    )
    try:
        endpoint = await forwarder.start()

        async def hold_unix(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await release_gate.wait()
            finally:
                writer.close()
                await writer.wait_closed()

        unix_server = await asyncio.start_unix_server(
            hold_unix, path=str(endpoint.unix_socket_path)
        )
        os.chmod(endpoint.unix_socket_path, 0o600)

        reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port)
        # Send nothing; forwarder must close with EOF after idle_timeout_seconds.
        assert await asyncio.wait_for(reader.read(64), timeout=5.0) == b""
        await wait_until(
            lambda: forwarder.stats.idle_timeout_closures >= 1,
            what="idle_timeout_closures counter",
        )
        writer.close()
        await writer.wait_closed()
    finally:
        release_gate.set()
        await forwarder.close()
        if unix_server is not None:
            unix_server.close()
            await unix_server.wait_closed()
        if run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)


def test_sync_forwarder_bridges_and_cleans_up_owned_dir():
    forwarder = SyncMacOsLoopbackSocketForwarder()
    unix_sock: socket.socket | None = None
    try:
        endpoint = forwarder.start()
        assert endpoint.run_dir.exists()
        unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        unix_sock.settimeout(5.0)
        unix_sock.bind(str(endpoint.unix_socket_path))
        os.chmod(endpoint.unix_socket_path, 0o600)
        unix_sock.listen(1)

        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        client.settimeout(5.0)
        try:
            client.connect((endpoint.host, endpoint.port))
            peer, _ = unix_sock.accept()
            peer.settimeout(5.0)
            try:
                client.sendall(b"ping")
                assert peer.recv(16) == b"ping"
                peer.sendall(b"pong")
                assert client.recv(16) == b"pong"
            finally:
                peer.close()
        finally:
            client.close()
    finally:
        if unix_sock is not None:
            unix_sock.close()
        forwarder.close()

    assert forwarder.state is ForwarderState.CLOSED
    assert not endpoint.unix_socket_path.exists()
    assert not endpoint.run_dir.exists()


# ------------------------------------------------------- Seatbelt profile unit

def test_seatbelt_profile_admits_only_narrow_unix_socket_and_rejects_unsafe_paths(tmp_path: Path):
    ws = (tmp_path / "ws").resolve()
    ws.mkdir()
    denied_dir = ws / "secrets"
    denied_dir.mkdir()
    ro_dir = ws / "readonly"
    ro_dir.mkdir()
    worker = (tmp_path / "worker").resolve()
    worker.mkdir()
    fwd_dir = create_ephemeral_socket_dir()
    sock_path = fwd_dir / "listener.sock"
    try:
        view = process_seatbelt.SeatbeltView(
            root=ws,
            denied=(str(denied_dir),),
            read_only=((str(ro_dir), True),),
            absent=(),
            levels=(".",),
            digest="0" * 64,
            entries=0,
        )
        token = process_seatbelt.LaunchToken(str(tmp_path / "tok"), str(tmp_path / "tok.canary"))
        sbpl = process_seatbelt.profile(
            view=view,
            runtime=(),
            worker_root=worker,
            tokens=[token],
            forwarded_socket=sock_path,
        )
        real_sock = os.path.join(os.path.realpath(sock_path.parent), sock_path.name)
        assert (
            f'(allow file-read-metadata file-write-create file-write-unlink file-write-mode (literal "{real_sock}"))'
            in sbpl
        )
        assert (
            f'(allow network-bind network-inbound (local unix-socket (literal "{real_sock}")))'
            in sbpl
        )
        # Broad file-read*/file-write* and network-outbound MUST NOT be granted for the socket literal.
        assert f'(allow file-read* file-write* (literal "{real_sock}"))' not in sbpl
        assert f'(allow network-outbound (remote unix-socket (literal "{real_sock}")))' not in sbpl
        # NEVER open any IP rule inside Seatbelt!
        assert "(local ip" not in sbpl
        assert "(remote ip" not in sbpl

        # Reject forwarded sockets overlapping workspace, denied, read-only, or empty names.
        for bad_sock in (
            ws / "inside.sock",
            denied_dir / "bad.sock",
            ro_dir / "bad.sock",
            Path("/"),
        ):
            with pytest.raises(process_seatbelt.SeatbeltUnrepresentable):
                process_seatbelt.profile(
                    view=view,
                    runtime=(),
                    worker_root=worker,
                    tokens=[token],
                    forwarded_socket=bad_sock,
                )
    finally:
        shutil.rmtree(fwd_dir, ignore_errors=True)


def test_macos_listener_dispatch_and_forward_loopback_validation(monkeypatch):
    seatbelt_posture = process_isolation.ProcessIsolationPosture("isolated", mechanism="seatbelt")
    assert (
        process_isolation.macos_listener_dispatch(seatbelt_posture, forward_loopback=False)
        == "macos_listeners_not_supported"
    )
    assert (
        process_isolation.macos_listener_dispatch(seatbelt_posture, forward_loopback=True) is None
    )

    linux_posture = process_isolation.ProcessIsolationPosture("isolated", mechanism="bwrap")
    assert process_isolation.macos_listener_dispatch(linux_posture, forward_loopback=False) is None

    # Non-boolean forward_loopback (e.g. "false") MUST be rejected, never coerced via bool("false")!
    preflight_str = start_process.get_approval_preflight_error(
        {"command": "git", "forward_loopback": "false"}
    )
    assert preflight_str is not None and "boolean" in preflight_str

    with pytest.raises(ValueError, match="boolean"):
        process_runtime_manager.start_process(
            command="git",
            forward_loopback="false",  # type: ignore[arg-type]
        )

    # forward_loopback=True on non-Seatbelt platforms MUST fail closed (no silent no-op).
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: linux_posture)
    preflight_linux = start_process.get_approval_preflight_error(
        {"command": "git", "forward_loopback": True}
    )
    assert preflight_linux is not None and "seatbelt" in preflight_linux.lower()
    with pytest.raises(ValueError, match="Seatbelt"):
        process_runtime_manager.start_process(command="git", forward_loopback=True)


# ---------------------------------------------- live macOS Seatbelt end-to-end

@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt sandbox-exec")
def test_start_process_with_governed_loopback_forwarder_end_to_end_on_macos(
    tmp_path_factory, monkeypatch
):
    root = tmp_path_factory.mktemp("seatbelt-fwd-ws").resolve()
    (root / "work").mkdir(parents=True)
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    try:
        posture = process_tools_module._sandbox_posture()
        if not posture.isolated:
            isolation_unavailable(posture.reason)

        # Unforwarded start_process MUST remain refused on macOS.
        with pytest.raises(
            ValueError, match=r"^process_isolation_unavailable:macos_listeners_not_supported"
        ):
            process_runtime_manager.start_process(command="git", args_json='["--version"]')

        # Reserved port with forward_loopback=True MUST be refused before launching.
        assert (
            start_process.get_approval_preflight_error(
                {"command": "git", "forward_loopback": True}
            )
            is None
        )
        preflight_reserved = start_process.get_approval_preflight_error(
            {"command": "git", "forward_loopback": True, "forward_port": 8004}
        )
        assert preflight_reserved is not None and "reserved_port" in preflight_reserved

        # Sandboxed server binds SERAPH_FORWARDED_SOCKET (relying on guard umask 0o077 for 0o600!)
        # and proves IP bind stays EPERM inside Seatbelt.
        server_script = root / "work" / "unix_echo_server.py"
        server_script.write_text(
            """
import errno, json, os, socket

def ip_bind_errno(addr):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(addr)
        return "BOUND"
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        s.close()

checks = {
    "bind_loopback": ip_bind_errno(("127.0.0.1", 0)),
    "bind_wildcard": ip_bind_errno(("0.0.0.0", 0)),
}
sock_path = os.environ["SERAPH_FORWARDED_SOCKET"]
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(sock_path)
srv.listen(4)
print("READY", flush=True)
while True:
    conn, _ = srv.accept()
    data = conn.recv(1024).decode("utf-8", errors="replace")
    conn.sendall(json.dumps({"echo": data, "checks": checks}).encode("utf-8"))
    conn.close()
"""
        )

        started = process_runtime_manager.start_process(
            command="python3",
            args_json=json.dumps(["work/unix_echo_server.py"]),
            forward_loopback=True,
        )
        process_id = started["process_id"]
        forwarded = started["forwarded_loopback"]
        assert forwarded["host"] == "127.0.0.1"
        assert forwarded["port"] not in RESERVED_PORTS
        sock_path = Path(forwarded["unix_socket_path"])

        def _ready() -> bool:
            out = process_runtime_manager.read_process_output(process_id)
            return bool(out and "READY" in out.get("output", "")) and sock_path.exists()

        wait_until_blocking(_ready, what="sandboxed Unix server READY")

        # Verify guard umask (0o077) created the socket strictly owner-only (zero group/other bits)!
        assert (stat.S_IMODE(os.lstat(sock_path).st_mode) & 0o077) == 0

        # Talk to the sandboxed server through the host-side 127.0.0.1 forwarder
        # (including live LOCAL_PEERPID seatbelt_supervisor membership check!).
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            client.settimeout(10.0)
            client.connect((forwarded["host"], forwarded["port"]))
            client.sendall(b"hello-from-host")
            raw = client.recv(4096)
        finally:
            client.close()

        reply = json.loads(raw.decode("utf-8"))
        assert reply["echo"] == "hello-from-host"
        # Seatbelt MUST still block every IP bind inside the sandbox!
        assert reply["checks"] == {"bind_loopback": "EPERM", "bind_wildcard": "EPERM"}

        stopped = process_runtime_manager.stop_process(process_id, force=True)
        assert stopped is not None
        assert stopped["cleanup_status"] == "stopped"
        assert not sock_path.exists()

        # Host loopback port must no longer accept connections after stop_process.
        probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe_sock.settimeout(5.0)
            with pytest.raises(OSError):
                probe_sock.connect((forwarded["host"], forwarded["port"]))
        finally:
            probe_sock.close()
    finally:
        process_runtime_manager.reset_for_tests()

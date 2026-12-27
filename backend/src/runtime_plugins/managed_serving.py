"""Serving the backend from the managed worker (#1210, #1026 §7 phase 2).

``backend/managed_entry.py`` writes a launch record into a pipe, then becomes
the Node supervisor (``runtime/cordis/src/managed.ts``), which starts the
worker entry (``worker_entry.py``) with that pipe as fd 3. The worker hardens
itself, checks its invocation and arms parent loss exactly as in its passive
mode, and only then reads the record here: the backend's environment and the
address to listen on. Node never reads it, so no setting or secret is in
Node's environment, arguments or memory.

The worker then builds the application (``src.app.create_app``, a pure
factory) and composes it (``application.compose_application``, #1211), which
takes the workspace owner lease and activates the providers in the #1024
order. It answers ``worker.hello`` once the server listens, so "ready"
means the same thing to the supervisor as to a client.

Importing this module creates nothing.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys
from types import MappingProxyType
from typing import Any, Mapping

RECORD_SCHEMA = "seraph.managed-launch.v1"
LAUNCH_FD = 3
# Larger than any pipe the launcher can fill (Linux's default fs.pipe-max-size).
MAX_RECORD = 1_048_576
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,255}\Z")
# Loader and interpreter injection: never part of the backend's environment,
# the rule `manage.sh` already applies to an env file.
_INJECTION_NAMES = frozenset({"ENV", "BASH_ENV", "IFS", "NODE_OPTIONS", "GCONV_PATH"})
_INJECTION_PREFIXES = ("LD_", "DYLD_", "PYTHON")

# The address this process serves the application on, set once by ``serve_application``.
_listener: tuple[str, int] | None = None


class LaunchRecordInvalid(ValueError):
    """The launch record is missing, malformed or too large; the message is a typed reason, never a value."""


@dataclass(frozen=True)
class LaunchRecord:
    env: Mapping[str, str]
    host: str
    port: int


def is_injection_name(name: str) -> bool:
    return name in _INJECTION_NAMES or name.startswith(_INJECTION_PREFIXES)


def backend_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The part of the launcher's own environment the backend gets."""
    return {name: value for name, value in environ.items() if _NAME.fullmatch(name) and not is_injection_name(name)}


def encode_record(record: LaunchRecord) -> bytes:
    return json.dumps({"schema": RECORD_SCHEMA, "env": dict(record.env), "host": record.host, "port": record.port},
                      separators=(",", ":")).encode("ascii")


def decode_record(data: bytes) -> LaunchRecord:
    try:
        value = json.loads(data)
    except ValueError:
        raise LaunchRecordInvalid("launch_record_invalid") from None  # the error text quotes the document
    if type(value) is not dict or value.keys() != {"schema", "env", "host", "port"} or value["schema"] != RECORD_SCHEMA:
        raise LaunchRecordInvalid("launch_record_invalid")
    env, host, port = value["env"], value["host"], value["port"]
    if type(env) is not dict or any(type(item) is not str or "\0" in item or not _NAME.fullmatch(name)
                                    or is_injection_name(name) for name, item in env.items()):
        raise LaunchRecordInvalid("launch_record_environment_invalid")
    if type(host) is not str or type(port) is not int or not 1 <= port <= 65535:
        raise LaunchRecordInvalid("launch_record_listener_invalid")
    return LaunchRecord(MappingProxyType(env), host, port)


def read_record(descriptor: int = LAUNCH_FD) -> LaunchRecord:
    """Read the record to its end and close the pipe, so nothing started later can read it again."""
    try:
        if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
            raise LaunchRecordInvalid("launch_record_not_a_pipe")
    except OSError as exc:
        raise LaunchRecordInvalid("launch_record_missing") from exc
    with os.fdopen(descriptor, "rb") as pipe:
        data = pipe.read(MAX_RECORD + 1)
    if len(data) > MAX_RECORD:
        raise LaunchRecordInvalid("launch_record_too_large")
    return decode_record(data)


def managed_listener() -> tuple[str, int] | None:
    """The (host, port) this process serves the application on, else ``None``.

    Set for the managed worker (``serve_application``) and for the management-only
    server (``management_serving``, #1211): both bind before the application loads.
    """
    return _listener


@contextmanager
def serving_listener(host: str, port: int):
    """Name the address this process serves on while the application runs."""
    global _listener
    _listener = (host, port)
    try:
        yield
    finally:
        _listener = None


def bind_listener(host: str, port: int) -> socket.socket:
    """Bind without listening: a busy port stops the start before any state is touched, and a client is
    refused, not left waiting, until the application is up."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    listener = socket.socket(family, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
    except BaseException:
        listener.close()
        raise
    return listener


def loop_factory():
    """uvicorn's own event loop choice, as its command line makes it."""
    import uvicorn
    return uvicorn.Config("src.app:create_app", log_config=None).get_loop_factory()


def _server(app):
    import uvicorn

    class ManagedServer(uvicorn.Server):
        """uvicorn without its signal handlers (the worker entry owns them) and with a readiness event."""

        def __init__(self, config):
            super().__init__(config)
            self.listening = asyncio.Event()

        @contextmanager
        def capture_signals(self):
            yield

        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            self.listening.set()

    # ``serve_application`` composes the application itself; FORWARDED_ALLOW_IPS names the trusted proxies.
    return ManagedServer(uvicorn.Config(app, lifespan="off", server_header=False, proxy_headers=True))


def _listener_failure(exc: OSError, record: LaunchRecord):
    from .worker_entry import WorkerExit
    logging.getLogger(__name__).error("Seraph cannot listen on %s port %d: %s", record.host, record.port, exc.strerror)
    return WorkerExit("listener_unavailable", "worker_listener_unavailable",
                      error=errno.errorcode.get(exc.errno or 0, "unknown"))


def _startup_failure(exc: BaseException):
    """The typed exit for an application that refused to start; its own message goes to the log."""
    from src.workspace.production import DuplicateWorkspaceOwnerError, ProductionWorkspaceError
    from src.workspace.state_registry import WorkspaceStateError
    from .profiles import CompositionProfileInvalid
    from .worker import ProviderActivationError
    from .worker_entry import WorkerExit
    logging.getLogger(__name__).error("Seraph did not start", exc_info=exc)
    if isinstance(exc, CompositionProfileInvalid):
        return WorkerExit("composition_refused", "composition_profile_invalid", detail=exc.reason)
    if isinstance(exc, DuplicateWorkspaceOwnerError):
        return WorkerExit("workspace_owner_busy", exc.reason_code)
    if isinstance(exc, (ProductionWorkspaceError, WorkspaceStateError)):  # the latter: e.g. a symlinked root
        return WorkerExit("workspace_lock_unavailable", getattr(exc, "reason_code", "workspace_lock_unavailable"))
    if isinstance(exc, ProviderActivationError):
        return WorkerExit("mandatory_provider_failed", exc.reason_code, provider=exc.provider)
    return WorkerExit("internal_error", "worker_application_start_failed", exception=type(exc).__name__)


async def serve_application(record: LaunchRecord, *, open_session, stop: asyncio.Event,
                            stop_reason: list[tuple[str, str]], request_stop, outbox, report: dict[str, Any]):
    """Run the application until the supervisor, a signal or parent loss stops it; return the outcome.

    ``open_session(provider_worker)`` makes the framed session. A stop asked
    for during startup waits for the startup to finish, then runs the whole
    orderly shutdown: an activation is never cut in half.
    """
    global _listener
    from .worker_entry import WorkerExit
    try:
        listener = bind_listener(record.host, record.port)
    except OSError as exc:
        raise _listener_failure(exc, record) from exc
    _listener = (record.host, record.port)
    from .bridge import cordis_host, select_composition_host
    active_host = select_composition_host(override=cordis_host)
    on_session_lost = lambda reason: request_stop("plugin_tree_lost", reason)
    # #1211: the plugin tree is a mandatory dependency. Losing an admitted session on the supervisor's tree
    # stops this worker in order with a typed exit, so the whole tree restarts instead of serving blocked.
    if hasattr(active_host, "on_session_lost"):
        active_host.on_session_lost = on_session_lost
    try:
        try:
            from src.app import create_app
            from .application import compose_application
            app = create_app()
            server = _server(app)
            composition = compose_application(app)
            await composition.__aenter__()
        except Exception as exc:
            raise _startup_failure(exc) from exc
        composed_host = getattr(getattr(app, "state", None), "composition_host", None)
        if composed_host is not None and composed_host is not active_host:
            if hasattr(active_host, "on_session_lost"):
                active_host.on_session_lost = None
            active_host = composed_host
            if hasattr(active_host, "on_session_lost"):
                active_host.on_session_lost = on_session_lost
        report["workspace_lock"] = "held"
        outcome, failure = None, None
        serving = asyncio.create_task(server.serve(sockets=[listener]), name="worker-entry-server")
        listening = asyncio.create_task(server.listening.wait(), name="worker-entry-listening")
        session = open_session(app.state.provider_worker)
        try:
            await asyncio.wait({serving, listening}, return_when=asyncio.FIRST_COMPLETED)
            if serving.done():
                serving.result()
                raise WorkerExit("internal_error", "worker_server_stopped")
            serving.add_done_callback(lambda _task: request_stop("internal_error", "worker_server_stopped"))
            outcome = await session.serve(stop, stop_reason)
        except OSError as exc:
            failure = _listener_failure(exc, record)
        except BaseException as exc:  # noqa: BLE001 - raised again below, after the orderly shutdown
            failure = exc
        # uvicorn's order: stop accepting and finish what is in flight, then the application's own shutdown.
        try:
            server.should_exit = True
            await asyncio.gather(serving, return_exceptions=True)
            listening.cancel()
            await asyncio.gather(listening, return_exceptions=True)
            await session.drain()
        finally:
            try:
                await composition.__aexit__(None, None, None)
            except Exception as exc:
                # The application releases the lease even when a later step of its shutdown failed.
                logging.getLogger(__name__).error("Seraph did not shut down cleanly", exc_info=exc)
                failure = failure or WorkerExit("internal_error", "worker_application_stop_failed",
                                                exception=type(exc).__name__)
            from src.workspace.production import runtime_workspace_owner_held
            report["workspace_lock"] = "held" if runtime_workspace_owner_held() else "released"
        if failure is not None:
            raise failure
        if outcome.ack is not None:
            session.acknowledge_shutdown(outcome.ack)
        await outbox.flush()
        return outcome
    finally:
        if hasattr(active_host, "on_session_lost"):
            active_host.on_session_lost = None
        _listener = None
        listener.close()


NATIVE_LAUNCHERS = ("local", "host")
NATIVE_SERVING_MESSAGE = "Seraph native Python + Rust server is serving on %s port %d"
EXIT_LISTENER_UNAVAILABLE = 72


def parse_native_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="managed_serving", allow_abbrev=False)
    parser.add_argument("--dump-config", action="store_true",
                        help="print the secret-free native composition dump and exit")
    parser.add_argument("--launcher", choices=NATIVE_LAUNCHERS, default="local")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8004)
    parser.add_argument("--ready-file", type=Path, default=None)
    return parser.parse_args(argv)


def _write_native_ready_file(ready_file: Path | None) -> None:
    if ready_file is None:
        return
    ready_file.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "supervisor": os.getpid(),
        "worker": os.getpid(),
        "state": "ready",
        "composition_host": "native_python_rust",
        "node_cordis_retired": True,
    }, separators=(",", ":")).encode("ascii") + b"\n"
    tmp_path = ready_file.with_name(f".{ready_file.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
        os.replace(tmp_path, ready_file)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _stop_native_on_signals(server: Any) -> None:
    loop = asyncio.get_running_loop()
    interrupts = [0]

    def stop() -> None:
        server.should_exit = True

    def interrupt() -> None:
        interrupts[0] += 1
        if interrupts[0] > 1:
            server.force_exit = True
        server.should_exit = True

    loop.add_signal_handler(signal.SIGTERM, stop)
    loop.add_signal_handler(signal.SIGINT, interrupt)


async def _announce_native_ready(server: Any, host: str, port: int, ready_file: Path | None) -> None:
    await server.listening.wait()
    _write_native_ready_file(ready_file)
    logging.getLogger("uvicorn.error").info(NATIVE_SERVING_MESSAGE, host, port)


async def serve_native_application(host: str, port: int, *, ready_file: Path | None = None) -> int:
    """Serve the full composed application under ADR-026 D3 native Python + Rust mode (#1622)."""
    from src.utils.background import track_task
    from .application import compose_application
    from .worker_entry import EXIT_CODES

    try:
        listener = bind_listener(host, port)
    except OSError as exc:
        logging.getLogger(__name__).error("Seraph cannot listen on %s port %d: %s (%s)", host, port, exc.strerror,
                                          errno.errorcode.get(exc.errno or 0, "unknown"))
        return EXIT_LISTENER_UNAVAILABLE
    try:
        with serving_listener(host, port):
            from src.app import create_app
            app = create_app()
            server = _server(app)
            _stop_native_on_signals(server)
            composition = compose_application(app)
            try:
                await composition.__aenter__()
            except Exception as exc:
                failure = _startup_failure(exc)
                logging.getLogger(__name__).error("Seraph did not start: %s (%s)", failure.name, failure.reason_code)
                return EXIT_CODES[failure.name]
            try:
                if not server.should_exit:
                    announced = track_task(
                        _announce_native_ready(server, host, port, ready_file),
                        name="native-serving-ready-announce",
                    )
                    try:
                        await server.serve(sockets=[listener])
                    finally:
                        announced.cancel()
                        await asyncio.gather(announced, return_exceptions=True)
                        for item in getattr(server, "servers", ()):
                            item.close()
            except BaseException as exc:
                if not await composition.__aexit__(type(exc), exc, exc.__traceback__):
                    raise
            else:
                try:
                    await composition.__aexit__(None, None, None)
                except Exception:
                    logging.getLogger(__name__).exception("Seraph did not shut down cleanly")
                    return EXIT_CODES["internal_error"]
            return 0
    finally:
        if ready_file is not None:
            try:
                ready_file.unlink(missing_ok=True)
            except OSError:
                pass
        listener.close()


def native_config_dump() -> dict[str, Any]:
    """Return a secret-free native composition config dump without spawning Node.js."""
    from config.settings import settings
    from .composition_dump import offline_composition_dump

    workspace = Path(settings.workspace_dir).resolve()
    return offline_composition_dump(
        workspace,
        profile=settings.composition_profile or None,
        deployment_environment=settings.deployment_environment,
        composition_mode=settings.runtime_composition_mode.value,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_native_arguments(argv)
    if args.dump_config:
        print(json.dumps(native_config_dump(), indent=2, sort_keys=True))
        return 0
    return asyncio.run(
        serve_native_application(args.host, args.port, ready_file=args.ready_file),
        loop_factory=loop_factory(),
    )


__all__ = ["LAUNCH_FD", "LaunchRecord", "LaunchRecordInvalid", "NATIVE_LAUNCHERS", "NATIVE_SERVING_MESSAGE",
           "backend_environment", "bind_listener", "decode_record", "encode_record", "is_injection_name",
           "loop_factory", "main", "managed_listener", "native_config_dump", "parse_native_arguments",
           "read_record", "serve_application", "serve_native_application", "serving_listener"]


if __name__ == "__main__":
    sys.exit(main())

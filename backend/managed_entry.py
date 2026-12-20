"""Start Seraph's backend under the managed Node supervisor (#1210, design #1026 §7 phase 2).

``manage.sh`` and Compose run this as the last step of a start, with the
backend's complete environment in their own:

    python -I -B managed_entry.py --host 127.0.0.1 --port 8003 [--ready-file PATH]
        [--management-only-file PATH --otherwise COMMAND ...]

It checks the reviewed Node and Cordis package, writes the launch record (the
environment, the address) into a pipe, and then *becomes* the Node supervisor
``runtime/cordis/dist/src/managed.js``: the pid stays the one the launcher
started. The supervisor gets two environment variables, ``LANG`` and ``TZ``,
and never reads the record; the Python worker it starts does.

``--otherwise`` is the native launchers' answer to a runtime that is not
available after all: the direct server command, run management-only with the
reason recorded for ``status``. Without it (containers, whose image carries
the runtime) the start is refused.

Exit codes of this step itself: 64 for a wrong invocation, 69 when the
runtime is unavailable and there is no ``--otherwise``.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import os
from pathlib import Path
import signal
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # -I leaves the script's own directory out

# The supervisor's whole environment; managed.ts refuses any other name.
SUPERVISOR_ENV = {"LANG": "C.UTF-8", "TZ": "UTC"}
EXIT_USAGE, EXIT_RUNTIME_UNAVAILABLE = 64, 69
CORDIS_LEGACY_MODE = "cordis_legacy"
_RUNTIME_COMPOSITION_MODE_KEYS = (
    "SERAPH_RUNTIME_COMPOSITION_MODE",
    "RUNTIME_COMPOSITION_MODE",
    "seraph_runtime_composition_mode",
    "runtime_composition_mode",
)


def _explicit_composition_mode(environment: dict[str, str]) -> str | None:
    """Return the normalized operator-configured composition mode, or None if unset/empty.

    Mirrors ``config.settings.Settings.runtime_composition_mode`` alias precedence
    and normalization without importing ``config.settings`` before ``LaunchRecord``.
    """
    for key in _RUNTIME_COMPOSITION_MODE_KEYS:
        if key in environment:
            normalized = environment[key].strip().lower()
            return normalized or None
    return None


def _fail(message: str, code: int) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return code


def launch_pipe(data: bytes) -> int:
    """The read end of a pipe that holds exactly ``data`` and has no writer left.

    Everything must fit into the pipe, because its reader starts only after
    this process is gone.
    """
    reader, writer = os.pipe()
    try:
        if hasattr(fcntl, "F_SETPIPE_SZ") and len(data) > fcntl.fcntl(writer, fcntl.F_GETPIPE_SZ):
            try:
                fcntl.fcntl(writer, fcntl.F_SETPIPE_SZ, len(data))
            except OSError as exc:
                raise OverflowError from exc
        os.set_blocking(writer, False)
        try:
            written = os.write(writer, data)
        except BlockingIOError:
            written = 0
        if written != len(data):
            raise OverflowError
    except BaseException:
        os.close(reader)
        raise
    finally:
        os.close(writer)
    return reader


def _become(command: list[str], env: dict[str, str]) -> int:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # Python ignores it, and exec would pass that on
    try:
        os.execve(command[0], command, env)
    except OSError as exc:
        return _fail(f"{command[0]} could not be started ({errno.errorcode.get(exc.errno, 'unknown')}).",
                     EXIT_RUNTIME_UNAVAILABLE)


def main(argv: list[str] | None = None) -> int:
    from src.runtime_plugins.composition import CompositionBlocked, reviewed_composition
    from src.runtime_plugins.managed_serving import LAUNCH_FD, LaunchRecord, backend_environment, encode_record

    parser = argparse.ArgumentParser(description="Start the backend under the managed Node supervisor.")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--ready-file", type=Path)
    parser.add_argument("--management-only-file", type=Path)
    parser.add_argument("--otherwise", nargs=argparse.REMAINDER, default=[])
    args = parser.parse_args(argv)
    if any(path is not None and not path.is_absolute() for path in (args.ready_file, args.management_only_file)):
        return _fail("--ready-file and --management-only-file must be absolute paths.", EXIT_USAGE)
    if not 1 <= args.port <= 65535:
        return _fail("--port must be between 1 and 65535.", EXIT_USAGE)
    environment = backend_environment(os.environ)
    explicit_mode = _explicit_composition_mode(environment)
    if explicit_mode is not None and explicit_mode != CORDIS_LEGACY_MODE:
        return _fail(
            f"managed_entry.py starts the deprecated Node Cordis supervisor and cannot run with "
            f"runtime composition mode '{explicit_mode}' (expected '{CORDIS_LEGACY_MODE}' or unset); "
            "use 'python -B -m src.runtime_plugins.managed_serving' for native mode.",
            EXIT_USAGE,
        )
    if args.ready_file is not None:
        # An earlier process's answer; this start has not answered yet.
        args.ready_file.unlink(missing_ok=True)
    node = environment.get("CORDIS_NODE_PATH")
    try:
        # No deadline: a slow answer never decides between a full and a management-only start.
        reviewed = reviewed_composition(node_path=Path(node) if node else None, liveness_seconds=None)
    except CompositionBlocked as exc:
        if not args.otherwise:
            return _fail(f"the reviewed Cordis runtime is not available ({exc.reason}); rebuild the image with "
                         "'docker compose build'.", EXIT_RUNTIME_UNAVAILABLE)
        print(f"Cordis runtime unavailable ({exc.reason}); Seraph starts management-only.", file=sys.stderr, flush=True)
        if args.management_only_file is not None:
            args.management_only_file.write_text(exc.reason + "\n", encoding="ascii")
        return _become(args.otherwise, {**environment, "SERAPH_MANAGEMENT_ONLY": exc.reason})
    # ADR-026 D3 (#1622): this entrypoint execs the deprecated Node Cordis supervisor,
    # which spawns both the Python worker and tree_process.js. Pin the worker to
    # cordis_legacy when unset/empty so the two never split-brain with native_host.
    launch_env = {**environment, "SERAPH_RUNTIME_COMPOSITION_MODE": CORDIS_LEGACY_MODE}
    try:
        reader = launch_pipe(encode_record(LaunchRecord(launch_env, args.host, args.port)))
    except OverflowError:
        return _fail("the backend's environment is too large to hand over; shorten the values in the env file.",
                     EXIT_USAGE)
    if reader != LAUNCH_FD:
        os.dup2(reader, LAUNCH_FD)
        os.close(reader)
    os.set_inheritable(LAUNCH_FD, True)
    # exec keeps an ignored SIGHUP (nohup, `host up`), but Node resets it: pass the choice on.
    hangup = "ignore" if signal.getsignal(signal.SIGHUP) == signal.SIG_IGN else "stop"
    return _become([str(reviewed.node), str(reviewed.managed_entrypoint), os.path.abspath(sys.executable), str(ROOT),
                    str(args.ready_file) if args.ready_file is not None else "-", hangup], SUPERVISOR_ENV)


if __name__ == "__main__":
    sys.exit(main())

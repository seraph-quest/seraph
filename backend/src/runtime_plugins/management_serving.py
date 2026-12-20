"""The management-only server (#1210 decision D3, #1211).

When the launcher finds no reviewed Node or no built Cordis package,
``manage.sh`` (``local`` and ``host``) and ``managed_entry.py --otherwise``
start this instead of the managed supervisor:

    python -B -m src.runtime_plugins.management_serving --launcher local|host --host 127.0.0.1 --port PORT

with ``SERAPH_MANAGEMENT_ONLY`` naming the reason. It serves only a
management-only boot: sign-in, status, composition repair, settings and the
vault, with every other route answering its typed 503. It refuses to start
without that reason, so it is never a way to run the full application outside
the managed entry.

Like the managed worker it binds its listener before the application loads
(a busy port stops the start before the workspace is touched, and the local
no-login check reads the real address), then builds the application with the
pure factory and composes it (``application.compose_application``), which
takes the workspace owner lease. A start the composition refuses ends with the
managed worker's exit code for it (66 profile refused, 73 workspace owner busy,
74 workspace lock unavailable, 78 mandatory provider failed, 70 otherwise); the
log has the error and then one line naming the refusal. A shutdown that fails
after a normal stop ends with 70, as the managed worker's does. SIGTERM or SIGINT stops the server and then
runs the composition's orderly shutdown, which releases the lease last; a
second SIGINT stops at once without waiting for open connections.

Importing this module starts nothing.
"""
from __future__ import annotations

import argparse
import asyncio
import errno
import logging
import signal
import sys

EXIT_USAGE = 64
EXIT_LISTENER_UNAVAILABLE = 72
LAUNCHERS = ("local", "host")


def parse_arguments(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="management_serving", allow_abbrev=False)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    # Names the launcher in the process list (first, so the marker needs no port), so its status and stop
    # never take another backend for it.
    parser.add_argument("--launcher", required=True, choices=LAUNCHERS)
    return parser.parse_args(argv)


def _stop_on_signals(server) -> None:
    loop = asyncio.get_running_loop()
    interrupts = [0]

    def stop() -> None:
        server.should_exit = True

    def interrupt() -> None:
        interrupts[0] += 1
        if interrupts[0] > 1:
            server.force_exit = True  # do not wait for open connections; the shutdown below still runs
        server.should_exit = True

    loop.add_signal_handler(signal.SIGTERM, stop)
    loop.add_signal_handler(signal.SIGINT, interrupt)


SERVING_MESSAGE = "Seraph management-only server is serving on %s port %d"


async def _announce(server, host: str, port: int) -> None:
    """One line once the listener accepts connections (the listener is bound, not listening, until then)."""
    await server.listening.wait()
    logging.getLogger("uvicorn.error").info(SERVING_MESSAGE, host, port)


async def serve(host: str, port: int) -> int:
    from .application import compose_application
    from .managed_serving import _server, _startup_failure, bind_listener, serving_listener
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
            # Before the composition starts: a stop asked for during startup waits for it, then shuts it down.
            _stop_on_signals(server)
            composition = compose_application(app)
            try:
                await composition.__aenter__()
            except Exception as exc:  # the composition released what it had taken; name the refusal
                failure = _startup_failure(exc)
                logging.getLogger(__name__).error("Seraph did not start: %s (%s)", failure.name, failure.reason_code)
                return EXIT_CODES[failure.name]
            try:
                if not server.should_exit:
                    announced = asyncio.create_task(_announce(server, host, port))
                    try:
                        await server.serve(sockets=[listener])
                    finally:
                        announced.cancel()
                        # A stop that arrived during the server's own startup returns before its shutdown.
                        for item in getattr(server, "servers", ()):
                            item.close()
            except BaseException as exc:
                if not await composition.__aexit__(type(exc), exc, exc.__traceback__):
                    raise
            else:
                try:
                    await composition.__aexit__(None, None, None)
                except Exception:  # the lease is still released by the composition's own finally chain
                    logging.getLogger(__name__).exception("Seraph did not shut down cleanly")
                    return EXIT_CODES["internal_error"]
    finally:
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
        asyncio.get_running_loop().remove_signal_handler(signal.SIGINT)
        listener.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(sys.argv[1:] if argv is None else argv)
    from .management_only import management_only_cause
    if management_only_cause() is None:
        print("Error: this server runs only a management-only start (SERAPH_MANAGEMENT_ONLY names the reason). "
              "Start Seraph with ./manage.sh.", file=sys.stderr)
        return EXIT_USAGE
    if not 1 <= args.port <= 65535:
        print("Error: --port must be 1 to 65535.", file=sys.stderr)
        return EXIT_USAGE
    from .managed_serving import loop_factory
    return asyncio.run(serve(args.host, args.port), loop_factory=loop_factory())


if __name__ == "__main__":
    sys.exit(main())

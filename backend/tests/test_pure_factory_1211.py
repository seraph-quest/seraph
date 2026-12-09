"""#1211: ``create_app()`` is a pure factory; only the managed entry and the management-only server compose it.

A hand-run ``uvicorn src.app:create_app --factory`` (or any other server that
loads the factory) starts nothing: no workspace lease, database, scheduler,
service or Cordis child. Every HTTP request answers the typed 503
``application_not_composed`` and every WebSocket closes 1013, and the log says
how to start Seraph instead.

The management-only server (``python -m src.runtime_plugins.management_serving``)
refuses to start without the reason the launcher gives it, and with one serves
the management-only boot and releases the lease when it stops.
"""
from __future__ import annotations

import ast
import logging
import signal
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from config.settings import settings
from src.runtime_plugins.application import (NOT_COMPOSED_CODE, NOT_COMPOSED_MESSAGE, NOT_COMPOSED_RECOVERY)
from tests.support import managed_entry_1210 as support
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.support.sync import wait_until_blocking

BACKEND = Path(__file__).resolve().parents[1]
NOT_COMPOSED = {"detail": {"code": NOT_COMPOSED_CODE, "automatic_retry": False,
                           "recovery_action": NOT_COMPOSED_RECOVERY}}


def _files(*roots: Path) -> list[str]:
    return sorted(str(path) for root in roots if root.exists() for path in root.rglob("*"))


def _children(pid: int) -> list[str]:
    return [command for parent, _group, command in support.processes().values() if parent == pid]


# ------------------------------------------------------------------ in process

def test_importing_the_application_and_building_it_starts_no_thread(tmp_path):
    """#1461 CI: src.app built an unused slowapi Limiter at import, whose in-memory storage started a timer
    thread, and importing lancedb started its event-loop thread; the first test to import the module was
    charged with them. Importing and building start none."""
    # Every start is recorded, so a short-lived thread (the limiter's timer lived about 10 ms) is seen too.
    # The command line of the hand-run server the factory serves: local no-login checks it at create_app().
    probe = ("import sys, threading\n"
             "sys.argv = ['uvicorn', 'src.app:create_app', '--factory', '--host', '127.0.0.1']\n"
             "started = []\n"
             "start = threading.Thread.start\n"
             "def recorded(thread):\n"
             "    started.append(f'{type(thread).__name__}:{thread.name}')\n"
             "    return start(thread)\n"
             "threading.Thread.start = recorded\n"
             "from src.app import create_app\n"
             "create_app()\n"
             "print(sorted(started))\n")
    environment = support.backend_environment(tmp_path, 0, LITELLM_LOCAL_MODEL_COST_MAP="true")
    result = subprocess.run([sys.executable, "-B", "-c", probe], cwd=str(BACKEND), env=environment,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180,  # a hang guard
                            check=False)
    assert result.returncode == 0 and result.stdout.strip(), result.stderr
    # Not even a process-lifetime library thread: lancedb's event loop starts at the first memory use.
    assert ast.literal_eval(result.stdout.strip().splitlines()[-1]) == [], result.stdout


def test_an_application_that_was_never_composed_starts_nothing_and_answers_only_the_typed_503(caplog):
    from src.app import create_app
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.worker import current_worker
    from src.scheduler import engine as scheduler_engine
    from src.workspace.production import runtime_workspace_owner_held

    app = create_app()
    assert app.state.composition is None
    caplog.set_level(logging.ERROR)
    # TestClient runs the ASGI lifespan, as a hand-run server does.
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert NOT_COMPOSED_MESSAGE in caplog.text
        for method, path in (("GET", "/health"), ("GET", "/api/goals"), ("GET", "/api/runtime/status"),
                             ("POST", "/api/auth/login"), ("GET", "/")):
            response = client.request(method, path)
            assert (response.status_code, response.json()) == (503, NOT_COMPOSED), path
        with client.websocket_connect("/ws/chat") as socket:
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_text()
        assert (closed.value.code, closed.value.reason) == (1013, NOT_COMPOSED_CODE)
        # Nothing was started for it.
        assert not runtime_workspace_owner_held() and current_worker() is None
        assert cordis_host.process is None
        scheduler = getattr(scheduler_engine, "_scheduler", None) or getattr(scheduler_engine, "scheduler", None)
        assert not getattr(scheduler, "running", False)


@pytest.mark.asyncio
async def test_the_composition_still_creates_the_workspace_defaults_a_backup_needs(monkeypatch, tmp_path):
    """The defaults are read from ``src/defaults`` wherever the composition module lives."""
    from src.runtime_plugins.application import _create_workspace_defaults
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    await _create_workspace_defaults()
    for name in ("mcp-servers", "stdio-proxies"):
        assert (tmp_path / f"{name}.json").read_bytes() == (BACKEND / "src" / "defaults" / f"{name}.default.json").read_bytes()


@pytest.mark.parametrize("argv", [["--host", "127.0.0.1", "--port", "8003", "--launcher", "local"],
                                  ["--host", "127.0.0.1", "--port", "8003", "--launcher", "host"]])
def test_the_management_only_server_refuses_to_start_without_the_launchers_reason(monkeypatch, capsys, argv):
    from src.runtime_plugins import management_serving
    monkeypatch.setattr(settings, "seraph_management_only", "")
    assert management_serving.main(argv) == management_serving.EXIT_USAGE
    assert "./manage.sh" in capsys.readouterr().err


def test_the_management_only_server_refuses_a_port_out_of_range(monkeypatch, capsys):
    from src.runtime_plugins import management_serving
    monkeypatch.setattr(settings, "seraph_management_only", "node_missing")
    assert management_serving.main(["--host", "127.0.0.1", "--port", "0", "--launcher", "local"]) == 64
    assert "--port" in capsys.readouterr().err


# ------------------------------------------------------------------ real processes

def test_a_hand_run_uvicorn_factory_starts_nothing_and_serves_only_the_typed_503(tmp_path, spawned):  # noqa: F811
    port = support.free_port()
    environment = support.backend_environment(tmp_path, port)
    roots = (tmp_path / "workspace", tmp_path / "lifecycle")
    before = _files(*roots)
    log = tmp_path / "uvicorn.log"
    with log.open("wb") as output:
        process = spawned.popen([sys.executable, "-B", "-m", "uvicorn", "src.app:create_app", "--factory",
                                 "--host", "127.0.0.1", "--port", str(port)],
                                cwd=str(BACKEND), env=environment, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=output)

    def text() -> str:
        return log.read_text(errors="replace")

    def started() -> bool:
        assert process.poll() is None, text()[-4000:]
        return "Application startup complete" in text()

    wait_until_blocking(started, what="uvicorn to finish its startup", state=lambda: text()[-2000:], bound=120.0)
    assert NOT_COMPOSED_MESSAGE in text()
    for method, path in (("GET", "/health"), ("GET", "/api/goals"), ("GET", "/api/runtime/status")):
        response = httpx.request(method, f"http://127.0.0.1:{port}{path}", trust_env=False, timeout=60)
        assert (response.status_code, response.json()) == (503, NOT_COMPOSED), path
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect
    with connect(f"ws://127.0.0.1:{port}/ws/chat", open_timeout=60) as socket:
        with pytest.raises(ConnectionClosed) as closed:
            socket.recv(timeout=60)
    assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (1013, NOT_COMPOSED_CODE)
    # No lease, database or file in the workspace, and no child process (Cordis or any other).
    assert _files(*roots) == before
    assert _children(process.pid) == []
    process.send_signal(signal.SIGTERM)
    # uvicorn re-raises the SIGTERM it caught once its shutdown is complete.
    assert process.wait(timeout=120) in (0, -signal.SIGTERM), text()[-4000:]  # a hang guard, never the synchronisation
    assert "Application shutdown complete" in text()
    assert _files(*roots) == before


def test_the_management_only_server_serves_the_management_only_boot_and_releases_the_lease(tmp_path, spawned):  # noqa: F811
    from src.runtime_plugins.management_only import RECOVERY_ACTION, management_only_reason
    from src.workspace.production import runtime_workspace_owner
    port = support.free_port()
    environment = support.backend_environment(tmp_path, port, SERAPH_MANAGEMENT_ONLY="node_missing")
    log = tmp_path / "management.log"
    with log.open("wb") as output:
        process = spawned.popen([sys.executable, "-B", "-m", "src.runtime_plugins.management_serving",
                                 "--launcher", "local", "--host", "127.0.0.1", "--port", str(port)],
                                cwd=str(BACKEND), env=environment, stdin=subprocess.DEVNULL, stdout=output,
                                stderr=output)

    def text() -> str:
        return log.read_text(errors="replace")

    def serving() -> bool:
        assert process.poll() is None, text()[-4000:]
        return f"Seraph management-only server is serving on 127.0.0.1 port {port}" in text()

    wait_until_blocking(serving, what="the management-only server to serve", state=lambda: text()[-2000:],
                        bound=120.0)
    url = f"http://127.0.0.1:{port}"
    assert httpx.get(f"{url}/health", trust_env=False, timeout=120).status_code == 200, text()[-4000:]
    status = httpx.get(f"{url}/api/runtime/status", trust_env=False, timeout=60).json()
    reason = management_only_reason("node_missing")
    assert status["management_only"]["active"] is True and status["management_only"]["reason"] == reason
    goals = httpx.get(f"{url}/api/goals", trust_env=False, timeout=60)
    assert goals.status_code == 503
    assert (goals.json()["detail"]["code"], goals.json()["detail"]["recovery_action"]) == (reason, RECOVERY_ACTION)
    assert _children(process.pid) == []  # no Cordis child in a management-only boot
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=120) == 0, text()[-4000:]  # a hang guard, never the synchronisation
    with runtime_workspace_owner(tmp_path / "workspace"):  # the lease was released at the stop
        pass


def _management_only_run(tmp_path: Path, port: int) -> subprocess.CompletedProcess:
    environment = support.backend_environment(tmp_path, port, SERAPH_MANAGEMENT_ONLY="node_missing")
    return subprocess.run([sys.executable, "-B", "-m", "src.runtime_plugins.management_serving", "--launcher", "local",
                           "--host", "127.0.0.1", "--port", str(port)], cwd=str(BACKEND), env=environment,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180,  # a hang guard
                          check=False)


def test_the_management_only_server_names_a_busy_port_before_it_touches_the_workspace(tmp_path):
    import socket
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        result = _management_only_run(tmp_path, taken.getsockname()[1])
    assert result.returncode == 72, result.stderr[-4000:]
    assert "cannot listen" in result.stderr
    assert _files(tmp_path / "workspace") == []


def test_a_start_the_composition_refuses_ends_with_its_typed_exit(tmp_path):
    from src.workspace.production import runtime_workspace_owner
    (tmp_path / "workspace").mkdir(mode=0o700)
    with runtime_workspace_owner(tmp_path / "workspace"):  # another backend owns this workspace
        result = _management_only_run(tmp_path, support.free_port())
    assert result.returncode == 73, result.stderr[-4000:]
    # The last line names the refusal; the exception escaped nothing (exit 1 would be an unhandled one).
    assert "Seraph did not start: workspace_owner_busy" in result.stderr.rstrip().splitlines()[-1]


@pytest.mark.asyncio
async def test_a_shutdown_that_fails_after_a_stop_ends_with_exit_70_and_frees_the_port(monkeypatch, caplog):
    import socket
    from contextlib import asynccontextmanager
    from src.runtime_plugins import management_serving
    stages = []

    @asynccontextmanager
    async def composition(app):
        stages.append("composed")
        yield
        stages.append("shutdown")
        raise RuntimeError("the last step failed")

    def stop_at_once(server):  # a stop asked for during startup: the server never serves
        server.should_exit = True

    monkeypatch.setattr("src.runtime_plugins.application.compose_application", composition)
    monkeypatch.setattr(management_serving, "_stop_on_signals", stop_at_once)
    port = support.free_port()
    assert await management_serving.serve("127.0.0.1", port) == 70
    assert stages == ["composed", "shutdown"] and "Seraph did not shut down cleanly" in caplog.text
    with socket.socket() as again:  # the listener was closed
        again.bind(("127.0.0.1", port))

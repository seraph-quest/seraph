"""A real managed backend for the #1210 tests: launcher step, Node supervisor, Python worker, application.

Every process is this test's own child (or its descendant), started on a
temporary workspace and a free loopback port, with no provider configured.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import httpx

from tests.support.sync import wait_until_blocking

BACKEND = Path(__file__).resolve().parents[2]
PACKAGE = BACKEND.parent / "runtime" / "cordis"
NODE = os.environ.get("SERAPH_CORDIS_TEST_NODE", "")
AVAILABLE = bool(NODE) and (PACKAGE / "dist" / "build-manifest.json").is_file() and (PACKAGE / "node_modules").is_dir()
SECRET = "fixture-vault-secret-1210"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def backend_environment(base: Path, port: int, **extra: str) -> dict[str, str]:
    """The complete environment a launcher would pass: local no-login development, one secret, no provider."""
    (base / "workspace").mkdir(mode=0o700, parents=True, exist_ok=True)
    (base / "logs").mkdir(exist_ok=True)
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(base), "LANG": "C.UTF-8",
            "WORKSPACE_DIR": str(base / "workspace"), "LLM_LOG_DIR": str(base / "logs"),
            "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(base / "lifecycle"), "SERAPH_SETTINGS_ENV_FILE": "",
            "DEPLOYMENT_ENVIRONMENT": "development", "OPERATOR_AUTH_LOCAL_NO_LOGIN": "true",
            "BACKEND_BIND_HOST": "127.0.0.1", "OPERATOR_AUTH_ALLOWED_HOSTS": "127.0.0.1",
            "OPERATOR_AUTH_ALLOWED_ORIGINS": f"http://127.0.0.1:{port}", "CAPABILITY_JOURNAL_SECRET": SECRET,
            "CORDIS_NODE_PATH": NODE, **extra}


def processes() -> dict[int, tuple[int, int, str]]:
    """pid -> (parent, process group, command) of every live (not zombie) process."""
    listing = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,pgid=,stat=,command="], text=True, capture_output=True,
                             check=True).stdout
    rows = (line.split(None, 4) for line in listing.splitlines())
    return {int(row[0]): (int(row[1]), int(row[2]), row[4]) for row in rows if len(row) == 5 and row[3][0] != "Z"}


def group_members(group: int) -> list[str]:
    return [command for _parent, pgid, command in processes().values() if pgid == group]


@dataclass
class Managed:
    process: subprocess.Popen
    ready_file: Path
    log: Path
    port: int

    def text(self) -> str:
        return self.log.read_text(errors="replace")

    def worker(self) -> int:
        """The worker's pid, as soon as the supervisor started it."""
        def found() -> int | None:
            assert self.process.poll() is None, self.text()[-4000:]
            return next((pid for pid, (parent, _group, command) in processes().items()
                         if parent == self.process.pid and "src.runtime_plugins.worker" in command), None)
        return wait_until_blocking(found, what="the worker to start", state=lambda: self.text()[-2000:], bound=120.0)

    def wait_ready(self) -> dict:
        def ready() -> bool:
            assert self.process.poll() is None, self.text()[-4000:]
            return self.ready_file.exists()
        wait_until_blocking(ready, what="the managed backend to be ready", state=lambda: self.text()[-2000:], bound=180.0)
        return json.loads(self.ready_file.read_text())

    def health(self) -> int:
        return httpx.get(f"http://127.0.0.1:{self.port}/health", trust_env=False, timeout=60).status_code

    def wait_exit(self) -> int:
        return self.process.wait(timeout=180)  # a hang guard, never the synchronisation

    def exit_record(self, event: str) -> dict:
        lines = [line for line in self.text().splitlines() if line.startswith("{") and f'"{event}"' in line]
        assert lines, self.text()[-4000:]
        return json.loads(lines[-1])


def start(spawned, base: Path, *, name: str = "backend", port: int | None = None, environment=None) -> Managed:
    port = port or free_port()
    ready, log = base / f"{name}.ready", base / f"{name}.log"
    environment = environment if environment is not None else backend_environment(base, port)
    with log.open("wb") as output:
        process = spawned.popen(
            [sys.executable, "-I", "-B", str(BACKEND / "managed_entry.py"), "--host", "127.0.0.1", "--port", str(port),
             "--ready-file", str(ready)],
            cwd=str(BACKEND), env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=output)
    return Managed(process, ready, log, port)

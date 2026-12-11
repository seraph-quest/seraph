"""A real managed backend for the #1210 tests: launcher step, Node supervisor, Python worker, application.

Every process is this test's own child (or its descendant), started on a
temporary workspace and a free loopback port, with no provider configured.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import shutil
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


def managed_children(supervisor: int) -> tuple[int, int]:
    """The supervisor's only two children (#1211): its worker and its plugin tree, as ``(worker, tree)``."""
    children = {pid: row for pid, row in processes().items() if row[0] == supervisor}
    trees = [pid for pid, row in children.items() if "dist/src/tree_process.js" in row[2]]
    assert len(children) == 2 and len(trees) == 1, children
    (tree,) = trees
    (worker,) = set(children) - {tree}
    return worker, tree


def check_tree_closed(supervisor: int, tree: int) -> None:
    """The plugin tree leads its own process group and, on Linux, has the supervisor's closed environment, `/` as
    its directory, stdin on /dev/null, stdout on the supervisor's stderr, the channel on 3 and 4, and no other
    open descriptor but Node's own close-on-exec ones."""
    _parent, group, command = processes()[tree]
    assert group == tree
    # Under Node's permission model, with nothing allowed but reading (#1211): no process, thread, addon or write.
    assert "-permission " in command and "--allow-fs-read=" in command
    assert not any(flag in command for flag in ("--allow-child-process", "--allow-worker", "--allow-addons",
                                                "--allow-fs-write", "--allow-wasi"))
    if sys.platform != "linux":
        return

    def names(pid: int) -> set[bytes]:
        return {item.split(b"=", 1)[0] for item in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0") if item}

    assert names(tree) == names(supervisor) and names(tree) <= {b"LANG", b"TZ"}
    assert os.readlink(f"/proc/{tree}/cwd") == "/"
    assert all(os.readlink(f"/proc/{tree}/fd/{fd}").startswith("socket:") for fd in (3, 4))
    assert os.readlink(f"/proc/{tree}/fd/0") == "/dev/null"
    assert os.readlink(f"/proc/{tree}/fd/1") == os.readlink(f"/proc/{supervisor}/fd/2")
    assert tree_inherited_descriptors(tree) == []


def tree_inherited_descriptors(tree: int) -> list[str]:
    """The tree's open descriptors beyond stdio and the channel that are not close-on-exec (Linux): what it
    inherited and kept."""
    found = []
    for name in os.listdir(f"/proc/{tree}/fd"):
        if int(name) in {0, 1, 2, 3, 4}:
            continue
        try:
            info = Path(f"/proc/{tree}/fdinfo/{name}").read_text()
        except FileNotFoundError:
            continue  # closed by Node meanwhile
        flags = next(int(line.split()[1], 8) for line in info.splitlines() if line.startswith("flags:"))
        if not flags & os.O_CLOEXEC:
            found.append(name)
    return found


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


def start(spawned, base: Path, *, name: str = "backend", port: int | None = None, environment=None,
          pass_fds: tuple[int, ...] = ()) -> Managed:
    port = port or free_port()
    ready, log = base / f"{name}.ready", base / f"{name}.log"
    environment = environment if environment is not None else backend_environment(base, port)
    with log.open("wb") as output:
        process = spawned.popen(
            [sys.executable, "-I", "-B", str(BACKEND / "managed_entry.py"), "--host", "127.0.0.1", "--port", str(port),
             "--ready-file", str(ready)],
            cwd=str(BACKEND), env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
            pass_fds=pass_fds)
    return Managed(process, ready, log, port)


class LocalInstall:
    """A copy of this checkout with its own ``.env.dev``, ports and workspace, driven through its ``manage.sh``.

    ``uv`` installs nothing and the cockpit's dev server is a plain HTTP server. Node comes from the shell only.
    """

    def __init__(self, base: Path) -> None:
        self.root, self.workspace = base / "seraph", base / "data" / "workspace"
        self.port, self.frontend_port = free_port(), free_port()
        self.pid_file = self.root / "pids" / "seraph-local-backend.pid"
        repository = BACKEND.parent
        self.root.mkdir()
        shutil.copy2(repository / "manage.sh", self.root / "manage.sh")
        skipped = shutil.ignore_patterns(".venv", "tests", "__pycache__", "test-results", ".pytest_cache", ".env*")
        shutil.copytree(BACKEND, self.root / "backend", ignore=skipped, symlinks=True)
        shutil.copytree(repository / "runtime", self.root / "runtime", symlinks=True)
        shutil.copytree(repository / "scripts", self.root / "scripts", ignore=skipped)
        (self.root / "backend" / ".venv").symlink_to(sys.prefix)
        (self.root / ".env.dev").write_text("".join(f"{name}={shlex.quote(value)}\n" for name, value in {
            "LOCAL_BACKEND_PORT": str(self.port), "LOCAL_FRONTEND_PORT": str(self.frontend_port),
            "LOCAL_WORKSPACE_DIR": str(self.workspace), "LOCAL_LLM_LOG_DIR": str(base / "data" / "logs"),
            "LOCAL_UV_CACHE_DIR": str(base / "uv"), "OPERATOR_AUTH_LOCAL_NO_LOGIN": "true",
            "OPERATOR_AUTH_ALLOWED_HOSTS": "127.0.0.1", "CAPABILITY_JOURNAL_SECRET": SECRET,
            "OPERATOR_AUTH_ALLOWED_ORIGINS": f"http://127.0.0.1:{self.frontend_port}"}.items()), encoding="utf-8")
        self.bin = base / "bin"
        python = shlex.quote(sys.executable)
        for path, text in {
            self.bin / "uv": '[ "$*" = "sync --inexact" ]',
            self.bin / "python3": f'exec {python} "$@"',
            self.root / "frontend/node_modules/.bin/vite": f'exec {python} -m http.server --bind "$2" "$4"',
        }.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"#!/bin/bash\n{text}\n", encoding="utf-8")
            path.chmod(0o755)

    def run(self, command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(self.root / "manage.sh"), "-e", "dev", "local", command], cwd=self.root,
                              text=True, capture_output=True, check=False,
                              env={"PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                                   "HOME": str(self.root.parent), "LANG": "C.UTF-8", "CORDIS_NODE_PATH": NODE})

    def log(self) -> str:
        path = self.root / "logs" / "seraph-local-backend.log"
        return path.read_text(errors="replace")[-4000:] if path.exists() else ""

    def health(self) -> int:
        return httpx.get(f"http://127.0.0.1:{self.port}/health", trust_env=False, timeout=60).status_code

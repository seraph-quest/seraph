"""#1138: the native production install end to end, through the real ``manage.sh``.

Each test makes a temporary install: a copy of this checkout's launcher, backend
and Cordis package with its own ``.env.prod`` (made from ``env.prod.example``),
workspace and port. ``./manage.sh -e prod ...`` then runs for real: build,
preflight, start, stop, backup, restore and rollback, with the real backend
serving on loopback. Only the outside world is faked: ``uv`` and ``npm`` install
nothing, ``docker`` and ``systemctl`` report nothing running, and the HTTPS
ingress is its forwarded headers sent straight to the loopback port. No
provider is configured and no other address is contacted.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys

import httpx
import pytest

from src.auth.service import encode_secret
from tests.repo_isolation_support import isolation_unavailable
from tests.support.managed_entry_1210 import check_tree_closed, group_members, managed_children, processes
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.support.sync import wait_until_blocking

ROOT = Path(__file__).resolve().parents[2]
HOST = "seraph.test"
ORIGIN = f"https://{HOST}"
PASSWORD = "fixture-password-1138"
CORDIS_NODE = os.environ.get("SERAPH_CORDIS_TEST_NODE", "")
# The reviewed runtime is used when this host has it built; otherwise the real
# launcher starts management-only (#1210), which has no chat socket.
FULL_RUNTIME = bool(CORDIS_NODE) and (ROOT / "runtime/cordis/dist").is_dir() and (
    ROOT / "runtime/cordis/node_modules").is_dir()
# What the operator's same-host ingress adds to a browser request (198.51.100.7).
INGRESS = {"Host": HOST, "Origin": ORIGIN, "X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.7"}

_FAKE_UV = """#!/bin/bash
[ "$*" = "sync --locked --no-dev" ] || exit 64
[ -e .venv ] || ln -s {venv} .venv
"""
_FAKE_NPM = """#!/bin/bash
case "$*" in
  ci) exit 0 ;;
  "run build") [ "$VITE_API_URL" = /api ] && [ -z "${OPERATOR_AUTH_SECRET_HASH:-}" ] || exit 65
    mkdir -p dist/assets && echo '<html>cockpit-1138</html>' > dist/index.html && echo 'export {}' > dist/assets/app.js ;;
  *) exit 64 ;;
esac
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Install:
    """One temporary native production install, driven only through its ``manage.sh``."""

    def __init__(self, base: Path, *, full_runtime: bool = FULL_RUNTIME, **extra_env: str) -> None:
        self.full_runtime, self.extra_env = full_runtime, extra_env
        self.root = base / "seraph"
        self.workspace = base / "data" / "workspace"
        self.lifecycle = base / "data" / "lifecycle"
        self.port = _free_port()
        self.pid_file = self.root / "pids" / "seraph-host-backend.pid"
        self.log_file = self.root / "logs" / "seraph-host-backend.log"
        self.secret_hash = encode_secret(PASSWORD)
        self.workspace.mkdir(parents=True, mode=0o700)
        self._copy()
        self._write_env(base)
        self.bin = base / "bin"
        self.bin.mkdir()
        for name, text in {
            "uv": _FAKE_UV.replace("{venv}", shlex.quote(sys.prefix)), "npm": _FAKE_NPM,
            "docker": "#!/bin/bash\nexit 1\n", "systemctl": "#!/bin/bash\nexit 3\n",
            # The python3 on an operator's PATH may be too old: a built install must not need it.
            "python3": "#!/bin/bash\necho 'an unusable python3' >&2\nexit 97\n",
        }.items():
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)

    def _copy(self) -> None:
        self.root.mkdir()
        shutil.copy2(ROOT / "manage.sh", self.root / "manage.sh")
        skipped = shutil.ignore_patterns(".venv", "tests", "__pycache__", "test-results", ".pytest_cache")
        shutil.copytree(ROOT / "backend", self.root / "backend", ignore=skipped, symlinks=True)
        shutil.copytree(ROOT / "runtime", self.root / "runtime", symlinks=True)
        (self.root / "frontend").mkdir()
        for name in ("index.html", "package.json", "package-lock.json"):
            shutil.copy2(ROOT / "frontend" / name, self.root / "frontend" / name)

    def _write_env(self, base: Path) -> None:
        text = (ROOT / "env.prod.example").read_text(encoding="utf-8")
        for name, value in {
            "BACKEND_DATA_PATH_PROD": str(self.workspace), "WORKSPACE_DIR": str(self.workspace),
            "BACKEND_LOGS_PATH_PROD": str(base / "data" / "logs"), "PROD_HOST_BACKEND_PORT": str(self.port),
            "OPERATOR_AUTH_ALLOWED_HOSTS": HOST, "OPERATOR_AUTH_ALLOWED_ORIGINS": ORIGIN,
            # Pasted between the example's own quotes, as its comment says.
            "OPERATOR_AUTH_SECRET_HASH": f"'{self.secret_hash}'",
        }.items():
            text, count = re.subn(rf"(?m)^{name}=.*$", lambda _match, n=name, v=value: f"{n}={v}", text)
            assert count == 1, name
        text += f"\nSERAPH_WORKSPACE_LIFECYCLE_PATH={self.lifecycle}\n"
        text += "".join(f"{name}={value}\n" for name, value in self.extra_env.items())
        if self.full_runtime:
            text += f"CORDIS_NODE_PATH={CORDIS_NODE}\n"
        # `.env.dev` in the same checkout must never reach the production backend.
        (self.root / ".env.dev").write_text("DEBUG=not-a-boolean\n", encoding="utf-8")
        (self.root / ".env.prod").write_text(text, encoding="utf-8")

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        path = f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"
        result = subprocess.run(["bash", str(self.root / "manage.sh"), "-e", "prod", *arguments], cwd=self.root,
                                text=True, capture_output=True, check=False,
                                env={"PATH": path, "HOME": str(self.root.parent), "LANG": "C.UTF-8"})
        assert PASSWORD not in result.stdout + result.stderr
        assert self.secret_hash not in result.stdout + result.stderr
        return result

    def ok(self, *arguments: str) -> str:
        result = self.run(*arguments)
        log = self.log_file.read_text(errors="replace")[-4000:] if self.log_file.exists() else ""
        if result.returncode != 0:
            names = sorted(path.name for path in self.workspace.iterdir())
            pytest.fail(f"{arguments}: exit {result.returncode}\n{result.stdout}\n{result.stderr}\n{log}\n{names}")
        return result.stdout

    def receipt(self, *arguments: str) -> dict:
        return json.loads(self.ok(*arguments).strip().splitlines()[-1])

    def backend_environment(self) -> dict[str, str]:
        """The environment the launcher hands to the backend. Neither process shows it: the Node
        supervisor has two variables and the worker's is private (#1210)."""
        body = "\n".join((
            "export SERAPH_MANAGE_SOURCE_ONLY=true", "source ./manage.sh", "ENV=prod COMMAND=host",
            'ENV_FILE="$SCRIPT_DIR/.env.prod"', 'set -a; source "$ENV_FILE"; set +a', "host_constants",
            "refresh_production_bind_identity >&2", "host_backend_env",
            'host_exec "$HOST_VENV_PYTHON" -I -c "import json, os; print(json.dumps(dict(os.environ)))"'))
        made = subprocess.run(["bash", "-c", body], cwd=self.root, text=True, capture_output=True, check=False,
                              env={"PATH": f"{self.bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                                   "HOME": str(self.root.parent), "LANG": "C.UTF-8"})
        assert made.returncode == 0, made.stderr
        return json.loads(made.stdout.strip().splitlines()[-1])

    def pid(self) -> int:
        return int(self.pid_file.read_text())

    def ingress(self) -> httpx.Client:
        """A browser behind the HTTPS ingress: its forwarded headers, on the loopback upstream."""
        return httpx.Client(base_url=f"http://127.0.0.1:{self.port}", headers=INGRESS, trust_env=False, timeout=60)

    @contextmanager
    def signed_in(self):
        with self.ingress() as client:
            login = client.post("/api/auth/login", json={"password": PASSWORD})
            assert login.status_code == 200, login.text
            cookies = login.headers.get_list("set-cookie")
            assert cookies and all("secure" in cookie.lower() and "httponly" in cookie.lower() for cookie in cookies)
            # The ingress origin is https, so the browser returns Secure cookies; the loopback client is told to.
            client.headers["Cookie"] = "; ".join(cookie.split(";", 1)[0] for cookie in cookies)
            yield client


@pytest.fixture
def install(tmp_path, request):
    made = Install(tmp_path.resolve(), **getattr(request, "param", {}))
    yield made
    if made.pid_file.exists():
        made.run("host", "down", "--force")


def _set_mode(client: httpx.Client, mode: str) -> None:
    response = client.put("/api/settings/interruption-mode", json={"mode": mode})
    assert response.status_code == 200, response.text


def _mode(client: httpx.Client) -> str:
    return client.get("/api/settings/interruption-mode").json()["mode"]


def _check_served_only_through_the_ingress(install: Install) -> None:
    base = f"http://127.0.0.1:{install.port}"
    with httpx.Client(base_url=base, trust_env=False, timeout=60) as direct:
        assert direct.get("/health", headers={"Host": HOST}).json() == {"status": "ok"}
        assert direct.get("/health").status_code == 403  # the Host allowlist covers /health
        # Plain HTTP straight to the listener: no API, whatever the Host and Origin say.
        for headers in ({}, {"Host": HOST, "Origin": ORIGIN}, {**INGRESS, "X-Forwarded-Proto": "http"}):
            refused = direct.post("/api/auth/login", json={"password": PASSWORD}, headers=headers)
            assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "https_ingress_required"), headers
        unnamed = direct.get("/api/auth/session", headers={"Host": HOST, "X-Forwarded-Proto": "https"})
        assert (unnamed.status_code, unnamed.json()["detail"]["code"]) == (403, "ingress_forwarded_for_required")
    with install.ingress() as browser:
        index = browser.get("/")
        assert index.status_code == 200 and "cockpit-1138" in index.text
        assert browser.get("/assets/app.js").status_code == 200
        assert browser.get("/goals/some-page").text == index.text
        assert browser.get("/.seraph-host-build.json").status_code in {200, 404}
        assert "inputs" not in browser.get("/.seraph-host-build.json").text
        assert browser.get("/api/settings/interruption-mode").status_code == 401
        assert browser.post("/api/auth/login", json={"password": "wrong"}).status_code == 401


def _check_managed_processes(install: Install) -> tuple[int, int]:
    """The PID file names the Node supervisor, whose environment is closed; returns its worker (#1210) and its
    plugin tree (#1211), launched closed."""
    supervisor = install.pid()
    table = processes()
    assert "dist/src/managed.js" in table[supervisor][2]
    worker, tree = managed_children(supervisor)
    assert table[worker][1] == worker and "src.runtime_plugins.worker" in table[worker][2]
    check_tree_closed(supervisor, tree)
    if sys.platform == "linux":
        names = {item.split(b"=", 1)[0] for item in Path(f"/proc/{supervisor}/environ").read_bytes().split(b"\0") if item}
        assert names == {b"LANG", b"TZ"}
        with pytest.raises(PermissionError):
            Path(f"/proc/{worker}/environ").read_bytes()
    return worker, tree


def _check_chat_socket(install: Install, cookie: str) -> None:
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    def open_socket(headers):
        sock = socket.create_connection(("127.0.0.1", install.port))
        return connect(f"ws://{HOST}/ws/chat", sock=sock, origin=ORIGIN, additional_headers=headers, proxy=None)

    with pytest.raises(InvalidStatus) as refused:
        open_socket({"Cookie": cookie})
    assert refused.value.response.status_code == 403
    forwarded = {"Cookie": cookie, "X-Forwarded-Proto": "https", "X-Forwarded-For": "198.51.100.7"}
    with open_socket(forwarded) as chat:
        chat.send(json.dumps({"type": "ping"}))
        received = []
        while not received or received[-1]["type"] != "pong":
            received.append(json.loads(chat.recv(timeout=60)))


def _check_sandboxed_command(install: Install) -> None:
    """One agent command, with the environment the launcher builds for the backend, its code and workspace, and
    hardened like it (Linux). The running worker's own environment is private, so it is not read here."""
    environment = install.backend_environment()
    assert environment["SERAPH_HOST_MODE"] == "native" and environment["SERAPH_SETTINGS_ENV_FILE"] == ""
    (install.workspace / "notes").mkdir(exist_ok=True)
    (install.workspace / "notes" / "probe.py").write_text(
        "import os\nprint('ran')\n"
        "for name in ('seraph.db', '.vault-key'):\n"
        "    try:\n        open(name, 'rb').read(1)\n        print('readable', name)\n"
        "    except OSError:\n        print('denied', name)\n"
        "print('secrets', [k for k in os.environ if k.startswith('OPERATOR_AUTH')])\n")
    code = ("from src.runtime_plugins.worker_entry import _harden; _harden()\n"
            "import json; from src.tools.process_tools import process_sandbox_report as report, "
            "process_runtime_manager as manager\n"
            "state = report()\n"
            "result = manager.run_command(command='python3', args_json='[\"notes/probe.py\"]', timeout_seconds=120) "
            "if state['available'] else None\n"
            "print(json.dumps({'state': state, 'result': result}, default=str))")
    ran = subprocess.run([str(install.root / "backend/.venv/bin/python"), "-B", "-c", code], text=True,
                         capture_output=True, check=False, cwd=install.root / "backend", env=environment)
    assert ran.returncode == 0, ran.stderr
    observed = json.loads(ran.stdout.strip().splitlines()[-1])
    if not observed["state"]["available"]:
        isolation_unavailable(observed["state"]["code"])  # fails in CI, a visible skip elsewhere
    assert observed["result"]["exit_code"] == 0, observed
    assert observed["result"]["stdout"].splitlines() == [
        "ran", "denied seraph.db", "denied .vault-key", "secrets []"], observed


def test_native_install_builds_serves_stops_and_restores(install):
    # Nothing starts before a build exists.
    assert "host build" in install.run("host", "up").stderr
    if FULL_RUNTIME:
        install.ok("host", "build")
    else:
        assert "management-only" in install.run("host", "build").stderr
    preflight = install.run("host", "preflight", "--format", "json")
    report = json.loads(preflight.stdout.strip().splitlines()[-1])
    checks = {check["name"]: check for check in report["core"]["checks"]}
    assert preflight.returncode == 0 and report["overall_status"] == "ready", checks
    if sys.platform != "linux":
        assert "process_isolation_unavailable:platform_unsupported" in checks["process_sandbox"]["detail"]

    started = install.ok("host", "up")
    assert f"http://127.0.0.1:{install.port}" in started and ORIGIN in started
    first = install.pid()
    assert "already running" in install.ok("host", "up") and install.pid() == first
    _check_served_only_through_the_ingress(install)
    with install.signed_in() as operator:
        assert operator.get("/api/auth/session").status_code == 200
        status = operator.get("/api/runtime/status").json()
        assert status["management_only"]["active"] is (not FULL_RUNTIME), status["management_only"]
        _set_mode(operator, "focus")
        if FULL_RUNTIME:
            _check_chat_socket(install, operator.headers["Cookie"])
            worker, tree = _check_managed_processes(install)
        # No schema or docs pages in production, with or without a sign-in.
        assert [operator.get(path).status_code for path in ("/docs", "/redoc", "/openapi.json")] == [404, 404, 404]

    # The running backend owns the workspace: no lifecycle command touches it.
    for command in (("backup",), ("restore", "--archive", "none.zip", "--confirm"),
                    ("rollback", "--restore-id", "none", "--confirm"), ("host", "build")):
        refused = install.run(*command)
        assert refused.returncode == 1 and "stop it first" in refused.stderr, command
    status_text = install.ok("host", "status")
    assert f"Backend: running (PID {first})" in status_text and "Health: ok" in status_text, status_text

    assert "Workspace owner lease: free" in install.ok("host", "down")
    assert not install.pid_file.exists() and not install.pid_file.with_suffix(".ready").exists()
    if FULL_RUNTIME:
        assert group_members(worker) == [] and tree not in processes()
    assert "Backend: stopped" in install.ok("host", "status")
    archive = install.receipt("backup", "--archive", "before.zip")
    assert archive["status"] == "created", archive

    # Work done after the backup.
    install.ok("host", "up")
    with install.signed_in() as operator:
        assert _mode(operator) == "focus"
        _set_mode(operator, "active")
        if FULL_RUNTIME:
            worker, tree = _check_managed_processes(install)
    # Killed, not stopped: the last writes are still only in the database's log.
    assert "force-killed" in (killed := install.ok("host", "down", "--force"))
    # The worker owns the workspace, so `down` waited for it too.
    assert "Workspace owner lease: free" in killed
    if FULL_RUNTIME:
        assert group_members(worker) == [] and tree not in processes()
    assert (install.workspace / "seraph.db-wal").stat().st_size > 0
    for name in ("after-kill.zip", "again.zip"):
        assert install.receipt("backup", "--archive", name)["status"] == "created"
    before = install.workspace.stat().st_ino

    unconfirmed = install.run("restore", "--archive", "before.zip")
    assert unconfirmed.returncode != 0 and install.workspace.stat().st_ino == before
    restored = install.receipt("restore", "--archive", "before.zip", "--confirm")
    assert restored["status"] == "restored", restored
    assert install.workspace.stat().st_ino != before
    install.ok("host", "up")  # the launcher re-derives the bind identity itself
    with install.signed_in() as operator:
        assert _mode(operator) == "focus"
    install.ok("host", "down")

    rolled_back = install.receipt("rollback", "--restore-id", restored["restore_id"], "--confirm")
    assert rolled_back["status"] == "rolled_back", rolled_back
    install.ok("host", "up")
    with install.signed_in() as operator:
        assert _mode(operator) == "active"
        _set_mode(operator, "focus")
    assert "Workspace owner lease: free" in install.ok("host", "down")

    assert install.receipt("restore", "--archive", "again.zip", "--confirm")["status"] == "restored"
    install.ok("host", "up")
    with install.signed_in() as operator:
        assert _mode(operator) == "active"
    install.ok("host", "down")


@pytest.mark.parametrize("install", [
    {"full_runtime": False, "SERAPH_RUNTIME_COMPOSITION_MODE": "cordis_legacy"},
    {"full_runtime": False, "SERAPH_RUNTIME_COMPOSITION_MODE": "cordis_legacy",
     "CAPABILITY_JOURNAL_SECRET": "fixture-journal-secret-1138-0123456789abcdef"},
    {"VAULT_ENCRYPTION_KEY": "Zml4dHVyZS12YXVsdC1rZXktMTEzOC0wMTIzNDU2Nzg=",
     "SERAPH_RUNTIME_COMPOSITION_MODE": "cordis_legacy"},
], ids=["management-only", "configured-journal-secret", "configured-vault-key"], indirect=True)
def test_a_new_install_can_be_backed_up_and_restored_after_its_first_start(install):
    """Also without the Cordis runtime, and when the operator configures the keys a start would create."""
    if not install.full_runtime:
        # As on a host without the reviewed runtime, whatever this checkout has built.
        shutil.rmtree(install.root / "runtime" / "cordis" / "dist", ignore_errors=True)
        shutil.rmtree(install.root / "runtime" / "cordis" / "node_modules", ignore_errors=True)
    install.run("host", "build")
    install.ok("host", "up")
    with install.signed_in() as operator:
        status = operator.get("/api/runtime/status").json()
        assert status["management_only"]["active"] is (not install.full_runtime)
        _set_mode(operator, "focus")
    install.ok("host", "down")
    assert (install.workspace / ".vault-key").exists() is ("VAULT_ENCRYPTION_KEY" not in install.extra_env)
    assert install.receipt("backup", "--archive", "first.zip")["status"] == "created"
    assert install.receipt("restore", "--archive", "first.zip", "--confirm")["status"] == "restored"
    install.ok("host", "up")
    with install.signed_in() as operator:
        assert _mode(operator) == "focus"
    install.ok("host", "down")


_STAND_IN = """
import json, os, signal, sys
from src.runtime_plugins.worker_entry import _harden
_harden()
from config.settings import settings
settings.workspace_dir = sys.argv[1]
from src.tools.process_tools import process_runtime_manager
from src.workspace.production import runtime_workspace_owner
with runtime_workspace_owner(sys.argv[1]):
    process_runtime_manager.start_process(command="python3", args_json=json.dumps(["notes/hold.py"]))
    os.write(int(sys.argv[2]), b"r")
    signal.pause()
"""


@pytest.mark.skipif(sys.platform != "linux", reason="agent commands run only on Linux")
def test_agent_commands_are_sandboxed_and_end_with_a_killed_workspace_owner(install, spawned):  # noqa: F811
    """With the install's environment and code: one sandboxed command, then SIGKILL of a stand-in
    for the backend (no model runs here) that owns the workspace and has a command running: the
    command ends with it, and nothing keeps the workspace from a restore."""
    install.run("host", "build")
    install.ok("host", "up")
    environment = install.backend_environment()
    _check_sandboxed_command(install)
    install.ok("host", "down")
    install.receipt("backup", "--archive", "before.zip")
    python, backend = str(install.root / "backend/.venv/bin/python"), install.root / "backend"
    notes = install.workspace / "notes"
    notes.mkdir(exist_ok=True)
    os.mkfifo(notes / "liveness")
    (notes / "hold.py").write_text(
        "import os, signal\nos.open('notes/liveness', os.O_RDWR)\nopen('notes/ready', 'w').close()\nsignal.pause()\n")
    # The host's read end: EOF arrives once the command's write end is gone.
    reader = os.open(notes / "liveness", os.O_RDONLY | os.O_NONBLOCK)
    try:
        ready = spawned.ready_pipe()
        owner = spawned.popen([python, "-B", "-c", _STAND_IN, str(install.workspace), str(ready.child_fd)],
                              ready=ready, cwd=str(backend), env=environment)
        ready.wait(watchdog_seconds=180.0)
        wait_until_blocking((notes / "ready").exists, what="the agent command to start")
        held = install.run("restore", "--archive", "before.zip", "--confirm")
        assert held.returncode == 1 and "workspace owner lease held" in held.stderr
        owner.send_signal(signal.SIGKILL)
        owner.wait()
        # Liveness watchdog only; the EOF is the synchronisation.
        os.set_blocking(reader, True)
        readable, _, _ = select.select([reader], [], [], 60)
        assert readable and os.read(reader, 1) == b"", "an agent command outlived its killed backend"
    finally:
        os.close(reader)
    (notes / "liveness").unlink()
    assert install.receipt("restore", "--archive", "before.zip", "--confirm")["status"] == "restored"
    install.ok("host", "up")
    with install.signed_in() as operator:
        assert operator.get("/api/auth/session").status_code == 200
    install.ok("host", "down")


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyze is not installed")
def test_systemd_accepts_the_printed_unit(tmp_path):
    """The printed unit parses in systemd's own checker; nothing is installed or started."""
    import native_host
    root = tmp_path / "my seraph"
    root.mkdir()
    (root / "manage.sh").write_text("#!/bin/bash\n")
    (root / "manage.sh").chmod(0o755)
    unit = tmp_path / native_host.UNIT_NAME
    unit.write_text(native_host.unit_text(root), encoding="utf-8")
    checked = subprocess.run(["systemd-analyze", "verify", "--user", "--man=no", "--generators=no", str(unit)],
                             text=True, capture_output=True, check=False,
                             env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_RUNTIME_DIR": str(tmp_path)})
    assert native_host.UNIT_NAME not in checked.stdout + checked.stderr, checked
    assert checked.returncode == 0, checked

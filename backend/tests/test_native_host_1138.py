"""#1138: native host production mode (``manage.sh -e prod host``).

Covers the launcher (routing, refusals, the exact server argv, the scrubbed
environment, stop semantics, no secret in any output), the native preflight
checks, Compose/native environment parity, the build stamp, the owner lease
(including after the owner is SIGKILLed), the systemd unit text, and the
backend's cockpit server and HTTPS-ingress gate. No ingress, network, provider
or real production stack is used: the manage.sh functions run sourced with
stubs, and the backend pieces run as plain ASGI apps.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(BACKEND))

import native_host  # noqa: E402
from production_preflight import NativeProbes, build_preflight_report, native_host_checks  # noqa: E402
from src.native_host import (ASSET_CACHE, FORWARDED_FOR_REQUIRED, HTTPS_INGRESS_REQUIRED, INDEX_CACHE, CockpitStaticMiddleware,  # noqa: E402
                             HttpsIngressMiddleware, install_native_host)
from src.workspace.production import ProductionWorkspace, runtime_workspace_owner  # noqa: E402
from tests.support.sync import wait_until_blocking  # noqa: E402

SENTINEL = "sentinel-secret-1138-value"
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="manage.sh is a POSIX shell script")


# ---------------------------------------------------------------- manage.sh harness


def _python_shim(tmp_path: Path) -> Path:
    """A bin dir whose python3 is this interpreter (the host python3 may be older)."""
    bin_dir = tmp_path / "shim-bin"
    bin_dir.mkdir(exist_ok=True)
    shim = bin_dir / "python3"
    if not shim.exists():
        shim.symlink_to(sys.executable)
    return bin_dir


def _env_file(tmp_path: Path, workspace: Path, **extra: str) -> Path:
    values = {
        "BACKEND_DATA_PATH_PROD": str(workspace),
        "BACKEND_LOGS_PATH_PROD": str(tmp_path / "logs"),
        "WORKSPACE_DIR": str(workspace),
        "OPERATOR_AUTH_SECRET": SENTINEL,
        "OPERATOR_AUTH_COOKIE_SECURE": "true",
        "OPERATOR_AUTH_ALLOWED_HOSTS": "seraph.test",
        "OPERATOR_AUTH_ALLOWED_ORIGINS": "https://seraph.test",
        "SERAPH_SETTINGS_ENV_FILE": "/should/be/overridden",
        "LD_PRELOAD": "/should/not/pass",
        "PYTHONPATH": "/should/not/pass",
        # ADR-040: a retired local-model name is no longer pinned by the
        # launcher; the backend ignores it (and names it in a notice).
        "LOCAL_LLM_API_BASE": "http://retired-and-ignored",
        "NODE_OPTIONS": "--require=/should/not/pass.js",
        "GCONV_PATH": "/should/not/pass",
        **extra,
    }
    path = tmp_path / "env.prod.fixture"
    path.write_text("".join(f"{name}={value}\n" for name, value in values.items()), encoding="utf-8")
    return path


def _manage(tmp_path: Path, body: str, *, env_file: Path | None = None, env: str = "prod",
            extra_path: Path | None = None, ambient: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    lines = [
        "set -u",
        "export SERAPH_MANAGE_SOURCE_ONLY=true",
        f"source {shlex.quote(str(ROOT / 'manage.sh'))}",
        "PROG_NAME=./manage.sh",
        f"ENV={env}",
        f"PID_DIR={shlex.quote(str(tmp_path / 'pids'))}",
        f"LOG_DIR={shlex.quote(str(tmp_path / 'run-logs'))}",
        f"HOST_BACKEND_PID_FILE={shlex.quote(str(tmp_path / 'pids' / 'host.pid'))}",
        f"HOST_BACKEND_READY_FILE={shlex.quote(str(tmp_path / 'pids' / 'host.ready'))}",
        f"HOST_MANAGEMENT_ONLY_FILE={shlex.quote(str(tmp_path / 'pids' / 'host-management-only'))}",
        f"HOST_BACKEND_LOG_FILE={shlex.quote(str(tmp_path / 'run-logs' / 'host.log'))}",
        f"HOST_VENV_PYTHON={shlex.quote(sys.executable)}",
        # No systemd user unit, no Docker, not in a container unless a test says so.
        "host_unit_active() { return 1; }",
        "host_compose_backend_running() { return 1; }",
        "host_inside_container() { return 1; }",
    ]
    if env_file is not None:
        lines += [f"ENV_FILE={shlex.quote(str(env_file))}", "set -a", f"source {shlex.quote(str(env_file))}", "set +a"]
    lines.append(body)
    path_value = os.environ.get("PATH", "/usr/bin:/bin")
    if extra_path is not None:
        path_value = f"{extra_path}:{path_value}"
    return subprocess.run(["bash", "-c", "\n".join(lines)], text=True, capture_output=True, check=False,
                          env={"PATH": path_value, "HOME": str(tmp_path), "LANG": "C.UTF-8", **(ambient or {})})


@POSIX_ONLY
def test_dev_host_is_refused_and_points_at_the_dev_stack(tmp_path):
    for sub in ("up", "run", "down", "status", "build", "preflight", "unit", "logs"):
        result = _manage(tmp_path, f"host_command {sub}", env="dev")
        assert result.returncode == 1, sub
        assert "is production-only" in result.stderr and "-e dev local up" in result.stderr, sub


@POSIX_ONLY
def test_unknown_host_subcommand_lists_the_commands(tmp_path):
    result = _manage(tmp_path, "host_command restart")
    assert result.returncode == 1
    assert "build|preflight [--format json]|up|run|down [--force]|status|logs|unit" in result.stderr


@POSIX_ONLY
@pytest.mark.parametrize(("stub", "message"), [
    ("host_inside_container() { return 0; }", "refuses to run inside a container"),
    ("host_compose_backend_running() { return 0; }", "Compose backend-prod container is running"),
    ("host_unit_active() { return 0; }", "systemctl --user start seraph-host.service"),
    ("refresh_production_bind_identity() { echo 'Error: owner busy' >&2; return 1; }", "owner busy"),
    ("refresh_production_bind_identity() { return 0; }\nhost_run_preflight() { echo 'stale build'; return 78; }",
     "the native production preflight failed; nothing was started"),
])
def test_host_up_refuses_before_starting_anything(tmp_path, stub, message):
    started = tmp_path / "started"
    body = "\n".join((stub, f"require_free_port() {{ : > {shlex.quote(str(started))}; }}", "host_command up"))
    result = _manage(tmp_path, body, env_file=_env_file(tmp_path, tmp_path / "ws"))
    assert result.returncode == 1
    assert message in result.stdout + result.stderr
    assert not started.exists()
    assert SENTINEL not in result.stdout + result.stderr


@POSIX_ONLY
def test_server_argv_is_loopback_single_worker_with_loopback_proxy_trust_and_no_reload(tmp_path):
    # ADR-026 D3 (#1622): default native Python + Rust mode runs managed_serving directly without Node.js.
    native = _manage(tmp_path, "PROD_HOST_BACKEND_PORT=8123\nhost_backend_argv\nprintf '%s\\n' \"${HOST_BACKEND_ARGV[@]}\"")
    assert native.returncode == 0, native.stderr
    assert native.stdout.splitlines() == [
        sys.executable, "-B", "-m", "src.runtime_plugins.managed_serving", "--launcher", "host",
        "--host", "127.0.0.1", "--port", "8123", "--ready-file", str(tmp_path / "pids" / "host.ready")]
    # #1211: the management-only server (one process, no server header, proxy headers trusted
    # from FORWARDED_ALLOW_IPS, which host_backend_env sets to loopback only).
    direct = [sys.executable, "-B", "-m", "src.runtime_plugins.management_serving", "--launcher", "host",
              "--host", "127.0.0.1", "--port", "8123"]
    # #1210: in cordis_legacy mode, the managed entry trusts FORWARDED_ALLOW_IPS from the environment;
    # the management-only server is only its management-only answer.
    legacy = _manage(
        tmp_path,
        "SERAPH_RUNTIME_COMPOSITION_MODE=cordis_legacy PROD_HOST_BACKEND_PORT=8123\n"
        "host_backend_argv\nprintf '%s\\n' \"${HOST_BACKEND_ARGV[@]}\"",
    )
    assert legacy.returncode == 0, legacy.stderr
    assert legacy.stdout.splitlines() == [
        sys.executable, "-I", "-B", str(BACKEND / "managed_entry.py"), "--host", "127.0.0.1", "--port", "8123",
        "--ready-file", str(tmp_path / "pids" / "host.ready"),
        "--management-only-file", str(tmp_path / "pids" / "host-management-only"), "--otherwise", *direct]
    management_only = _manage(tmp_path, "PROD_HOST_BACKEND_PORT=8123 MANAGEMENT_ONLY_REASON=node_missing\n"
                              "host_backend_argv\nprintf '%s\\n' \"${HOST_BACKEND_ARGV[@]}\"")
    assert management_only.stdout.splitlines() == direct
    manage = (ROOT / "manage.sh").read_text()
    host_block = manage[manage.index("function host_backend_argv()"):manage.index("function host_backend_running()")]
    assert "--reload" not in host_block and "0.0.0.0" not in host_block


@POSIX_ONLY
def test_backend_environment_is_the_base_the_env_file_keys_and_the_native_overrides_only(tmp_path):
    workspace = tmp_path / "ws"
    env_file = _env_file(tmp_path, workspace)
    body = "\n".join((
        "export AMBIENT_SHELL_ONLY=leak",
        "SERAPH_WORKSPACE_LIFECYCLE_PATH=/life SERAPH_PRODUCTION_BIND_IDENTITY=abc123",
        "host_backend_env",
        "leaked_function() { :; }; export -f leaked_function",
        # The real launch path; prints names plus the non-secret values only.
        f"host_exec {shlex.quote(sys.executable)} -c "
        "'import json, os; v = dict(os.environ); v.pop(\"__CF_USER_TEXT_ENCODING\", None); "
        "print(json.dumps({k: (\"<set>\" if k == \"OPERATOR_AUTH_SECRET\" else x) for k, x in v.items()}))'",
    ))
    # Names that are no shell identifiers cannot be un-exported by bash.
    result = _manage(tmp_path, body, env_file=env_file, ambient={
        "npm_config_//registry/:_authToken": "leak", "a.b": "leak", "CORDIS_NODE_PATH": "/opt/node"})
    assert result.returncode == 0, result.stderr
    assert SENTINEL not in result.stdout + result.stderr
    environment = json.loads(result.stdout)
    assert "AMBIENT_SHELL_ONLY" not in environment and "leak" not in environment.values()
    assert environment["CORDIS_NODE_PATH"] == "/opt/node"  # the Node this launcher checked, also from the shell
    assert "LD_PRELOAD" not in environment and "PYTHONPATH" not in environment
    assert "NODE_OPTIONS" not in environment and "GCONV_PATH" not in environment
    assert environment["OPERATOR_AUTH_SECRET"] == "<set>"
    assert environment["SERAPH_SETTINGS_ENV_FILE"] == ""
    assert environment["SERAPH_HOST_MODE"] == "native"
    assert environment["SERAPH_FRONTEND_DIST"] == str(ROOT / "frontend" / "dist")
    assert environment["DEPLOYMENT_ENVIRONMENT"] == "production"
    assert environment["WORKSPACE_DIR"] == environment["BACKEND_DATA_PATH_PROD"] == str(workspace)
    assert environment["LLM_LOG_DIR"] == str(tmp_path / "logs")
    assert environment["SERAPH_WORKSPACE_LIFECYCLE_PATH"] == "/life"
    assert environment["SERAPH_PRODUCTION_BIND_IDENTITY"] == "abc123"
    assert environment["LOCAL_LLM_API_BASE"] == "http://retired-and-ignored"
    assert environment["BACKEND_BIND_HOST"] == "127.0.0.1"
    assert environment["OPERATOR_AUTH_TRUSTED_PROXY_IPS"] == environment["FORWARDED_ALLOW_IPS"] == "127.0.0.1,::1"
    base = {"PATH", "HOME", "USER", "LANG", "TZ", "CORDIS_NODE_PATH"}
    file_keys = {line.split("=", 1)[0] for line in env_file.read_text().splitlines()}
    overrides = set(_native_overrides())
    assert set(environment) <= base | file_keys | overrides


def _native_overrides() -> dict[str, str]:
    manage = (ROOT / "manage.sh").read_text()
    block = manage[manage.index("    HOST_BACKEND_ENV+=(\n        \"DEPLOYMENT_ENVIRONMENT"):]
    block = block[:block.index("\n    )\n")]
    return dict(re.findall(r'^\s+"([A-Z_]+)=([^"]*)"$', block, re.M))


# Compose keys the native host deliberately does not mirror, with the reason.
CONTAINER_ONLY = {
    "CORDIS_NODE_PATH": "the image's Node; natively the env file's CORDIS_NODE_PATH or PATH applies",
    "SERAPH_PRODUCTION_MOUNT_CHECK": "container /proc mount check; natively canonical_workspace_host replaces it",
    "SERAPH_PRODUCTION_MOUNT_SOURCE": "container mount source",
}


def test_every_compose_forced_key_has_a_native_override_or_is_named_container_only():
    compose = (ROOT / "docker-compose.prod.yaml").read_text()
    environment = compose.split("    environment:\n", 1)[1].split("    networks:\n", 1)[0]
    forced = set(re.findall(r"^      ([A-Z_]+):", environment, re.M))
    overrides = _native_overrides()
    missing = sorted(forced - set(overrides) - set(CONTAINER_ONLY))
    assert not missing, f"Compose forces these keys with no native override: {missing}"
    assert set(CONTAINER_ONLY) <= forced
    # The literal pins agree with Compose.
    for name in ("DEPLOYMENT_ENVIRONMENT", "SERAPH_LAUNCHER_ENV_FILE", "LLM_API_BASE", "OPENROUTER_PROVIDER_ONLY",
                 "OPENROUTER_ALLOW_FALLBACKS"):
        value = re.search(rf"^      {name}: (.*)$", environment, re.M).group(1).strip().strip('"')
        assert overrides[name] == value, name


_FAKE_SERVER = r'''
import os, signal, subprocess, sys
marker = sys.argv[1]
# "sessions": the managed shape (#1210), a worker in its own session with a tool in yet another one.
PAUSE = "import signal; signal.pause()"
WORKER = ("import subprocess, sys; tool = subprocess.Popen([sys.executable, '-c', sys.argv[1]], start_new_session=True); "
          "print(tool.pid, flush=True); tool.wait()")
tool = None
if sys.argv[3] == "sessions":
    child = subprocess.Popen([sys.executable, "-c", WORKER, PAUSE], start_new_session=True, stdout=subprocess.PIPE)
    tool = int(child.stdout.readline())
    with open(os.path.join(marker, "tool.pid"), "w") as out:
        out.write(str(tool))
else:
    child = subprocess.Popen([sys.executable, "-c", PAUSE])
def on_term(_signum, _frame):
    # The launcher must signal only the server: its child is still running now.
    with open(os.path.join(marker, "term"), "w") as out:
        out.write("child_alive" if child.poll() is None else "child_gone")
    child.terminate()
    child.wait()
    sys.exit(0)
signal.signal(signal.SIGTERM, on_term if sys.argv[3] == "graceful" else signal.SIG_IGN)
with open(os.path.join(marker, "child.pid"), "w") as out:
    out.write(str(child.pid))
print("ready", flush=True)
signal.pause()
'''


def _fake_server_script(tmp_path: Path, mode: str) -> str:
    script = tmp_path / "fake_server.py"
    script.write_text(_FAKE_SERVER, encoding="utf-8")
    fifo = tmp_path / "ready.fifo"
    pid_file = tmp_path / "pids" / "host.pid"
    # The server is started from a subshell that exits at once, so it is not
    # this harness's child: like a real `host up` backend it is reaped by init.
    return "\n".join((
        f"mkdir -p {shlex.quote(str(tmp_path / 'pids'))}",
        f"mkfifo {shlex.quote(str(fifo))}",
        f"( cd {shlex.quote(str(ROOT / 'backend'))}; {shlex.quote(sys.executable)} {shlex.quote(str(script))} {shlex.quote(str(tmp_path))} "
        # The management-only server's own command line (#1211), which host_backend_running knows.
        f"fake-server {mode} src.runtime_plugins.management_serving --launcher host --host 127.0.0.1 --port 8003 "
        f"> {shlex.quote(str(fifo))} 2>/dev/null & echo $! > {shlex.quote(str(pid_file))} )",
        f"read -r ready < {shlex.quote(str(fifo))}",
        "[ \"$ready\" = ready ] || exit 9",
        "host_report_lease() { echo 'Workspace owner lease: (stubbed)'; }",
    ))


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@POSIX_ONLY
def test_host_down_sends_term_to_the_server_only_and_waits_for_it(tmp_path):
    # A narrow exported COLUMNS must not hide the end of the server's command line.
    result = _manage(tmp_path, _fake_server_script(tmp_path, "graceful") + "\nhost_command down", ambient={"COLUMNS": "80"})
    assert result.returncode == 0, result.stderr
    assert "waiting for its shutdown to finish" in result.stdout
    assert "Native production backend stopped" in result.stdout
    assert (tmp_path / "term").read_text() == "child_alive"
    assert _gone(int((tmp_path / "child.pid").read_text()))
    assert not (tmp_path / "pids" / "host.pid").exists()


@POSIX_ONLY
def test_host_down_force_kills_the_whole_tree(tmp_path):
    result = _manage(tmp_path, _fake_server_script(tmp_path, "ignore") + "\nhost_command down --force")
    assert result.returncode == 0, result.stderr
    assert "force-killed" in result.stdout
    assert not (tmp_path / "term").exists()
    child = int((tmp_path / "child.pid").read_text())
    # The child was KILLed with its parent; init reaps it once it is reparented.
    wait_until_blocking(lambda: _gone(child), what="the killed server's child to be gone")
    assert not (tmp_path / "pids" / "host.pid").exists()


@POSIX_ONLY
def test_host_down_force_reaches_what_the_worker_started_in_another_session(tmp_path):
    result = _manage(tmp_path, _fake_server_script(tmp_path, "sessions") + "\nhost_command down --force")
    assert result.returncode == 0, result.stderr
    for name in ("child.pid", "tool.pid"):
        pid = int((tmp_path / name).read_text())
        wait_until_blocking(lambda: _gone(pid), what=f"{name} to be gone")


@POSIX_ONLY
def test_a_development_backend_is_never_taken_for_the_native_one(tmp_path):
    """A stale PID file whose number the dev backend now has stops nothing."""
    pid_file = tmp_path / "pids" / "host.pid"
    body = "\n".join((
        "process_command() { echo 'python -B -m src.runtime_plugins.management_serving --launcher local --host 127.0.0.1 --port 8004'; }",
        f"mkdir -p {shlex.quote(str(pid_file.parent))}; echo $$ > {shlex.quote(str(pid_file))}",
        "kill() { [ \"$1\" = -0 ] || echo \"signalled $*\"; }", "host_report_lease() { :; }", "host_command down"))
    result = _manage(tmp_path, body)
    assert result.returncode == 0 and "is not running" in result.stdout, result
    assert "signalled" not in result.stdout


@POSIX_ONLY
def test_the_backend_of_another_checkout_is_never_taken_for_this_one(tmp_path):
    body = _fake_server_script(tmp_path, "graceful") + "\nprocess_cwd() { echo /; }\nhost_command down"
    result = _manage(tmp_path, body)
    child = int((tmp_path / "child.pid").read_text())
    server = int((tmp_path / "pids" / "host.pid").read_text())
    try:
        assert "is not running" in result.stdout and not (tmp_path / "term").exists()
        assert not _gone(server) and not _gone(child)
    finally:
        os.kill(server, signal.SIGTERM)
        wait_until_blocking(lambda: _gone(server), what="the fake server to exit")


@POSIX_ONLY
@pytest.mark.parametrize("name", ["DAEMON", "PROXY"])
@pytest.mark.parametrize("own", [True, False])
def test_host_down_stops_only_this_checkouts_daemon_and_proxy(tmp_path, name, own):
    """A stale PID file may name any process of this user by now."""
    command = f"/bin/bash ${name}_DIR/run.sh" if own else "/usr/bin/unrelated"
    body = "\n".join((
        f"DAEMON_PID_FILE={shlex.quote(str(tmp_path / 'daemon.pid'))}; PROXY_PID_FILE={shlex.quote(str(tmp_path / 'proxy.pid'))}",
        f"echo 4242 > \"${name}_PID_FILE\"", f"process_command() {{ echo \"{command}\"; }}",
        # 4242 exists until it is signalled; no real process is touched.
        "alive=true; kill() { if [ \"$1\" = -0 ]; then $alive; else echo \"signalled $*\"; alive=false; fi; }",
        "host_report_lease() { :; }", "host_command down"))
    result = _manage(tmp_path, body)
    assert result.returncode == 0, result.stderr
    assert ("signalled 4242" in result.stdout) is own, result.stdout


@POSIX_ONLY
@pytest.mark.parametrize(("listener", "ready"), [("$$", True), ("1", False), ("", False)])
def test_only_the_started_process_can_answer_the_readiness_probe(tmp_path, listener, ready):
    """Something else on the port may answer /health; it never makes the start succeed."""
    body = "\n".join((
        f"pids_listening_on_port() {{ [ -z \"{listener}\" ] || echo \"{listener}\"; }}",
        "curl() { return 0; }",
        # The started process is alive for one round, then exits (as when it cannot bind).
        "rounds=0; kill() { rounds=$((rounds + 1)); [ $rounds -le 1 ]; }", "sleep() { :; }",
        "mkdir -p \"$PID_DIR\"; echo 4242 > \"$HOST_BACKEND_PID_FILE\"",
        "host_wait_ready $$; echo \"result=$?\"; echo \"file=$(cat \"$HOST_BACKEND_PID_FILE\")\""))
    result = _manage(tmp_path, body)
    assert f"result={0 if ready else 1}" in result.stdout, result
    assert "file=4242" in result.stdout  # another start's PID file is left alone


@POSIX_ONLY
@pytest.mark.parametrize("origins", ["https://seraph.test", " , https://seraph.test/,https://other.test"])
def test_the_readiness_probe_names_the_first_allowed_origin(tmp_path, origins):
    body = f"OPERATOR_AUTH_ALLOWED_ORIGINS={shlex.quote(origins)}\ncurl() {{ printf '%s\n' \"$@\"; }}\nhost_health_ok"
    assert "Host: seraph.test" in _manage(tmp_path, body).stdout.splitlines()


@POSIX_ONLY
def test_a_second_host_up_is_refused_while_one_is_starting(tmp_path):
    body = "\n".join(("mkdir -p \"$PID_DIR\"", "host_start_checks() { echo checked; return 1; }",
                      "exec 8>>\"$PID_DIR/seraph-host-start.lock\"",
                      f"{shlex.quote(sys.executable)} -c 'import fcntl; fcntl.flock(8, fcntl.LOCK_EX)'",
                      "for action in up run build; do (host_command $action); done", "exec 8>&-", "(host_command up)"))
    result = _manage(tmp_path, body)
    assert result.stderr.count("another './manage.sh -e prod host' start, build or foreground 'host run' is active") == 3, result
    assert result.stdout.count("checked") == 1  # free again as soon as the first one ended


@POSIX_ONLY
def test_a_foreground_run_keeps_the_start_lock(tmp_path):
    """Until its server owns the workspace nothing else shows that it is starting."""
    program = ("import fcntl, os\nother = os.open(os.environ['LOCK'], os.O_RDWR)\n"
               "try:\n    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB); print('free')\n"
               "except BlockingIOError:\n    print('held by the server')")
    body = "\n".join(("host_start_checks() { :; }", "host_check_cordis() { :; }",
                      "host_backend_env() { HOST_BACKEND_ENV=(\"PATH=$PATH\" \"LOCK=$PID_DIR/seraph-host-start.lock\"); }",
                      f"host_backend_argv() {{ HOST_BACKEND_ARGV=({shlex.quote(sys.executable)} -c {shlex.quote(program)}); }}",
                      "host_command run"))
    assert _manage(tmp_path, body).stdout.strip() == "held by the server"


@POSIX_ONLY
def test_an_unusable_start_lock_is_not_reported_as_another_start(tmp_path):
    (tmp_path / "pids" / "seraph-host-start.lock").mkdir(parents=True)
    result = _manage(tmp_path, "host_start_checks() { echo checked; return 1; }\nhost_command up")
    assert result.returncode == 1 and "cannot open" in result.stderr and "another" not in result.stderr, result
    assert "checked" not in result.stdout


@POSIX_ONLY
@pytest.mark.parametrize("missing", ["lsof", "curl"])
def test_host_up_names_a_missing_tool_instead_of_waiting(tmp_path, missing):
    body = f"command() {{ [ \"$2\" != {missing} ] && builtin command \"$@\"; }}\nhost_command up"
    result = _manage(tmp_path, body)
    assert result.returncode == 1 and f"'{missing}' is not installed" in result.stderr


@POSIX_ONLY
def test_no_value_of_the_environment_becomes_a_process_argument(tmp_path):
    """Other local users can read process arguments: `env NAME=value` would show every secret."""
    workspace = tmp_path / "ws"
    workspace.mkdir(mode=0o700)
    shim = _python_shim(tmp_path)
    (shim / "env").write_text("#!/bin/bash\nprintf '%s\\n' \"$@\" >> \"$HOME/env-arguments\"\nexec /usr/bin/env \"$@\"\n")
    (shim / "env").chmod(0o755)
    body = "host_command preflight >/dev/null\nhost_report_lease\nhost_lease_held\ncurl() { return 7; }\nhost_command status"
    result = _manage(tmp_path, body, env_file=_env_file(tmp_path, workspace), extra_path=shim)
    assert "Workspace owner lease: free" in result.stdout, result
    recorded = tmp_path / "env-arguments"
    assert SENTINEL not in (recorded.read_text() if recorded.exists() else "")


@POSIX_ONLY
def test_host_down_refuses_while_the_systemd_unit_is_active(tmp_path):
    result = _manage(tmp_path, "host_unit_active() { return 0; }\nhost_command down")
    assert result.returncode == 1
    assert "systemctl --user stop seraph-host.service" in result.stderr


_HOLDER_SCRIPT = r'''
import signal, sys
sys.path.insert(0, sys.argv[2])
from src.workspace.production import runtime_workspace_owner
with runtime_workspace_owner(sys.argv[1]):
    print("held", flush=True)
    signal.pause()
'''


def _held_lease(tmp_path: Path, workspace: Path, body: str) -> str:
    """Bash that holds the real owner lease in a child (like `host run` under systemd), runs body, then releases."""
    holder = tmp_path / "lease_holder.py"
    holder.write_text(_HOLDER_SCRIPT, encoding="utf-8")
    fifo = tmp_path / "lease.fifo"
    return "\n".join((
        f"mkfifo {shlex.quote(str(fifo))}",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(holder))} {shlex.quote(str(workspace))} "
        f"{shlex.quote(str(BACKEND))} > {shlex.quote(str(fifo))} &",
        "holder=$!",
        f"read -r line < {shlex.quote(str(fifo))}",
        "[ \"$line\" = held ] || exit 9",
        "set +e",
        body,
        "result=$?",
        "kill -KILL \"$holder\"; wait \"$holder\" 2>/dev/null",
        "exit $result",
    ))


@POSIX_ONLY
@pytest.mark.parametrize("command", ["backup", "restore", "rollback", "accounting-reconcile", "accounting-rebind"])
def test_lifecycle_commands_refuse_while_a_backend_holds_the_workspace(tmp_path, command):
    workspace = tmp_path / "ws"
    workspace.mkdir(mode=0o700)
    env_file = _env_file(tmp_path, workspace)
    # A systemd-managed `host run` writes no PID file: the unit alone refuses.
    result = _manage(tmp_path, f"host_unit_active() {{ return 0; }}\nhost_lifecycle_guard {command}", env_file=env_file)
    assert result.returncode == 1
    assert "a production backend is running (systemd unit seraph-host.service)" in result.stderr
    assert "stop it first" in result.stderr
    assert ("POST /api/runtime/maintenance/backup" in result.stderr) == (command == "backup")
    # A held owner lease alone refuses too.
    result = _manage(tmp_path, _held_lease(tmp_path, workspace, f"host_lifecycle_guard {command}"),
                     env_file=env_file)
    assert result.returncode == 1, result
    assert "(workspace owner lease held)" in result.stderr
    # Read-only commands and a free workspace pass.
    for free in (f"host_lifecycle_guard {command}", "host_unit_active() { return 0; }\nhost_lifecycle_guard status",
                 "host_unit_active() { return 0; }\nhost_lifecycle_guard identity"):
        assert _manage(tmp_path, free, env_file=env_file).returncode == 0, free
    manage = (ROOT / "manage.sh").read_text()
    guard = manage[manage.index('if [ "$COMMAND" = "backup" ] || [ "$COMMAND" = "restore" ]'):]
    assert guard.index('host_lifecycle_guard "$COMMAND" || exit 1') < guard.index('production_workspace_lifecycle "$COMMAND"')


@POSIX_ONLY
def test_host_build_and_status_see_a_unit_or_lease_backend_without_a_pid_file(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir(mode=0o700)
    env_file = _env_file(tmp_path, workspace)
    synced = tmp_path / "synced"
    stub = f"uv() {{ : > {shlex.quote(str(synced))}; return 1; }}\n"
    result = _manage(tmp_path, stub + "host_unit_active() { return 0; }\nhost_command build", env_file=env_file)
    assert result.returncode == 1 and "(systemd unit seraph-host.service)" in result.stderr
    result = _manage(tmp_path, _held_lease(tmp_path, workspace, stub + "host_command build"), env_file=env_file)
    assert result.returncode == 1 and "(workspace owner lease held)" in result.stderr, result
    assert not synced.exists()
    status = _manage(tmp_path, _held_lease(tmp_path, workspace, "curl() { return 7; }\nhost_command status"),
                     env_file=env_file)
    assert "Backend: running (workspace owner lease held)" in status.stdout, status
    status = _manage(tmp_path, "curl() { return 7; }\nhost_command status", env_file=env_file)
    assert "Backend: stopped" in status.stdout


@POSIX_ONLY
def test_host_build_refuses_frontend_env_files(tmp_path):
    fake = tmp_path / "repo"
    (fake / "frontend").mkdir(parents=True)
    (fake / "frontend" / ".env.production.local").write_text("VITE_X=1\n")
    (fake / "frontend" / ".env.example").write_text("VITE_X=\n")
    synced = tmp_path / "synced"
    body = "\n".join((f"SCRIPT_DIR={shlex.quote(str(fake))}", "host_backend_active() { return 1; }",
                      f"uv() {{ : > {shlex.quote(str(synced))}; return 1; }}", "host_command build"))
    result = _manage(tmp_path, body)
    assert result.returncode == 1
    assert ".env.production.local" in result.stderr and ".env.example" not in result.stderr
    assert "only VITE_API_URL=/api" in result.stderr
    assert not synced.exists()


@POSIX_ONLY
def test_env_file_cannot_redirect_the_fixed_host_paths(tmp_path):
    env_file = _env_file(tmp_path, tmp_path / "ws", HOST_VENV_PYTHON="/evil/python",
                         HOST_BACKEND_PID_FILE="/evil/pid", HOST_FRONTEND_DIST="/evil/dist",
                         HOST_LOOPBACK_TRUST="0.0.0.0")
    result = _manage(tmp_path, "host_constants\nprintf '%s\\n' \"$HOST_VENV_PYTHON\" \"$HOST_BACKEND_PID_FILE\" "
                     "\"$HOST_FRONTEND_DIST\" \"$HOST_LOOPBACK_TRUST\"", env_file=env_file)
    assert result.stdout.splitlines() == [str(ROOT / "backend/.venv/bin/python"),
                                          str(ROOT / "pids/seraph-host-backend.pid"),
                                          str(ROOT / "frontend/dist"), "127.0.0.1,::1"]
    manage = (ROOT / "manage.sh").read_text()
    sourced = manage.index('source "$ENV_FILE"\nset +a')
    assert manage.index("\nhost_constants\n", sourced) < manage.index('if [ "$COMMAND" = "host" ]')


@POSIX_ONLY
def test_daemon_and_proxy_are_known_by_one_path_also_through_a_symbolic_link(tmp_path):
    link = tmp_path / "linked"
    link.symlink_to(ROOT, target_is_directory=True)
    script = f"export SERAPH_MANAGE_SOURCE_ONLY=true; source {shlex.quote(str(link / 'manage.sh'))}; echo $DAEMON_DIR; echo $PROXY_DIR"
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=True)
    real = ROOT.resolve()
    assert result.stdout.splitlines()[-2:] == [str(real / "daemon"), str(real / "seraph-rs")]


@POSIX_ONLY
@pytest.mark.parametrize("command", ["preflight", "up", "run"])
@pytest.mark.parametrize("foreign", ["data dir", "data dir/seraph.db", "data dir.backups", "life", "logs"])
def test_files_the_docker_backend_owns_are_named_with_the_command_to_run(tmp_path, command, foreign):
    """`id` names another user, and the stubbed `find` limits that to one path, like files written as root."""
    (tmp_path / "data dir").mkdir()
    (tmp_path / "data dir" / "seraph.db").touch()
    for name in ("data dir.backups", "life", "logs"):
        (tmp_path / name).mkdir()
    env_file = _env_file(tmp_path, Path("/unused"))
    body = "\n".join((
        f"BACKEND_DATA_PATH_PROD={shlex.quote(str(tmp_path / 'data dir'))}",
        f"SERAPH_WORKSPACE_LIFECYCLE_PATH={shlex.quote(str(tmp_path / 'life'))}",
        f"id() {{ echo {os.getuid() + 1}; }}",
        f'find() {{ command find "$@" | grep -Fx -- {shlex.quote(str(tmp_path / foreign))}; }}',
        "sudo() { echo RAN-SUDO; }", "chown() { echo RAN-CHOWN; }",
        "refresh_production_bind_identity() { echo REACHED-IDENTITY; return 1; }",
        "curl() { :; }", "lsof() { :; }", f"host_command {command}"))
    result = _manage(tmp_path, body, env_file=env_file)
    assert result.returncode == 1
    assert f"{tmp_path / foreign} does not belong to the user running Seraph" in result.stderr
    target = str(tmp_path / foreign.split("/")[0]).replace(" ", "\\ ")
    assert f'sudo chown -R "$(id -u):$(id -g)" {target}\n' in result.stderr
    assert result.stderr.count("sudo chown") == 1
    assert "RAN-" not in result.stdout + result.stderr and "REACHED-IDENTITY" not in result.stdout + result.stderr


@POSIX_ONLY
def test_host_preflight_runs_with_the_backend_environment_and_prints_no_secret(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir(mode=0o700)
    env_file = _env_file(tmp_path, workspace, SERAPH_WORKSPACE_LIFECYCLE_PATH=str(tmp_path / "life"))
    result = _manage(tmp_path, "host_command preflight --format json", env_file=env_file,
                     extra_path=_python_shim(tmp_path))
    assert SENTINEL not in result.stdout + result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["host_mode"] == "native"
    checks = {check["name"]: check for check in report["core"]["checks"]}
    assert checks["settings_env_file"]["status"] == "ready"
    assert checks["https_ingress_config"]["status"] == "ready", checks["https_ingress_config"]
    assert checks["canonical_workspace_host"]["status"] == "ready", checks["canonical_workspace_host"]
    assert checks["lifecycle_directory"]["status"] == "ready", checks["lifecycle_directory"]
    assert checks["workspace_owner_free"]["status"] == "ready"
    assert checks["process_sandbox"]["status"] in {"ready", "degraded"}
    assert "canonical_workspace_mount" not in checks


@POSIX_ONLY
def test_prod_local_names_both_production_paths(tmp_path):
    result = _manage(tmp_path, "local_up")
    assert result.returncode == 1
    assert "-e prod host up' (native host, recommended" in result.stderr
    assert "-e prod up -d' (Docker; agent commands need the seraph-backend AppArmor profile on AppArmor hosts)" in result.stderr


# ---------------------------------------------------------------- preflight


def _ready_probes(**overrides) -> NativeProbes:
    values = dict(
        in_container=lambda: False,
        build_stamp=lambda: ("ready", "matches"),
        lease_free=lambda env: (True, "free"),
        python_version=(3, 12),
        venv_python=Path(sys.executable),
        process_sandbox=lambda: {"available": True, "status": "ready"},
        cordis_runtime=lambda env: ("ready", "reviewed package available (Node 24.13.1)"),
        uid=os.getuid(),
    )
    values.update(overrides)
    return NativeProbes(**values)


def _native_env(tmp_path: Path) -> dict[str, str]:
    workspace = tmp_path / "ws"
    workspace.mkdir(mode=0o700, exist_ok=True)
    os.chmod(workspace, 0o700)
    life = tmp_path / "life"
    life.mkdir(mode=0o700, exist_ok=True)
    return {
        "DEPLOYMENT_ENVIRONMENT": "production",
        "SERAPH_HOST_MODE": "native",
        "OPERATOR_AUTH_SECRET": "operator-secret-for-test",
        "BACKEND_DATA_PATH_PROD": str(workspace),
        "WORKSPACE_DIR": str(workspace),
        "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(life),
        "SERAPH_PRODUCTION_BIND_IDENTITY": ProductionWorkspace(host_root=workspace).bind_identity_digest,
        "SERAPH_SETTINGS_ENV_FILE": "",
        "OPERATOR_AUTH_COOKIE_SECURE": "true",
        "OPERATOR_AUTH_ALLOWED_HOSTS": "seraph.test,localhost",
        "OPERATOR_AUTH_ALLOWED_ORIGINS": "https://seraph.test",
        "BACKEND_BIND_HOST": "127.0.0.1",
        "OPERATOR_AUTH_TRUSTED_PROXY_IPS": "127.0.0.1,::1",
        "FORWARDED_ALLOW_IPS": "127.0.0.1,::1",
    }


def _checks(env, probes) -> tuple[dict, dict[str, dict]]:
    report = build_preflight_report(env, native_probes=probes)
    return report, {check["name"]: check for check in report["core"]["checks"]}


def test_native_preflight_ready_host(tmp_path):
    report, checks = _checks(_native_env(tmp_path), _ready_probes())
    assert report["core"]["status"] == "ready", report["core"]
    assert report["overall_status"] == "ready"
    assert report["host_mode"] == "native"
    assert {"not_in_container", "canonical_workspace_host", "lifecycle_directory", "workspace_owner_free",
            "settings_env_file", "https_ingress_config", "host_build", "python_runtime", "process_sandbox",
            "cordis_runtime"} <= set(checks)
    assert "canonical_workspace_mount" not in checks


@pytest.mark.parametrize(("change", "check", "status"), [
    ({"OPERATOR_AUTH_ALLOWED_ORIGINS": "http://seraph.test"}, "https_ingress_config", "invalid"),
    ({"OPERATOR_AUTH_COOKIE_SECURE": "false"}, "https_ingress_config", "invalid"),
    ({"OPERATOR_AUTH_ALLOWED_HOSTS": "localhost"}, "https_ingress_config", "invalid"),
    # The backend compares origins as text with what a browser sends.
    *[({"OPERATOR_AUTH_ALLOWED_ORIGINS": origin}, "https_ingress_config", "invalid") for origin in (
        "https://seraph.test:", "https://u@seraph.test", "https://seraph.test#x", "https://seraph.test:99999",
        "https://Seraph.Test", "https://seraph.test:443", "https://s\u00e9raph.test", "https://seraph.test/path")],
    # Entries the backend itself would ignore do not cover the origin.
    ({"OPERATOR_AUTH_ALLOWED_HOSTS": "user@seraph.test"}, "https_ingress_config", "invalid"),
    ({"OPERATOR_AUTH_ALLOWED_HOSTS": "seraph.test:"}, "https_ingress_config", "invalid"),
    ({"OPERATOR_AUTH_ALLOWED_HOSTS": "seraph.test/path"}, "https_ingress_config", "invalid"),
    ({"FORWARDED_ALLOW_IPS": "127.0.0.1,10.0.0.2"}, "https_ingress_config", "invalid"),
    ({"OPERATOR_AUTH_TRUSTED_PROXY_IPS": "*"}, "https_ingress_config", "invalid"),
    ({"BACKEND_BIND_HOST": "0.0.0.0"}, "https_ingress_config", "invalid"),
    ({"OPERATOR_AUTH_LOCAL_NO_LOGIN": "true"}, "https_ingress_config", "invalid"),
    ({"SERAPH_SETTINGS_ENV_FILE": "/repo/.env.dev"}, "settings_env_file", "invalid"),
    ({"SERAPH_PRODUCTION_BIND_IDENTITY": "0" * 24}, "canonical_workspace_host", "invalid"),
    ({"WORKSPACE_DIR": "/elsewhere"}, "canonical_workspace_host", "invalid"),
    ({"BACKEND_DATA_PATH_PROD": "relative/path"}, "canonical_workspace_host", "configuration_required"),
    ({"SERAPH_WORKSPACE_LIFECYCLE_PATH": ""}, "lifecycle_directory", "configuration_required"),
])
def test_native_preflight_fails_each_unsafe_configuration(tmp_path, change, check, status):
    env = _native_env(tmp_path)
    env.update(change)
    report, checks = _checks(env, _ready_probes())
    assert checks[check]["status"] == status, checks[check]
    assert report["overall_status"] != "ready"


def test_native_preflight_requires_the_settings_selector_to_be_present(tmp_path):
    env = _native_env(tmp_path)
    del env["SERAPH_SETTINGS_ENV_FILE"]
    _report, checks = _checks(env, _ready_probes())
    assert checks["settings_env_file"]["status"] == "invalid"


def test_group_writable_or_foreign_workspace_prints_the_chown_command_for_the_operator(tmp_path):
    env = _native_env(tmp_path)
    os.chmod(env["WORKSPACE_DIR"], 0o770)
    _report, checks = _checks(env, _ready_probes())
    assert checks["canonical_workspace_host"]["status"] == "invalid"
    assert "writable by group or others" in checks["canonical_workspace_host"]["detail"]
    assert "sudo chown -R" in checks["canonical_workspace_host"]["detail"]
    os.chmod(env["WORKSPACE_DIR"], 0o700)
    _report, checks = _checks(env, _ready_probes(uid=os.getuid() + 1))
    assert "not owned by the user running Seraph" in checks["canonical_workspace_host"]["detail"]
    os.chmod(env["SERAPH_WORKSPACE_LIFECYCLE_PATH"], 0o750)
    _report, checks = _checks(env, _ready_probes())
    assert checks["lifecycle_directory"]["status"] == "invalid"
    assert "&& chmod 700 " in checks["lifecycle_directory"]["detail"]


def test_symlinked_workspace_is_refused(tmp_path):
    env = _native_env(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(env["WORKSPACE_DIR"], target_is_directory=True)
    env.update(BACKEND_DATA_PATH_PROD=str(link), WORKSPACE_DIR=str(link))
    _report, checks = _checks(env, _ready_probes())
    assert checks["canonical_workspace_host"]["status"] == "invalid"


@pytest.mark.parametrize(("probes", "check", "status"), [
    (_ready_probes(in_container=lambda: True), "not_in_container", "invalid"),
    (_ready_probes(build_stamp=lambda: ("stale", "changed: frontend_source")), "host_build", "configuration_required"),
    (_ready_probes(lease_free=lambda env: (False, "production_workspace_owner_busy")), "workspace_owner_free",
     "unavailable"),
    (_ready_probes(venv_python=Path("/nonexistent/.venv/bin/python")), "python_runtime", "configuration_required"),
    (_ready_probes(python_version=(3, 11)), "python_runtime", "invalid"),
])
def test_native_preflight_host_failures_block_start(tmp_path, probes, check, status):
    report, checks = _checks(_native_env(tmp_path), probes)
    assert checks[check]["status"] == status
    assert report["overall_status"] != "ready"


def test_blocked_sandbox_and_cordis_are_degraded_but_start_is_allowed(tmp_path):
    blocked = {"available": False, "code": "process_isolation_unavailable:userns_denied",
               "remedy": "allow unprivileged user namespaces for bwrap"}
    report, checks = _checks(_native_env(tmp_path), _ready_probes(
        process_sandbox=lambda: blocked, cordis_runtime=lambda env: ("blocked", "node_missing")))
    assert report["overall_status"] == "ready"
    assert checks["process_sandbox"]["status"] == "degraded"
    assert "process_isolation_unavailable:userns_denied" in checks["process_sandbox"]["detail"]
    assert "agent command tools are blocked" in checks["process_sandbox"]["detail"]
    assert checks["cordis_runtime"]["status"] == "degraded"

    def raises():
        raise RuntimeError("probe crashed")
    report, checks = _checks(_native_env(tmp_path), _ready_probes(process_sandbox=raises))
    assert report["overall_status"] == "ready"
    assert "process_isolation_unavailable:probe_failed" in checks["process_sandbox"]["detail"]


def test_the_sandbox_line_states_agent_internet(tmp_path):
    """#1130 slice 2: the process_sandbox line says whether agent commands have internet, and why not."""
    online = {"available": True, "status": "ready", "agent_network": {"egress": "pasta"}}
    _report, checks = _checks(_native_env(tmp_path), _ready_probes(process_sandbox=lambda: online))
    assert checks["process_sandbox"]["status"] == "ready"
    assert "internet: allowed through pasta" in checks["process_sandbox"]["detail"]
    offline = {"available": True, "status": "ready", "agent_network": {
        "egress": "none", "egress_code": "agent_egress_unavailable:pasta_missing",
        "egress_remedy": "install the passt package (apt install passt) to give agent commands internet access."}}
    _report, checks = _checks(_native_env(tmp_path), _ready_probes(process_sandbox=lambda: offline))
    assert checks["process_sandbox"]["status"] == "ready"
    assert ("internet: off (agent_egress_unavailable:pasta_missing); fix: install the passt package"
            in checks["process_sandbox"]["detail"])


def test_a_crashing_lease_reader_is_never_a_free_lease(tmp_path):
    def raises(env):
        raise OSError("boom")
    report, checks = _checks(_native_env(tmp_path), _ready_probes(lease_free=raises))
    assert checks["workspace_owner_free"]["status"] == "unavailable"
    assert report["overall_status"] != "ready"


def test_docker_path_is_unchanged_without_native_mode(tmp_path):
    env = _native_env(tmp_path)
    del env["SERAPH_HOST_MODE"]
    report = build_preflight_report(env)  # no native probes are touched on this path
    names = [check["name"] for check in report["core"]["checks"]]
    assert names == ["operator_auth", "canonical_workspace", "channel_signing_key", "canonical_workspace_mount"]
    assert report["host_mode"] == "container"


def test_default_native_probes_report_the_real_sandbox_posture(tmp_path):
    # The real reader: on macOS it is platform_unsupported, on Linux whatever this host provides.
    from production_preflight import default_native_probes
    checks = {check.name: check for check in native_host_checks(_native_env(tmp_path), default_native_probes())}
    sandbox = checks["process_sandbox"]
    if sys.platform != "linux":
        assert sandbox.status == "degraded"
        assert "process_isolation_unavailable:platform_unsupported" in sandbox.detail
    else:
        assert sandbox.status in {"ready", "degraded"}


# ---------------------------------------------------------------- build stamp, lease, unit


def _fake_repo(root: Path) -> Path:
    (root / "backend").mkdir(parents=True)
    (root / "backend" / "uv.lock").write_text("lock-1\n")
    (root / "backend" / "pyproject.toml").write_text("[project]\n")
    (root / "frontend" / "src").mkdir(parents=True)
    (root / "frontend" / "src" / "main.tsx").write_text("one\n")
    (root / "frontend" / "package-lock.json").write_text("{}\n")
    (root / "runtime" / "cordis").mkdir(parents=True)
    (root / "runtime" / "cordis" / "package-lock.json").write_text("{}\n")
    return root


def test_build_stamp_is_content_based(tmp_path):
    repo = _fake_repo(tmp_path / "repo")
    assert native_host.stamp_status(repo)[0] == "missing"
    with pytest.raises(FileNotFoundError):
        native_host.write_stamp(repo)
    (repo / "frontend" / "dist").mkdir()
    (repo / "frontend" / "dist" / "index.html").write_text("<html></html>")
    native_host.write_stamp(repo)
    assert native_host.stamp_status(repo) == ("ready", "the backend environment and the built cockpit match this checkout")
    # Rewriting identical content keeps it ready (no time in the stamp).
    (repo / "frontend" / "src" / "main.tsx").write_text("one\n")
    assert native_host.stamp_status(repo)[0] == "ready"
    (repo / "frontend" / "src" / "main.tsx").write_text("two\n")
    status, detail = native_host.stamp_status(repo)
    assert status == "stale" and "frontend_source" in detail
    native_host.write_stamp(repo)
    (repo / "backend" / "uv.lock").write_text("lock-2\n")
    assert "backend_lockfile" in native_host.stamp_status(repo)[1]
    native_host.stamp_path(repo).write_text("not json")
    assert native_host.stamp_status(repo)[0] == "invalid"


def test_owner_lease_is_reported_busy_while_held_and_free_after(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir(mode=0o700)
    env = {"BACKEND_DATA_PATH_PROD": str(workspace), "WORKSPACE_DIR": str(workspace)}
    assert native_host.workspace_lease_free(env) == (True, "free")
    with runtime_workspace_owner(workspace):
        assert native_host.workspace_lease_free(env) == (False, "production_workspace_owner_busy")
    assert native_host.workspace_lease_free(env) == (True, "free")


_HOLDER = r'''
import signal, sys
sys.path.insert(0, sys.argv[2])
from src.workspace.production import runtime_workspace_owner
with runtime_workspace_owner(sys.argv[1]):
    print("held", flush=True)
    signal.pause()
'''


@POSIX_ONLY
def test_owner_lease_is_free_once_a_killed_owner_is_gone(tmp_path):
    """A SIGKILLed backend leaves no lock behind: restore can take the lease at once."""
    workspace = tmp_path / "ws"
    workspace.mkdir(mode=0o700)
    holder = tmp_path / "holder.py"
    holder.write_text(_HOLDER, encoding="utf-8")
    check = (f"BACKEND_DATA_PATH_PROD={shlex.quote(str(workspace))} WORKSPACE_DIR={shlex.quote(str(workspace))} "
             f"{shlex.quote(sys.executable)} -B {shlex.quote(str(BACKEND / 'native_host.py'))} lease")
    script = "\n".join((
        f"mkfifo {shlex.quote(str(tmp_path / 'held.fifo'))}",
        f"{shlex.quote(sys.executable)} {shlex.quote(str(holder))} {shlex.quote(str(workspace))} "
        f"{shlex.quote(str(BACKEND))} > {shlex.quote(str(tmp_path / 'held.fifo'))} &",
        "pid=$!",
        f"read -r line < {shlex.quote(str(tmp_path / 'held.fifo'))}",
        "[ \"$line\" = held ] || exit 9",
        f"{check}; echo \"while_held=$?\"",
        "kill -KILL \"$pid\"; wait \"$pid\" 2>/dev/null",
        f"{check}; echo \"after_kill=$?\"",
    ))
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=False)
    assert "while_held=3" in result.stdout, result
    assert "after_kill=0" in result.stdout, result


def test_systemd_unit_runs_host_run_with_no_secrets_or_environment_lines():
    unit = native_host.unit_text(Path("/srv/seraph"))
    assert 'ExecStart="/srv/seraph/manage.sh" -e prod host run' in unit
    assert "WorkingDirectory=/srv/seraph" in unit
    # SIGTERM reaches the server only, as with `host down`; systemd kills what is left.
    assert "KillMode=mixed" in unit and "KillSignal=SIGTERM" in unit
    assert "Restart=on-failure" in unit and "WantedBy=default.target" in unit
    assert "Environment" not in unit
    # No Seraph-added restart or stop timing: systemd's defaults stay.
    for directive in ("RestartSec", "TimeoutStopSec", "StartLimitIntervalSec", "StartLimitBurst", "WatchdogSec"):
        assert directive not in unit
    assert "loginctl enable-linger" in unit
    assert "set CORDIS_NODE_PATH (absolute) in .env.prod" in unit


def test_systemd_unit_quotes_paths_with_spaces_and_percent_and_names_the_node():
    unit = native_host.unit_text(Path("/srv/my seraph/100%"), node_path="/opt/node/bin/node")
    assert 'ExecStart="/srv/my seraph/100%%/manage.sh" -e prod host run' in unit
    assert "WorkingDirectory=/srv/my seraph/100%%" in unit
    assert "CORDIS_NODE_PATH=/opt/node/bin/node in .env.prod" in unit
    assert "Environment" not in unit


@POSIX_ONLY
def test_host_unit_prints_only_on_linux(tmp_path):
    result = _manage(tmp_path, "host_command unit", extra_path=_python_shim(tmp_path))
    if sys.platform == "linux":
        assert result.returncode == 0 and f'ExecStart="{ROOT}/manage.sh" -e prod host run' in result.stdout
    else:
        assert result.returncode == 1 and "launchd" in result.stderr


# ---------------------------------------------------------------- backend serving


class _Inner:
    """Stands in for the app behind the native middlewares (auth, interface gate, routers)."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.paths: list[str] = []

    async def __call__(self, scope, receive, send):
        self.paths.append(scope["path"])
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.close", "code": 1000})
            return
        await send({"type": "http.response.start", "status": self.status, "headers": []})
        await send({"type": "http.response.body", "body": b"inner"})


def _http(app, path: str, *, method: str = "GET", scheme: str = "http", host: str = "seraph.test",
          headers: dict[str, str] | None = None, client: tuple[str, int] = ("127.0.0.1", 50000)):
    raw = [(b"host", host.encode())] + [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": scheme,
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "", "headers": raw,
             "client": client, "server": ("127.0.0.1", 8003)}
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return start["status"], {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}, body


def _websocket(app, path: str, *, scheme: str, headers: list[tuple[bytes, bytes]] = ()) -> list[dict]:
    scope = {"type": "websocket", "asgi": {"version": "3.0"}, "scheme": scheme, "path": path,
             "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"host", b"seraph.test"), *headers],
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8003), "subprotocols": []}
    sent: list[dict] = []
    incoming = [{"type": "websocket.connect"}, {"type": "websocket.disconnect", "code": 1000}]

    async def receive():
        return incoming.pop(0)

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


@pytest.fixture
def dist(tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<html>cockpit</html>")
    (root / "assets" / "app-abc123.js").write_text("console.log(1)")
    (root / "favicon.svg").write_text("<svg/>")
    (root / native_host.STAMP_NAME).write_text("{}")
    (tmp_path / "outside.txt").write_text("secret-outside")
    (root / "assets" / "link.js").symlink_to(tmp_path / "outside.txt")
    return root


@pytest.fixture
def allowed_hosts(monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "seraph.test,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_local_no_login", False)


def test_cockpit_server_serves_index_assets_and_spa_fallback(dist, allowed_hosts):
    inner = _Inner(status=503)  # e.g. a blocked HTTP interface domain behind it
    app = CockpitStaticMiddleware(inner, dist=dist)
    status, headers, body = _http(app, "/")
    assert (status, body, headers["cache-control"]) == (200, b"<html>cockpit</html>", INDEX_CACHE)
    status, headers, body = _http(app, "/assets/app-abc123.js")
    assert (status, body, headers["cache-control"]) == (200, b"console.log(1)", ASSET_CACHE)
    status, headers, body = _http(app, "/favicon.svg")
    assert (status, body, headers["cache-control"]) == (200, b"<svg/>", INDEX_CACHE)
    for route in ("/work-board", "/settings/runtime", "/index.html"):
        status, headers, body = _http(app, route)
        assert (status, body) == (200, b"<html>cockpit</html>"), route
    # Missing hashed assets, symlinks out of dist, traversal: never served.
    assert _http(app, "/assets/missing.js")[0] == 404
    assert _http(app, "/assets/link.js")[0] == 404
    assert _http(app, "/assets/../../outside.txt")[0] == 404
    # Dot files (the build stamp) are never served: the SPA index answers.
    assert _http(app, "/" + native_host.STAMP_NAME)[2] == b"<html>cockpit</html>"
    assert inner.paths == []
    # A HEAD answers like GET, without the body.
    status, headers, body = _http(app, "/", method="HEAD")
    assert (status, body, headers["content-length"]) == (200, b"", str(len(b"<html>cockpit</html>")))
    assert _http(app, "/")[1]["content-type"] == "text/html; charset=utf-8"
    assert _http(app, "/assets/app-abc123.js")[1]["x-content-type-options"] == "nosniff"
    for route in ("/", "/assets/app-abc123.js", "/work-board"):
        headers = _http(app, route)[1]
        assert headers["content-security-policy"] == "frame-ancestors 'none'", route
        assert headers["x-frame-options"] == "DENY", route


def test_cockpit_server_never_shadows_api_ws_health_or_docs(dist, allowed_hosts):
    inner = _Inner()
    app = CockpitStaticMiddleware(inner, dist=dist)
    for path in ("/api", "/api/runtime/status", "/ws/chat", "/health", "/docs", "/docs/oauth2-redirect",
                 "/redoc", "/openapi.json"):
        assert _http(app, path)[2] == b"inner", path
    assert _http(app, "/", method="POST")[2] == b"inner"
    assert inner.paths[-1] == "/"


def test_cockpit_server_keeps_the_host_allowlist(dist, allowed_hosts):
    app = CockpitStaticMiddleware(_Inner(), dist=dist)
    status, _headers, body = _http(app, "/", host="evil.example")
    assert status == 403 and b"origin_forbidden" in body


def test_https_gate_refuses_api_and_ws_that_bypassed_the_ingress():
    inner = _Inner()
    app = HttpsIngressMiddleware(inner)
    status, _headers, body = _http(app, "/api/runtime/status")
    assert status == 403 and json.loads(body)["detail"]["code"] == HTTPS_INGRESS_REQUIRED
    assert _http(app, "/api/runtime/status", scheme="https", headers={"x-forwarded-for": "203.0.113.9"})[2] == b"inner"
    # Health, the cockpit and the paired-edge daemon ingress stay reachable on loopback.
    assert _http(app, "/health")[2] == b"inner"
    assert _http(app, "/")[2] == b"inner"
    assert _http(app, "/api/nodes/edge/heartbeat", method="POST")[2] == b"inner"
    assert _http(app, "/api/observer/captures", method="POST")[2] == b"inner"
    # ...but not with a browser cookie, and not other methods.
    assert _http(app, "/api/nodes/edge/heartbeat", method="POST", headers={"cookie": "s=1"})[0] == 403
    assert _http(app, "/api/nodes/edge/heartbeat")[0] == 403
    refused = _websocket(app, "/ws/chat", scheme="ws")
    assert refused == [{"type": "websocket.close", "code": 1008, "reason": HTTPS_INGRESS_REQUIRED}]
    # A secure scheme alone is not enough: the ingress must name the client.
    status, _headers, body = _http(app, "/api/runtime/status", scheme="https", headers={})
    assert status == 403 and json.loads(body)["detail"]["code"] == FORWARDED_FOR_REQUIRED
    assert _websocket(app, "/ws/chat", scheme="wss") == [
        {"type": "websocket.close", "code": 1008, "reason": FORWARDED_FOR_REQUIRED}]
    accepted = _websocket(app, "/ws/chat", scheme="wss", headers=[(b"x-forwarded-for", b"203.0.113.9")])
    assert accepted[0] == {"type": "websocket.accept"}


def test_https_gate_trusts_forwarded_proto_only_from_the_loopback_ingress():
    """uvicorn --proxy-headers --forwarded-allow-ips 127.0.0.1,::1, as host_backend_argv runs it."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    inner = _Inner()
    app = ProxyHeadersMiddleware(HttpsIngressMiddleware(inner), trusted_hosts=["127.0.0.1", "::1"])
    forwarded = {"x-forwarded-proto": "https", "x-forwarded-for": "203.0.113.9"}
    assert _http(app, "/api/auth/session", headers=forwarded)[2] == b"inner"
    # The same headers from a non-loopback peer are not trusted.
    assert _http(app, "/api/auth/session", headers=forwarded, client=("10.0.0.5", 4000))[0] == 403
    # Direct loopback access without the ingress header is refused.
    assert _http(app, "/api/auth/session")[0] == 403
    # X-Forwarded-Proto without X-Forwarded-For: the peer would stay loopback ("local"), so refused.
    status, _headers, body = _http(app, "/api/auth/session", headers={"x-forwarded-proto": "https"})
    assert status == 403 and json.loads(body)["detail"]["code"] == FORWARDED_FOR_REQUIRED


def test_install_native_host_adds_the_middlewares_only_when_configured(dist):
    from fastapi import FastAPI

    plain = FastAPI()
    assert install_native_host(plain, host_mode="", frontend_dist="") == {
        "https_ingress_required": False, "cockpit_static": False}
    assert plain.user_middleware == []
    native = FastAPI()
    assert install_native_host(native, host_mode="native", frontend_dist=str(dist)) == {
        "https_ingress_required": True, "cockpit_static": True}
    assert [entry.cls for entry in native.user_middleware] == [HttpsIngressMiddleware, CockpitStaticMiddleware]


def test_create_app_installs_the_native_host_middlewares_outermost():
    source = (BACKEND / "src" / "app.py").read_text()
    create = source[source.index("def create_app()"):]
    install = create.index("install_native_host(app, host_mode=settings.seraph_host_mode")
    # Only the composition guard (#1211) comes after it: an application that is not composed serves nothing.
    after = create[install:]
    assert after.count("app.add_middleware(") == 1
    assert "app.add_middleware(ApplicationCompositionMiddleware)" in after
    assert create.index("app.add_middleware(\n        CORSMiddleware") < install

"""A version-manager shim as `node` on PATH (asdf, mise, nodenv, volta).

A shim needs the manager's shell environment, so it fails in the keyless
Cordis checks and under the managed entry (#1447). manage.sh resolves it in
the operator's shell with the manager's own `which`; the closed environment
never runs it. The npm pin stays exact; a Node that bundles another npm gets
an honest reason with the fix.
"""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from src.runtime_plugins import cli
from src.runtime_plugins.composition import NPM_VERSION, CompositionBlocked, reviewed_node, version_manager_shim
from tests.test_managed_entry_1210 import BACKEND, _manage
from tests.test_native_host_1138 import POSIX_ONLY


def _executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


class Fixture:
    """A fake asdf: a shim that records being run, the `asdf` command, and a real (fake) Node 24.15.0."""

    def __init__(self, root: Path, *, npm: str = "11.12.1") -> None:
        self.marker = root / "shim-was-run"
        self.shims = root / "home/.asdf/shims"
        self.node_shim = _executable(self.shims / "node", f"#!/bin/sh\ntouch {shlex.quote(str(self.marker))}\nexit 1\n")
        self.npm_shim = _executable(self.shims / "npm", f"#!/bin/sh\ntouch {shlex.quote(str(self.marker))}\nexit 1\n")
        install = root / "home/.asdf/installs/nodejs/24.15.0"
        # The real binary answers `--version` and, run as `node npm-cli.js ... --version`, its bundled npm's version.
        self.node = _executable(install / "bin/node",
                                f"#!/bin/sh\ncase \"$1\" in --version) echo v24.15.0 ;; *) echo {npm} ;; esac\n")
        (install / "lib/node_modules/npm/bin").mkdir(parents=True)
        (install / "lib/node_modules/npm/bin/npm-cli.js").write_text("// bundled npm\n")
        self.asdf_bin = root / "asdf-bin"
        _executable(self.asdf_bin / "asdf",
                    f"#!/bin/sh\n[ \"$1 $2\" = \"which node\" ] && echo {shlex.quote(str(self.node))}\n")

    def path(self, *, with_asdf: bool = True) -> str:
        return ":".join((*([str(self.asdf_bin)] if with_asdf else []), str(self.shims), "/usr/bin:/bin"))


@pytest.mark.parametrize(("path", "manager"), [
    ("/Users/me/.asdf/shims/node", "asdf"), ("/home/me/.local/share/mise/shims/node", "mise"),
    ("/home/me/.nodenv/shims/node", "nodenv"), ("/home/me/.volta/bin/node", "volta"),
    ("/home/me/.volta/bin/volta-shim", "volta"), ("/opt/custom/shims/node", "version manager"),
    ("/Users/me/.asdf/installs/nodejs/24.13.1/bin/node", None), ("/usr/local/bin/node", None),
])
def test_shims_are_recognised_by_their_place(path, manager):
    assert version_manager_shim(Path(path)) == manager


@POSIX_ONLY
def test_a_shim_on_path_or_named_explicitly_is_never_run_and_says_why(tmp_path, monkeypatch):
    fake = Fixture(tmp_path)
    monkeypatch.setenv("PATH", fake.path(with_asdf=False))
    for node_path in (None, fake.node_shim):
        with pytest.raises(CompositionBlocked) as blocked:
            reviewed_node(node_path)
        assert blocked.value.reason == "node_is_version_manager_shim"
        assert "CORDIS_NODE_PATH" in blocked.value.detail and "asdf which node" in blocked.value.detail
    assert not fake.marker.exists()
    # The real binary the shim stands for passes every usual check, under the closed environment.
    assert reviewed_node(fake.node) == (fake.node.resolve(), "v24.15.0")


@POSIX_ONLY
def test_a_node_that_bundles_another_npm_gets_the_mismatch_and_the_fix(tmp_path, monkeypatch, capsys):
    fake = Fixture(tmp_path)
    # npm on PATH is an asdf shim (no .js): never run, and not reported as an unreviewed path.
    monkeypatch.setenv("PATH", fake.path(with_asdf=False))
    with pytest.raises(CompositionBlocked) as blocked:
        cli.reviewed_npm(fake.node.resolve())
    assert blocked.value.reason == "npm_version_mismatch"
    detail = blocked.value.detail
    assert f"npm {NPM_VERSION} is required" in detail and "bundles npm 11.12.1" in detail
    assert "Node 24.13.1" in detail and "CORDIS_NODE_PATH" in detail
    assert not fake.marker.exists()
    # The CLI build says the same in its blocked receipt.
    assert cli.build(fake.node) == 1
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt == {"state": "blocked", "reason": "npm_version_mismatch", "detail": detail}


@POSIX_ONLY
def test_the_exact_pin_is_still_accepted(tmp_path, monkeypatch):
    fake = Fixture(tmp_path, npm=NPM_VERSION)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    bundled = fake.node.resolve().parent.parent / "lib/node_modules/npm/bin/npm-cli.js"
    assert cli.reviewed_npm(fake.node.resolve()) == bundled.resolve()


@POSIX_ONLY
def test_manage_sh_resolves_the_shim_in_the_shell_and_the_closed_checks_use_the_real_node(tmp_path):
    fake = Fixture(tmp_path)
    env_file = tmp_path / ".env.dev"
    env_file.write_text("")
    body = "\n".join((
        f"ENV_FILE={shlex.quote(str(env_file))}",
        "resolve_node_shim",
        "echo \"node=[${CORDIS_NODE_PATH:-}]\"",
        # The keyless check (env -i) with the resolved Node: never a node_* reason.
        "cordis_cli status --node \"$CORDIS_NODE_PATH\" || true",
        # The backend environment, which the managed entry reads (#1447), carries it too.
        "local_backend_env",
        f"host_exec {shlex.quote(sys.executable)} -c 'import os; print(\"entry=[\" + os.environ[\"CORDIS_NODE_PATH\"] + \"]\")'",
    ))
    result = _manage(tmp_path, body, PATH=fake.path())
    assert result.returncode == 0, result.stderr
    assert f"node=[{fake.node}]" in result.stdout and f"entry=[{fake.node}]" in result.stdout
    assert f"is a version-manager shim (asdf); Seraph uses the Node it runs: {fake.node}" in result.stderr
    status = json.loads(next(line for line in result.stdout.splitlines() if line.startswith("{")))
    assert not str(status["reason"] or "").startswith("node_"), status
    assert not fake.marker.exists()


@POSIX_ONLY
def test_manage_sh_keeps_an_explicit_node_and_says_plainly_when_it_cannot_resolve(tmp_path):
    fake = Fixture(tmp_path)
    kept = _manage(tmp_path, "ENV_FILE=.env.dev\nCORDIS_NODE_PATH=/opt/node\nresolve_node_shim\necho \"node=[$CORDIS_NODE_PATH]\"",
                   PATH=fake.path())
    assert "node=[/opt/node]" in kept.stdout and "shim" not in kept.stderr
    unresolved = _manage(tmp_path, "\n".join((
        "ENV_FILE=.env.dev", "resolve_node_shim", "echo \"node=[${CORDIS_NODE_PATH:-}]\"", "cordis_cli status || true")),
        PATH=fake.path(with_asdf=False))
    assert "node=[]" in unresolved.stdout
    assert "could not resolve (node_is_version_manager_shim)" in unresolved.stderr
    assert "set CORDIS_NODE_PATH in .env.dev to the real node binary (the path 'asdf which node' prints)" in unresolved.stderr
    status = json.loads(next(line for line in unresolved.stdout.splitlines() if line.startswith("{")))
    assert status["reason"] == "node_is_version_manager_shim" and "asdf which node" in status["detail"]
    assert not fake.marker.exists()


@POSIX_ONLY
def test_the_managed_entry_with_a_shim_on_path_starts_management_only_with_the_honest_reason(tmp_path):
    fake = Fixture(tmp_path)
    reason_file = tmp_path / "management-only"
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(BACKEND / "managed_entry.py"), "--host", "127.0.0.1", "--port", "8003",
         "--management-only-file", str(reason_file), "--otherwise", sys.executable, "-c", "print('direct')"],
        text=True, capture_output=True, check=False, cwd=tmp_path,
        env={"PATH": fake.path(with_asdf=False), "LANG": "C.UTF-8"})
    assert result.returncode == 0, result.stderr
    assert reason_file.read_text() == "node_is_version_manager_shim\n"
    assert "direct" in result.stdout and not fake.marker.exists()


@POSIX_ONLY
def test_local_up_reports_the_npm_mismatch_from_the_build_with_its_fix(tmp_path):
    (tmp_path / "logs").mkdir()
    build = json.dumps({"state": "blocked", "reason": "npm_version_mismatch",
                        "detail": "npm 11.8.0 is required to build the Cordis runtime; the Node at /n/node bundles npm 11.12.1."})
    status = json.dumps({"state": "blocked", "runtime_role": "lifecycle_host", "reason": "runtime_package_missing"})
    body = "\n".join((
        "ENV_FILE=.env.dev", "CORDIS_NODE_PATH=/n/node",
        f"LOCAL_BACKEND_LOG_FILE={shlex.quote(str(tmp_path / 'logs/local.log'))}",
        f"cordis_cli() {{ if [ \"$1\" = build ]; then echo 'tsc output'; printf '%s\\n' {shlex.quote(build)}; return 1; fi; "
        f"printf '%s\\n' {shlex.quote(status)}; return 1; }}",
        "prepare_local_cordis", "echo \"decided=[$MANAGEMENT_ONLY_REASON]\""))
    result = _manage(tmp_path, body)
    assert result.returncode == 0, result.stderr
    assert "decided=[npm_version_mismatch]" in result.stdout
    assert "bundles npm 11.12.1" in result.stderr
    assert "install Node 24.13.1 (it bundles npm 11.8.0, the exact npm the build needs)" in result.stderr
    assert "npm_version_mismatch" in (tmp_path / "logs/local.log").read_text()


# ------------------------------------------------------------------ a busy machine (operator's Mac, load ~140)

def _timeout(argv, **kwargs):
    raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))


@POSIX_ONLY
def test_an_npm_check_that_outlives_its_bound_is_reported_as_timed_out(tmp_path, monkeypatch):
    fake = Fixture(tmp_path, npm=NPM_VERSION)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(cli.subprocess, "run", _timeout)
    with pytest.raises(CompositionBlocked) as blocked:
        cli.reviewed_npm(fake.node.resolve())
    assert blocked.value.reason == "npm_check_timed_out"
    assert "rerun when the machine is less busy" in blocked.value.detail


def test_a_build_that_outlives_its_bound_is_reported_as_timed_out_and_its_group_is_stopped(tmp_path, monkeypatch, capsys):
    root = tmp_path / "cordis"
    (root / "node_modules/typescript/bin").mkdir(parents=True)
    (root / "node_modules/typescript/bin/tsc").write_text("")
    monkeypatch.setattr(cli, "PACKAGE_ROOT", root)
    monkeypatch.setattr(cli, "reviewed_node", lambda _path: (Path("/n/bin/node"), "v24.13.1"))
    monkeypatch.setattr(cli, "reviewed_npm", lambda _node: Path("/n/lib/node_modules/npm/bin/npm-cli.js"))
    seen: dict = {"bounds": [], "killed": [], "reaped": 0}

    class Build:
        pid = 4242

        def __init__(self, argv, **kwargs):
            seen["session"] = kwargs["start_new_session"]
            seen["handler"] = cli.signal.getsignal(cli.signal.SIGTERM)

        def wait(self, timeout=None):
            if timeout is None:
                seen["reaped"] += 1
                return -9
            seen["bounds"].append(timeout)
            raise subprocess.TimeoutExpired("npm run build", timeout)

    monkeypatch.setattr(cli.subprocess, "Popen", Build)
    monkeypatch.setattr(cli.os, "killpg", lambda pid, sig: seen["killed"].append((pid, sig)))
    assert cli.build(None) == 1
    # The bound is unchanged; only the reason is new, and the tsc that npm started is stopped with it.
    assert seen["bounds"] == [cli.BUILD_TIMEOUT_SECONDS] == [60]
    assert seen["session"] is True and seen["killed"] == [(4242, cli.signal.SIGKILL)] and seen["reaped"] == 1
    assert seen["handler"] is cli._stop_build  # a SIGTERM/SIGHUP during the build also stops its group
    assert cli.signal.getsignal(cli.signal.SIGTERM) is not cli._stop_build  # restored afterwards
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["reason"] == "build_timed_out" and "rerun when the machine is less busy" in receipt["detail"]


@POSIX_ONLY
def test_a_timed_out_bundled_npm_is_not_reported_as_a_mismatch_of_the_one_on_path(tmp_path, monkeypatch):
    fake = Fixture(tmp_path)
    other = tmp_path / "global/lib/node_modules/npm/bin/npm-cli.js"
    other.parent.mkdir(parents=True)
    other.write_text("// another npm\n")
    (tmp_path / "global/bin").mkdir()
    (tmp_path / "global/bin/npm").symlink_to(other)
    monkeypatch.setenv("PATH", f"{tmp_path / 'global/bin'}:/usr/bin:/bin")
    original = cli.subprocess.run

    def run(argv, **kwargs):
        if argv[1].endswith("24.15.0/lib/node_modules/npm/bin/npm-cli.js"):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return original(argv, **kwargs)  # the fake node answers 11.12.1 for the npm on PATH

    monkeypatch.setattr(cli.subprocess, "run", run)
    with pytest.raises(CompositionBlocked) as blocked:
        cli.reviewed_npm(fake.node.resolve())
    assert blocked.value.reason == "npm_check_timed_out"


@pytest.mark.parametrize("host_mode", ["", "native"])
@pytest.mark.parametrize("reason", ["npm_check_timed_out", "build_timed_out"])
def test_the_cockpit_names_a_busy_machine_and_says_to_rerun(monkeypatch, host_mode, reason):
    from config.settings import settings
    from src.runtime_plugins.management_only import management_only_recovery
    monkeypatch.setattr(settings, "seraph_host_mode", host_mode)
    text = management_only_recovery("management_only_" + reason)
    assert reason in text and "too busy" in text and "less busy" in text and len(text) <= 600
    assert ("host build again" in text) is (host_mode == "native")


@POSIX_ONLY
def test_local_up_reports_a_timed_out_build_with_the_rerun_fix(tmp_path):
    (tmp_path / "logs").mkdir()
    build = json.dumps({"state": "blocked", "reason": "build_timed_out", "detail": "The Cordis build did not finish in time"})
    status = json.dumps({"state": "blocked", "runtime_role": "lifecycle_host", "reason": "runtime_build_stale"})
    body = "\n".join((
        "ENV_FILE=.env.dev", "CORDIS_NODE_PATH=/n/node",
        f"LOCAL_BACKEND_LOG_FILE={shlex.quote(str(tmp_path / 'logs/local.log'))}",
        f"cordis_cli() {{ if [ \"$1\" = build ]; then printf '%s\\n' {shlex.quote(build)}; return 1; fi; "
        f"printf '%s\\n' {shlex.quote(status)}; return 1; }}",
        "prepare_local_cordis", "echo \"decided=[$MANAGEMENT_ONLY_REASON]\""))
    result = _manage(tmp_path, body)
    assert result.returncode == 0, result.stderr
    assert "decided=[build_timed_out]" in result.stdout
    assert "rerun when it is less busy" in result.stderr


@POSIX_ONLY
@pytest.mark.parametrize(("manager", "shims"), [("mise", "home/.local/share/mise/shims"), ("nodenv", "home/.nodenv/shims")])
def test_other_managers_are_named_when_they_cannot_be_resolved(tmp_path, manager, shims):
    marker = tmp_path / "shim-was-run"
    shim_dir = tmp_path / shims
    _executable(shim_dir / "node", f"#!/bin/sh\ntouch {shlex.quote(str(marker))}\nexit 1\n")
    result = _manage(tmp_path, "ENV_FILE=.env.dev\nresolve_node_shim\necho \"node=[${CORDIS_NODE_PATH:-}]\"",
                     PATH=f"{shim_dir}:/usr/bin:/bin")
    assert "node=[]" in result.stdout
    assert f"is a version-manager shim ({manager}) that Seraph could not resolve" in result.stderr
    assert f"(the path '{manager} which node' prints)" in result.stderr and not marker.exists()


@POSIX_ONLY
@pytest.mark.parametrize("exported", [False, True])
def test_the_cordis_command_passes_the_resolved_or_exported_node(tmp_path, exported):
    fake = Fixture(tmp_path)
    ambient = {"PATH": fake.path(with_asdf=not exported)}
    if exported:
        ambient["CORDIS_NODE_PATH"] = str(fake.node)
    result = subprocess.run(["bash", str(BACKEND.parent / "manage.sh"), "-e", "dev", "cordis", "status"],
                            text=True, capture_output=True, check=False, cwd=tmp_path,
                            env={"HOME": str(tmp_path), "LANG": "C.UTF-8", **ambient})
    status = json.loads(result.stdout.strip().splitlines()[-1])
    assert not str(status["reason"] or "").startswith("node_"), (status, result.stderr)
    assert not fake.marker.exists()


@POSIX_ONLY
@pytest.mark.parametrize("refusal", ["npm_version_mismatch", "build_timed_out"])
def test_the_native_host_names_a_refused_build_instead_of_the_missing_package(tmp_path, refusal):
    (tmp_path / "pids").mkdir()
    receipt_file = tmp_path / "pids" / "build-reason"
    build = json.dumps({"state": "blocked", "reason": refusal, "detail": "plain detail"})
    status = json.dumps({"state": "blocked", "runtime_role": "lifecycle_host", "reason": "runtime_package_missing"})
    common = (f"ENV_FILE=.env.prod\nHOST_CORDIS_BUILD_REASON_FILE={shlex.quote(str(receipt_file))}\n"
              f"HOST_MANAGEMENT_ONLY_FILE={shlex.quote(str(tmp_path / 'pids' / 'mo'))}\n"
              f"cordis_cli() {{ if [ \"$1\" = build ]; then printf '%s\\n' {shlex.quote(build)}; return 1; fi; "
              f"printf '%s\\n' {shlex.quote(status)}; return 1; }}\n")
    # The build step of `host build` alone (the rest needs uv, npm and a lock).
    script = (BACKEND.parent / "manage.sh").read_text()
    start = script.index("    local build_output build_reason\n    mkdir -p")
    end = script.index('    "$HOST_VENV_PYTHON" -B "$SCRIPT_DIR/backend/native_host.py" stamp-write', start)
    build_step = script[start:end]
    assert build_step.strip()
    built = _manage(tmp_path, common + "node_args=()\nhost_build_step() {\n" + build_step + "}\nhost_build_step")
    assert receipt_file.read_text() == refusal + "\n", built.stderr
    assert f"the Cordis build was refused ({refusal})" in built.stderr and "host build' again" in built.stderr
    checked = _manage(tmp_path, common + "host_check_cordis\necho \"decided=[$MANAGEMENT_ONLY_REASON]\"")
    assert f"decided=[{refusal}]" in checked.stdout, checked.stderr
    assert "Fix: " in checked.stderr
    # An available package (built by any route) removes the old cause too.
    available = json.dumps({"state": "available", "reason": None})
    ready = common.replace(f"printf '%s\\n' {shlex.quote(status)}; return 1",
                           f"printf '%s\\n' {shlex.quote(available)}; return 0", 1)
    assert ready != common
    _manage(tmp_path, ready + "host_check_cordis")
    assert not receipt_file.exists()
    receipt_file.write_text(refusal + "\n")
    # A build that is not refused removes the old cause.
    rebuilt = _manage(tmp_path, common.replace(f"printf '%s\\n' {shlex.quote(build)}; return 1", "return 0", 1)
                      + "node_args=()\nhost_build_step() {\n" + build_step + "}\nhost_build_step")
    assert rebuilt.returncode == 0 and not receipt_file.exists(), rebuilt.stderr


@POSIX_ONLY
def test_the_native_host_shim_check_gives_the_shim_fix(tmp_path):
    status = json.dumps({"state": "blocked", "runtime_role": "lifecycle_host", "reason": "node_is_version_manager_shim",
                         "detail": "a shim"})
    result = _manage(tmp_path, f"ENV_FILE=.env.prod\nHOST_MANAGEMENT_ONLY_FILE={shlex.quote(str(tmp_path / 'mo'))}\n"
                     f"cordis_cli() {{ printf '%s\\n' {shlex.quote(status)}; return 1; }}\n"
                     "host_check_cordis\necho \"decided=[$MANAGEMENT_ONLY_REASON]\"")
    assert "decided=[node_is_version_manager_shim]" in result.stdout
    assert "Fix: set CORDIS_NODE_PATH in .env.prod to the real node binary" in result.stderr


def test_the_systemd_unit_never_suggests_pinning_a_shim():
    import native_host
    unit = native_host.unit_text(Path("/srv/seraph"), node_path="/home/me/.asdf/shims/node")
    assert "Pin it with" not in unit
    assert "is a version-manager shim (asdf)" in unit and "`asdf which node`" in unit

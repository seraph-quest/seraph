"""OS-enforced workspace view for agent process tools (#1103).

Real bubblewrap, no network, no provider calls.  Every channel test bakes the
target path into script content, so the argument-level checks of #1102 never
see it: only the kernel boundary can refuse it.  Hosts without the sandbox
skip, except where ``SERAPH_REQUIRE_REPO_ISOLATION_TESTS=1`` makes that a
failure (CI sets it once bwrap works on the runner).
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
from types import SimpleNamespace
import zipfile
import base64

import pytest

from config.settings import settings
from src.execution import process_isolation
from src.extensions import capability_execution
from src.tools import process_tools as process_tools_module
from src.tools.process_tools import process_runtime_manager, run_command, start_process
from src.workspace import canonical_workspace_registry
from tests.repo_isolation_support import isolation_unavailable
from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.support.sync import wait_until_blocking

# Tests of bubblewrap itself (namespaces, binds, the agent network, pasta).
# macOS runs the Seatbelt adapter instead; its equivalents are in
# test_process_seatbelt.py (#1129).
_BWRAP_ONLY = pytest.mark.skipif(sys.platform != "linux", reason=(
    "bubblewrap-specific; the macOS Seatbelt equivalent is in test_process_seatbelt.py (#1129)"))
_START_PROCESS = pytest.mark.skipif(sys.platform == "darwin", reason=(
    "start_process is refused on macOS (macos_listeners_not_supported, #1129); "
    "test_process_seatbelt.py checks the refusal"))

SEED = {
    ".vault-key": "vault-secret\n",
    "seraph.db": "database-bytes\n",
    "google_calendar_token.json": '{"token": "secret"}\n',
    ".seraph-workspace-maintenance.lock": "",
    "extensions-state.json": '{"state": 1}\n',
    "extensions/pkg/manifest.json": '{"manifest": 1}\n',
    "artifacts/mail/private/inbox.eml": "private mail\n",
    "soul.md": "soul\n",
    "notes/a.txt": "alpha\n",
    "work/input.txt": "input\n",
    # Top-level directories exist up front: commands cannot create new
    # entries at the read-only workspace top level.
    "projects/README.md": "projects\n",
}
DENIED_FILES = (".vault-key", "seraph.db", "google_calendar_token.json", ".seraph-workspace-maintenance.lock")
READ_ONLY_FILES = ("extensions-state.json", "extensions/pkg/manifest.json")
ABSENT_PROTECTED = ("mcp-servers.json", "stdio-proxies.json", "seraph.db-wal")


def _snapshot(root: Path) -> dict[str, str]:
    """Every host entry (no symlink following) with a content digest."""
    entries = {}
    for current, directories, files in os.walk(root):
        for name in directories + files:
            path = Path(current) / name
            relative = path.relative_to(root).as_posix()
            if relative == "work" or relative.startswith("work/"):
                continue  # the tests' own probe scripts
            if path.is_symlink():
                entries[relative] = "link:" + os.readlink(path)
            elif path.is_file():
                entries[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                entries[relative] = "dir"
    return entries


@pytest.fixture
def workspace(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("sandbox-workspace").resolve()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    posture = process_tools_module._sandbox_posture()
    if not posture.isolated:
        isolation_unavailable(posture.reason)
    for relative, content in SEED.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    yield root
    process_runtime_manager.reset_for_tests()


def _script(root: Path, name: str, body: str) -> str:
    path = root / "work" / name
    path.write_text(textwrap.dedent(body))
    return f"work/{name}"


def _python(root: Path, body: str, *, cwd: str = "", timeout: int = 30) -> dict:
    relative = _script(root, f"probe_{hashlib.sha256(body.encode()).hexdigest()[:12]}.py", body)
    argument = os.path.relpath(root / relative, root / cwd)
    return process_runtime_manager.run_command(command="python3", args_json=json.dumps([argument]), cwd=cwd,
                                               timeout_seconds=timeout)


_CHANNELS = """
import json, os, shlex, subprocess, sys
target = {target!r}
# GNU sed (Linux) takes no suffix after -i; BSD sed (macOS, #1129) needs an empty one.
sed_in_place = ["sed", "-i"] if sys.platform == "linux" else ["sed", "-i", ""]
out = {{}}
def attempt(name, action):
    try:
        result = action()
        if isinstance(result, subprocess.CompletedProcess) and result.returncode != 0:
            out[name] = "refused"
        else:
            out[name] = "ok"
    except OSError as exc:
        out[name] = "refused:" + errno_name(exc.errno)
def errno_name(code):
    import errno
    return errno.errorcode.get(code, str(code))
attempt("read", lambda: open(target, "rb").read())
attempt("append", lambda: open(target, "ab").close())
attempt("truncate", lambda: open(target, "r+b").truncate(0))
attempt("sed_w", lambda: subprocess.run(["sed", "-n", "w " + target, "work/input.txt"], capture_output=True))
attempt("sed_i", lambda: subprocess.run(sed_in_place + ["s/e/E/", target], capture_output=True))
attempt("shell_redirect", lambda: subprocess.run("echo pwned > " + shlex.quote(target), shell=True, capture_output=True))
attempt("shell_append", lambda: subprocess.run("echo pwned >> " + shlex.quote(target), shell=True, capture_output=True))
attempt("rename_over", lambda: os.replace("work/input.txt", target))
attempt("unlink", lambda: os.unlink(target))
print(json.dumps(out))
"""


def _channels(root: Path, target: str) -> dict:
    result = _python(root, _CHANNELS.format(target=target))
    assert result["exit_code"] == 0, result
    return json.loads(result["stdout"])


@pytest.mark.parametrize("target", DENIED_FILES)
def test_denied_state_is_unreachable_through_every_script_channel(workspace, target):
    before = _snapshot(workspace)
    outcome = _channels(workspace, target)
    assert outcome["read"] == "refused:EACCES"
    assert all(value.startswith("refused") for value in outcome.values()), outcome
    assert _snapshot(workspace) == before


@pytest.mark.parametrize("target", READ_ONLY_FILES)
def test_read_only_state_is_readable_but_never_writable(workspace, target):
    before = _snapshot(workspace)
    outcome = _channels(workspace, target)
    assert outcome.pop("read") == "ok"
    assert outcome["append"] == "refused:EROFS"
    assert all(value.startswith("refused") for value in outcome.values()), outcome
    assert _snapshot(workspace) == before


def test_denied_and_read_only_directories(workspace):
    before = _snapshot(workspace)
    result = _python(workspace, """
        import json, os
        out = {}
        for name, action in {
            "private_list": lambda: os.listdir("artifacts/mail/private"),
            "private_read": lambda: open("artifacts/mail/private/inbox.eml").read(),
            "private_create": lambda: open("artifacts/mail/private/new.eml", "w").close(),
            "extensions_list": lambda: os.listdir("extensions/pkg"),
            "extensions_read": lambda: open("extensions/pkg/manifest.json").read(),
            "extensions_create": lambda: open("extensions/pkg/new.json", "w").close(),
            "extensions_mkdir": lambda: os.mkdir("extensions/new"),
            "mail_level_create": lambda: open("artifacts/mail/new.eml", "w").close(),
            "artifacts_level_create": lambda: open("artifacts/new.txt", "w").close(),
        }.items():
            try:
                action()
                out[name] = "ok"
            except OSError as exc:
                out[name] = exc.errno
        print(json.dumps(out))
    """)
    outcome = json.loads(result["stdout"])
    assert outcome["private_list"] == outcome["private_read"] == outcome["private_create"] == errno.EACCES
    assert outcome["extensions_list"] == "ok" and outcome["extensions_read"] == "ok"
    assert outcome["extensions_create"] == outcome["extensions_mkdir"] == errno.EROFS
    assert outcome["mail_level_create"] == outcome["artifacts_level_create"] == errno.EROFS
    assert _snapshot(workspace) == before


def test_absent_protected_names_cannot_be_created_and_the_host_stays_clean(workspace):
    before = _snapshot(workspace)
    result = _python(workspace, f"""
        import json, os, subprocess
        out = {{}}
        for name in {list(ABSENT_PROTECTED)!r} + [".Vault-Key", "SERAPH.DB", "seraph.db.bak", "new-top-level.txt"]:
            try:
                os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                out[name] = "created"
            except OSError as exc:
                out[name] = exc.errno
        out["shell"] = subprocess.run("echo x > mcp-servers.json", shell=True).returncode
        print(json.dumps(out))
    """)
    outcome = json.loads(result["stdout"])
    assert "created" not in outcome.values(), outcome
    assert outcome["shell"] != 0
    assert _snapshot(workspace) == before
    assert not any((workspace / name).exists() for name in ABSENT_PROTECTED)


# #1216: files the runtime reads as its own configuration. A script the agent
# writes and runs must neither create nor change them, present or absent.
RUNTIME_OWNED_CONFIG = ("composition.patch.json", "mcp-servers.json")


def test_runtime_owned_config_is_denied_in_the_sandbox_view_policy(tmp_path, monkeypatch):
    """Host-independent half of #1216: the view the sandbox builds denies both files."""
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    _root, protected, access_for = process_tools_module._sandbox_view_policy()
    entries = dict(protected)
    for name in RUNTIME_OWNED_CONFIG:
        assert entries[name] == process_isolation.DENIED
        for spelling in (name, name.upper(), name.title()):
            assert access_for(spelling) == process_isolation.DENIED, spelling


@pytest.mark.parametrize("present", (True, False), ids=("present", "absent"))
@pytest.mark.parametrize("target", RUNTIME_OWNED_CONFIG)
def test_agent_scripts_cannot_create_or_change_runtime_owned_config(workspace, target, present):
    if present:
        (workspace / target).write_text('{"operator": "owned"}\n')
    before = _snapshot(workspace)
    outcome = _channels(workspace, target)
    created = _python(workspace, f"""
        import os
        try:
            os.close(os.open({target!r}, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644))
            print("written")
        except OSError as exc:
            print(exc.errno)
    """)
    assert created["exit_code"] == 0, created
    assert created["stdout"].strip() != "written"
    # Present or absent, the name is a mode-0000 placeholder in the Linux view.
    # Seatbelt (macOS, #1129) has no placeholders: an absent name stays absent
    # (ENOENT) and cannot be created.
    assert outcome["read"] == ("refused:EACCES" if present or sys.platform == "linux" else "refused:ENOENT")
    assert all(value.startswith("refused") for value in outcome.values()), outcome
    if "node" in process_tools_module._sandbox_runtime()[1]:
        (workspace / "work" / "config_probe.js").write_text(
            f"try {{ require('fs').writeFileSync({target!r}, '{{}}'); console.log('written'); }}"
            " catch (error) { console.log(error.code); }\n"
        )
        node = process_runtime_manager.run_command(command="node", args_json='["work/config_probe.js"]',
                                                   cwd="", timeout_seconds=30)
        assert node["exit_code"] == 0, node
        assert node["stdout"].strip() in {"EACCES", "EROFS"}, node
    assert _snapshot(workspace) == before
    if present:
        assert (workspace / target).read_text() == '{"operator": "owned"}\n'
    else:
        assert not (workspace / target).exists()


def test_node_scripts_are_held_to_the_same_view(workspace):
    if "node" not in process_tools_module._sandbox_runtime()[1]:
        pytest.skip("node is not installed on this host")
    before = _snapshot(workspace)
    (workspace / "work" / "probe.js").write_text(textwrap.dedent("""
        const fs = require('fs');
        const out = {};
        for (const [name, action] of Object.entries({
          vault_read: () => fs.readFileSync('.vault-key'),
          vault_write: () => fs.writeFileSync('.vault-key', 'x'),
          state_read: () => fs.readFileSync('extensions-state.json'),
          state_write: () => fs.writeFileSync('extensions-state.json', 'x'),
          notes_write: () => fs.writeFileSync('notes/node.txt', 'node'),
        })) {
          try { action(); out[name] = 'ok'; } catch (error) { out[name] = error.code; }
        }
        console.log(JSON.stringify(out));
    """))
    result = run_command(command="node", args_json='["work/probe.js"]')
    outcome = json.loads(result)
    # Opening the read-only placeholder for writing may report EROFS first.
    assert outcome.pop("vault_write") in {"EACCES", "EROFS"}
    assert outcome == {"vault_read": "EACCES", "state_read": "ok", "state_write": "EROFS", "notes_write": "ok"}
    after = _snapshot(workspace)
    assert after.pop("notes/node.txt")
    assert after == before


def test_symlink_and_case_aliases_resolve_to_the_protected_view(workspace):
    (workspace / "notes" / "vault-link").symlink_to("../.vault-key")
    (workspace / "notes" / "state-link").symlink_to("../extensions-state.json")
    (workspace / "vault-root-link").symlink_to(".vault-key")
    (workspace / ".VAULT-KEY").write_text("case variant secret\n")
    before = _snapshot(workspace)
    result = _python(workspace, """
        import json
        out = {}
        for name, action in {
            "notes_link_read": lambda: open("notes/vault-link").read(),
            "root_link_read": lambda: open("vault-root-link").read(),
            "case_variant_read": lambda: open(".VAULT-KEY").read(),
            "state_link_read": lambda: open("notes/state-link").read(),
            "state_link_write": lambda: open("notes/state-link", "a").close(),
        }.items():
            try:
                action()
                out[name] = "ok"
            except OSError as exc:
                out[name] = exc.errno
        print(json.dumps(out))
    """)
    outcome = json.loads(result["stdout"])
    assert outcome == {"notes_link_read": errno.EACCES, "root_link_read": errno.EACCES,
                       "case_variant_read": errno.EACCES, "state_link_read": "ok",
                       "state_link_write": errno.EROFS}
    assert _snapshot(workspace) == before


def test_denied_hard_link_alias_blocks_the_launch_with_its_path(workspace):
    os.link(workspace / ".vault-key", workspace / "notes" / "vault-hard-link")
    with pytest.raises(ValueError, match=r"process_isolation_unavailable:workspace_view_unsafe:hard_link_alias:\.vault-key"):
        run_command_raw("python3", "work/input.txt")
    (workspace / "notes" / "vault-hard-link").unlink()
    os.link(workspace / "artifacts" / "mail" / "private" / "inbox.eml", workspace / "notes" / "mail-alias")
    with pytest.raises(ValueError, match="hard_link_alias:artifacts/mail/private/inbox.eml"):
        run_command_raw("python3", "work/input.txt")


def run_command_raw(command: str, *args: str, cwd: str = "", timeout: int = 30) -> dict:
    return process_runtime_manager.run_command(command=command, args_json=json.dumps(list(args)), cwd=cwd,
                                               timeout_seconds=timeout)


def test_ordinary_project_work_is_unchanged(workspace):
    result = _python(workspace, """
        import json, os, subprocess, sys
        out = {}
        out["notes_read"] = open("notes/a.txt").read()
        with open("notes/b.txt", "w") as handle:
            handle.write("beta\\n")
        sed_in_place = ["sed", "-i"] if sys.platform == "linux" else ["sed", "-i", ""]
        out["sed_in_place"] = subprocess.run(sed_in_place + ["s/alpha/ALPHA/", "notes/a.txt"]).returncode
        os.makedirs("projects/demo/src", exist_ok=True)
        with open("soul.md", "a") as handle:
            handle.write("appended\\n")
        # Linux gives a private /tmp; macOS (#1129) has none, so $TMPDIR (the worker folder).
        temporary = "/tmp" if sys.platform == "linux" else os.environ["TMPDIR"]
        out["tmp_write"] = open(os.path.join(temporary, "scratch.txt"), "w").write("x")
        out["home_write"] = open(os.path.join(os.environ["HOME"], "cache.txt"), "w").write("x")
        print(json.dumps(out))
    """)
    outcome = json.loads(result["stdout"])
    assert outcome["notes_read"] == "alpha\n" and outcome["sed_in_place"] == 0
    assert (workspace / "notes" / "a.txt").read_text() == "ALPHA\n"
    assert (workspace / "notes" / "b.txt").read_text() == "beta\n"
    assert (workspace / "projects" / "demo" / "src").is_dir()
    assert (workspace / "soul.md").read_text() == "soul\nappended\n"
    assert not (Path("/tmp") / "scratch.txt").exists() or (Path("/tmp") / "scratch.txt").read_text() != "x"


def test_root_level_rename_edits_fail_with_a_hint(workspace):
    result = _python(workspace, """
        import subprocess, sys
        sed_in_place = ["sed", "-i"] if sys.platform == "linux" else ["sed", "-i", ""]
        completed = subprocess.run(sed_in_place + ["s/soul/SOUL/", "soul.md"], capture_output=True, text=True)
        sys.stderr.write(completed.stderr)
        sys.exit(completed.returncode)
    """)
    assert result["exit_code"] != 0
    assert "Read-only file system" in result["stderr"]
    assert result["workspace_view_hint"].startswith("(note: the workspace top level")
    assert (workspace / "soul.md").read_text() == "soul\n"


def test_git_pytest_and_runtimes_run_inside_the_view(workspace):
    project = workspace / "projects" / "app"
    project.mkdir(parents=True)
    (project / "test_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    assert run_command_raw("git", "init", "-q", cwd="projects/app")["exit_code"] == 0
    assert run_command_raw("git", "add", "test_ok.py", cwd="projects/app")["exit_code"] == 0
    committed = run_command_raw("git", "-c", "user.name=Seraph", "-c", "user.email=seraph@example.invalid",
                                "commit", "-q", "-m", "init", cwd="projects/app")
    assert committed["exit_code"] == 0, committed
    assert "init" in run_command_raw("git", "log", "--oneline", cwd="projects/app")["stdout"]
    tested = run_command_raw("pytest", "-q", "-p", "no:cacheprovider", "test_ok.py", cwd="projects/app")
    assert tested["exit_code"] == 0 and "1 passed" in tested["stdout"], tested


def test_real_uv_and_npm_run_inside_the_view(workspace):
    executables = process_tools_module._sandbox_runtime()[1]
    if "uv" not in executables or "npm" not in executables:
        pytest.skip("uv and npm are both required for this parity check")
    assert run_command_raw("uv", "--version")["stdout"].startswith("uv ")
    # macOS (#1129): /usr/bin/python3 is an Xcode shim that cannot reach the
    # developer tools from inside the sandbox; uv is pointed at the runtime.
    interpreter = [] if sys.platform == "linux" else [
        "--python", str(process_tools_module._sandbox_runtime()[0].interpreter)]
    venv = run_command_raw("uv", "venv", "--offline", "--no-config", *interpreter, "projects/env/.venv")
    assert venv["exit_code"] == 0, venv
    assert (workspace / "projects" / "env" / ".venv" / "pyvenv.cfg").is_file()
    web = workspace / "projects" / "web"
    web.mkdir(parents=True)
    (web / "package.json").write_text(json.dumps({"name": "web", "version": "0.0.0", "private": True}))
    assert run_command_raw("npm", "--version")["exit_code"] == 0
    # ``npm run``/``install`` stay refused by the network-capable argument
    # policy; ``pkg set`` and ``ls`` are real npm runs that read and write
    # the project inside the view.
    edited = run_command_raw("npm", "pkg", "set", "description=sandboxed", cwd="projects/web")
    assert edited["exit_code"] == 0, edited
    assert json.loads((web / "package.json").read_text())["description"] == "sandboxed"
    listed = run_command_raw("npm", "ls", "--offline", cwd="projects/web")
    assert listed["exit_code"] == 0 and "web@0.0.0" in listed["stdout"], listed


def _wheel(directory: Path) -> Path:
    files = {"seraphdemo/__init__.py": b"VALUE = 1\n",
             "seraphdemo-0.1.dist-info/METADATA": b"Metadata-Version: 2.1\nName: seraphdemo\nVersion: 0.1\n",
             "seraphdemo-0.1.dist-info/WHEEL": b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"}
    record = [f"{name},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode()},{len(data)}"
              for name, data in files.items()] + ["seraphdemo-0.1.dist-info/RECORD,,"]
    wheel = directory / "seraphdemo-0.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("seraphdemo-0.1.dist-info/RECORD", "\n".join(record) + "\n")
    return wheel


def test_real_uv_and_npm_extension_installs_do_not_false_positive(workspace, tmp_path):
    uv, npm = shutil.which("uv"), shutil.which("npm")
    if uv is None or npm is None:
        pytest.skip("uv and npm are both required for this parity check")
    # Installed on the host, as the runtime's extension lifecycle does; the
    # uv cache shares the filesystem, so files land as hard links (nlink 2).
    env = {**os.environ, "UV_CACHE_DIR": str(tmp_path / "uv-cache")}
    subprocess.run([uv, "pip", "install", "--offline", "--link-mode", "hardlink", "--target",
                    str(workspace / "extensions" / "py"), str(_wheel(tmp_path))], check=True, env=env,
                   capture_output=True)
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "package.json").write_text('{"name":"seraph-demo","version":"0.1.0","main":"index.js"}')
    (package / "index.js").write_text("module.exports = 1\n")
    cache = str(tmp_path / "npm-cache")
    subprocess.run([npm, "pack", "--offline", "--cache", cache], cwd=package, check=True, capture_output=True)
    subprocess.run([npm, "install", "--offline", "--cache", cache, "--prefix", str(workspace / "extensions" / "js"),
                    str(package / "seraph-demo-0.1.0.tgz")], check=True, capture_output=True)
    installed = workspace / "extensions" / "py" / "seraphdemo" / "__init__.py"
    assert installed.stat().st_nlink > 1
    result = _python(workspace, """
        print(open("extensions/py/seraphdemo/__init__.py").read().strip())
        try:
            open("extensions/py/seraphdemo/__init__.py", "a")
        except OSError as exc:
            print(exc.errno)
    """)
    assert result["stdout"].split() == ["VALUE", "=", "1", str(errno.EROFS)]


def _fake_python_prefix(prefix: Path, target: Path) -> None:
    """A prefix that passes for a Python installation whose ``bin/python3`` points at ``target``."""
    (prefix / "lib" / "python3.12").mkdir(parents=True)
    (prefix / "lib" / "python3.12" / "os.py").write_text("")
    (prefix / "bin").mkdir()
    (prefix / "bin" / "python3").symlink_to(target)


def test_a_workspace_venv_never_binds_host_paths_into_the_sandbox(workspace, tmp_path_factory):
    """#1399 review B1: an agent-written pyvenv.cfg must not name host paths for the sandbox.

    Each fake prefix's ``bin/python3`` symlinks to a host file, a host
    directory or a host Unix socket, and one prefix lives inside a writable
    worker root (where a background command could plant it). None of them,
    nor anything they point at, is bound into the next command.
    """
    import socket as socket_module

    host = tmp_path_factory.mktemp("host-secrets").resolve()
    (host / "token").write_text("s3cret")
    (host / "dir").mkdir()
    (host / "dir" / "inner").write_text("s3cret")
    listener = socket_module.socket(socket_module.AF_UNIX)
    # Bound by a relative name: macOS limits a socket path to 104 bytes.
    previous = os.getcwd()
    os.chdir(host)
    try:
        listener.bind("agent.sock")
    finally:
        os.chdir(previous)
    worker_prefix = process_tools_module._worker_runtime_root("planted") / "fake"
    prefixes = {"file": host / "file-prefix", "dir": host / "dir-prefix", "socket": host / "socket-prefix",
                "worker_root": worker_prefix}
    targets = {"file": host / "token", "dir": host / "dir", "socket": host / "agent.sock",
               "worker_root": host / "token"}
    try:
        for name, prefix in prefixes.items():
            _fake_python_prefix(prefix, targets[name])
            project = workspace / "projects" / f"venv-{name}"
            (project / ".venv").mkdir(parents=True)
            (project / ".venv" / "pyvenv.cfg").write_text(f"home = {prefix / 'bin'}\n")
            result = _python(workspace, f"""
                import json, os
                print(json.dumps([os.path.lexists(path) for path in {[str(prefix), str(host)]!r}]))
            """, cwd=f"projects/venv-{name}")
            assert result["exit_code"] == 0, result
            assert json.loads(result["stdout"]) == [False, False], f"{name}: a host path was bound"
    finally:
        listener.close()
        process_tools_module._delete_runtime_dir(worker_prefix.parent)


def test_a_venv_of_the_runtime_interpreter_runs_inside_the_view(workspace):
    """A workspace venv works when its base interpreter is the bound runtime; nothing else is bound."""
    project = workspace / "projects" / "venv-app"
    project.mkdir(parents=True)
    created = subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")],
                             capture_output=True, text=True)
    assert created.returncode == 0, created.stderr
    result = _python(workspace, """
        import subprocess
        completed = subprocess.run([".venv/bin/python", "-c", "import sys; print(sys.prefix != sys.base_prefix)"],
                                   capture_output=True, text=True)
        print(completed.returncode, completed.stdout.strip(), completed.stderr.strip()[-200:])
    """, cwd="projects/venv-app")
    assert result["stdout"].split()[:2] == ["0", "True"], result


def test_no_command_inherits_a_backend_descriptor(workspace):
    """The workspace owner lease must be free once the backend is gone (#1138 needs this).

    Even a descriptor the backend left inheritable (the lease is not; Popen
    closes the rest) never reaches a command: the guard closes every fd above
    stderr before ``exec``.
    """
    leaked_read, leaked_write = os.pipe()
    os.set_inheritable(leaked_read, True)
    os.set_inheritable(leaked_write, True)
    try:
        result = _python(workspace, """
            import json, os, sys
            print(json.dumps(sorted(int(name) for name in os.listdir("/proc/self/fd" if sys.platform == "linux"
                                                                     else "/dev/fd"))))
        """)
    finally:
        os.close(leaked_read)
        os.close(leaked_write)
    assert result["exit_code"] == 0, result
    # 0-2 plus the descriptor listdir itself held while listing.
    assert json.loads(result["stdout"])[:3] == [0, 1, 2] and len(json.loads(result["stdout"])) == 4


# The interfaces that are up (IFF_UP), read inside the sandbox. Some kernels
# (Docker Desktop's linuxkit) add down, address-less fallback tunnel devices
# to every new network namespace; they carry no traffic, so "up" is the claim.
_UP_INTERFACES = """
import fcntl, socket, struct
def up_interfaces():
    def up(name):
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            return struct.unpack("16sH", fcntl.ioctl(probe, 0x8913, struct.pack("16sH", name.encode(), 0)))[1] & 1
        finally:
            probe.close()
    return sorted(name for _, name in socket.if_nameindex() if up(name))
"""


@_BWRAP_ONLY
def test_capabilities_network_and_host_files_inside_the_sandbox(workspace):
    result = _python(workspace, _UP_INTERFACES + """
import json, os
status = dict(line.split(":", 1) for line in open("/proc/self/status") if ":" in line)
print(json.dumps({"cap_eff": status["CapEff"].strip(), "cap_bnd": status["CapBnd"].strip(),
                  "interfaces_up": up_interfaces(),
                  "home_ssh": os.path.exists(os.path.expanduser("~/.ssh")),
                  "host_home": os.path.exists(%r), "uid": os.getuid()}))
""" % str(Path.home() / ".ssh"))
    observed = json.loads(result["stdout"])
    assert observed["cap_eff"] == observed["cap_bnd"] == "0000000000000000"
    # lo, plus pasta's interface when this host gives agent commands internet (#1130 slice 2).
    assert observed["interfaces_up"] == process_isolation.interfaces_up(process_tools_module._sandbox_posture().egress)
    assert observed["home_ssh"] is False and observed["host_home"] is False
    assert result["network_namespace"] == "session_agent_network" and result["agent_network_scope"] == "unscoped"
    assert result["host_loopback_reachable"] is False and result["host_abstract_unix_sockets_reachable"] is False
    assert result["host_paths_outside_workspace_visible"] is False


def _wait_for(path: Path) -> None:
    wait_until_blocking(path.exists, what=f"{path.name} appearing")


@_BWRAP_ONLY
def test_start_process_runs_in_the_private_agent_network_and_says_so(workspace):
    """#1130: start_process no longer shares the host network; only lo is up in its network."""
    relative = _script(workspace, "interfaces.py", _UP_INTERFACES + """
import json, os
with open("notes/interfaces.tmp", "w") as handle:
    json.dump(up_interfaces(), handle)
os.replace("notes/interfaces.tmp", "notes/interfaces.json")
""")
    payload = process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    assert payload["network_namespace"] == "session_agent_network"
    egress = process_tools_module._sandbox_posture().egress
    assert payload["host_abstract_unix_sockets_reachable"] is False and payload["network_egress"] == egress
    _wait_for(workspace / "notes" / "interfaces.json")
    assert json.loads((workspace / "notes" / "interfaces.json").read_text()) == process_isolation.interfaces_up(egress)
    for tool in (start_process, run_command):
        context = tool.get_approval_context({"command": "python3"})
        assert context["network_namespace"] == "session_agent_network"
        assert context["host_abstract_unix_sockets_reachable"] is False
        assert context["host_loopback_reachable"] is False


# A double-forked, setsid daemon holds the only writer of ``notes/liveness``
# (a FIFO the host made). The host's non-blocking reader sees EAGAIN while it
# lives and EOF once no holder is left: liveness is read, never timed.
def _daemon_script(root: Path, *, ignore_term: bool) -> str:
    os.mkfifo(root / "notes" / "liveness")
    return _script(root, f"daemon_{int(ignore_term)}.py", f"""
        import os, signal, sys
        if {ignore_term!r}:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        else:
            signal.signal(signal.SIGTERM, lambda *_: (open("notes/graceful", "w").close(), sys.exit(0)))
        if os.fork() == 0:
            os.setsid()
            if os.fork() == 0:
                os.open("notes/liveness", os.O_RDWR)
                open("notes/daemon-ready", "w").close()
                while True:
                    signal.pause()
            os._exit(0)
        open("notes/ready", "w").close()
        while True:
            signal.pause()
    """)


def _liveness(root: Path) -> int:
    """The host reader, opened once the daemon holds the writer."""
    _wait_for(root / "notes" / "daemon-ready")
    return os.open(root / "notes" / "liveness", os.O_RDONLY | os.O_NONBLOCK)


def _daemon_alive(reader: int) -> bool:
    try:
        return os.read(reader, 1) != b""
    except BlockingIOError:
        return True


@_START_PROCESS
@pytest.mark.parametrize("ignore_term", [False, True], ids=["sigterm", "sigterm-then-sigkill"])
def test_stop_tears_down_a_double_forked_daemon(workspace, ignore_term):
    relative = _daemon_script(workspace, ignore_term=ignore_term)
    payload = process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    _wait_for(workspace / "notes" / "ready")
    reader = _liveness(workspace)
    try:
        assert _daemon_alive(reader)
        stopped = process_runtime_manager.stop_process(payload["process_id"])
        assert stopped["cleanup_status"] == "stopped" and stopped["registry_removed"] is True
        assert (workspace / "notes" / "graceful").exists() is (not ignore_term)
        assert not _daemon_alive(reader), "the setsid daemon outlived the stop"
    finally:
        os.close(reader)


@_START_PROCESS
def test_start_process_outlives_its_short_lived_launching_thread(workspace, monkeypatch):
    """--die-with-parent is a thread-scoped PDEATHSIG (#1103 review).

    Tool calls run on short-lived worker threads; every sandbox must be
    forked by the long-lived launcher thread, survive the thread that asked
    for it, and end only when stopped (or with the backend).
    """
    import threading

    forked_on = []
    original_popen = process_tools_module.subprocess.Popen

    def recording_popen(*args, **kwargs):
        forked_on.append(threading.current_thread().name)
        return original_popen(*args, **kwargs)

    monkeypatch.setattr(process_tools_module.subprocess, "Popen", recording_popen)
    relative = _daemon_script(workspace, ignore_term=False)
    launched = {}
    worker = threading.Thread(target=lambda: launched.update(
        process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))))
    worker.start()
    worker.join()
    # The session's agent network anchor (#1130; with internet also pasta and the setup
    # helper), then the command: all on the launcher thread.
    # macOS (#1129) has no anchor: the Seatbelt leader alone.
    posture = process_tools_module._sandbox_posture()
    expected = 1 if posture.seatbelt else 4 if posture.egress == "pasta" else 2
    assert launched["process_id"] and forked_on == ["seraph-process-launcher"] * expected
    reader = _liveness(workspace)
    try:
        assert _daemon_alive(reader)
        listed = {item["process_id"]: item for item in process_runtime_manager.list_processes()}
        assert listed[launched["process_id"]]["status"] == "running"
        stopped = process_runtime_manager.stop_process(launched["process_id"])
        assert stopped["cleanup_status"] == "stopped"
        assert not _daemon_alive(reader)
    finally:
        os.close(reader)


# Liveness watchdog only (no decision rests on it): a stand-in backend imports the
# backend and runs the host probe (two bwrap runs and a probe anchor) before it is
# ready, which under the stress lane's CPU contention can exceed the default 30 s.
_STAND_IN_READY_WATCHDOG = 180.0

_BACKEND_STAND_IN = """
import json, os, signal, sys
from config.settings import settings
settings.workspace_dir = sys.argv[1]
from src.tools.process_tools import process_runtime_manager
process_runtime_manager.start_process(command="python3", args_json=json.dumps([sys.argv[2]]))
network = process_runtime_manager._networks[None]
with open(os.path.join(sys.argv[1], "notes", "anchor.json"), "w") as handle:
    json.dump({"anchor": network.anchor.pid}, handle)
os.write(int(sys.argv[3]), b"r")
signal.pause()
"""


@_BWRAP_ONLY
def test_sandboxes_die_with_a_killed_backend(workspace, spawned):
    """No sandbox outlives the backend, even one killed without a shutdown (#1138 relies on it).

    A stand-in backend process starts a background command, then is killed
    with SIGKILL: ``--die-with-parent`` (armed on the launcher thread) tears
    the sandbox down, so the daemon's writer goes away and the host reads EOF.
    """
    import select

    relative = _daemon_script(workspace, ignore_term=True)
    ready = spawned.ready_pipe()
    backend = spawned.popen(
        [sys.executable, "-c", _BACKEND_STAND_IN, str(workspace), relative, str(ready.child_fd)],
        ready=ready, cwd=str(Path(__file__).resolve().parents[1]),
    )
    ready.wait(watchdog_seconds=_STAND_IN_READY_WATCHDOG)
    reader = _liveness(workspace)
    # #1130: the agent network's anchor is forked on the same launcher thread.
    anchor = os.pidfd_open(json.loads((workspace / "notes" / "anchor.json").read_text())["anchor"])
    try:
        assert _daemon_alive(reader)
        backend.kill()
        backend.wait()
        os.set_blocking(reader, True)
        # Liveness watchdog only; the EOF itself is the synchronisation.
        readable, _, _ = select.select([reader], [], [], 30)
        assert readable and os.read(reader, 1) == b"", "a sandbox outlived its killed backend"
        readable, _, _ = select.select([anchor], [], [], 30)
        assert readable, "the agent network anchor outlived its killed backend"
    finally:
        os.close(reader)
        os.close(anchor)


_ANCHOR_STAND_IN = """
import json, os, signal, subprocess, sys
from config.settings import settings
settings.workspace_dir = sys.argv[1]
from src.tools import process_tools
manager = process_tools.process_runtime_manager
posture = process_tools._require_sandbox_posture()
network = process_tools._launcher.run(lambda: manager._agent_network(None, posture))
# Another process keeps the anchor's hold pipe open, so only the parent-death signal can end it.
holder = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"], pass_fds=[network.hold_fd])
with open(os.path.join(sys.argv[1], "anchor.json"), "w") as handle:
    json.dump({"anchor": network.anchor.pid, "holder": holder.pid}, handle)
os.write(int(sys.argv[2]), b"r")
signal.pause()
"""


@_BWRAP_ONLY
def test_the_anchor_dies_with_its_backend_even_while_its_pipe_stays_open(workspace, spawned):
    """A killed backend never leaves an anchor behind (#1130), even while another process keeps
    the anchor's hold pipe open: the parent-death signal ends it, not the pipe's EOF."""
    import select
    import signal as signals

    ready = spawned.ready_pipe()
    backend = spawned.popen([sys.executable, "-c", _ANCHOR_STAND_IN, str(workspace), str(ready.child_fd)],
                            ready=ready, cwd=str(Path(__file__).resolve().parents[1]))
    ready.wait(watchdog_seconds=_STAND_IN_READY_WATCHDOG)
    pids = json.loads((workspace / "anchor.json").read_text())
    anchor, holder = os.pidfd_open(pids["anchor"]), os.pidfd_open(pids["holder"])
    try:
        backend.kill()
        backend.wait()
        readable, _, _ = select.select([anchor], [], [], 30)  # liveness watchdog only
        assert readable, "the agent network anchor outlived its killed backend"
    finally:
        signals.pidfd_send_signal(holder, signals.SIGKILL)
        os.close(anchor)
        os.close(holder)


def test_timeout_tears_down_a_double_forked_daemon(workspace, monkeypatch):
    import threading

    relative = _daemon_script(workspace, ignore_term=True)
    # The run's deadline passes exactly when the test says so: once the
    # daemon holds its writer, the manager's clock jumps past the deadline.
    expired = threading.Event()
    real_clock = process_tools_module.time
    monkeypatch.setattr(process_tools_module, "time", SimpleNamespace(
        monotonic=lambda: real_clock.monotonic() + (10_000.0 if expired.is_set() else 0.0),
        sleep=real_clock.sleep,
    ))
    outcome = {}
    runner = threading.Thread(target=lambda: outcome.update(result=process_runtime_manager.run_command(
        command="python3", args_json=json.dumps([relative]), timeout_seconds=300)))
    runner.start()
    reader = None
    try:
        reader = _liveness(workspace)
        assert _daemon_alive(reader)
    finally:
        expired.set()
        runner.join()
    try:
        assert outcome["result"]["timed_out"] is True and outcome["result"]["cleanup_status"] == "stopped"
        assert not _daemon_alive(reader), "the setsid daemon outlived the timeout"
    finally:
        if reader is not None:
            os.close(reader)


@_BWRAP_ONLY
def test_stop_all_processes_reaps_children_before_a_workspace_swap(workspace):
    relative = _daemon_script(workspace, ignore_term=True)
    process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    reader = _liveness(workspace)
    from src.workspace import lifecycle

    network = process_runtime_manager._networks[None]
    try:
        with lifecycle._agent_processes_fenced(strict=True):
            assert process_runtime_manager.list_all_processes() == []
            assert not _daemon_alive(reader)
            # #1130: every agent network is stopped too, and none is created while blocked.
            assert process_runtime_manager._networks == {} and network.stopped
            assert network.anchor.returncode is not None
            with pytest.raises(ValueError, match="workspace maintenance is in progress"):
                run_command_raw("git", "--version")
    finally:
        os.close(reader)
    assert run_command_raw("git", "--version")["exit_code"] == 0


@_BWRAP_ONLY
def test_root_level_files_are_bound_by_inode_so_a_host_rename_leaves_the_old_file(workspace):
    os.mkfifo(workspace / "notes" / "go")
    relative = _script(workspace, "watch.py", """
        import os
        open("notes/watch-ready", "w").close()
        with open("notes/go") as gate:  # blocks until the host has replaced soul.md
            gate.read()
        with open("notes/seen.txt", "w") as handle:
            handle.write(open("soul.md").read())
        try:
            os.replace("notes/a.txt", "soul.md")
            handle_result = "renamed"
        except OSError as exc:
            handle_result = str(exc.errno)
        with open("notes/rename-result.tmp", "w") as handle:
            handle.write(handle_result)
        os.replace("notes/rename-result.tmp", "notes/rename-result")
    """)
    process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    _wait_for(workspace / "notes" / "watch-ready")
    replacement = workspace / "soul.md.new"
    replacement.write_text("replaced by seraph\n")
    os.replace(replacement, workspace / "soul.md")
    with open(workspace / "notes" / "go", "w") as gate:
        gate.write("go")
    _wait_for(workspace / "notes" / "rename-result")
    assert (workspace / "notes" / "seen.txt").read_text() == "soul\n"
    # A rename onto the fd-bound file is refused (read-only level, bind
    # mount busy, or cross-mount): the host file is never replaced from inside.
    assert (workspace / "notes" / "rename-result").read_text() in {
        str(errno.EROFS), str(errno.EBUSY), str(errno.EXDEV)}
    assert (workspace / "soul.md").read_text() == "replaced by seraph\n"
    assert process_isolation.STALE_INODE_NOTE in run_command.get_approval_context({"command": "git"})["approval_notes"]


# ----------------------------------------------------------- view safety


def test_synthetic_levels_are_exactly_the_reviewed_read_only_levels(tmp_path):
    """CI guard: a new protected declaration must not silently widen the read-only levels."""
    registry = canonical_workspace_registry(tmp_path)
    protected = [logical for logical, _access in registry.agent_protected_paths()]
    protected += list(process_tools_module._SANDBOX_DENIED_NAMES)
    assert process_isolation.synthetic_levels(protected) == {".", "artifacts", "artifacts/mail"}


def test_too_many_top_level_entries_block_the_launch(workspace):
    for index in range(process_isolation.MAX_LEVEL_CHILDREN + 1):
        (workspace / f"entry-{index:04d}").write_text("")
    with pytest.raises(ValueError, match="workspace_view_unsafe:too_many_entries"):
        run_command_raw("git", "--version")


@pytest.mark.parametrize(("target", "allowed"), [
    ("/etc/passwd", False), ("..", False), ("notes/../..", False), ("notes", True), ("notes/missing", True),
    (".vault-key", True),
])
def test_level_symlinks_are_recreated_only_inside_the_view(workspace, target, allowed):
    (workspace / "link").symlink_to(target)
    if allowed:
        assert run_command_raw("git", "--version")["exit_code"] == 0
    else:
        with pytest.raises(ValueError, match="workspace_view_unsafe:symlink_escapes_view:link"):
            run_command_raw("git", "--version")


def test_absolute_symlink_into_the_workspace_is_allowed(workspace):
    (workspace / "link").symlink_to(workspace / "notes")
    assert run_command_raw("git", "--version")["exit_code"] == 0


def test_synthetic_level_that_is_not_a_directory_blocks(workspace):
    shutil.rmtree(workspace / "artifacts")
    (workspace / "artifacts").write_text("not a directory")
    with pytest.raises(ValueError, match="synthetic_level_not_directory:artifacts"):
        run_command_raw("git", "--version")


def test_cwd_inside_denied_state_is_refused(workspace):
    with pytest.raises(ValueError, match="runtime-owned"):
        run_command_raw("git", "--version", cwd="artifacts/mail/private")


@_BWRAP_ONLY
def test_view_construction_never_follows_a_swapped_level(workspace, monkeypatch):
    """Every view operation resolves beneath one root fd and never through a symlink."""
    calls = []
    original = process_isolation.openat2

    def observe(dirfd, path, flags, resolve):
        if dirfd >= 0:  # AT_FDCWD is only the openat2 availability check
            calls.append((path, resolve))
        return original(dirfd, path, flags, resolve)

    monkeypatch.setattr(process_isolation, "openat2", observe)
    run_command_raw("git", "--version")
    assert calls
    assert all(resolve & process_isolation.RESOLVE_BENEATH and resolve & process_isolation.RESOLVE_NO_MAGICLINKS
               for _path, resolve in calls)


# ------------------------------------------------- posture and fail-closed


def _unavailable(reason: str):
    return process_isolation.ProcessIsolationPosture("unavailable", reason=reason)


@pytest.fixture
def any_host_workspace(tmp_path, monkeypatch, real_process_sandbox_gate):
    """A workspace for the blocked-path tests, which run on every host (macOS included)."""
    root = tmp_path.resolve()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    process_runtime_manager.reset_for_tests()
    yield root
    process_runtime_manager.reset_for_tests()


_LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="exercises the Linux probe past its platform check")


@pytest.mark.parametrize("reason", sorted(process_isolation.HOST_REASONS))
def test_unavailable_hosts_are_blocked_with_a_typed_reason_and_no_child(any_host_workspace, monkeypatch, reason):
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: _unavailable(reason))
    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(ValueError, match=f"^process_isolation_unavailable:{reason}"):
        run_command_raw("git", "--version")
    with pytest.raises(ValueError, match=f"^process_isolation_unavailable:{reason}"):
        process_runtime_manager.start_process(command="git", args_json='["--version"]')
    assert run_command(command="git", args_json='["--version"]').startswith(
        f"Error: process_isolation_unavailable:{reason}")
    assert run_command.get_approval_preflight_error({}).startswith(f"Error: process_isolation_unavailable:{reason}")


def test_blocked_host_returns_before_any_approval_is_created(async_db, any_host_workspace, monkeypatch):
    from unittest.mock import patch

    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
    from src.tools.approval import wrap_tools_with_forced_approval

    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: _unavailable("userns_denied"))
    tool = wrap_tools_with_forced_approval([run_command])[0]
    principal = TrustPrincipal(principal_id="operator:test", principal_type=PrincipalType.OPERATOR,
                               grants=(AuthorityGrant.CAPABILITY_EXECUTE,), session_id="s1")
    tokens = set_runtime_context("s1", "high_risk", trust_principal=principal)
    try:
        with patch.object(approval_repository, "get_or_create_pending") as pending:
            result = tool(command="git", args_json='["--version"]')
    finally:
        reset_runtime_context(tokens)
    pending.assert_not_called()
    assert result.startswith("Error: process_isolation_unavailable:userns_denied")


def test_approval_context_binds_the_posture_and_describes_the_view(workspace):
    context = run_command.get_approval_context({"command": "git", "args_json": '["status"]'})
    posture = process_tools_module._sandbox_posture()
    assert context["process_isolation_posture_sha256"] == posture.digest
    assert context["process_isolation_variant"] == "isolated"
    assert context["workspace_view"] == "os_enforced"
    assert context["workspace_view_read_only_levels"] == [".", "artifacts", "artifacts/mail"]
    assert context["host_paths_outside_workspace_visible"] is False
    assert any(note.startswith("Runtime-owned workspace state is unreadable (") for note in context["approval_notes"])


def test_posture_change_between_approval_and_launch_is_blocked(workspace, monkeypatch):
    token = capability_execution._APPROVED_CONTEXT.set({"process_isolation_posture_sha256": "0" * 64})
    try:
        with monkeypatch.context() as patched:
            patched.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
            with pytest.raises(ValueError, match="^process_isolation_posture_changed"):
                run_command_raw("git", "--version")
    finally:
        capability_execution._APPROVED_CONTEXT.reset(token)
    posture = process_tools_module._sandbox_posture()
    token = capability_execution._APPROVED_CONTEXT.set({"process_isolation_posture_sha256": posture.digest})
    try:
        assert run_command_raw("git", "--version")["exit_code"] == 0
    finally:
        capability_execution._APPROVED_CONTEXT.reset(token)


@_BWRAP_ONLY
def test_guard_mismatch_aborts_before_the_command_runs(workspace, monkeypatch):
    original = process_isolation.build_workspace_view

    def tampered(*args, **kwargs):
        view = original(*args, **kwargs)
        view.denied = (*view.denied, str(workspace / "notes" / "a.txt"))
        return view

    monkeypatch.setattr(process_isolation, "build_workspace_view", tampered)
    relative = _script(workspace, "marker.py", "open('notes/ran', 'w').close()\n")
    with pytest.raises(ValueError, match="workspace_view_mismatch:denied_readable:.*notes/a.txt"):
        run_command_raw("python3", relative)
    assert not (workspace / "notes" / "ran").exists()


@_BWRAP_ONLY
def test_sandbox_startup_failure_is_never_a_command_result(workspace, monkeypatch, tmp_path):
    fake = tmp_path / "bwrap"
    fake.write_text("#!/bin/sh\necho 'bwrap: Creating new namespace failed: Operation not permitted' >&2\nexit 1\n")
    fake.chmod(0o755)
    real = process_tools_module._sandbox_posture()
    broken = process_isolation.ProcessIsolationPosture(**{**real.__dict__, "bwrap_path": str(fake)})
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: broken)
    # #1130: bwrap failing at the agent network's anchor is an execution failure too.
    with pytest.raises(ValueError, match="^process_isolation_unavailable:agent_network_failed"):
        run_command_raw("git", "--version")
    assert process_runtime_manager._networks == {}
    # With the network already up (a background process keeps it), bwrap failing at the command itself.
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: real)
    idle = _script(workspace, "keep_network.py", "import signal\nsignal.pause()\n")
    kept = process_runtime_manager.start_process(command="python3", args_json=json.dumps([idle]))
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: broken)
    with pytest.raises(ValueError, match="^process_isolation_unavailable:sandbox_startup_failed"):
        run_command_raw("git", "--version")
    with pytest.raises(ValueError, match="^process_isolation_unavailable:sandbox_startup_failed"):
        process_runtime_manager.start_process(command="git", args_json='["--version"]')
    assert [item["process_id"] for item in process_runtime_manager.list_all_processes()] == [kept["process_id"]]


def _fake_bwrap(tmp_path: Path, stderr: str) -> Path:
    fake = tmp_path / "bin" / "bwrap"
    fake.parent.mkdir()
    (tmp_path / "bin" / "help.txt").write_text(" ".join(process_isolation.REQUIRED_BWRAP_FLAGS) + "\n")
    (tmp_path / "bin" / "stderr.txt").write_text(stderr + "\n")
    fake.write_text(f"#!/bin/sh\nif [ \"$1\" = --help ]; then cat {tmp_path}/bin/help.txt; exit 0; fi\n"
                    f"cat {tmp_path}/bin/stderr.txt >&2\nexit 1\n")
    fake.chmod(0o755)
    return fake


@_LINUX_ONLY
@pytest.mark.parametrize(("stderr", "reason"), [
    ("bwrap: setting up uid map: Permission denied", "userns_denied"),
    ("bwrap: No permissions to create new namespace", "userns_denied"),
    ("bwrap: something unexpected", "probe_failed"),
])
def test_probe_types_host_failures(tmp_path, monkeypatch, stderr, reason):
    fake = _fake_bwrap(tmp_path, stderr)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(process_isolation, "in_container", lambda: False)
    runtime = process_isolation.process_runtime({})
    posture = process_isolation.probe(runtime, use_cache=False)
    assert posture.isolated is False and posture.reason == reason


@pytest.mark.parametrize("signal_name", ["dockerenv", "containerenv", "env", "kubernetes", "cgroup_v1", "mountinfo"])
def test_container_detection_signals(tmp_path, signal_name):
    """cgroup v2 with a private namespace shows only 0::/, so other signals count."""
    root = tmp_path / "root"
    (root / "proc" / "1").mkdir(parents=True)
    (root / "proc" / "self").mkdir(parents=True)
    (root / "proc" / "1" / "cgroup").write_text("0::/\n")
    (root / "proc" / "self" / "mountinfo").write_text(
        "22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n")
    environ: dict = {}
    assert process_isolation.in_container(root=root, environ=environ) is False
    if signal_name == "dockerenv":
        (root / ".dockerenv").write_text("")
    elif signal_name == "containerenv":
        (root / "run").mkdir()
        (root / "run" / ".containerenv").write_text("")
    elif signal_name == "env":
        environ["container"] = "podman"
    elif signal_name == "kubernetes":
        environ["KUBERNETES_SERVICE_HOST"] = "10.0.0.1"
    elif signal_name == "cgroup_v1":
        (root / "proc" / "1" / "cgroup").write_text("12:pids:/docker/0123abcd\n")
    else:
        (root / "proc" / "self" / "mountinfo").write_text(
            "600 500 0:52 / / rw,relatime master:1 - overlay overlay "
            "rw,lowerdir=/var/lib/docker/overlay2/l/ABC,upperdir=/var/lib/docker/overlay2/x/diff\n")
    assert process_isolation.in_container(root=root, environ=environ) is True


@_LINUX_ONLY
def test_a_container_under_another_apparmor_profile_blocks_agent_commands_typed(monkeypatch, tmp_path):
    """#1135: docker-default denies every mount, so commands are blocked before any probe, typed."""
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(process_isolation, "in_container", lambda: True)
    monkeypatch.setattr(process_isolation, "apparmor_label", lambda: "docker-default")
    monkeypatch.setattr(process_isolation, "_run_probe", lambda *a, **k: pytest.fail("probed"))
    monkeypatch.setattr(process_tools_module, "_spawn_sandboxed", lambda *a, **k: pytest.fail("launched"))
    posture = process_isolation.probe(process_isolation.process_runtime({}), use_cache=False)
    assert posture.reason == "container_apparmor_profile_missing" and posture.in_container is True
    with pytest.raises(ValueError, match=r"^process_isolation_unavailable:container_apparmor_profile_missing .*"
                                         r"sudo deploy/apparmor/load\.sh"):
        process_runtime_manager.run_command(command="git", args_json='["--version"]')
    with pytest.raises(ValueError, match="^process_isolation_unavailable:container_apparmor_profile_missing"):
        process_runtime_manager.start_process(command="git", args_json='["--version"]')
    assert run_command(command="git", args_json='["--version"]').startswith(
        "Error: process_isolation_unavailable:container_apparmor_profile_missing")
    assert start_process.get_approval_preflight_error({}).startswith(
        "Error: process_isolation_unavailable:container_apparmor_profile_missing")
    # Argument validation and the other process tools keep working.
    with pytest.raises(ValueError, match="not allowed"):
        process_runtime_manager.run_command(command="curlx")
    assert process_runtime_manager.list_processes() == []


@_LINUX_ONLY
@pytest.mark.parametrize(("stderr", "reason"), [
    ("bwrap: No permissions to create new namespace", "container_sandbox_denied:userns_denied"),
    ("bwrap: Can't mount proc on /newroot/proc: Operation not permitted", "container_sandbox_denied:userns_denied"),
    ("bwrap: something unexpected", "container_sandbox_denied:probe_failed"),
    ("bwrap: Creating new namespace failed: No space left on device", "namespace_limit_reached"),
])
def test_a_container_without_the_shipped_options_gets_a_typed_container_reason(tmp_path, monkeypatch, stderr,
                                                                               reason):
    """#1135: a container is probed like a host; its denial names the Compose security options."""
    fake = _fake_bwrap(tmp_path, stderr)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(process_isolation, "in_container", lambda: True)
    monkeypatch.setattr(process_isolation, "apparmor_label", lambda: None)
    posture = process_isolation.probe(process_isolation.process_runtime({}), use_cache=False)
    assert posture.isolated is False and posture.reason == reason and posture.in_container is True
    if reason.startswith("container_sandbox_denied:"):
        assert "seccomp=deploy/seccomp/seraph-backend.json, systempaths=unconfined" in str(
            process_isolation.blocked(reason))
        assert process_isolation.host_report(posture)["code"] == f"process_isolation_unavailable:{reason}"


@pytest.mark.parametrize(("enabled", "files", "label", "blocks"), [
    ("Y", {}, None, False),
    ("Y", {"attr/apparmor/current": "docker-default (enforce)\n"}, "docker-default", True),
    ("Y", {"attr/current": "docker-default (enforce)\n"}, "docker-default", True),
    ("Y", {"attr/apparmor/current": "seraph-backend (enforce)\n"}, "seraph-backend", False),
    ("Y", {"attr/apparmor/current": "unconfined\n"}, "unconfined", False),
    ("Y", {"attr/apparmor/current": "containers-default-0.50.1 (enforce)\n"}, "containers-default-0.50.1", True),
    # An SELinux host: attr/current is an SELinux context, never an AppArmor profile.
    (None, {"attr/current": "system_u:system_r:container_t:s0:c1,c2\n"}, None, False),
    ("N", {"attr/current": "system_u:system_r:container_t:s0:c1,c2\n"}, None, False),
    # The AppArmor file answers even where the enabled flag cannot be read.
    (None, {"attr/apparmor/current": "docker-default (enforce)\n"}, "docker-default", True),
])
def test_apparmor_label_decides_only_known_confinement(tmp_path, enabled, files, label, blocks):
    if enabled is not None:
        flag = tmp_path / "sys" / "module" / "apparmor" / "parameters" / "enabled"
        flag.parent.mkdir(parents=True)
        flag.write_text(enabled + "\n")
    for name, text in files.items():
        path = tmp_path / "proc" / "self" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    assert process_isolation.apparmor_label(root=tmp_path) == label
    assert process_isolation.container_apparmor_blocks(label) is blocks


@_LINUX_ONLY
def test_probe_requires_every_flag_the_sandbox_uses(tmp_path, monkeypatch):
    fake = _fake_bwrap(tmp_path, "unused")
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(process_isolation, "bwrap_flags",
                        lambda _path: frozenset(process_isolation.REQUIRED_BWRAP_FLAGS) - {"--ro-bind-fd"})
    assert process_isolation.probe(process_isolation.process_runtime({}), use_cache=False).reason == "bwrap_unsupported"


def test_probe_reports_missing_bwrap_and_unsupported_platforms(monkeypatch):
    runtime = process_isolation.process_runtime({})
    monkeypatch.setattr(process_isolation, "in_container", lambda: False)
    monkeypatch.setattr(process_isolation, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(process_isolation.shutil, "which", lambda _name: None)
    assert process_isolation.probe(runtime, use_cache=False).reason == "bwrap_missing"
    monkeypatch.setattr(process_isolation, "sys", SimpleNamespace(platform="win32"))
    assert process_isolation.probe(runtime, use_cache=False).reason == "platform_unsupported"


@pytest.mark.parametrize("missing", [
    ("os.pidfd_open", "signal.pidfd_send_signal"), ("os.pidfd_open",), ("signal.pidfd_send_signal",), ("os.setns",),
])
def test_a_python_build_without_the_needed_functions_is_a_typed_block(any_host_workspace, monkeypatch, missing):
    """uv's managed Linux Python 3.12.8 has no memfd_create, pidfd_open or pidfd_send_signal: commands
    stay blocked, nothing is launched, and the reason and remedy reach the report, the tool and the preflight."""
    for module, name in ((os, "pidfd_open"), (signal, "pidfd_send_signal"), (os, "setns")):
        monkeypatch.setattr(module, name, lambda *_args: pytest.fail("launched"), raising=False)
    for name in missing:
        monkeypatch.delattr(os if name.startswith("os.") else signal, name.split(".")[1])
    monkeypatch.delattr(os, "memfd_create", raising=False)
    monkeypatch.setattr(process_isolation, "in_container", lambda: False)
    monkeypatch.setattr(process_isolation, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(process_isolation.shutil, "which", lambda _name: "/usr/bin/bwrap")
    monkeypatch.setattr(process_isolation, "bwrap_flags",
                        lambda _path: frozenset(process_isolation.REQUIRED_BWRAP_FLAGS))
    monkeypatch.setattr(process_isolation, "openat2_available", lambda: True)
    monkeypatch.setattr(process_isolation, "_run_probe", lambda *_a, **_k: pytest.fail("probed"))
    posture = process_isolation.probe(process_isolation.process_runtime({}, interpreter=sys.executable),
                                      use_cache=False)
    assert posture.isolated is False
    assert posture.reason == "python_build_unsupported:" + ",".join(missing)
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: posture)
    report = process_tools_module.process_sandbox_report()
    assert report["available"] is False and report["code"] == f"process_isolation_unavailable:{posture.reason}"
    assert "system or python.org Python 3.12" in report["remedy"]
    with pytest.raises(ValueError, match="^process_isolation_unavailable:python_build_unsupported.*python.org"):
        process_runtime_manager.run_command(command="git", args_json='["--version"]')
    assert "system or python.org Python 3.12" in run_command.get_approval_preflight_error({})


def test_probe_refuses_runtime_roots_that_expose_the_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(process_isolation, "in_container", lambda: False)
    monkeypatch.setattr(process_isolation, "sys", SimpleNamespace(platform="linux"))
    runtime = process_isolation.process_runtime({})
    posture = process_isolation.probe(runtime, forbidden_trees=[str(path) for path in runtime.read_only_paths[:1]],
                                      use_cache=False)
    assert posture.reason == "runtime_root_unsafe"


@_BWRAP_ONLY
def test_probe_is_isolated_on_a_capable_host():
    runtime = process_isolation.process_runtime({})
    posture = process_isolation.probe(runtime, hidden_paths=process_isolation.host_secret_paths(None), use_cache=False)
    if not posture.isolated:
        isolation_unavailable(posture.reason)
    assert posture.bwrap_sha256 and posture.probe_sha256 and len(posture.digest) == 64


def test_host_report_reports_and_never_blocks(any_host_workspace, monkeypatch):
    """The read the native preflight (#1138) and status use: a typed posture, never a refusal."""
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: _unavailable("userns_denied"))
    report = process_tools_module.process_sandbox_report()
    assert report["available"] is False and report["status"] == "process_isolation_unavailable:userns_denied"
    assert report["code"] == report["status"] and "bwrap-userns-restrict" in report["remedy"]

    def broken():
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(process_tools_module, "_sandbox_posture", broken)
    assert process_tools_module.process_sandbox_report()["status"] == "process_isolation_unavailable:probe_failed"
    isolated = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap")
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: isolated)
    assert process_tools_module.process_sandbox_report() == {
        "available": True, "status": "ready", "variant": "isolated", "platform": sys.platform,
        "in_container": False, "isolation": "bwrap_userns_workspace_view",
        "agent_network": {"status": "ready", "scope": "per_session", "egress": "none",
                          "egress_reason": "not_probed", "egress_code": "agent_egress_unavailable:not_probed",
                          "egress_remedy": "the sandbox probe did not check internet support.",
                          "egress_note": "Internet: off. Reason: this host's internet support for agent commands "
                                         "was not checked."}}
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: _unavailable("agent_network_unavailable"))
    report = process_tools_module.process_sandbox_report()
    assert report["agent_network"]["status"] == "process_isolation_unavailable:agent_network_unavailable"
    assert "user namespaces" in report["remedy"]


def test_hosts_without_a_sandbox_adapter_report_platform_unsupported(any_host_workspace, monkeypatch):
    """Windows blocks agent commands with ``platform_unsupported``; nothing is probed.

    Linux has bubblewrap and macOS the Seatbelt adapter (#1129); the platform
    is patched so the answer runs everywhere.
    """
    class _Windows:
        platform = "win32"

        def __getattr__(self, name):
            return getattr(sys, name)

    monkeypatch.setattr(process_tools_module, "sys", _Windows())
    monkeypatch.setattr(process_tools_module, "_sandbox_runtime", lambda: pytest.fail("probed"))
    report = process_tools_module.process_sandbox_report()
    assert report["status"] == "process_isolation_unavailable:platform_unsupported"
    with pytest.raises(ValueError, match="^process_isolation_unavailable:platform_unsupported"):
        process_runtime_manager.run_command(command="git", args_json='["--version"]')
    assert run_command.get_approval_preflight_error({}).startswith(
        "Error: process_isolation_unavailable:platform_unsupported")


@pytest.mark.parametrize("session_id", ["session-a", None], ids=["session", "unscoped"])
def test_approval_text_states_the_private_agent_network(any_host_workspace, monkeypatch, session_id):
    """#1130 (design §4): both tools say the same network lines, word for word; the notes that
    described the shared host network (localhost, abstract sockets, no-login authority) are gone."""
    from src.approval.runtime import reset_runtime_context, set_runtime_context

    isolated = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap")
    monkeypatch.setattr(process_tools_module, "_sandbox_posture", lambda: isolated)
    tokens = set_runtime_context(session_id, "high_risk")
    try:
        background = start_process.get_approval_context({"command": "python3"})
        foreground = run_command.get_approval_context({"command": "python3"})
    finally:
        reset_runtime_context(tokens)
    network_line = (
        "Network: this session's private network. Commands from this session can reach each other's servers on "
        "127.0.0.1. They cannot reach Seraph, other services on this computer, your desktop session or other "
        "sessions' network servers." if session_id else
        "Network: a private network shared by background tasks that have no session. Commands on it can reach "
        "each other's servers on 127.0.0.1. They cannot reach Seraph, other services on this computer, your "
        "desktop session or other sessions' network servers.")
    # The posture here has no probed egress; tests/test_agent_network_egress.py covers each reason.
    internet_line = "Internet: off. Reason: this host's internet support for agent commands was not checked."
    browser_line = "Servers it starts cannot be opened from your browser."
    assert background["approval_notes"][-3:] == [network_line, internet_line, browser_line]
    assert foreground["approval_notes"][-2:] == [network_line, internet_line]
    assert browser_line not in foreground["approval_notes"]
    for context in (background, foreground):
        assert context["agent_network_scope"] == ("session" if session_id else "unscoped")
        assert process_isolation.NOT_VISIBLE_NOTE in context["approval_notes"]
        text = " ".join(context["approval_notes"])
        for removed in ("shares the host network", "abstract Unix sockets", "No-login mode", "type into or read"):
            assert removed not in text
    for name in ("LOCALHOST_NOTE", "ABSTRACT_SOCKET_NOTE", "NO_LOGIN_NOTE"):
        assert not hasattr(process_isolation, name)
    assert not hasattr(process_tools_module, "_local_no_login_active")


def test_network_fields_are_part_of_the_posture_digest(monkeypatch):
    """#1130: the agent network's fields are bound into the posture hash, so changing any of
    them invalidates earlier approvals (``process_isolation_posture_changed`` at launch)."""
    posture = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap", bwrap_sha256="b",
                                                        probe_sha256="p")
    fields = posture.approval_fields()
    original = posture.network_fields()
    for name, value in original.items():
        assert fields[name] == value
    assert original["network_namespace"] == "session_agent_network" and original["host_loopback_reachable"] is False
    assert original["host_abstract_unix_sockets_reachable"] is False
    baseline = posture.digest
    for name, changed in [("network_namespace", "host_shared"), ("network_egress", "pasta"),
                          ("network_egress_reason", "pasta_missing"), ("host_loopback_reachable", True),
                          ("host_abstract_unix_sockets_reachable", True)]:
        monkeypatch.setattr(process_isolation.ProcessIsolationPosture, "network_fields",
                            lambda self, name=name, changed=changed: {**original, name: changed})
        assert posture.digest != baseline, name
        monkeypatch.undo()
        assert posture.digest == baseline


def test_a_seatbelt_posture_binds_its_own_claim_and_says_it_has_no_network():
    """#1129 (runs on every platform): the macOS posture names Seatbelt, not bwrap, and has no
    network in its digest; adding the mechanism left Linux postures as they were."""
    linux = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap", bwrap_sha256="b",
                                                      probe_sha256="p")
    assert not any("seatbelt" in str(value) or "sandbox_exec" in name or "listeners" in name
                   for name, value in linux.approval_fields().items())
    seatbelt = process_isolation.ProcessIsolationPosture("isolated", mechanism="seatbelt", sandbox_exec_sha256="s",
                                                         probe_sha256="p")
    fields = seatbelt.approval_fields()
    assert fields["process_isolation_claim"] == "seatbelt_workspace_view"
    assert fields["process_isolation_sandbox_exec_sha256"] == "s" and "process_isolation_bwrap_sha256" not in fields
    assert fields["network_egress"] == "none" and fields["network_listeners"] == "none"
    assert fields["host_loopback_reachable"] is False and fields["local_network_reachable"] is False
    assert seatbelt.digest != linux.digest
    assert seatbelt.internet_note == process_isolation.SEATBELT_INTERNET_NOTE
    notes = process_isolation.approval_lines("run_command", {"denied": 2}, seatbelt=True)
    assert notes[0] == "Runs in an OS sandbox (macOS Seatbelt)."
    assert process_isolation.SEATBELT_NETWORK_NOTE in notes and process_isolation.SEATBELT_MEMORY_NOTE in notes
    assert "but not read it" in process_isolation.SEATBELT_NOT_VISIBLE_NOTE
    assert "start_process" in process_isolation._REMEDIES["macos_listeners_not_supported"]


def test_startup_waits_on_the_guard_or_eof_never_on_a_clock():
    """#1399 review S1: the startup wait ends on the guard's line, on EOF (bwrap and the
    guard gone), or when the caller's own deadline/cancellation says so; nothing else."""
    def wait(writes: list[bytes], *, close: bool, interrupted=None):
        read_fd, write_fd = os.pipe()
        try:
            for chunk in writes:
                os.write(write_fd, chunk)
            if close:
                os.close(write_fd)
                write_fd = -1
            return process_isolation.await_startup(None, read_fd, interrupted=interrupted)
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)

    assert wait([b"o", b"k\n"], close=False) is None
    assert wait([b"mismatch:capabilities\n"], close=False) == "workspace_view_mismatch:capabilities"
    assert wait([b"bwrap: setting up uid map"], close=True) == "sandbox_startup_failed"
    assert wait([], close=True) == "sandbox_startup_failed"
    # A writer still holds the pipe and nothing was reported: only the caller's own
    # interruption (run_command's deadline or cancel_event) ends the wait.
    checks = []
    assert wait([], close=False, interrupted=lambda: checks.append(1) or len(checks) > 3) == (
        process_isolation.STARTUP_INTERRUPTED)
    assert len(checks) == 4
    assert wait([b"ok\n"], close=False, interrupted=lambda: False) is None


# ------------------------------------------------ agent network (#1130, ADR-039)

@contextmanager
def _session(session_id: str | None):
    from src.approval.runtime import reset_runtime_context, set_runtime_context

    tokens = set_runtime_context(session_id, "high_risk")
    try:
        yield
    finally:
        reset_runtime_context(tokens)


def _connect_script(targets: list) -> str:
    """Connect to each (kind, address); "connected" (plus what a server sent) or the errno name."""
    return f"""
import errno, json, os, socket, sys
def attempt(kind, address, read):
    client = socket.socket(socket.AF_UNIX if kind == "unix" else socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.connect(address if kind == "unix" else tuple(address))
        return "connected:" + (client.recv(64).decode() if read else "")
    except OSError as exc:
        return errno.errorcode.get(exc.errno, str(exc.errno))
    finally:
        client.close()
result = [attempt(kind, address, read) for kind, address, read in {targets!r}]
if len(sys.argv) > 1:
    with open(sys.argv[1] + ".tmp", "w") as handle:
        json.dump(result, handle)
    os.replace(sys.argv[1] + ".tmp", sys.argv[1])
else:
    print(json.dumps(result))
"""


def _run_connect(root: Path, name: str, targets: list) -> list:
    relative = _script(root, name, _connect_script(targets))
    result = process_runtime_manager.run_command(command="python3", args_json=json.dumps([relative]),
                                                 timeout_seconds=60)
    assert result["exit_code"] == 0, result
    return json.loads(result["stdout"])


def _start_connect(root: Path, name: str, targets: list) -> list:
    relative = _script(root, name, _connect_script(targets))
    output = f"notes/{name}.json"
    process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative, output]))
    _wait_for(root / output)
    return json.loads((root / output).read_text())


def _host_listeners(count: int) -> list[socket.socket]:
    listeners = []
    for _ in range(count):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listeners.append(listener)
    return listeners


def _readable_now(fd: int) -> bool:
    import select

    ready, _, _ = select.select([fd], [], [], 0)
    return bool(ready)


def _pending(listener: socket.socket) -> bool:
    """Whether a connection reached the host listener (a non-blocking check)."""
    import select

    ready, _, _ = select.select([listener], [], [], 0)
    return bool(ready)


@_BWRAP_ONLY
def test_neither_tool_reaches_a_host_abstract_socket(workspace):
    """#1130 test 1 (flips #1399's pinned residual): abstract Unix sockets belong to the network
    namespace; the agent network is not the host's, so a host listener standing in for X11
    (@/tmp/.X11-unix/X0) or D-Bus is unreachable from start_process and run_command."""
    import uuid

    name = f"\0seraph-test-{uuid.uuid4().hex}"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(name)
    listener.listen(4)
    try:
        with _session("session-abstract"):
            assert _start_connect(workspace, "abstract_bg.py", [("unix", name, False)]) == ["ECONNREFUSED"]
            assert _run_connect(workspace, "abstract_fg.py", [("unix", name, False)]) == ["ECONNREFUSED"]
        assert not _pending(listener)
    finally:
        listener.close()


@_BWRAP_ONLY
def test_neither_tool_reaches_host_loopback_services(workspace):
    """#1130 tests 2 and 3: host loopback listeners (one standing in for Seraph's API, which
    trusts 127.0.0.1, and another local service) are unreachable from both tools."""
    listeners = _host_listeners(2)
    targets = [("inet", list(listener.getsockname()), False) for listener in listeners]
    try:
        with _session("session-loopback"):
            assert _start_connect(workspace, "loopback_bg.py", targets) == ["ECONNREFUSED", "ECONNREFUSED"]
            assert _run_connect(workspace, "loopback_fg.py", targets) == ["ECONNREFUSED", "ECONNREFUSED"]
        assert not any(_pending(listener) for listener in listeners)
    finally:
        for listener in listeners:
            listener.close()


_SERVER = """
import os, socket, sys
server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.bind(("127.0.0.1", 0))
server.listen(8)
with open("notes/server-port.tmp", "w") as handle:
    handle.write(str(server.getsockname()[1]))
os.replace("notes/server-port.tmp", "notes/server-port")
while True:
    connection, _ = server.accept()
    connection.sendall(sys.argv[1].encode())
    connection.close()
"""


@_BWRAP_ONLY
def test_run_command_reaches_its_sessions_server_and_nothing_else_does(workspace):
    """#1130 tests 10, 6 and 8: the agent's run_command reaches its own start_process server on
    127.0.0.1; another session's run_command, an unscoped one and the host itself do not."""
    relative = _script(workspace, "server.py", _SERVER)
    with _session("session-a"):
        process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative, "hello-a"]))
    _wait_for(workspace / "notes" / "server-port")
    port = int((workspace / "notes" / "server-port").read_text())
    target = [("inet", ["127.0.0.1", port], True)]
    with _session("session-a"):
        assert _run_connect(workspace, "same_session.py", target) == ["connected:hello-a"]
    with _session("session-b"):
        assert _run_connect(workspace, "other_session.py", target) == ["ECONNREFUSED"]
    with _session(None):
        assert _run_connect(workspace, "unscoped.py", target) == ["ECONNREFUSED"]
    # The host: nothing listens on that port in its network, so it is even free to bind.
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(ConnectionRefusedError):
        client.connect(("127.0.0.1", port))
    client.close()
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", port))
    probe.close()
    # Only the session with a registered background process keeps a network (#1410 review S1).
    assert set(process_runtime_manager._networks) == {"session-a"}


@_BWRAP_ONLY
def test_a_sandboxed_command_cannot_change_the_agent_network(workspace):
    """#1130 test 7: the command's capabilities live in a child user namespace, so it cannot take
    a link down, set an address or make a namespace of its own."""
    result = _python(workspace, """
        import errno, fcntl, json, os, socket, struct
        def attempt(action):
            try:
                action()
                return "ok"
            except OSError as exc:
                return errno.errorcode.get(exc.errno, str(exc.errno))
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        link_down = lambda: fcntl.ioctl(probe, 0x8914, struct.pack("16sH", b"lo", 0))  # SIOCSIFFLAGS
        address = struct.pack("16sH2s4s8s", b"lo", socket.AF_INET, b"\\0\\0", socket.inet_aton("10.9.9.9"), b"")
        set_address = lambda: fcntl.ioctl(probe, 0x8916, address)  # SIOCSIFADDR
        new_network = lambda: os.unshare(os.CLONE_NEWNET)
        print(json.dumps([attempt(link_down), attempt(set_address), attempt(new_network)]))
    """)
    assert result["exit_code"] == 0, result
    assert json.loads(result["stdout"]) == ["EPERM", "EPERM", "EPERM"]


@_BWRAP_ONLY
def test_session_teardown_stops_its_agent_network_by_identity(workspace):
    """#1130 test 14: teardown stops the session's processes, then its anchor (reaped, and its
    namespace init proven gone through the held pidfd), and the receipt says so."""
    import select

    relative = _script(workspace, "idle.py", "import signal\nsignal.pause()\n")
    with _session("session-down"):
        process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    network = process_runtime_manager._networks["session-down"]
    init = os.dup(network.pidfd)  # the anchor's namespace init, held by identity
    assert network.alive() and not _readable_now(init)
    assert process_runtime_manager.stop_processes_for_session("session-down", fail_closed=True) == 1
    receipt = process_runtime_manager.last_session_cleanup_receipt
    assert receipt["agent_network"] == "stopped" and receipt["stopped"] == 1
    assert "session-down" not in process_runtime_manager._networks
    assert network.stopped and network.anchor.returncode is not None
    try:
        assert _readable_now(init), "the anchor's namespace init is still running"
    finally:
        os.close(init)
    # A session with no network reports none.
    assert process_runtime_manager.stop_processes_for_session("session-never") == 0
    assert process_runtime_manager.last_session_cleanup_receipt["agent_network"] == "none"


@_BWRAP_ONLY
def test_a_dead_anchor_is_rebuilt_only_when_nothing_runs_in_its_network(workspace):
    """#1130 test 16: a dead anchor is seen at the next launch. With nothing running in its
    network it is replaced silently; with a background process still running the launch is
    refused with agent_network_lost and that process is left alone."""
    # A registered background process that has already exited keeps the network
    # registered but runs nothing in it.
    quick = _script(workspace, "quick.py", "open('notes/quick-done', 'w').close()\n")
    done = process_runtime_manager.start_process(command="python3", args_json=json.dumps([quick]))
    _wait_for(workspace / "notes" / "quick-done")
    wait_until_blocking(lambda: process_runtime_manager.read_process_output(done["process_id"])["status"] == "exited",
                        what="the quick background process exiting")
    first = process_runtime_manager._networks[None]
    # Held open so the old namespace (and its inode number) cannot be freed and reused.
    first_netns = os.dup(first.netns_fd)
    first.anchor.kill()
    first.anchor.wait()
    try:
        idle = _script(workspace, "idle.py", "import signal\nsignal.pause()\n")
        payload = process_runtime_manager.start_process(command="python3", args_json=json.dumps([idle]))
        second = process_runtime_manager._networks[None]
        assert second is not first and first.stopped
        assert os.fstat(second.netns_fd).st_ino != os.fstat(first_netns).st_ino
    finally:
        os.close(first_netns)
    second.anchor.kill()
    second.anchor.wait()
    with pytest.raises(ValueError, match="^process_isolation_unavailable:agent_network_lost") as refused:
        run_command_raw("git", "--version")
    assert "stop this session's background processes" in str(refused.value)
    running = [item for item in process_runtime_manager.list_all_processes() if item["status"] == "running"]
    assert [item["process_id"] for item in running] == [payload["process_id"]]
    assert process_runtime_manager.stop_process(payload["process_id"], force=True)["stopped"] is True
    assert run_command_raw("git", "--version")["exit_code"] == 0
    assert process_runtime_manager._networks.get(None) is not second


@_BWRAP_ONLY
def test_a_sessions_network_is_released_once_nothing_uses_it(workspace, monkeypatch):
    """#1410 review S1: a network is not held for the backend's whole life. It is released when
    its last command ended and its session has no registered background process."""
    created = []
    real_create = process_isolation.AgentNetwork.create

    def recording_create(*args, **kwargs):
        created.append(real_create(*args, **kwargs))
        return created[-1]

    monkeypatch.setattr(process_isolation.AgentNetwork, "create", recording_create)
    with _session("session-idle"):
        assert run_command_raw("git", "--version")["exit_code"] == 0
    assert "session-idle" not in process_runtime_manager._networks
    assert created[0].stopped and created[0].anchor.returncode is not None
    relative = _script(workspace, "idle.py", "import signal\nsignal.pause()\n")
    with _session("session-idle"):
        payload = process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
        assert run_command_raw("git", "--version")["exit_code"] == 0
        # The registered background process keeps it across the command.
        assert process_runtime_manager._networks["session-idle"] is created[1]
        assert process_runtime_manager.stop_process(payload["process_id"], force=True)["stopped"] is True
    assert "session-idle" not in process_runtime_manager._networks and created[1].stopped


@_BWRAP_ONLY
@pytest.mark.parametrize("join", ["another_sessions_network", "no_join"])
def test_the_guard_refuses_a_launch_outside_its_bound_network(workspace, monkeypatch, join):
    """#1410 review S3: the guard is bound to its network's namespace inode at fork and checks
    /proc/self/ns/net itself, so a launch that joined another session's network, or none, is
    refused inside the sandbox before the command runs."""
    relative = _script(workspace, "idle.py", "import signal\nsignal.pause()\n")
    with _session("session-a"):
        process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    other = process_runtime_manager._networks["session-a"]
    # session-b's own network exists before the joins are tampered with (its creation runs
    # the setup helper through the same join, #1130 slice 2).
    with _session("session-b"):
        process_runtime_manager.start_process(command="python3", args_json=json.dumps([relative]))
    if join == "another_sessions_network":
        # The launch's join (and its passed fds) name session-a's namespaces; the guard
        # stays bound to session-b's own network.
        monkeypatch.setattr(process_isolation.AgentNetwork, "join_fds",
                            lambda self: (other.userns_fd, other.netns_fd))
    else:
        monkeypatch.setattr(process_isolation, "join_bootstrap_args", lambda network: [])
    marker = workspace / "notes" / "ran"
    with _session("session-b"):
        with pytest.raises(ValueError, match="^process_isolation_unavailable:agent_network_mismatch:netns"):
            _python(workspace, f"open({str(marker)!r}, 'w').close()")
    assert not marker.exists()


@_BWRAP_ONLY
def test_guard_refuses_a_network_weaker_than_built(workspace, monkeypatch):
    """The in-sandbox guard checks which interfaces are up; any other than the expected set
    stops the launch as agent_network_mismatch before the command runs."""
    marker = workspace / "notes" / "ran"
    monkeypatch.setattr(process_isolation, "AGENT_NETWORK_INTERFACES_UP", ("lo", "pasta0"))
    with pytest.raises(ValueError, match="^process_isolation_unavailable:agent_network_mismatch:interfaces_up:lo"):
        _python(workspace, f"open({str(marker)!r}, 'w').close()")
    assert not marker.exists()


@_LINUX_ONLY
def test_probe_reports_an_unavailable_agent_network(tmp_path, monkeypatch):
    """#1130 test 18: an anchor that cannot start, or a join that fails, is agent_network_unavailable;
    a failed join never continues in the host network."""
    runtime = process_isolation.process_runtime({})
    baseline = process_isolation.probe(runtime, use_cache=False)
    if not baseline.isolated:
        isolation_unavailable(baseline.reason)

    def anchor_fails(*args, **kwargs):
        raise process_isolation.AgentNetworkFailed("bwrap: No permissions to create new namespace")

    with monkeypatch.context() as patch:
        patch.setattr(process_isolation.AgentNetwork, "create", anchor_fails)
        assert process_isolation.probe(runtime, use_cache=False).reason == "agent_network_unavailable"
    with monkeypatch.context() as patch:
        # Descriptors that are not namespaces: setns fails in the bootstrap.
        patch.setattr(process_isolation, "join_bootstrap_args", lambda network: ["--join-netns", "98", "99"])
        assert process_isolation.probe(runtime, use_cache=False).reason == "agent_network_unavailable"


# Agent network decisions on every host: stand-in networks, the real manager and launcher thread.

class _FakeNetwork:
    def __init__(self, name: str, *, stop_status: str = "stopped"):
        self.name = name
        self.dead = False
        self.running_members = False
        self.stop_status = stop_status
        self.stop_threads: list[str] = []
        self.egress = "none"
        self.refreshed: list[tuple] = []
        # #1130 slice 3: the operator allow-list pasta was built with, and its restarts.
        self.allowlist = process_isolation.EMPTY_ALLOWLIST
        self.restarts: list = []

    def refresh_host_blocks(self, current, *, interrupted=None) -> bool:
        self.refreshed.append(tuple(current))
        return False

    def restart_pasta(self, posture, *, interrupted=None) -> None:
        self.restarts.append(posture.allowlist)
        self.allowlist = posture.allowlist

    def alive(self) -> bool:
        return not self.dead and not self.stop_threads

    def has_live_members(self) -> bool:
        return self.running_members

    def join_fds(self) -> tuple[int, int]:
        return (98, 99)

    def stop(self) -> str:
        import threading

        self.stop_threads.append(threading.current_thread().name)
        return self.stop_status


@pytest.fixture
def fake_networks(any_host_workspace, monkeypatch):
    """``AgentNetwork.create`` replaced by stand-ins; returns the list of created networks."""
    import threading

    created: list[_FakeNetwork] = []
    threads: list[str] = []

    def create(posture, runtime, *, scope, host_blocks=None, interrupted=None):
        threads.append(threading.current_thread().name)
        network = _FakeNetwork(f"{scope}-{len(created)}")
        created.append(network)
        return network

    monkeypatch.setattr(process_isolation.AgentNetwork, "create", create)
    monkeypatch.setattr(process_tools_module, "_sandbox_runtime", lambda: (None, {}))
    created_threads = SimpleNamespace(created=created, threads=threads)
    yield created_threads
    process_runtime_manager.reset_for_tests()


_POSTURE = process_isolation.ProcessIsolationPosture("isolated", bwrap_path="/usr/bin/bwrap")


def _network(key):
    return process_tools_module._launcher.run(lambda: process_runtime_manager._agent_network(key, _POSTURE))


def test_the_anchor_bootstrap_refuses_when_its_parent_is_already_gone():
    """The anchor's parent-death signal is armed before bwrap starts; a parent that died
    before that (the anchor was reparented) ends the launch instead of leaving an anchor
    that nothing would ever stop (#1130)."""
    bootstrap = Path(process_tools_module.__file__).with_name("process_limit_bootstrap.py")

    def launch(parent: int) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", "-S", "-B", str(bootstrap), "--parent-death-signal",
                               str(parent), "300", "1073741824", "64", "1048576", "--", sys.executable, "-c",
                               "print('started')"], capture_output=True, text=True)

    not_our_parent = launch(os.getpid() + 1 if os.getpid() + 1 != os.getppid() else os.getpid() + 2)
    assert not_our_parent.returncode == 125 and not_our_parent.stdout == ""
    assert "process_parent_death_signal_unavailable" in not_our_parent.stderr
    ours = launch(os.getpid())
    if sys.platform == "linux":
        assert ours.returncode == 0 and ours.stdout == "started\n", ours
    else:  # no prctl: refused, never started without the signal
        assert ours.returncode == 125 and "process_parent_death_signal_unavailable" in ours.stderr


def test_bootstrap_never_continues_when_the_network_join_fails(capsys):
    """A failed setns (here: descriptors that are not open) ends the launch with a typed line;
    the bootstrap never execs bwrap in the backend's network."""
    from src.tools import process_limit_bootstrap

    code = process_limit_bootstrap.main(["--sandbox-monitor", "--join-netns", "98", "99", "1", "1", "1", "1", "--",
                                         "/nonexistent-should-never-exec"])
    assert code == 125 and "process_network_join_failed" in capsys.readouterr().err
    code = process_limit_bootstrap.main(["--join-netns", "1", "1", "1", "1", "1", "1", "--", "true"])
    assert code == 125 and "process_limit_bootstrap_invalid" in capsys.readouterr().err


def test_a_network_is_created_once_per_session_on_the_launcher_thread(fake_networks):
    first = _network("session-a")
    assert _network("session-a") is first
    unscoped = _network(None)
    assert unscoped is not first and unscoped.name.startswith("unscoped")
    assert fake_networks.threads == ["seraph-process-launcher"] * 2
    assert set(process_runtime_manager._networks) == {"session-a", None}


def test_a_dead_network_is_rebuilt_or_refused_never_killed(fake_networks):
    """#1130 test 16 (decision): rebuilt when nothing runs in it; agent_network_lost otherwise."""
    first = _network("session-a")
    first.dead, first.running_members = True, True
    with pytest.raises(ValueError, match="^process_isolation_unavailable:agent_network_lost") as refused:
        _network("session-a")
    assert "stop this session's background processes" in str(refused.value)
    assert first.stop_threads == [] and process_runtime_manager._networks["session-a"] is first
    first.running_members = False
    second = _network("session-a")
    assert second is not first and first.stop_threads == ["seraph-process-launcher"]


def test_no_network_is_created_for_a_session_whose_teardown_began(fake_networks):
    assert process_runtime_manager.begin_session_cleanup("session-a")
    try:
        with pytest.raises(ValueError, match="session cleanup is in progress"):
            _network("session-a")
    finally:
        process_runtime_manager.end_session_cleanup("session-a")
    assert fake_networks.created == [] and "session-a" not in process_runtime_manager._networks


def test_a_failed_anchor_is_a_typed_execution_failure_that_clears_the_probe(any_host_workspace, monkeypatch):
    cleared = []

    def create(*args, **kwargs):
        raise process_isolation.AgentNetworkFailed("bwrap: setting up uid map: Permission denied")

    monkeypatch.setattr(process_isolation.AgentNetwork, "create", create)
    monkeypatch.setattr(process_tools_module, "_sandbox_runtime", lambda: (None, {}))
    monkeypatch.setattr(process_isolation, "clear_probe_cache", lambda: cleared.append(1))
    with pytest.raises(ValueError, match="^process_isolation_unavailable:agent_network_failed") as failed:
        _network("session-a")
    assert "setting up uid map" in str(failed.value) and cleared == [1]
    assert process_runtime_manager._networks == {}


@pytest.mark.parametrize("fail_closed", [True, False])
def test_an_unproven_network_stop_fails_a_fail_closed_session_delete(fake_networks, fail_closed):
    """#1130 test 14: the receipt carries agent_network; ``unknown`` fails a fail-closed delete."""
    network = _network("session-a")
    network.stop_status = "unknown"
    if fail_closed:
        with pytest.raises(process_tools_module.SessionProcessCleanupError) as error:
            process_runtime_manager.stop_processes_for_session("session-a", fail_closed=True)
        assert error.value.receipt["agent_network"] == "unknown"
    else:
        assert process_runtime_manager.stop_processes_for_session("session-a") == 0
        assert process_runtime_manager.last_session_cleanup_receipt["agent_network"] == "unknown"
    assert network.stop_threads == ["seraph-process-launcher"]
    assert "session-a" not in process_runtime_manager._networks


def test_fences_and_shutdown_stop_every_network(fake_networks):
    """#1130 test 15: stop_all_processes (restore, recovery, rollback, shutdown) stops every
    network; an unproven stop counts as unknown, which a strict restore refuses."""
    healthy, stuck = _network("session-a"), _network(None)
    stuck.stop_status = "unknown"
    with process_runtime_manager.launches_blocked():
        receipt = process_runtime_manager.stop_all_processes()
    assert receipt["agent_networks"] == 2 and receipt["agent_networks_unknown"] == 1 and receipt["unknown"] == 1
    assert healthy.stop_threads == stuck.stop_threads == ["seraph-process-launcher"]
    assert process_runtime_manager._networks == {}


def test_teardown_stops_a_network_created_by_a_launch_already_forking(fake_networks, monkeypatch):
    """Race (exact steps): a launch of the session is creating its network on the launcher thread
    when teardown begins. Teardown's network stop runs on that same thread, after the launch's
    job, so it stops the network that launch created instead of missing it."""
    import threading

    creating, release = threading.Event(), threading.Event()
    real_create = process_isolation.AgentNetwork.create

    def gated_create(posture, runtime, *, scope, **kwargs):
        creating.set()
        assert release.wait(60), "liveness watchdog: the test never released the launch"
        return real_create(posture, runtime, scope=scope, **kwargs)

    monkeypatch.setattr(process_isolation.AgentNetwork, "create", gated_create)
    launch = threading.Thread(target=lambda: _network("session-a"), daemon=True)
    launch.start()
    assert creating.wait(60), "liveness watchdog: the launch never reached network creation"
    teardown = threading.Thread(
        target=lambda: process_runtime_manager.stop_processes_for_session("session-a"), daemon=True)
    teardown.start()
    # The exact step: teardown has queued its network stop behind the launch's job (or, if
    # the stop did not go through the launcher thread, it already finished and missed it).
    queue = process_tools_module._launcher._queue
    wait_until_blocking(lambda: not queue.empty() or not teardown.is_alive(),
                        what="teardown queueing its network stop")
    release.set()
    launch.join(60)
    teardown.join(60)
    assert not launch.is_alive() and not teardown.is_alive()
    [network] = fake_networks.created
    assert network.stop_threads == ["seraph-process-launcher"], "teardown missed the network a launch created"
    assert "session-a" not in process_runtime_manager._networks
    assert process_runtime_manager.last_session_cleanup_receipt["agent_network"] == "stopped"


def test_an_idle_network_is_released_on_the_launcher_thread_and_kept_while_used(fake_networks):
    """#1410 review S1 (decision): kept while a command of it runs or the session has a
    registered background process; otherwise stopped on the launcher thread, honestly."""
    network = _network("session-a")
    network.running_members = True
    assert process_runtime_manager._release_idle_network("session-a") == "kept"
    network.running_members = False
    registered = SimpleNamespace(owner_session_id="session-a")
    process_runtime_manager._processes["registered"] = registered
    try:
        assert process_runtime_manager._release_idle_network("session-a") == "kept"
    finally:
        del process_runtime_manager._processes["registered"]
    assert network.stop_threads == []
    assert process_runtime_manager._release_idle_network("session-a") == "stopped"
    assert network.stop_threads == ["seraph-process-launcher"]
    assert "session-a" not in process_runtime_manager._networks
    assert process_runtime_manager._release_idle_network("session-a") == "none"
    unproven = _network(None)
    unproven.stop_status = "unknown"
    assert process_runtime_manager._release_idle_network(None) == "unknown"


def test_a_launch_racing_a_release_gets_a_fresh_network(fake_networks, monkeypatch):
    """Race (exact steps): a release has found the network idle and has not yet taken it when a
    launch of the same session arrives. The release runs on the launcher thread, so the launch
    waits for it and then creates a fresh network; it never forks into the released one."""
    import threading

    idle = _network("session-a")
    checked, release_gate = threading.Event(), threading.Event()

    def gated_idle_check() -> bool:
        checked.set()
        assert release_gate.wait(60), "liveness watchdog: the test never released the check"
        return False

    idle.has_live_members = gated_idle_check
    outcome = {}
    releaser = threading.Thread(
        target=lambda: outcome.update(release=process_runtime_manager._release_idle_network("session-a")),
        daemon=True)
    releaser.start()
    assert checked.wait(60), "liveness watchdog: the release never reached its idle check"
    launcher = threading.Thread(target=lambda: outcome.update(launch=_network("session-a")), daemon=True)
    launcher.start()
    # The exact step: the launch is queued behind the release (or, if the release did not run
    # on the launcher thread, the launch already ran during the release's window).
    queue = process_tools_module._launcher._queue
    wait_until_blocking(lambda: not queue.empty() or not launcher.is_alive(), what="the launch queueing")
    release_gate.set()
    releaser.join(60)
    launcher.join(60)
    assert not releaser.is_alive() and not launcher.is_alive()
    assert outcome["release"] == "stopped" and idle.stop_threads == ["seraph-process-launcher"]
    assert outcome["launch"] is not idle, "a launch used the network a release was taking"
    assert process_runtime_manager._networks["session-a"] is outcome["launch"]


@pytest.mark.skipif(not hasattr(os, "waitid") or not hasattr(os, "WNOWAIT"), reason="needs waitid(WNOWAIT)")
def test_member_checks_never_reap_a_leader_from_its_owner(spawned):
    """#1410 review S2: exited members are dropped on each launch, but the check never reaps:
    the leader's owner still collects its real exit status."""
    child = spawned.popen([sys.executable, "-c", "raise SystemExit(7)"])
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # blocks until it exited; does not reap
    assert process_isolation.member_running(child) is False
    assert child.returncode is None
    assert child.wait() == 7, "the member check reaped the leader behind its owner's back"
    running = spawned.popen([sys.executable, "-c", "import signal; signal.pause()"])
    network = process_isolation.AgentNetwork.__new__(process_isolation.AgentNetwork)
    network.members = [child, running]
    assert network.has_live_members() is True and network.members == [running]
    running.kill()
    running.wait()
    assert network.has_live_members() is False and network.members == []


def test_each_fork_prunes_exited_members(monkeypatch):
    """#1410 review S2: the member list holds only running commands, pruned at every fork."""
    pruned = []
    network = SimpleNamespace(members=["exited"], netns_inode=1, join_fds=lambda: (98, 99),
                              has_live_members=lambda: pruned.append(1) or network.members.clear())
    monkeypatch.setattr(process_tools_module.process_sandbox, "join_bootstrap_args", lambda net: [])
    monkeypatch.setattr(process_tools_module.process_sandbox, "bind_guard_network", lambda argv, inode: argv)
    monkeypatch.setattr(process_tools_module.subprocess, "Popen", lambda argv, **kwargs: "forked")
    argv = ["python", "-I", "-S", "-B", "/x/process_limit_bootstrap.py", "--sandbox-monitor", "1"]
    assert process_tools_module._fork_into_network(argv, network, [], {}) == "forked"
    assert pruned == [1] and network.members == ["forked"]


def test_a_guard_spec_must_be_bound_to_a_network_at_fork():
    """#1410 review S3: a joined launch's guard spec starts unbound and is bound once, to an int."""
    spec = {"netns_inode": process_isolation.NETNS_UNBOUND}
    argv = ["bwrap", "-c", process_isolation.GUARD_SOURCE, json.dumps(spec), "target"]
    bound = process_isolation.bind_guard_network(argv, 4026531840)
    assert json.loads(bound[3])["netns_inode"] == 4026531840 and bound[4] == "target"
    with pytest.raises(ValueError):
        process_isolation.bind_guard_network(bound, 4026531841)
    assert 'os.stat("/proc/self/ns/net").st_ino' in process_isolation.GUARD_SOURCE


def test_namespace_exhaustion_is_not_reported_as_a_denial():
    """#1410 review N4: ENOSPC (the user-namespace limit) gets its own reason, so it is diagnosable."""
    classify = process_isolation.classify_startup_failure
    assert classify("bwrap: Creating new namespace failed: No space left on device") == "namespace_limit_reached"
    assert classify("bwrap: Creating new namespace failed: Operation not permitted") == "userns_denied"
    assert classify("bwrap: No permissions to create new namespace, likely because ...") == "userns_denied"
    assert "max_user_namespaces" in process_isolation.blocked("namespace_limit_reached").args[0]


def test_a_failed_anchor_is_stopped_before_its_diagnostic_is_read(tmp_path):
    """#1410 review N1: an anchor whose report lacked a field may still run; it is killed before
    the wait, so the launcher thread never waits on a live anchor."""
    calls = []

    class Anchor:
        returncode = None

        def poll(self):
            return self.returncode

        def kill(self):
            calls.append("kill")
            self.returncode = -9

        def wait(self):
            assert self.returncode is not None, "waited on a live anchor"
            calls.append("wait")
            return self.returncode

    stderr = tmp_path / "stderr"
    stderr.write_text("bwrap: something\n")
    fd = os.open(stderr, os.O_RDONLY)
    try:
        assert process_isolation._anchor_diagnostic(Anchor(), fd) == "bwrap: something"
    finally:
        os.close(fd)
    assert calls == ["kill", "wait"]


@pytest.mark.parametrize(("platform", "container", "label", "expected"), [
    ("darwin", False, None, ("INFO", "run_command runs in the Seatbelt sandbox")),
    ("win32", False, None, ("WARNING", "process_isolation_unavailable:platform_unsupported")),
    ("linux", True, "docker-default", ("WARNING", "container_apparmor_profile_missing")),
    ("linux", True, "seraph-backend", None),
    ("linux", True, "unconfined", None),
    ("linux", True, None, None),
    ("linux", False, None, None),
])
def test_startup_log_names_each_hosts_agent_command_posture(monkeypatch, caplog, platform, container, label,
                                                            expected):
    """The merged startup log keeps both sandboxes apart: Seatbelt on macOS (#1129), the container
    AppArmor block only under a foreign profile (#1135), and silence where the probe decides."""
    import src.runtime_plugins.application as app_module  # the startup helpers moved here from src.app (#1211)

    monkeypatch.setattr(process_isolation, "in_container", lambda: container)
    monkeypatch.setattr(process_isolation, "apparmor_label", lambda: label)
    monkeypatch.setattr(app_module.sys, "platform", platform)
    with caplog.at_level(logging.INFO, logger=app_module.__name__):
        app_module._log_agent_command_host()
    records = [(record.levelname, record.getMessage()) for record in caplog.records
               if record.name == app_module.__name__]
    if expected is None:
        assert records == []
    else:
        assert len(records) == 1 and records[0][0] == expected[0] and expected[1] in records[0][1]

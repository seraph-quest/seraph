"""Docker deployment of the agent command sandbox (#1135).

Offline checks of the Compose files, the image, the shipped seccomp and
AppArmor profiles, the ownership migration and the container preflight. The
image build and the in-container probe run in CI's ``container-process-sandbox``
job (``scripts/check_container_process_sandbox.py``), which starts the real
container.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import container_ownership  # noqa: E402
import production_preflight  # noqa: E402

PROFILE = REPO / "deploy" / "seccomp" / "seraph-backend.json"
APPARMOR = REPO / "deploy" / "apparmor" / "seraph-backend"
BASE_PROFILE = REPO / "deploy" / "seccomp" / "docker-default.json"
EXPECTED_SECURITY_OPT = [
    "seccomp=./deploy/seccomp/seraph-backend.json",
    "systempaths=unconfined",
    "no-new-privileges:true",
]
CLONE_NEWCGROUP = 0x02000000
CLONE_NEWTIME = 0x80
DOCKER_DEFAULT_NAMESPACE_MASK = 2114060288
WRITABLE = {"dev": ["/app/data", "/app/logs"],
            "prod": ["/app/data", "/app/workspace-lifecycle", "/app/logs"]}


def _script():
    sys.path.insert(0, str(REPO / "scripts"))
    try:
        import check_container_process_sandbox as script
    finally:
        sys.path.remove(str(REPO / "scripts"))
    return script


@pytest.mark.parametrize("name", ["dev", "prod"])
def test_compose_backend_uses_the_shipped_profiles_and_drops_all_capabilities(name):
    services = yaml.safe_load((REPO / f"docker-compose.{name}.yaml").read_text())["services"]
    backend = services[f"backend-{name}"]
    assert backend["security_opt"] == EXPECTED_SECURITY_OPT
    assert backend["cap_drop"] == ["ALL"]
    assert "cap_add" not in backend and not backend.get("privileged") and "user" not in backend
    assert (REPO / backend["security_opt"][0].split("=", 1)[1]).resolve() == PROFILE
    # The AppArmor profile is an override, added only once it is loaded:
    # referencing an unloaded profile would stop the container starting.
    override = yaml.safe_load((REPO / f"docker-compose.{name}.apparmor.yaml").read_text())
    assert override == {"services": {f"backend-{name}": {"security_opt": ["apparmor=seraph-backend"]}}}


def _target(volume: str) -> str:
    """A short-syntax volume's container path (the source may hold ``${VAR:-default}``)."""
    parts = volume.rsplit(":", 2) if volume.endswith((":ro", ":rw")) else volume.rsplit(":", 1)
    return parts[1] if not volume.endswith(":ro") else "read-only:" + parts[1]


@pytest.mark.parametrize("name", ["dev", "prod"])
def test_the_ownership_service_runs_first_on_every_writable_mount_with_only_chown(name):
    services = yaml.safe_load((REPO / f"docker-compose.{name}.yaml").read_text())["services"]
    backend, ownership = services[f"backend-{name}"], services[f"backend-{name}-ownership"]
    assert backend["depends_on"][f"backend-{name}-ownership"] == {"condition": "service_completed_successfully"}
    assert ownership["build"] == backend["build"]
    assert ownership["user"] == "0:0" and ownership["network_mode"] == "none" and ownership["restart"] == "no"
    assert ownership["cap_drop"] == ["ALL"] and ownership["cap_add"] == ["CHOWN", "DAC_READ_SEARCH"]
    assert ownership["security_opt"] == ["no-new-privileges:true"]
    # Standard library only, so the image's own Python, not the runtime user's .venv.
    assert ownership["command"] == ["/usr/local/bin/python3", "-I", "-B", "container_ownership.py", *WRITABLE[name]]
    # Exactly the backend's writable state mounts, from the same sources.
    writable = [volume for volume in backend["volumes"] if _target(volume) in WRITABLE[name]]
    assert sorted(ownership["volumes"]) == sorted(writable)
    assert [_target(volume) for volume in ownership["volumes"]] == WRITABLE[name]


def test_manage_adds_the_apparmor_override_only_when_the_profile_is_loaded():
    manage = (REPO / "manage.sh").read_text()
    gate = manage[manage.index("APPARMOR_OVERRIDE="):manage.index('echo "          Running command')]
    # Only the Docker Compose path reaches the gate: local and host have exited.
    assert manage.index('if [ "$COMMAND" = "host" ]') < manage.index("APPARMOR_OVERRIDE=")
    assert manage.index('if [ "$COMMAND" = "local" ]; then\n    LOCAL_SUB') < manage.index("APPARMOR_OVERRIDE=")
    assert "docker-compose.$ENV.apparmor.yaml" in gate
    assert "/sys/module/apparmor/parameters/enabled" in gate
    assert "/sys/kernel/security/apparmor/policy/profiles/seraph-backend.*" in gate
    assert 'COMPOSE_FILES+=(-f "$APPARMOR_OVERRIDE")' in gate
    assert "container_apparmor_profile_missing" in gate and "deploy/apparmor/load.sh" in gate


def test_check_script_uses_the_production_compose_files():
    script = _script()
    assert script.COMPOSE == REPO / "docker-compose.prod.yaml"
    assert script.APPARMOR_OVERRIDE == REPO / "docker-compose.prod.apparmor.yaml"
    assert script.SERVICE == "backend-prod" and script.OWNERSHIP == "backend-prod-ownership"
    # The in-container escape tests must run the real sandbox: no silent skips.
    source = (REPO / "scripts" / "check_container_process_sandbox.py").read_text()
    assert '"SERAPH_REQUIRE_REPO_ISOLATION_TESTS=1"' in source
    assert script.ALLOWED_ESCAPE_SKIPS == ("uv and npm are both required for this parity check",
                                           "the non-Linux platform answer")


def test_image_runs_as_the_fixed_non_root_user_with_bubblewrap():
    dockerfile = (BACKEND / "Dockerfile").read_text()
    final = dockerfile[dockerfile.index("FROM ghcr.io/astral-sh/uv"):]
    assert re.search(r"^RUN apt install .*\bbubblewrap\b", final, re.M)
    assert "--uid 10001 --gid 10001" in final and "--gid 10001 seraph" in final
    assert re.findall(r"^USER (\S+)$", final, re.M) == ["10001:10001"]
    # No later instruction runs as root, and the runtime command follows.
    after_user = final[final.index("USER 10001:10001"):]
    assert not re.search(r"^(RUN|COPY|ADD) ", after_user, re.M) and re.search(r"^CMD ", after_user, re.M)
    assert "ENV SERAPH_CONTAINER_IMAGE=backend" in after_user
    assert final.index("ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright") < final.index("playwright install chromium")
    assert "RUN uv sync --frozen && chown -R 10001:10001 /app/.venv\n" in final
    assert re.search(r"mkdir -p /app/data /app/logs /app/workspace-lifecycle \\\n"
                     r" +&& chown 10001:10001 /app/data /app/logs /app/workspace-lifecycle\n", final)
    assert container_ownership.RUNTIME_UID == container_ownership.RUNTIME_GID == 10001


def test_shipped_profile_is_exactly_the_vendored_base_plus_the_seraph_rules():
    base = json.loads(BASE_PROFILE.read_text())
    profile = json.loads(PROFILE.read_text())
    seraph = [rule for rule in profile["syscalls"] if str(rule.get("comment", "")).startswith("seraph #")]
    assert {key: value for key, value in profile.items() if key != "syscalls"} == {
        key: value for key, value in base.items() if key != "syscalls"}
    assert profile["syscalls"] == base["syscalls"] + seraph
    assert not any(str(rule.get("comment", "")).startswith("seraph") for rule in base["syscalls"])


def _rules():
    profile = json.loads(PROFILE.read_text())
    seraph = [rule for rule in profile["syscalls"] if str(rule.get("comment", "")).startswith("seraph #")]
    base = [rule for rule in profile["syscalls"] if rule not in seraph]
    return profile, base, seraph


def test_seccomp_profile_is_dockers_default_plus_exactly_the_bwrap_rules():
    profile, base, seraph = _rules()
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO" and profile["defaultErrnoRet"] == 1
    assert sorted(name for rule in seraph for name in rule["names"]) == [
        "clone", "clone", "mount", "pivot_root", "setns", "setns", "umount2", "unshare"]
    # setns only with an explicit user or network namespace type (the agent network join).
    assert sorted((rule["args"] for rule in seraph if rule["names"] == ["setns"]), key=lambda args: args[0]["value"]) == [
        [{"index": 1, "value": 0x10000000, "valueTwo": 0, "op": "SCMP_CMP_EQ"}],
        [{"index": 1, "value": 0x40000000, "valueTwo": 0, "op": "SCMP_CMP_EQ"}]]
    clone = [rule for rule in seraph if rule["names"] == ["clone"]]
    assert {rule["args"][0]["index"] for rule in clone} == {0, 1}
    for rule in clone:
        assert rule["args"][0] | {"index": 0} == {"index": 0, "value": CLONE_NEWCGROUP, "valueTwo": 0,
                                                  "op": "SCMP_CMP_MASKED_EQ"}
    unshare = next(rule for rule in seraph if rule["names"] == ["unshare"])
    assert unshare["args"] == [{"index": 0, "value": CLONE_NEWCGROUP | CLONE_NEWTIME, "valueTwo": 0,
                                "op": "SCMP_CMP_MASKED_EQ"}]
    assert not any("includes" in rule and "caps" in rule["includes"] for rule in seraph)
    # Docker's own namespace rules are kept: clone without namespaces for
    # everyone, clone3 -> ENOSYS so glibc falls back to the filtered clone.
    assert any(rule["names"] == ["clone"] and rule.get("args", [{}])[0].get("value") == DOCKER_DEFAULT_NAMESPACE_MASK
               for rule in base)
    clone3 = next(rule for rule in base if rule["names"] == ["clone3"])
    assert clone3["action"] == "SCMP_ACT_ERRNO" and clone3["errnoRet"] == 38


def test_seccomp_profile_grants_nothing_broader_than_the_bwrap_needs():
    _profile, base, seraph = _rules()
    unconditional = {name for rule in base + seraph if rule["action"] == "SCMP_ACT_ALLOW"
                     and "caps" not in rule.get("includes", {}) and not rule.get("args")
                     for name in rule["names"]}
    for name in ("setns", "bpf", "open_tree", "move_mount", "fsopen", "fsmount", "fsconfig", "fspick",
                 "mount_setattr", "keyctl", "add_key", "request_key", "init_module", "finit_module", "kexec_load",
                 "reboot", "swapon", "chroot", "sethostname", "setdomainname", "clone", "clone3", "unshare",
                 "perf_event_open", "open_by_handle_at", "quotactl"):
        assert name not in unconditional, name
    assert unconditional & {"mount", "umount2", "pivot_root"} == {"mount", "umount2", "pivot_root"}


def test_seccomp_comparison_reports_a_rule_docker_does_not_grant(tmp_path):
    """The comparison CI runs against moby's file (--compare-seccomp) reports any narrower upstream."""
    script = _script()
    assert script.compare_seccomp(BASE_PROFILE) == []
    narrowed = json.loads(BASE_PROFILE.read_text())
    narrowed["syscalls"][0]["names"] = [name for name in narrowed["syscalls"][0]["names"] if name != "read"]
    (tmp_path / "narrow.json").write_text(json.dumps(narrowed))
    assert any("'read'" in problem for problem in script.compare_seccomp(tmp_path / "narrow.json"))


def _run_load_script(tmp_path: Path, version: str, uid: str = "0") -> tuple[subprocess.CompletedProcess, Path]:
    """deploy/apparmor/load.sh against a stub parser and id, installing into a scratch directory."""
    stubs, target = tmp_path / "bin", tmp_path / "apparmor.d"
    stubs.mkdir()
    target.mkdir(exist_ok=True)
    (stubs / "apparmor_parser").write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "--version" ]; then echo "AppArmor parser version {version}"; exit 0; fi\n'
        f'echo "$@" >> "{tmp_path}/parser-calls"\n'
        f'if [ "$1" = "-Q" ] && grep -q BROKEN "$3"; then exit 1; fi\n')
    (stubs / "id").write_text(f"#!/bin/sh\necho {uid}\n")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    completed = subprocess.run(["sh", str(REPO / "deploy" / "apparmor" / "load.sh")], capture_output=True, text=True,
                               env={"PATH": f"{stubs}:/usr/bin:/bin", "SERAPH_APPARMOR_DIR": str(target),
                                    "TMPDIR": str(tmp_path)})
    return completed, target


@pytest.mark.parametrize(("version", "keeps_userns"), [("4.0.1", True), ("3.0.4", False)])
def test_apparmor_load_script_installs_the_profile_and_drops_userns_only_for_apparmor_3(tmp_path, version,
                                                                                       keeps_userns):
    completed, target = _run_load_script(tmp_path, version)
    assert completed.returncode == 0, completed.stderr
    installed = (target / "seraph-backend").read_text().splitlines()
    shipped = APPARMOR.read_text().splitlines()
    # Installed under the AppArmor directory, so the boot-time service loads it again.
    assert installed == (shipped if keeps_userns else [line for line in shipped if line != "  userns,"])
    assert shipped.count("  userns,") == 1
    check, install = (tmp_path / "parser-calls").read_text().splitlines()
    # Compiled from a scratch copy before anything is installed, then loaded from the installed file.
    assert check.startswith("-Q -K ") and not check.endswith("/seraph-backend")
    assert install == f"-r -W {target / 'seraph-backend'}"
    assert os.access(REPO / "deploy" / "apparmor" / "load.sh", os.X_OK)


def test_apparmor_load_script_installs_nothing_that_does_not_compile(tmp_path, monkeypatch):
    broken = tmp_path / "repo" / "deploy" / "apparmor"
    broken.mkdir(parents=True)
    (broken / "load.sh").write_text((REPO / "deploy" / "apparmor" / "load.sh").read_text())
    (broken / "seraph-backend").write_text(APPARMOR.read_text() + "BROKEN\n")
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path / "repo")
    (tmp_path / "apparmor.d").mkdir()
    (tmp_path / "apparmor.d" / "seraph-backend").write_text("previously installed\n")
    completed, target = _run_load_script(tmp_path, "4.0.1")
    assert completed.returncode != 0
    assert (target / "seraph-backend").read_text() == "previously installed\n"
    assert not [name for name in os.listdir(tmp_path) if name.startswith("tmp.")]  # the scratch copy is gone
    assert (tmp_path / "parser-calls").read_text().splitlines()[0].startswith("-Q -K ")


def test_apparmor_load_script_refuses_without_root(tmp_path):
    completed, target = _run_load_script(tmp_path, "4.0.1", uid="1000")
    assert completed.returncode == 1 and "run as root" in completed.stderr
    assert not (target / "seraph-backend").exists() and not (tmp_path / "parser-calls").exists()


def test_apparmor_profile_is_docker_default_with_only_the_bwrap_relaxations():
    text = APPARMOR.read_text()
    rules = [line.split("#", 1)[0].strip() for line in text.splitlines()]
    rules = [rule for rule in rules if rule]
    assert "profile seraph-backend flags=(attach_disconnected,mediate_deleted) {" in rules
    assert {"userns,", "mount,", "pivot_root,", "umount,"} <= set(rules)
    assert not any(rule.startswith("deny mount") for rule in rules)
    for kept in ("deny @{PROC}/sysrq-trigger rwklx,", "deny @{PROC}/kcore rwklx,",
                 "deny /sys/kernel/security/** rwklx,", "deny /sys/firmware/** rwklx,"):
        assert kept in rules
    # Only user/max_user_namespaces is excepted from docker-default's /proc/sys write denial.
    assert "deny @{PROC}/sys/user/max_{cgroup,fanotify,inotify,ipc,mnt,net,pid,time,uts}_* w," in rules
    assert "deny @{PROC}/sys/{abi,crypto,debug,dev,fs,net,sunrpc,vm}/** w," in rules


def test_apparmor_profile_compiles_where_the_parser_is_available():
    parser = Path("/usr/sbin/apparmor_parser")
    if not parser.exists() or not Path("/etc/apparmor.d/abstractions/base").exists():
        pytest.skip("apparmor_parser is not installed on this host")
    completed = subprocess.run([str(parser), "-Q", "-K", "-I", "/etc/apparmor.d", str(APPARMOR)],
                               capture_output=True, text=True)
    if "userns" in completed.stderr and completed.returncode != 0:
        # AppArmor 3: compile what load.sh installs there, the profile without `userns,`.
        without = "\n".join(line for line in APPARMOR.read_text().splitlines() if line != "  userns,") + "\n"
        completed = subprocess.run([str(parser), "-Q", "-K", "-I", "/etc/apparmor.d"], input=without,
                                   capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


def _tree(root: Path) -> None:
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "a.txt").write_text("a")
    (root / ".vault-key").write_text("k")
    (root / "link").symlink_to("/etc/hostname")


def test_ownership_migration_lchowns_every_foreign_entry_and_never_follows_a_symlink(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _tree(root)
    calls = []

    def chown(path, uid, gid, *, dir_fd=None, follow_symlinks=True):
        # Resolve what the call names now, through the directory fd it was given.
        if dir_fd is None:
            # A directory is changed through its own opened, checked fd.
            assert isinstance(path, int)
            where = next(d for d in (root, root / "notes") if os.path.samestat(os.fstat(path), d.stat()))
        else:
            parent = next(d for d in (root, root / "notes") if os.path.samestat(os.fstat(dir_fd), d.stat()))
            where = parent / path
        calls.append((os.path.relpath(where, root), uid, gid, dir_fd is None, follow_symlinks))

    monkeypatch.setattr(container_ownership.os, "chown", chown)
    receipt = container_ownership.migrate(root, uid=os.getuid() + 1, gid=os.getgid())
    assert receipt["status"] == "ready" and receipt["entries"] == 5 and receipt["changed"] == 5
    assert sorted(path for path, *_ in calls) == [".", ".vault-key", "link", "notes", "notes/a.txt"]
    assert {(uid, gid) for _path, uid, gid, _by_fd, _follow in calls} == {(os.getuid() + 1, os.getgid())}
    # By name, a link is never followed (an fd is the directory itself).
    assert {follow for _path, _uid, _gid, by_fd, follow in calls if not by_fd} == {False}
    # Directories go through their own fd; every other entry through its open parent.
    assert sorted(path for path, _uid, _gid, by_fd, _follow in calls if by_fd) == [".", "notes"]
    assert sorted(entry.split(" ")[0] for entry in receipt["changed_sample"]) == [
        ".", ".vault-key", "link", "notes", "notes/a.txt"]


def test_ownership_migration_changes_nothing_already_owned_and_dry_run_only_counts(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _tree(root)
    monkeypatch.setattr(container_ownership.os, "chown", lambda *a, **k: pytest.fail("changed"))
    owned = container_ownership.migrate(root, uid=os.getuid(), gid=os.getgid())
    assert owned["status"] == "ready" and owned["changed"] == 0 and owned["entries"] == 5
    counted = container_ownership.migrate(root, uid=os.getuid() + 1, gid=os.getgid(), dry_run=True)
    assert counted["status"] == "ready" and counted["changed"] == 5


def test_ownership_migration_refuses_a_symlinked_or_missing_root_and_reports_failures(tmp_path, monkeypatch, capsys):
    real = tmp_path / "real"
    _tree(real)
    (tmp_path / "alias").symlink_to(real)
    assert container_ownership.migrate(tmp_path / "alias")["status"] == "invalid"
    assert container_ownership.migrate(tmp_path / "missing")["status"] == "invalid"

    def refuse(path, *_args, **_kwargs):
        raise PermissionError(path)

    monkeypatch.setattr(container_ownership.os, "chown", refuse)
    failed = container_ownership.migrate(real, uid=os.getuid() + 1, gid=os.getgid())
    assert failed["status"] == "invalid" and failed["failed_count"] == 5 and failed["changed"] == 0
    assert "notes/a.txt: PermissionError" in failed["failed"]
    # The CLI exits 1 so Compose never starts the backend into write failures.
    assert container_ownership.main([str(real)]) == 1
    printed = json.loads(capsys.readouterr().out)
    assert printed["schema"] == "seraph.container-ownership.v1" and printed["status"] == "invalid"
    assert container_ownership.main([]) == 64


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_ownership_migration_never_changes_a_directory_it_could_not_open(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _tree(root)
    locked = root / "notes" / "locked"
    locked.mkdir()
    locked.chmod(0)
    changed = []
    monkeypatch.setattr(container_ownership.os, "chown", lambda target, *a, **k: changed.append(target))
    try:
        receipt = container_ownership.migrate(root, uid=os.getuid() + 1, gid=os.getgid())
    finally:
        locked.chmod(0o700)
    assert receipt["status"] == "invalid" and receipt["failed"] == ["notes/locked: PermissionError"]
    assert receipt["entries"] == 5 and receipt["changed"] == 5 and "locked" not in changed


def test_ownership_migration_refuses_a_directory_that_changed_while_being_opened(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _tree(root)
    real_stat = container_ownership.os.stat

    def stat(path, *args, **kwargs):
        metadata = real_stat(path, *args, **kwargs)
        if path == "notes" and kwargs.get("dir_fd") is not None:
            # What was found under that name is not what gets opened.
            return os.stat_result((metadata.st_mode, metadata.st_ino + 1, *tuple(metadata)[2:]))
        return metadata

    changed = []
    monkeypatch.setattr(container_ownership.os, "stat", stat)
    monkeypatch.setattr(container_ownership.os, "chown", lambda target, *a, **k: changed.append(target))
    receipt = container_ownership.migrate(root, uid=os.getuid() + 1, gid=os.getgid())
    assert receipt["status"] == "invalid" and receipt["failed"] == ["notes: changed during walk"]
    assert receipt["entries"] == 3 and "notes" not in changed and "a.txt" not in changed


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="counts open fds through /proc")
def test_ownership_migration_holds_one_fd_per_level_not_per_directory(tmp_path):
    """A wide tree under a low open-file limit (a container's default is 1024) still migrates."""
    import resource

    root = tmp_path / "data"
    for index in range(200):
        (root / f"d{index:03}" / "inner").mkdir(parents=True)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (len(os.listdir("/proc/self/fd")) + 16, hard))
    try:
        receipt = container_ownership.migrate(root, uid=os.getuid() + 1, gid=os.getgid(), dry_run=True)
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert receipt["status"] == "ready", receipt["failed"]
    assert receipt["entries"] == 401 and receipt["changed"] == 401


def test_ownership_migration_never_enters_a_directory_twice(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _tree(root)
    real_stat = container_ownership.os.stat
    loop_target = real_stat(root)

    def stat(path, *args, **kwargs):
        # "notes" reports the root's identity, as a bind mount of an ancestor would.
        if path == "notes" and kwargs.get("dir_fd") is not None:
            return loop_target
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(container_ownership.os, "stat", stat)
    receipt = container_ownership.migrate(root, uid=os.getuid(), gid=os.getgid(), dry_run=True)
    assert receipt["status"] == "invalid" and receipt["failed"] == ["notes: already walked"]
    assert receipt["entries"] == 3  # the repeated directory is neither changed nor entered


def test_ownership_migration_does_not_enter_another_filesystem(tmp_path, monkeypatch):
    root = tmp_path / "data"
    _tree(root)
    real_stat = container_ownership.os.stat

    def stat(path, *args, **kwargs):
        metadata = real_stat(path, *args, **kwargs)
        if path == "notes" and kwargs.get("dir_fd") is not None:
            return os.stat_result((metadata.st_mode, metadata.st_ino, metadata.st_dev + 1, *tuple(metadata)[3:]))
        return metadata

    monkeypatch.setattr(container_ownership.os, "stat", stat)
    receipt = container_ownership.migrate(root, uid=os.getuid(), gid=os.getgid(), dry_run=True)
    assert receipt["other_filesystems"] == ["notes"] and receipt["entries"] == 3


def _container_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    workspace, lifecycle, logs = tmp_path / "data", tmp_path / "lifecycle", tmp_path / "logs"
    for path in (workspace, lifecycle, logs):
        path.mkdir(parents=True)
    return {"WORKSPACE_DIR": str(workspace), "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(lifecycle),
            "LLM_LOG_DIR": str(logs), "SERAPH_AUTH_REQUIRED": "false", **extra}


def _checks(report):
    return {check["name"]: check for check in report["core"]["checks"]}


def _report(report):
    return lambda: report


def _as_runtime_user(monkeypatch) -> None:
    """The report's ownership check runs as a non-root runtime user, also when the suite runs as root."""
    check = production_preflight._container_ownership_check
    monkeypatch.setattr(production_preflight, "_container_ownership_check",
                        lambda values, *, uid=None: check(values, uid=_runtime_uid(values) if uid is None else uid))


def test_container_preflight_reports_a_blocked_sandbox_without_refusing(tmp_path, monkeypatch):
    blocked = {"available": False, "code": "process_isolation_unavailable:container_apparmor_profile_missing",
               "remedy": "load the seraph-backend profile"}
    monkeypatch.setattr(production_preflight, "_container_sandbox_report", _report(blocked))
    _as_runtime_user(monkeypatch)
    report = production_preflight.build_preflight_report(_container_env(tmp_path, SERAPH_CONTAINER_IMAGE="backend"))
    checks = _checks(report)
    assert checks["process_sandbox"]["status"] == "degraded"
    assert checks["process_sandbox"]["detail"].startswith(
        "process_isolation_unavailable:container_apparmor_profile_missing: agent command tools are blocked")
    assert checks["container_ownership"]["status"] == "ready"
    assert report["core"]["status"] != "invalid"
    isolated = {"available": True, "agent_network": {"egress": "none", "egress_reason": "pasta_missing"}}
    monkeypatch.setattr(production_preflight, "_container_sandbox_report", _report(isolated))
    checks = _checks(production_preflight.build_preflight_report(
        _container_env(tmp_path / "again", SERAPH_CONTAINER_IMAGE="backend")))
    assert checks["process_sandbox"]["status"] == "ready"


def test_container_preflight_refuses_a_mount_the_runtime_user_does_not_own(tmp_path, monkeypatch):
    env = _container_env(tmp_path, SERAPH_CONTAINER_IMAGE="backend")
    monkeypatch.setattr(production_preflight, "_container_sandbox_report",
                        _report({"available": True, "agent_network": {}}))
    real = container_ownership.migrate
    lifecycle = Path(env["SERAPH_WORKSPACE_LIFECYCLE_PATH"])
    (lifecycle / "receipt.json").write_text("{}")

    def migrate(path, *, uid, gid, dry_run=False):
        # The lifecycle directory as the earlier root image left it.
        assert dry_run is True
        return real(path, uid=uid + 1 if Path(path) == lifecycle else uid, gid=gid, dry_run=True)

    monkeypatch.setattr(container_ownership, "migrate", migrate)
    _as_runtime_user(monkeypatch)
    report = production_preflight.build_preflight_report(env)
    check = _checks(report)["container_ownership"]
    assert check["status"] == "invalid" and report["core"]["status"] == "invalid"
    assert check["detail"].startswith(f"container_ownership_mismatch: {lifecycle}: 2 entries not owned by")
    assert "run --rm backend-prod-ownership" in check["detail"]
    # Root needs no migration.
    assert production_preflight._container_ownership_check(env, uid=0).status == "ready"


def _runtime_uid(env: dict[str, str]) -> int:
    """A non-root uid that owns the test's mount directories (uid 0 makes the check return ready at once).

    As root only the mount directories themselves are handed to 10001: a test
    that puts files in a mount gets those files counted as foreign-owned.
    Assumes new files take the process's gid (no setgid directories).
    """
    if os.getuid() != 0:
        return os.getuid()
    for key in ("WORKSPACE_DIR", "SERAPH_WORKSPACE_LIFECYCLE_PATH", "LLM_LOG_DIR"):
        path = env.get(key, "")
        if "\0" not in path and os.path.isdir(path) and not os.path.islink(path):
            os.chown(path, 10001, os.getgid())
    return 10001


def test_container_preflight_names_why_a_mount_cannot_be_checked(tmp_path):
    env = _container_env(tmp_path)
    logs = Path(env["LLM_LOG_DIR"])
    logs.rmdir()
    logs.symlink_to(tmp_path / "elsewhere", target_is_directory=True)  # dangling, refused by migrate
    check = production_preflight._container_ownership_check(env, uid=_runtime_uid(env))
    assert check.status == "invalid"
    assert f"{logs}: not a directory (symlinks are refused); fix:" in check.detail
    assert "failed:" not in check.detail


def test_container_preflight_refuses_a_mount_under_a_file_as_any_user(tmp_path):
    """ENOTDIR is not absence either; unlike EACCES this runs as root too."""
    env = _container_env(tmp_path)
    (tmp_path / "afile").write_text("x")
    logs = tmp_path / "afile" / "logs"
    env["LLM_LOG_DIR"] = str(logs)
    check = production_preflight._container_ownership_check(env, uid=_runtime_uid(env))
    assert check.status == "invalid"
    assert f"{logs}: unreadable: NotADirectoryError; fix:" in check.detail


def test_container_preflight_refuses_a_path_with_a_nul_byte(tmp_path):
    env = _container_env(tmp_path)
    env["LLM_LOG_DIR"] = str(tmp_path / "logs") + "\0x"
    check = production_preflight._container_ownership_check(env, uid=_runtime_uid(env))
    assert check.status == "invalid" and "not a valid path" in check.detail


def test_container_preflight_skips_only_a_missing_mount(tmp_path):
    env = _container_env(tmp_path)
    Path(env["LLM_LOG_DIR"]).rmdir()
    assert production_preflight._container_ownership_check(env, uid=_runtime_uid(env)).status == "ready"


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 directory")
def test_container_preflight_refuses_a_mount_behind_an_unsearchable_parent(tmp_path):
    """EACCES is not absence: the check fails closed with the reason instead of skipping the mount."""
    env = _container_env(tmp_path)
    parent = tmp_path / "locked"
    logs = parent / "logs"
    logs.mkdir(parents=True)
    env["LLM_LOG_DIR"] = str(logs)
    parent.chmod(0)
    try:
        check = production_preflight._container_ownership_check(env, uid=os.getuid())
    finally:
        parent.chmod(0o700)
    assert check.status == "invalid"
    assert f"{logs}: unreadable: PermissionError; fix:" in check.detail


def test_preflight_outside_the_backend_image_neither_probes_nor_walks(tmp_path, monkeypatch):
    monkeypatch.setattr(production_preflight, "_container_sandbox_report", lambda: pytest.fail("probed"))
    monkeypatch.setattr(container_ownership, "migrate", lambda *a, **k: pytest.fail("walked"))
    report = production_preflight.build_preflight_report(_container_env(tmp_path))
    assert not {"process_sandbox", "container_ownership"} & set(_checks(report))


def test_a_failed_container_sandbox_report_is_degraded_never_invalid(tmp_path, monkeypatch):
    def fail():
        raise RuntimeError("sandbox report exited 1")

    monkeypatch.setattr(production_preflight, "_container_sandbox_report", fail)
    _as_runtime_user(monkeypatch)
    report = production_preflight.build_preflight_report(_container_env(tmp_path, SERAPH_CONTAINER_IMAGE="backend"))
    check = _checks(report)["process_sandbox"]
    assert check["status"] == "degraded" and check["detail"].startswith(
        "process_isolation_unavailable:probe_failed (RuntimeError)")
    assert report["core"]["status"] != "invalid"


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
    import logging

    import src.app as app_module
    import src.execution.process_isolation as isolation

    monkeypatch.setattr(isolation, "in_container", lambda: container)
    monkeypatch.setattr(isolation, "apparmor_label", lambda: label)
    monkeypatch.setattr(app_module.sys, "platform", platform)
    with caplog.at_level(logging.INFO, logger="src.app"):
        app_module._log_agent_command_host()
    records = [(record.levelname, record.getMessage()) for record in caplog.records if record.name == "src.app"]
    if expected is None:
        assert records == []
    else:
        assert len(records) == 1 and records[0][0] == expected[0] and expected[1] in records[0][1]

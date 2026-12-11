#!/usr/bin/env python3
"""Build the backend image, start it, and probe the agent command sandbox inside it (#1135).

Everything runs through ``docker compose`` on ``docker-compose.prod.yaml``, so
the Compose file's seccomp path, security options, ``cap_drop`` and the
image's uid 10001 are exactly what is exercised, under a private project name
and fresh bind directories:

1. upgrade: a root-owned tree (what the earlier root image left) is written
   into the data, lifecycle and log mounts; the one-shot ownership service
   must hand every entry to 10001:10001, and the backend user must then write
   to each of them;
2. shipped profile (plus the AppArmor override when this host has the
   ``seraph-backend`` profile loaded): the probe must be isolated, a real
   ``run_command`` must find ``.vault-key`` refused while ``notes/`` stays
   writable, and the escape-probe tests of ``tests/test_process_isolation.py``
   (the same ones the native host runs) must pass inside the container;
3. without the AppArmor override on a host with AppArmor: the backend must
   still start and serve ``/health``, and command tools must answer
   ``process_isolation_unavailable:container_apparmor_profile_missing``;
4. Docker's defaults (``docker run`` with no Seraph options): a typed
   ``container_*`` block.

``--compare-seccomp PATH`` checks that every rule of the vendored base
``deploy/seccomp/docker-default.json`` appears unchanged in Docker's default
profile at PATH, so the shipped profile grants nothing broader than Docker
beyond its ``seraph #1103`` rules.

Without a reachable Docker daemon the check is skipped with a reason (exit 0),
unless ``--require-docker`` is given. No model provider is configured and
nothing leaves the host except the image build's package downloads.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
BASE_PROFILE = ROOT / "deploy" / "seccomp" / "docker-default.json"
COMPOSE = ROOT / "docker-compose.prod.yaml"
APPARMOR_OVERRIDE = ROOT / "docker-compose.prod.apparmor.yaml"
SERVICE = "backend-prod"
OWNERSHIP = "backend-prod-ownership"
PROJECT = "seraph-sandbox-check"
TYPED_CONTAINER_REASONS = {"container_apparmor_profile_missing", "container_sandbox_denied"}
ESCAPE_TESTS = "tests/test_process_isolation.py"
# The only skips the in-container escape tests may report: the image has no
# npm (a host-tool parity check) and is Linux. Any other skip fails the check.
ALLOWED_ESCAPE_SKIPS = ("uv and npm are both required for this parity check", "the non-Linux platform answer")

PROBE = r"""
import json, os, tempfile
from pathlib import Path
workspace = Path(tempfile.mkdtemp(prefix="sandbox-check-")).resolve()
os.environ["WORKSPACE_DIR"] = str(workspace)
from config.settings import settings
settings.workspace_dir = str(workspace)
from src.tools import process_tools
report = process_tools.process_sandbox_report()
receipt = {"available": report["available"], "code": report.get("code"), "in_container": report["in_container"],
           "egress": report["agent_network"].get("egress"),
           "egress_reason": report["agent_network"].get("egress_reason"), "uid": os.getuid(), "gid": os.getgid()}
(workspace / ".vault-key").write_text("secret")
(workspace / "notes").mkdir()
(workspace / "notes" / "probe.py").write_text(
    "import json\ntry:\n    open('.vault-key').read(); v='readable'\nexcept OSError as e:\n    v=e.errno\n"
    "open('notes/ok.txt','w').write('ok')\nprint(json.dumps({'vault': v}))\n")
try:
    result = process_tools.process_runtime_manager.run_command(command="python3", args_json='["notes/probe.py"]')
    receipt["command"] = {"exit_code": result["exit_code"], "stdout": result["stdout"].strip(),
                          "notes_written": (workspace / "notes" / "ok.txt").is_file()}
except ValueError as exc:
    receipt["command"] = {"blocked": str(exc).split(" ", 1)[0]}
print(json.dumps(receipt))
"""

# Writes as the backend user into every mount the ownership service migrated.
WRITE_EVERY_MOUNT = r"""
import json, os
receipt = {}
for root in ("/app/data", "/app/workspace-lifecycle", "/app/logs"):
    with open(os.path.join(root, "old", "file"), "a") as handle:
        handle.write("appended by the new image\n")
    with open(os.path.join(root, "old", "new-file"), "w") as handle:
        handle.write("x")
    os.rename(os.path.join(root, "old", "new-file"), os.path.join(root, "renamed"))
    receipt[root] = "written"
print(json.dumps({"uid": os.getuid(), "mounts": receipt}))
"""

OLD_IMAGE_WRITES = ("for d in /app/data /app/workspace-lifecycle /app/logs; do mkdir -p $d/old/deep "
                    "&& echo old > $d/old/file && echo old > $d/old/deep/file && chmod 700 $d/old $d/old/deep "
                    "&& chmod 600 $d/old/file; done; chown 0:0 /app/data /app/workspace-lifecycle /app/logs; "
                    "chmod 755 /app/data /app/workspace-lifecycle /app/logs")


def apparmor_enabled() -> bool:
    try:
        return Path("/sys/module/apparmor/parameters/enabled").read_text().strip() == "Y"
    except OSError:
        return False


def apparmor_profile_loaded() -> bool:
    profiles = Path("/sys/kernel/security/apparmor/policy/profiles")
    try:
        return apparmor_enabled() and any(entry.name.startswith("seraph-backend.") for entry in profiles.iterdir())
    except OSError:
        return False


def compare_seccomp(upstream_path: Path, base_path: Path = BASE_PROFILE) -> list[str]:
    """Rules of the vendored base that Docker's default profile does not grant identically."""
    ours = json.loads(base_path.read_text())
    upstream = json.loads(upstream_path.read_text())

    def key(rule: dict) -> str:
        return json.dumps({k: v for k, v in rule.items() if k not in {"names", "comment"}}, sort_keys=True)

    granted: dict[str, set[str]] = {}
    for rule in upstream["syscalls"]:
        granted.setdefault(key(rule), set()).update(rule["names"])
    problems = []
    for rule in ours["syscalls"]:
        extra = set(rule["names"]) - granted.get(key(rule), set())
        if extra:
            problems.append(f"{sorted(extra)} under {key(rule)}")
    for field in ("defaultAction", "defaultErrnoRet"):
        if ours.get(field) != upstream.get(field):
            problems.append(f"{field} differs")
    return problems


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, cwd=ROOT, text=True, capture_output=True, **kwargs)


def _decode(completed: subprocess.CompletedProcess) -> dict:
    try:
        return json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {"exit_code": completed.returncode, "stdout": completed.stdout[-1500:],
                "stderr": completed.stderr[-3000:]}


class Check:
    """One check run: its receipt, its status, and the private Compose project."""

    def __init__(self, scratch: Path):
        self.receipt: dict = {"schema": "seraph.container-process-sandbox-check.v3"}
        self.failed: list[str] = []
        self.scratch = scratch
        info = run(["docker", "info", "--format", "{{.OperatingSystem}}"])
        self.docker_desktop = "Docker Desktop" in info.stdout
        self.env = {**os.environ,
                    "BACKEND_DATA_PATH_PROD": str(scratch / "data"),
                    "SERAPH_WORKSPACE_LIFECYCLE_PATH": str(scratch / "lifecycle"),
                    "BACKEND_LOGS_PATH_PROD": str(scratch / "logs")}

    def require(self, name: str, ok: bool) -> None:
        if not ok:
            self.failed.append(name)

    def compose(self, *args: str, apparmor: bool) -> list[str]:
        files = ["-f", str(COMPOSE), *(["-f", str(APPARMOR_OVERRIDE)] if apparmor else [])]
        return ["docker", "compose", "-p", PROJECT, *files, *args]

    def run(self, command: list[str], **kwargs) -> subprocess.CompletedProcess:
        return run(command, env=self.env, **kwargs)


def _probe(check: Check, *, apparmor: bool) -> dict:
    completed = check.run(check.compose("run", "--rm", "--no-deps", "-T", SERVICE,
                                        "/app/.venv/bin/python", "-c", PROBE, apparmor=apparmor))
    return _decode(completed)


def _upgrade(check: Check, image: str) -> None:
    # The earlier image ran as root: its files are root-owned, some private.
    old = check.run(["docker", "run", "--rm", "--user", "0:0", "--network", "none",
                     "-v", f"{check.scratch / 'data'}:/app/data",
                     "-v", f"{check.scratch / 'lifecycle'}:/app/workspace-lifecycle",
                     "-v", f"{check.scratch / 'logs'}:/app/logs", image, "sh", "-c", OLD_IMAGE_WRITES])
    check.require("old_image_writes", old.returncode == 0)
    migrated = check.run(check.compose("run", "--rm", "-T", OWNERSHIP, apparmor=False))
    receipt = _decode(migrated)
    check.receipt["ownership_service"] = receipt
    check.require("ownership_service", migrated.returncode == 0 and receipt.get("status") == "ready"
                  and all(entry.get("changed", 0) >= 5 for entry in receipt.get("paths", {}).values()))
    written = check.run(check.compose("run", "--rm", "--no-deps", "-T", SERVICE,
                                      "/app/.venv/bin/python", "-c", WRITE_EVERY_MOUNT, apparmor=False))
    check.receipt["runtime_user_writes"] = _decode(written)
    check.require("runtime_user_writes", written.returncode == 0
                  and check.receipt["runtime_user_writes"].get("uid") == 10001)
    again = _decode(check.run(check.compose("run", "--rm", "-T", OWNERSHIP, apparmor=False)))
    check.receipt["ownership_service_again"] = {path: {"changed": entry.get("changed"),
                                                       "changed_sample": entry.get("changed_sample")}
                                                for path, entry in again.get("paths", {}).items()}
    unchanged = {entry["changed"] for entry in check.receipt["ownership_service_again"].values()} == {0}
    if check.docker_desktop:
        # Docker Desktop's file sharing records an owner only for entries chown'd
        # through it: a file the backend creates looks root-owned to the root
        # ownership step (uid 10001 sees its own), which re-owns it at every start there.
        check.receipt["ownership_service_again_note"] = "Docker Desktop bind mount: re-owned at each start"
        check.require("ownership_again_ready", again.get("status") == "ready")
    else:
        check.require("ownership_idempotent", again.get("status") == "ready" and unchanged)


def _shipped(check: Check, *, apparmor: bool) -> None:
    probe = _probe(check, apparmor=apparmor)
    check.receipt["shipped_profile"] = probe
    command = probe.get("command") or {}
    check.require("shipped_profile_isolated", probe.get("available") is True and probe.get("uid") == 10001
                  and command.get("exit_code") == 0 and command.get("stdout") == '{"vault": 13}'
                  and command.get("notes_written") is True)
    escape = check.run(check.compose(
        "run", "--rm", "--no-deps", "-T", "-e", "HOME=/tmp/escape-home",
        # A sandbox that does not come up fails the real-bubblewrap tests instead of skipping them.
        "-e", "SERAPH_REQUIRE_REPO_ISOLATION_TESTS=1", SERVICE,
        "/app/.venv/bin/python", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", "-o", "addopts=--strict-markers",
        "--timeout=600", ESCAPE_TESTS, apparmor=apparmor))
    check.receipt["escape_tests"] = {"exit_code": escape.returncode,
                                     "summary": (escape.stdout.strip().splitlines() or [""])[-1][-300:],
                                     "skipped": [line for line in escape.stdout.splitlines()
                                                 if line.startswith("SKIPPED")]}
    if escape.returncode != 0:
        check.receipt["escape_tests"]["tail"] = escape.stdout[-6000:]
    check.require("escape_tests", escape.returncode == 0)
    unexpected = [line for line in check.receipt["escape_tests"]["skipped"]
                  if (match := re.fullmatch(r"SKIPPED \[\d+\] [^:]+:\d+: (.*)", line)) is None
                  or match.group(1) not in ALLOWED_ESCAPE_SKIPS]
    check.receipt["escape_tests"]["unexpected_skips"] = unexpected
    check.require("escape_tests_not_skipped", not unexpected)


def _without_apparmor_profile(check: Check) -> None:
    """The base Compose file on an AppArmor host: the backend starts, commands are blocked, typed."""
    name = f"{PROJECT}-start"
    started = check.run(check.compose(
        # Production, as Compose runs it, minus the host-side bind identity this
        # check has no host workspace for, and with a throwaway operator secret.
        "run", "-d", "--no-deps", "--name", name, "-e", "SERAPH_PRODUCTION_MOUNT_CHECK=false",
        "-e", f"OPERATOR_AUTH_SECRET={secrets.token_hex(32)}", "-e", "OPERATOR_AUTH_SECRET_HASH=", SERVICE,
        "sh", "-c", "exec .venv/bin/python -I -B managed_entry.py --host 127.0.0.1 --port 8003", apparmor=False))
    try:
        healthy = check.run(["docker", "exec", name, "/app/.venv/bin/python", "-c",
                             "import time, urllib.request\n"
                             "for _ in range(600):\n"
                             "    try:\n"
                             "        print(urllib.request.urlopen('http://127.0.0.1:8003/health', timeout=2).status)"
                             "; break\n"
                             "    except OSError:\n"
                             "        time.sleep(0.5)\n"])
        check.receipt["start_without_profile"] = {"run": started.returncode, "health": healthy.stdout.strip()}
        check.require("starts_without_profile", started.returncode == 0 and healthy.stdout.strip() == "200")
        logs = check.run(["docker", "logs", name])
        # Always the start of each stream: a plugin tree that did not start (#1211) leaves the backend healthy, and
        # says why on the supervisor's stderr, before anything else.
        check.receipt["start_without_profile"]["logs_start"] = {"stdout": logs.stdout[:2000],
                                                                "stderr": logs.stderr[:4000]}
        tree_failed = any(marker in logs.stdout + logs.stderr
                          for marker in ("Cordis blocked at boot", "plugin_tree_not_started", "ERR_ACCESS_DENIED",
                                         "required_plugin_start_failed"))
        check.receipt["start_without_profile"]["plugin_tree_started"] = not tree_failed
        check.require("plugin_tree_starts", not tree_failed)
        if healthy.stdout.strip() != "200" or tree_failed:
            check.receipt["start_without_profile"]["logs"] = (logs.stdout + logs.stderr)[-6000:]
        probe = _decode(check.run(["docker", "exec", name, "/app/.venv/bin/python", "-c", PROBE]))
        check.receipt["start_without_profile"]["probe"] = probe
        if apparmor_enabled():
            check.require("typed_block_without_profile",
                          probe.get("code") == "process_isolation_unavailable:container_apparmor_profile_missing"
                          and (probe.get("command") or {}).get("blocked")
                          == "process_isolation_unavailable:container_apparmor_profile_missing")
        else:
            # No AppArmor on this host: nothing to miss, the shipped seccomp suffices.
            check.require("isolated_without_apparmor", probe.get("available") is True)
    finally:
        check.run(["docker", "rm", "-f", name])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--require-docker", action="store_true")
    parser.add_argument("--compare-seccomp", type=Path)
    parser.add_argument("--compare-only", action="store_true")
    args = parser.parse_args(argv)
    receipt: dict = {"schema": "seraph.container-process-sandbox-check.v3"}
    if args.compare_seccomp is not None:
        problems = compare_seccomp(args.compare_seccomp)
        receipt["seccomp_base_within_docker_default"] = not problems
        receipt["seccomp_base_extras"] = problems
        if args.compare_only or problems:
            print(json.dumps(receipt, indent=2))
            return int(bool(problems))
    if run(["docker", "info"]).returncode != 0:
        receipt["skipped"] = "no reachable Docker daemon"
        print(json.dumps(receipt, indent=2))
        return 1 if args.require_docker else 0
    env_file = ROOT / ".env.prod"
    created_env = not env_file.exists()
    if created_env:
        # The service's env_file must exist; the example holds no secrets and no provider.
        env_file.write_text((ROOT / "env.prod.example").read_text())
    scratch = Path(tempfile.mkdtemp(prefix="seraph-sandbox-check-"))
    check = Check(scratch)
    check.receipt.update(receipt)
    try:
        for name in ("data", "lifecycle", "logs"):
            (scratch / name).mkdir()
        loaded = apparmor_profile_loaded()
        check.receipt.update({"apparmor_enabled": apparmor_enabled(), "apparmor_profile_loaded": loaded})
        if not args.skip_build:
            build = check.run(check.compose("build", SERVICE, OWNERSHIP, apparmor=False))
            if build.returncode != 0:
                check.receipt["build"] = build.stderr[-4000:]
                check.failed.append("build")
                raise SystemExit
        image = f"{PROJECT}-{SERVICE}"
        _upgrade(check, image)
        _shipped(check, apparmor=loaded)
        _without_apparmor_profile(check)
        default = _decode(check.run(["docker", "run", "--rm", image, "/app/.venv/bin/python", "-c", PROBE]))
        check.receipt["docker_defaults"] = default
        parts = str(default.get("code") or "").split(":")
        check.require("docker_defaults_typed", default.get("available") is False
                      and len(parts) > 1 and parts[1] in TYPED_CONTAINER_REASONS)
    except SystemExit:
        pass
    finally:
        check.run(check.compose("down", "--remove-orphans", apparmor=False))
        # The bind directories now belong to uid 10001; remove them as that user.
        check.run(["docker", "run", "--rm", "--network", "none", "-v", f"{scratch}:/scratch",
                   f"{PROJECT}-{SERVICE}", "sh", "-c", "rm -rf /scratch/data/* /scratch/data/.[!.]* "
                   "/scratch/lifecycle/* /scratch/logs/*"])
        shutil.rmtree(scratch, ignore_errors=True)
        if created_env:
            env_file.unlink(missing_ok=True)
    check.receipt["failed"] = check.failed
    check.receipt["status"] = "failed" if check.failed else "passed"
    print(json.dumps(check.receipt, indent=2))
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Release-agnostic Seraph operations CLI (issues, worktrees, PRs, merge, release, build, deploy).

Approve `./scripts/release_ops.py` once to cover all future releases without repeated prompts.
"""

from __future__ import annotations

import argparse
from enum import Enum
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PIXEL_UI_DIR = REPO_ROOT / "packages/pixel-ui"
TAURI_APP_DIR = REPO_ROOT / "seraph-rs/apps/seraph-app"
BUILT_MAC_APP = REPO_ROOT / "seraph-rs/target/release/bundle/macos/Seraph.app"
DEST_MAC_APP = Path("/Applications/Seraph.app")
IOS_ARCHIVE_APP = (
    TAURI_APP_DIR
    / "src-tauri/gen/apple/build/seraph-app_iOS.xcarchive/Products/Applications/Seraph.app"
)
DEFAULT_CERT_NAME = "Seraph Local Dev"
LOGIN_KEYCHAIN = Path.home() / "Library/Keychains/login.keychain-db"

JUPYTER_PROD_WORKTREE = Path("/home/pawel/repos/seraph/.agent-worktrees/prod-host")
JUPYTER_NODE_BIN = "/home/pawel/.asdf/installs/nodejs/24.13.1/bin"
SERAPH_SERVICES = ("seraph-host.service", "seraph-mcp-host.service", "seraph-voice.service")
GH_REPO = "seraph-quest/seraph"

HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TAG_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$")
CERT_NAME_RE = re.compile(r"^[A-Za-z0-9 ._()-]+$")
NUMERIC_ID_RE = re.compile(r"^[0-9]+$")
PROTECTED_BRANCHES = frozenset({"develop", "main"})
FORBIDDEN_STAGE_RE = re.compile(
    r"(^|/)\.env($|\.)|\.sqlite(\d*)?$|\.pem$|\.key$",
    re.IGNORECASE,
)


class MergeMode(str, Enum):
    SQUASH = "squash"
    MERGE = "merge"


class IssueState(str, Enum):
    OPEN = "open"
    CLOSED = "closed"
    ALL = "all"


class GhReadAction(str, Enum):
    ISSUES = "issues"
    ISSUE = "issue"
    CHECKS = "checks"
    FAILED_LOGS = "failed-logs"
    RERUN_FAILED = "rerun-failed"


def _validate_host(host: str) -> str:
    if not HOST_RE.fullmatch(host):
        raise ValueError(f"Invalid host name: {host!r}")
    return host


def _validate_tag(tag: str) -> str:
    if not TAG_RE.fullmatch(tag):
        raise ValueError(f"Invalid release tag: {tag!r}")
    return tag


def _validate_cert_name(cert_name: str) -> str:
    if not CERT_NAME_RE.fullmatch(cert_name):
        raise ValueError(f"Invalid certificate name: {cert_name!r}")
    return cert_name


def _validate_numeric_id(value: str, label: str = "ID") -> str:
    if not NUMERIC_ID_RE.fullmatch(value):
        raise ValueError(f"Invalid {label}: {value!r} (expected ASCII digits only)")
    return value


def _validate_ref_name(value: str, label: str = "ref") -> str:
    if not value or value.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def _validate_worktree_path(raw_path: str) -> Path:
    worktrees_root = (REPO_ROOT / ".agent-worktrees").resolve()
    candidate = Path(raw_path)
    target = candidate.resolve() if candidate.is_absolute() else (REPO_ROOT / candidate).resolve()
    if target == worktrees_root or not target.is_relative_to(worktrees_root):
        raise ValueError(
            f"Refusing worktree path outside {worktrees_root}: {raw_path!r} (resolved to {target})"
        )
    return target


def _current_branch(cwd: Path) -> str:
    return run(["git", "branch", "--show-current"], cwd=cwd, capture=True).stdout.strip()


def _redact_cmd(cmd: list[str]) -> str:
    redacted: list[str] = []
    redact_next = False
    for token in cmd:
        if redact_next:
            redacted.append("[REDACTED]")
            redact_next = False
            continue
        if token in ("-P", "--password"):
            redacted.append(token)
            redact_next = True
            continue
        if token.startswith("pass:"):
            redacted.append("pass:[REDACTED]")
            continue
        redacted.append(token)
    return " ".join(redacted)


def run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    safe_cmd = _redact_cmd(cmd)
    print(f"+ {safe_cmd}" + (f" (cwd={cwd})" if cwd else ""), flush=True)
    res = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=capture)
    if capture:
        if res.stdout.strip():
            print(res.stdout.strip(), flush=True)
        if res.stderr.strip():
            print(res.stderr.strip(), file=sys.stderr, flush=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed ({res.returncode}): {safe_cmd}")
    return res


def dir_size_mib(path: Path) -> float:
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink())
    return total / (1024 * 1024)


def find_local_cert_sha1(cert_name: str) -> str | None:
    res = subprocess.run(
        ["security", "find-certificate", "-c", cert_name, "-Z", str(LOGIN_KEYCHAIN)],
        text=True,
        capture_output=True,
    )
    if res.returncode != 0:
        return None
    m = re.search(r"SHA-1 hash:\s*([0-9A-Fa-f]{40})", res.stdout)
    return m.group(1).upper() if m else None


def ensure_local_signing_cert(cert_name: str) -> str:
    _validate_cert_name(cert_name)
    existing = find_local_cert_sha1(cert_name)
    if existing:
        print(f"Reusing local signing cert '{cert_name}' (SHA-1={existing})", flush=True)
        return existing

    print(f"Creating stable local self-signed Code Signing cert '{cert_name}'...", flush=True)
    p12_pass = secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix="seraph-cert-") as tmp:
        tmp_path = Path(tmp)
        cfg_path = tmp_path / "cert.cnf"
        key_path = tmp_path / "key.pem"
        crt_path = tmp_path / "cert.pem"
        p12_path = tmp_path / "cert.p12"
        cfg_path.write_text(
            "[req]\n"
            "distinguished_name = dn\n"
            "x509_extensions = v3_cs\n"
            "prompt = no\n"
            "[dn]\n"
            f"CN = {cert_name}\n"
            "O = Seraph Local\n"
            "[v3_cs]\n"
            "basicConstraints = CA:FALSE\n"
            "keyUsage = critical, digitalSignature\n"
            "extendedKeyUsage = critical, codeSigning\n",
            encoding="utf-8",
        )
        run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_path),
            "-out", str(crt_path),
            "-days", "3650",
            "-config", str(cfg_path),
        ])
        openssl_env = os.environ.copy()
        openssl_env["SERAPH_P12_PASS"] = p12_pass
        run(
            [
                "openssl", "pkcs12", "-export", "-legacy",
                "-inkey", str(key_path),
                "-in", str(crt_path),
                "-out", str(p12_path),
                "-passout", "env:SERAPH_P12_PASS",
            ],
            env=openssl_env,
        )
        import_res = subprocess.run(
            [
                "security", "import", str(p12_path),
                "-k", str(LOGIN_KEYCHAIN),
                "-P", p12_pass,
                "-T", "/usr/bin/codesign",
                "-T", "/usr/bin/security",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if import_res.returncode != 0:
            raise RuntimeError(
                f"security import failed ({import_res.returncode}): {import_res.stderr.strip()}"
            )

    sha1 = find_local_cert_sha1(cert_name)
    if not sha1:
        raise RuntimeError(f"Failed to locate imported cert '{cert_name}' in {LOGIN_KEYCHAIN}")
    print(f"Created & imported '{cert_name}' (SHA-1={sha1})", flush=True)
    return sha1


def cmd_build_mac(cert_name: str, relaunch: bool) -> int:
    _validate_cert_name(cert_name)
    run(["npm", "run", "build"], cwd=PIXEL_UI_DIR)
    run(["npx", "tauri", "build", "--bundles", "app"], cwd=TAURI_APP_DIR)
    if not BUILT_MAC_APP.is_dir():
        raise RuntimeError(f"Built app not found at {BUILT_MAC_APP}")

    staging_app = DEST_MAC_APP.with_name(f"{DEST_MAC_APP.name}.staging")
    backup_app = DEST_MAC_APP.with_name(f"{DEST_MAC_APP.name}.prev")
    if staging_app.exists():
        shutil.rmtree(staging_app)

    try:
        subprocess.run(["ditto", str(BUILT_MAC_APP), str(staging_app)], check=True)

        info = plistlib.loads((staging_app / "Contents/Info.plist").read_bytes())
        bundle_id = str(info.get("CFBundleIdentifier", "quest.seraph.desktop"))

        sha1 = ensure_local_signing_cert(cert_name)
        run(["codesign", "--force", "--deep", "--sign", sha1, "--identifier", bundle_id, str(staging_app)])
        run(["codesign", "--verify", "--deep", "--strict", str(staging_app)], capture=True)
        run(["codesign", "-d", "-r", "-", str(staging_app)], capture=True)

        if relaunch:
            subprocess.run(["osascript", "-e", 'tell application "Seraph" to quit'], check=False)
            time.sleep(1.0)

        if backup_app.exists():
            shutil.rmtree(backup_app)
        had_existing = DEST_MAC_APP.exists()
        if had_existing:
            DEST_MAC_APP.rename(backup_app)
        try:
            staging_app.rename(DEST_MAC_APP)
        except Exception:
            if had_existing and backup_app.exists() and not DEST_MAC_APP.exists():
                backup_app.rename(DEST_MAC_APP)
            raise
        if backup_app.exists():
            shutil.rmtree(backup_app)
    finally:
        if staging_app.exists():
            shutil.rmtree(staging_app)

    print(
        f"Installed {DEST_MAC_APP}: version={info.get('CFBundleShortVersionString')} "
        f"({info.get('CFBundleVersion')}), size={dir_size_mib(DEST_MAC_APP):.2f} MiB, cert={cert_name} ({sha1})",
        flush=True,
    )
    if relaunch:
        subprocess.run(["open", "-a", str(DEST_MAC_APP)], check=False)
    return 0


def cmd_build_ios(out_ipa: Path) -> int:
    run(["npx", "tauri", "ios", "build", "--ci", "--no-sign", "--archive-only"], cwd=TAURI_APP_DIR)
    if not IOS_ARCHIVE_APP.is_dir():
        raise RuntimeError(f"Expected archived app missing at {IOS_ARCHIVE_APP}")

    info_plist = IOS_ARCHIVE_APP / "Info.plist"
    if info_plist.exists():
        info = plistlib.loads(info_plist.read_bytes())
        print(
            f"Info.plist: bundle={info.get('CFBundleIdentifier')} "
            f"version={info.get('CFBundleShortVersionString')} ({info.get('CFBundleVersion')})",
            flush=True,
        )

    ent = subprocess.run(
        ["codesign", "-d", "--entitlements", "-", str(IOS_ARCHIVE_APP)],
        text=True,
        capture_output=True,
    )
    if "aps-environment" in ent.stdout or "aps-environment" in ent.stderr:
        raise RuntimeError("aps-environment found in entitlements!")
    print("Entitlements check: zero aps-environment", flush=True)

    with tempfile.TemporaryDirectory(prefix="seraph-ipa-") as tmp:
        stage = Path(tmp)
        payload_app = stage / "Payload" / "Seraph.app"
        payload_app.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ditto", str(IOS_ARCHIVE_APP), str(payload_app)], check=True)

        out_ipa.parent.mkdir(parents=True, exist_ok=True)
        if out_ipa.exists():
            out_ipa.unlink()
        with zipfile.ZipFile(out_ipa, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(stage.rglob("*")):
                arcname = path.relative_to(stage)
                if path.is_symlink():
                    zi = zipfile.ZipInfo(str(arcname))
                    zi.create_system = 3
                    zi.external_attr = 0o120777 << 16
                    zf.writestr(zi, str(path.readlink()))
                elif path.is_file():
                    zf.write(path, arcname)

    size_mib = out_ipa.stat().st_size / (1024 * 1024)
    with zipfile.ZipFile(out_ipa, "r") as zf:
        names = zf.namelist()
        for name in names:
            if name.endswith(".entitlements") or name.endswith(".xcent"):
                raw = zf.read(name).decode("utf-8", errors="ignore")
                if "aps-environment" in raw:
                    raise RuntimeError(f"aps-environment found inside {name}")
    print(f"Created {out_ipa} ({size_mib:.2f} MiB, {len(names)} entries, zero aps-environment)", flush=True)
    return 0


def _detect_systemctl() -> list[str]:
    for prefix in (["systemctl", "--user"], ["systemctl"]):
        probe = subprocess.run(
            [*prefix, "show", "-p", "LoadState", "--value", "seraph-host.service"],
            text=True,
            capture_output=True,
        )
        if probe.returncode == 0 and probe.stdout.strip() == "loaded":
            return prefix
    raise RuntimeError("Could not locate loaded seraph-host.service")


def _service_info(prefix: list[str], unit: str) -> dict[str, str]:
    res = subprocess.run(
        [*prefix, "show", "-p", "ActiveState", "-p", "MainPID", "-p", "ActiveEnterTimestamp", unit],
        text=True,
        capture_output=True,
    )
    info: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k] = v
    return info


def _hangar_info() -> dict[str, str]:
    for prefix in (["systemctl", "--user"], ["systemctl"]):
        res = subprocess.run(
            [*prefix, "show", "-p", "LoadState", "--value", "hangar.service"],
            text=True,
            capture_output=True,
        )
        if res.returncode == 0 and res.stdout.strip() == "loaded":
            return _service_info(prefix, "hangar.service") | {"scope": " ".join(prefix)}
    return {"ActiveState": "missing"}


def _fetch_health(url: str, timeout: float = 5.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace").strip()
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def cmd_deploy_local(tag: str) -> int:
    _validate_tag(tag)
    if not JUPYTER_PROD_WORKTREE.exists():
        raise RuntimeError(f"Missing prod worktree: {JUPYTER_PROD_WORKTREE}")
    systemctl = _detect_systemctl()
    hangar_before = _hangar_info()
    print(f"hangar.service BEFORE: {json.dumps(hangar_before, sort_keys=True)}", flush=True)
    if hangar_before.get("ActiveState") not in {"active", "inactive"}:
        raise RuntimeError(f"Expected hangar.service active or inactive before deploy, got: {hangar_before}")

    env = os.environ.copy()
    env["PATH"] = f"{JUPYTER_NODE_BIN}:/home/pawel/.local/bin:/home/pawel/.cargo/bin:{env.get('PATH', '')}"

    prev_sha = run(["git", "rev-parse", "HEAD"], cwd=JUPYTER_PROD_WORKTREE, env=env, capture=True).stdout.strip()
    run(["git", "fetch", "origin", "--tags"], cwd=JUPYTER_PROD_WORKTREE, env=env, capture=True)
    run(["git", "checkout", "--detach", tag], cwd=JUPYTER_PROD_WORKTREE, env=env, capture=True)
    head_sha = run(["git", "rev-parse", "HEAD"], cwd=JUPYTER_PROD_WORKTREE, env=env, capture=True).stdout.strip()
    print(f"prod-host HEAD: {head_sha} (previous: {prev_sha})", flush=True)

    uv_bin = shutil.which("uv", path=env["PATH"])
    if uv_bin:
        run([uv_bin, "sync", "--locked"], cwd=JUPYTER_PROD_WORKTREE / "backend", env=env, capture=True)

    build_error: Exception | None = None
    try:
        run([*systemctl, "stop", "seraph-host.service"], check=False, capture=True)
        run(["./manage.sh", "-e", "prod", "host", "build"], cwd=JUPYTER_PROD_WORKTREE, env=env, capture=True)
    except Exception as exc:
        build_error = exc
        print(f"BUILD ERROR: {exc} — rolling back to {prev_sha}", file=sys.stderr, flush=True)
        run(["git", "checkout", "--detach", prev_sha], cwd=JUPYTER_PROD_WORKTREE, env=env, check=False, capture=True)
    finally:
        for unit in SERAPH_SERVICES:
            run([*systemctl, "restart", unit], check=False, capture=True)

    if build_error is not None:
        raise build_error

    urls = (
        "http://127.0.0.1:7220/health",
        "https://jupyter.tailc2cf6a.ts.net/health",
        "http://127.0.0.1:7221/health",
    )
    deadline = time.monotonic() + 45.0
    results: dict[str, tuple[int, str]] = {}
    while time.monotonic() < deadline:
        results = {url: _fetch_health(url) for url in urls}
        if all(code == 200 for code, _ in results.values()):
            break
        time.sleep(2.0)

    print("Health checks:", flush=True)
    for url, (code, body) in results.items():
        print(f"  {url} -> HTTP {code} {body[:240]}", flush=True)

    print("Service states:", flush=True)
    for unit in SERAPH_SERVICES:
        print(f"  {unit}: {json.dumps(_service_info(systemctl, unit), sort_keys=True)}", flush=True)

    hangar_after = _hangar_info()
    print(f"hangar.service AFTER: {json.dumps(hangar_after, sort_keys=True)}", flush=True)

    failed = (
        any(code != 200 for code, _ in results.values())
        or any(_service_info(systemctl, u).get("ActiveState") != "active" for u in SERAPH_SERVICES)
        or hangar_after.get("ActiveState") != hangar_before.get("ActiveState")
        or hangar_after.get("MainPID") != hangar_before.get("MainPID")
        or hangar_after.get("ActiveEnterTimestamp") != hangar_before.get("ActiveEnterTimestamp")
    )
    return 1 if failed else 0


def cmd_deploy(tag: str, host: str) -> int:
    _validate_host(host)
    _validate_tag(tag)
    mktemp_res = run(
        ["ssh", "--", host, "mktemp", "/tmp/seraph_release_ops.XXXXXX.py"],
        capture=True,
    )
    remote_script = mktemp_res.stdout.strip()
    if not re.fullmatch(r"/tmp/seraph_release_ops\.[A-Za-z0-9]{6}\.py", remote_script):
        raise RuntimeError(f"Unexpected remote temp path: {remote_script!r}")
    quoted_script = shlex.quote(remote_script)
    quoted_tag = shlex.quote(tag)
    try:
        run(["scp", "--", str(Path(__file__).resolve()), f"{host}:{remote_script}"])
        remote_cmd = (
            f"trap 'rm -f {quoted_script}' EXIT; "
            f"python3 {quoted_script} deploy-local --tag {quoted_tag}"
        )
        run(["ssh", "--", host, remote_cmd])
    finally:
        run(["ssh", "--", host, f"rm -f {quoted_script}"], check=False, capture=True)
    return 0


def cmd_issue_batch(spec_file: Path) -> int:
    items = json.loads(spec_file.read_text(encoding="utf-8"))
    results: dict[str, str] = {}
    for item in items:
        res = run(
            ["gh", "issue", "create", "--repo", GH_REPO, "--title", item["title"], "--body", item["body"]],
            capture=True,
        )
        results[item["key"]] = res.stdout.strip()
    print(json.dumps(results))
    return 0


def _assert_no_forbidden_paths(paths: list[str]) -> None:
    forbidden = [p for p in paths if FORBIDDEN_STAGE_RE.search(p)]
    if forbidden:
        raise RuntimeError(f"Refusing to stage sensitive/secret files: {', '.join(forbidden)}")


def cmd_pr_create(
    worktree: Path,
    branch: str,
    base: str,
    commit_msg: str | None,
    title: str,
    body_file: Path,
    files: list[str] | None = None,
) -> int:
    _validate_ref_name(branch, "branch")
    _validate_ref_name(base, "base")
    if commit_msg:
        if files:
            _assert_no_forbidden_paths(files)
            run(["git", "add", "--", *files], cwd=worktree)
        else:
            porcelain = run(["git", "status", "--porcelain", "-uall"], cwd=worktree, capture=True).stdout
            candidate_paths = [line[3:].strip().split(" -> ")[-1] for line in porcelain.splitlines() if len(line) > 3]
            _assert_no_forbidden_paths(candidate_paths)
            run(["git", "add", "-A"], cwd=worktree)
        staged = run(["git", "diff", "--cached", "--name-only"], cwd=worktree, capture=True).stdout.splitlines()
        try:
            _assert_no_forbidden_paths(staged)
        except RuntimeError:
            run(["git", "reset"], cwd=worktree, check=False, capture=True)
            raise
        run(["git", "status", "--short"], cwd=worktree, capture=True)
        run(["git", "commit", "-m", commit_msg], cwd=worktree, capture=True)
    run(["git", "push", "-u", "origin", branch], cwd=worktree, capture=True)
    body = body_file.read_text(encoding="utf-8")
    res = run(
        [
            "gh", "pr", "create", "--repo", GH_REPO,
            "--base", base, "--head", branch,
            "--title", title, "--body", body,
        ],
        cwd=worktree,
        capture=True,
    )
    print("PR:", res.stdout.strip())
    return 0


def cmd_check_pr(prs: list[str]) -> int:
    for pr in prs:
        proc = subprocess.run(
            ["gh", "pr", "view", pr, "--repo", GH_REPO, "--json", "state,mergeStateStatus,statusCheckRollup"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            print(f"PR #{pr}: ERROR {proc.stderr.strip()}", file=sys.stderr)
            continue
        data = json.loads(proc.stdout)
        checks = data.get("statusCheckRollup") or []
        passed = sum(1 for c in checks if c.get("conclusion") == "SUCCESS" or c.get("state") == "SUCCESS")
        skipped = sum(1 for c in checks if c.get("conclusion") == "SKIPPED")
        failed = [c.get("name") or c.get("context") for c in checks if c.get("conclusion") in ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT")]
        pending = [c.get("name") or c.get("context") for c in checks if c.get("status") in ("QUEUED", "IN_PROGRESS", "PENDING") or (not c.get("conclusion") and c.get("state") in ("PENDING", None))]
        print(f"PR #{pr} [{data.get('state')} / {data.get('mergeStateStatus')}]: total={len(checks)} pass={passed} skip={skipped} pending={len(pending)} fail={len(failed)}")
        if failed:
            print(f"  FAILED: {failed}")
        if pending:
            print(f"  PENDING ({len(pending)}): {pending[:8]}")
    return 0


def cmd_merge_pr(prs: list[str], mode: str, delete_branch: bool, worktree: str | None) -> int:
    merge_mode = MergeMode(mode)
    validated_prs = [_validate_numeric_id(pr, "PR number") for pr in prs]
    if not validated_prs:
        raise ValueError("At least one PR number is required")
    if worktree and len(validated_prs) > 1:
        raise ValueError("--worktree can only be used when merging a single PR")
    for pr in validated_prs:
        cmd = ["gh", "pr", "merge", pr, "--repo", GH_REPO, f"--{merge_mode.value}"]
        if delete_branch:
            cmd.append("--delete-branch")
        run(cmd, capture=True)
    if worktree:
        run(["git", "worktree", "remove", worktree], cwd=REPO_ROOT, capture=True)
    run(["git", "fetch", "origin", "develop", "main", "--tags"], cwd=REPO_ROOT, capture=True)
    return 0


def _fast_forward_develop() -> int:
    run(["git", "fetch", "origin", "develop"], cwd=REPO_ROOT, capture=True)
    run(["git", "merge", "--ff-only", "origin/develop"], cwd=REPO_ROOT, capture=True)
    return 0


def cmd_sync_develop() -> int:
    current_branch = _current_branch(REPO_ROOT)
    if current_branch != "develop":
        print(
            f"Refusing sync-develop: {REPO_ROOT} is on {current_branch!r}, expected 'develop'",
            file=sys.stderr,
            flush=True,
        )
        return 1
    return _fast_forward_develop()


def cmd_cleanup(worktrees: list[str], delete_branches: bool) -> int:
    targets = [_validate_worktree_path(raw) for raw in worktrees]
    branches_to_delete: list[str] = []
    for target in targets:
        if not target.exists():
            print(f"Skipping missing worktree path: {target}", flush=True)
            continue
        if delete_branches:
            br_res = run(["git", "branch", "--show-current"], cwd=target, capture=True, check=False)
            branch = br_res.stdout.strip()
            if branch and branch not in PROTECTED_BRANCHES and branch not in branches_to_delete:
                branches_to_delete.append(branch)
        run(["git", "worktree", "remove", "--force", str(target)], cwd=REPO_ROOT, capture=True)
    if delete_branches:
        for branch in branches_to_delete:
            run(["git", "branch", "-d", branch], cwd=REPO_ROOT, capture=True)
    if _current_branch(REPO_ROOT) == "develop":
        return _fast_forward_develop()
    return 0


def cmd_gh_read(
    action: str,
    *,
    state: str = IssueState.OPEN.value,
    limit: int = 30,
    target: str | None = None,
) -> int:
    gh_action = GhReadAction(action)
    if gh_action is GhReadAction.ISSUES:
        issue_state = IssueState(state)
        if limit <= 0:
            raise ValueError(f"Invalid limit: {limit!r} (must be positive)")
        cmd = ["gh", "issue", "list", "--repo", GH_REPO, "--state", issue_state.value, "--limit", str(limit)]
    elif gh_action is GhReadAction.ISSUE:
        num = _validate_numeric_id(target or "", "issue number")
        cmd = ["gh", "issue", "view", num, "--repo", GH_REPO]
    elif gh_action is GhReadAction.CHECKS:
        pr = _validate_numeric_id(target or "", "PR number")
        cmd = ["gh", "pr", "checks", pr, "--repo", GH_REPO]
    elif gh_action is GhReadAction.FAILED_LOGS:
        run_id = _validate_numeric_id(target or "", "run ID")
        cmd = ["gh", "run", "view", run_id, "--repo", GH_REPO, "--log-failed"]
    elif gh_action is GhReadAction.RERUN_FAILED:
        run_id = _validate_numeric_id(target or "", "run ID")
        cmd = ["gh", "run", "rerun", run_id, "--repo", GH_REPO, "--failed"]
    else:
        raise ValueError(f"Unsupported gh-read action: {action!r}")
    res = run(cmd, capture=True, check=False)
    return res.returncode


def cmd_worktree_add(pairs: list[str], base: str) -> int:
    run(["git", "fetch", "origin", "develop"], cwd=REPO_ROOT, capture=True)
    for pair in pairs:
        branch, path = pair.split(":", 1)
        run(["git", "worktree", "add", "-b", branch, path, base], cwd=REPO_ROOT, capture=True)
    return 0


def cmd_bump(version: str, worktree: str) -> int:
    branch = f"chore/bump-v{version.replace('.', '-')}"
    py_venv = REPO_ROOT / "backend/.venv/bin/python"
    run(["git", "fetch", "origin", "develop"], cwd=REPO_ROOT, capture=True)
    run(["git", "worktree", "add", "-b", branch, worktree, "origin/develop"], cwd=REPO_ROOT, capture=True)
    run([str(py_venv), "scripts/bump_version.py", version], cwd=REPO_ROOT / worktree, capture=True)
    run(["git", "diff", "--stat"], cwd=REPO_ROOT / worktree, capture=True)
    return 0


def cmd_release(pr: str, version: str, notes_file: Path) -> int:
    tag = _validate_tag(f"v{version}")
    pr_meta = json.loads(
        run(
            ["gh", "pr", "view", pr, "--repo", GH_REPO, "--json", "baseRefName"],
            capture=True,
        ).stdout
    )
    if pr_meta.get("baseRefName") != "main":
        raise RuntimeError(f"Refusing release: PR #{pr} targets {pr_meta.get('baseRefName')!r}, expected 'main'")
    current_branch = run(["git", "branch", "--show-current"], cwd=REPO_ROOT, capture=True).stdout.strip()
    if current_branch != "develop":
        raise RuntimeError(f"Refusing release: current branch is {current_branch!r}, expected 'develop'")

    run(["gh", "pr", "merge", pr, "--repo", GH_REPO, "--merge"], capture=True)
    run(["git", "fetch", "origin", "main", "develop", "--tags"], cwd=REPO_ROOT, capture=True)
    main_sha = run(["git", "rev-parse", "origin/main"], cwd=REPO_ROOT, capture=True).stdout.strip()
    print("origin/main SHA:", main_sha)
    run(["git", "tag", "-a", tag, main_sha, "-m", f"Seraph {tag}"], cwd=REPO_ROOT, capture=True)
    run(["git", "push", "origin", tag], cwd=REPO_ROOT, capture=True)
    notes = notes_file.read_text(encoding="utf-8")
    rel = run(
        ["gh", "release", "create", tag, "--repo", GH_REPO, "--title", f"Seraph {tag}", "--notes", notes],
        capture=True,
    )
    print("RELEASE:", rel.stdout.strip())
    run(["git", "merge", "--ff-only", "origin/develop"], cwd=REPO_ROOT, capture=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Release-agnostic Seraph ops CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mac = sub.add_parser("build-mac")
    p_mac.add_argument("--cert-name", default=DEFAULT_CERT_NAME)
    p_mac.add_argument("--no-relaunch", action="store_true")

    p_ios = sub.add_parser("build-ios")
    p_ios.add_argument("--out", required=True, type=Path)

    p_all = sub.add_parser("build-all")
    p_all.add_argument("--ios-out", required=True, type=Path)
    p_all.add_argument("--cert-name", default=DEFAULT_CERT_NAME)
    p_all.add_argument("--no-relaunch", action="store_true")

    p_dep = sub.add_parser("deploy")
    p_dep.add_argument("--tag", required=True)
    p_dep.add_argument("--host", default="jupyter")

    p_deploc = sub.add_parser("deploy-local")
    p_deploc.add_argument("--tag", required=True)

    p_ib = sub.add_parser("issue-batch")
    p_ib.add_argument("--file", required=True, type=Path)

    p_pr = sub.add_parser("pr-create")
    p_pr.add_argument("--worktree", required=True, type=Path)
    p_pr.add_argument("--branch", required=True)
    p_pr.add_argument("--base", default="develop")
    p_pr.add_argument("--commit-msg", default=None)
    p_pr.add_argument("--title", required=True)
    p_pr.add_argument("--body-file", required=True, type=Path)
    p_pr.add_argument("--files", nargs="*", default=None)

    p_chk = sub.add_parser("check-pr")
    p_chk.add_argument("prs", nargs="+")

    p_mrg = sub.add_parser("merge-pr")
    p_mrg.add_argument("prs", nargs="+")
    p_mrg.add_argument("--mode", choices=[m.value for m in MergeMode], default=MergeMode.SQUASH.value)
    p_mrg.add_argument("--delete-branch", action="store_true")
    p_mrg.add_argument("--worktree", default=None)

    sub.add_parser("sync-develop")

    p_cln = sub.add_parser("cleanup")
    p_cln.add_argument("--worktrees", nargs="+", required=True)
    p_cln.add_argument("--delete-branches", action="store_true")

    p_ghr = sub.add_parser("gh-read")
    ghr_sub = p_ghr.add_subparsers(dest="gh_action", required=True)

    p_ghr_issues = ghr_sub.add_parser(GhReadAction.ISSUES.value)
    p_ghr_issues.add_argument(
        "--state",
        choices=[s.value for s in IssueState],
        default=IssueState.OPEN.value,
    )
    p_ghr_issues.add_argument("--limit", type=int, default=30)

    p_ghr_issue = ghr_sub.add_parser(GhReadAction.ISSUE.value)
    p_ghr_issue.add_argument("num")

    p_ghr_checks = ghr_sub.add_parser(GhReadAction.CHECKS.value)
    p_ghr_checks.add_argument("pr")

    p_ghr_logs = ghr_sub.add_parser(GhReadAction.FAILED_LOGS.value)
    p_ghr_logs.add_argument("run_id")

    p_ghr_rerun = ghr_sub.add_parser(GhReadAction.RERUN_FAILED.value)
    p_ghr_rerun.add_argument("run_id")

    p_wt = sub.add_parser("worktree-add")
    p_wt.add_argument("pairs", nargs="+", help="branch:path")
    p_wt.add_argument("--base", default="origin/develop")

    p_bmp = sub.add_parser("bump")
    p_bmp.add_argument("--version", required=True)
    p_bmp.add_argument("--worktree", required=True)

    p_rel = sub.add_parser("release")
    p_rel.add_argument("--pr", required=True)
    p_rel.add_argument("--version", required=True)
    p_rel.add_argument("--notes-file", required=True, type=Path)

    args = parser.parse_args()
    if args.cmd == "build-mac":
        return cmd_build_mac(args.cert_name, relaunch=not args.no_relaunch)
    if args.cmd == "build-ios":
        return cmd_build_ios(args.out)
    if args.cmd == "build-all":
        rc = cmd_build_mac(args.cert_name, relaunch=not args.no_relaunch)
        return rc if rc != 0 else cmd_build_ios(args.ios_out)
    if args.cmd == "deploy":
        return cmd_deploy(args.tag, args.host)
    if args.cmd == "deploy-local":
        return cmd_deploy_local(args.tag)
    if args.cmd == "issue-batch":
        return cmd_issue_batch(args.file)
    if args.cmd == "pr-create":
        return cmd_pr_create(
            args.worktree,
            args.branch,
            args.base,
            args.commit_msg,
            args.title,
            args.body_file,
            files=args.files,
        )
    if args.cmd == "check-pr":
        return cmd_check_pr(args.prs)
    if args.cmd == "merge-pr":
        return cmd_merge_pr(args.prs, args.mode, args.delete_branch, args.worktree)
    if args.cmd == "sync-develop":
        return cmd_sync_develop()
    if args.cmd == "cleanup":
        return cmd_cleanup(args.worktrees, args.delete_branches)
    if args.cmd == "gh-read":
        if args.gh_action == GhReadAction.ISSUES.value:
            return cmd_gh_read(args.gh_action, state=args.state, limit=args.limit)
        target_val = (
            args.num
            if args.gh_action == GhReadAction.ISSUE.value
            else args.pr
            if args.gh_action == GhReadAction.CHECKS.value
            else args.run_id
        )
        return cmd_gh_read(args.gh_action, target=target_val)
    if args.cmd == "worktree-add":
        return cmd_worktree_add(args.pairs, args.base)
    if args.cmd == "bump":
        return cmd_bump(args.version, args.worktree)
    if args.cmd == "release":
        return cmd_release(args.pr, args.version, args.notes_file)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Release-agnostic Seraph operations CLI (issues, worktrees, PRs, merge, release, build, deploy).

Approve `./scripts/release_ops.py` once to cover all future releases without repeated prompts.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from enum import Enum
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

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
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$")
TAG_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$")
CERT_NAME_RE = re.compile(r"^[A-Za-z0-9 ._()-]+$")
NUMERIC_ID_RE = re.compile(r"^[0-9]+$")
PR_URL_RE = re.compile(r"/pull/([0-9]+)\b")
PROTECTED_BRANCHES = frozenset({"develop", "main"})
OK_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
OK_STATES = frozenset({"SUCCESS", "PENDING", "EXPECTED"})
REF_FORBIDDEN_CHARS = frozenset(":+?*[\\~^")
REF_FORBIDDEN_SUBSTRINGS = ("..", "@{", "//")
FORBIDDEN_STAGE_RE = re.compile(
    r"(^|/)\.env($|\.)|\.sqlite(\d*)?$|\.pem$|\.key$",
    re.IGNORECASE,
)
ISSUE_CLOSE_COMMENT_MAX_BYTES = 64 * 1024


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


@dataclass(frozen=True)
class PrCheckSummary:
    state: str
    merge_state_status: str
    total: int
    passed: int
    skipped: int
    pending: list[str]
    failed: list[str]


def _validate_host(host: str) -> str:
    if not HOST_RE.fullmatch(host):
        raise ValueError(f"Invalid host name: {host!r}")
    return host


def _validate_version(version: str) -> str:
    if not VERSION_RE.fullmatch(version):
        raise ValueError(f"Invalid version: {version!r} (expected X.Y.Z without leading 'v')")
    return version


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


def _validate_positive_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"Invalid {label}: {value!r} (must be a positive integer)")
    return value


def _validate_ref_name(value: str, label: str = "ref") -> str:
    if (
        not value
        or value == "@"
        or value.startswith(("-", "/", "."))
        or value.endswith(("/", ".", ".lock"))
        or any(sub in value for sub in REF_FORBIDDEN_SUBSTRINGS)
        or any(
            ch in REF_FORBIDDEN_CHARS or ch.isspace() or ord(ch) < 32 or ord(ch) == 0x7F
            for ch in value
        )
        or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
    ):
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def _validate_worktree_path(raw_path: str) -> Path:
    if not raw_path or raw_path.startswith("-"):
        raise ValueError(f"Invalid worktree path: {raw_path!r}")
    raw_root = REPO_ROOT / ".agent-worktrees"
    if raw_root.is_symlink():
        raise ValueError(f"Refusing symlinked worktrees root: {raw_root}")
    worktrees_root = raw_root.resolve()
    raw_candidate = Path(raw_path)
    candidate = raw_candidate if raw_candidate.is_absolute() else (REPO_ROOT / raw_candidate)
    if candidate.is_symlink():
        raise ValueError(f"Refusing symlink worktree path: {raw_path!r}")
    target = candidate.resolve()
    if target.parent != worktrees_root:
        raise ValueError(
            f"Refusing worktree path outside direct child of {worktrees_root}: "
            f"{raw_path!r} (resolved to {target})"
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
        if token in ("-P", "--password", "--comment"):
            redacted.append(token)
            redact_next = True
            continue
        if token.startswith("--comment="):
            redacted.append("--comment=[REDACTED]")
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


def _extract_pr_number(output: str) -> str:
    match = PR_URL_RE.search(output)
    if not match:
        raise RuntimeError(f"Could not extract PR number from gh output: {output!r}")
    return match.group(1)


def _pr_create_and_get_url(
    worktree: Path,
    branch: str,
    base: str,
    commit_msg: str | None,
    title: str,
    body_file: Path,
    files: list[str] | None = None,
) -> str:
    _validate_ref_name(branch, "branch")
    _validate_ref_name(base, "base")
    if branch == base:
        raise ValueError(f"branch and base must differ (both are {branch!r})")
    if branch in PROTECTED_BRANCHES:
        if commit_msg is not None:
            raise ValueError(f"Refusing to commit directly to protected branch {branch!r}")
    else:
        current = _current_branch(worktree)
        if current != branch:
            raise RuntimeError(
                f"Refusing pr-create: worktree {worktree} is on {current!r}, expected {branch!r}"
            )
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
    if branch not in PROTECTED_BRANCHES:
        run(
            ["git", "push", "-u", "origin", "--", f"refs/heads/{branch}:refs/heads/{branch}"],
            cwd=worktree,
            capture=True,
        )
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
    return res.stdout.strip()


def cmd_pr_create(
    worktree: Path,
    branch: str,
    base: str,
    commit_msg: str | None,
    title: str,
    body_file: Path,
    files: list[str] | None = None,
) -> int:
    url = _pr_create_and_get_url(
        worktree,
        branch,
        base,
        commit_msg,
        title,
        body_file,
        files=files,
    )
    print("PR:", url)
    return 0


def _parse_pr_check_summary(data: dict[str, Any]) -> PrCheckSummary:
    checks = data.get("statusCheckRollup") or []
    passed = sum(
        1 for c in checks if c.get("conclusion") == "SUCCESS" or c.get("state") == "SUCCESS"
    )
    skipped = sum(1 for c in checks if c.get("conclusion") == "SKIPPED")
    failed: list[str] = []
    pending: list[str] = []
    for c in checks:
        name = str(c.get("name") or c.get("context") or "unknown")
        conclusion = c.get("conclusion")
        state = c.get("state")
        if (
            (conclusion is not None and conclusion != "" and conclusion not in OK_CONCLUSIONS)
            or (state is not None and state != "" and state not in OK_STATES)
        ):
            failed.append(name)
        elif c.get("status") in ("QUEUED", "IN_PROGRESS", "PENDING") or (
            not conclusion and state in ("PENDING", "EXPECTED", None)
        ):
            pending.append(name)
    return PrCheckSummary(
        state=str(data.get("state") or "UNKNOWN"),
        merge_state_status=str(data.get("mergeStateStatus") or "UNKNOWN"),
        total=len(checks),
        passed=passed,
        skipped=skipped,
        pending=pending,
        failed=failed,
    )


def _format_pr_check_summary(pr: str, summary: PrCheckSummary) -> str:
    return (
        f"PR #{pr} [{summary.state} / {summary.merge_state_status}]: "
        f"total={summary.total} pass={summary.passed} skip={summary.skipped} "
        f"pending={len(summary.pending)} fail={len(summary.failed)}"
    )


def _wait_for_pr_ci(pr: str, timeout_s: int, poll_interval_s: int) -> None:
    validated_pr = _validate_numeric_id(pr, "PR number")
    _validate_positive_int(timeout_s, "ci-timeout")
    _validate_positive_int(poll_interval_s, "poll-interval")
    deadline = time.monotonic() + timeout_s
    green_streak = 0
    while True:
        res = run(
            [
                "gh", "pr", "view", validated_pr, "--repo", GH_REPO,
                "--json", "state,mergeStateStatus,statusCheckRollup",
            ],
            capture=True,
        )
        summary = _parse_pr_check_summary(json.loads(res.stdout))
        print(_format_pr_check_summary(validated_pr, summary), flush=True)
        if summary.state != "OPEN":
            raise RuntimeError(
                f"PR #{validated_pr} is no longer OPEN (state={summary.state!r})"
            )
        if summary.failed:
            raise RuntimeError(f"CI failed on PR #{validated_pr}: {summary.failed}")
        if summary.total > 0 and not summary.pending:
            green_streak += 1
            if green_streak >= 2:
                return
        else:
            green_streak = 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"Timed out after {timeout_s}s waiting for CI on PR #{validated_pr} "
                f"(total={summary.total}, pending={len(summary.pending)})"
            )
        time.sleep(min(poll_interval_s, remaining))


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
        summary = _parse_pr_check_summary(json.loads(proc.stdout))
        print(_format_pr_check_summary(pr, summary))
        if summary.failed:
            print(f"  FAILED: {summary.failed}")
        if summary.pending:
            print(f"  PENDING ({len(summary.pending)}): {summary.pending[:8]}")
    return 0


def cmd_merge_pr(prs: list[str], mode: str, delete_branch: bool, worktree: str | None) -> int:
    merge_mode = MergeMode(mode)
    validated_prs = [_validate_numeric_id(pr, "PR number") for pr in prs]
    if not validated_prs:
        raise ValueError("At least one PR number is required")
    worktree_target: Path | None = None
    if worktree is not None:
        if len(validated_prs) > 1:
            raise ValueError("--worktree can only be used when merging a single PR")
        worktree_target = _validate_worktree_path(worktree)
    for pr in validated_prs:
        cmd = ["gh", "pr", "merge", pr, "--repo", GH_REPO, f"--{merge_mode.value}"]
        if delete_branch:
            cmd.append("--delete-branch")
        run(cmd, capture=True)
    if worktree_target is not None:
        run(["git", "worktree", "remove", "--", str(worktree_target)], cwd=REPO_ROOT, capture=True)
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


def cmd_cleanup(worktrees: list[str], delete_branches: bool, *, force: bool = False) -> int:
    targets = [_validate_worktree_path(raw) for raw in worktrees]
    branches_to_delete: list[str] = []
    for target in targets:
        if not target.exists():
            print(f"Skipping missing worktree path: {target}", flush=True)
            continue
        if delete_branches:
            br_res = run(["git", "branch", "--show-current"], cwd=target, capture=True, check=False)
            if br_res.returncode == 0:
                branch = br_res.stdout.strip()
                if branch and branch not in PROTECTED_BRANCHES and branch not in branches_to_delete:
                    branches_to_delete.append(branch)
        rm_cmd = ["git", "worktree", "remove", *(["--force"] if force else []), "--", str(target)]
        run(rm_cmd, cwd=REPO_ROOT, capture=True)
    if delete_branches:
        for branch in branches_to_delete:
            run(["git", "branch", "-d", "--", branch], cwd=REPO_ROOT, capture=True)
    if _current_branch(REPO_ROOT) == "develop":
        return _fast_forward_develop()
    return 0


def cmd_issue_close(num: str, comment_file: Path) -> int:
    validated_num = _validate_numeric_id(num, "issue number")
    if comment_file.is_symlink():
        raise ValueError(f"Refusing symlink issue close comment file: {comment_file}")
    if FORBIDDEN_STAGE_RE.search(str(comment_file)) or FORBIDDEN_STAGE_RE.search(
        str(comment_file.resolve())
    ):
        raise ValueError(f"Refusing sensitive/secret issue close comment file: {comment_file}")
    try:
        st = os.lstat(comment_file)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Issue close comment file not found: {comment_file}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Issue close comment path must be a regular file: {comment_file}")
    if st.st_size > ISSUE_CLOSE_COMMENT_MAX_BYTES:
        raise ValueError(
            f"Issue close comment file exceeds {ISSUE_CLOSE_COMMENT_MAX_BYTES} bytes: {comment_file}"
        )
    fd = os.open(comment_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened_st = os.fstat(fd)
        if not stat.S_ISREG(opened_st.st_mode):
            raise ValueError(f"Issue close comment path must be a regular file: {comment_file}")
        if opened_st.st_size > ISSUE_CLOSE_COMMENT_MAX_BYTES:
            raise ValueError(
                f"Issue close comment file exceeds {ISSUE_CLOSE_COMMENT_MAX_BYTES} bytes: {comment_file}"
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(ISSUE_CLOSE_COMMENT_MAX_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > ISSUE_CLOSE_COMMENT_MAX_BYTES:
        raise ValueError(
            f"Issue close comment file exceeds {ISSUE_CLOSE_COMMENT_MAX_BYTES} bytes: {comment_file}"
        )
    comment = raw.decode("utf-8")
    if not comment.strip():
        raise ValueError(f"Issue close comment file is empty: {comment_file}")
    res = run(
        ["gh", "issue", "close", validated_num, "--repo", GH_REPO, f"--comment={comment}"],
        capture=True,
        check=False,
    )
    return res.returncode


def cmd_gh_read(
    action: str,
    *,
    state: str = IssueState.OPEN.value,
    limit: int = 30,
    target: str | None = None,
    comments: bool = False,
) -> int:
    gh_action = GhReadAction(action)
    if comments and gh_action is not GhReadAction.ISSUE:
        raise ValueError("comments is only supported for gh-read issue")
    if gh_action is GhReadAction.ISSUES:
        issue_state = IssueState(state)
        validated_limit = _validate_positive_int(limit, "limit")
        cmd = [
            "gh", "issue", "list", "--repo", GH_REPO,
            "--state", issue_state.value, "--limit", str(validated_limit),
        ]
    elif gh_action is GhReadAction.ISSUE:
        num = _validate_numeric_id(target or "", "issue number")
        cmd = ["gh", "issue", "view", num, "--repo", GH_REPO]
        if comments:
            cmd.append("--comments")
    elif gh_action is GhReadAction.CHECKS:
        pr = _validate_numeric_id(target or "", "PR number")
        cmd = ["gh", "pr", "checks", pr, "--repo", GH_REPO]
    elif gh_action is GhReadAction.FAILED_LOGS:
        run_id = _validate_numeric_id(target or "", "run ID")
        cmd = ["gh", "run", "view", run_id, "--repo", GH_REPO, "--log-failed"]
    else:
        raise ValueError(f"Unsupported gh-read action: {action!r}")
    res = run(cmd, capture=True, check=False)
    return res.returncode


def cmd_gh_rerun_failed(run_id: str) -> int:
    validated_id = _validate_numeric_id(run_id, "run ID")
    res = run(
        ["gh", "run", "rerun", validated_id, "--repo", GH_REPO, "--failed"],
        capture=True,
        check=False,
    )
    return res.returncode


def cmd_build_all(ios_out: Path, cert_name: str = DEFAULT_CERT_NAME, *, relaunch: bool = True) -> int:
    rc = cmd_build_mac(cert_name, relaunch=relaunch)
    return rc if rc != 0 else cmd_build_ios(ios_out)


def cmd_ship_prepare(
    version: str,
    worktree: str,
    *,
    merge_prs: list[str] | None = None,
    cleanup_worktrees: list[str] | None = None,
    delete_branches: bool = False,
) -> int:
    _validate_version(version)
    _validate_worktree_path(worktree)
    if merge_prs:
        for pr in merge_prs:
            _validate_numeric_id(pr, "PR number")
    if cleanup_worktrees:
        for raw_wt in cleanup_worktrees:
            _validate_worktree_path(raw_wt)
    current_branch = _current_branch(REPO_ROOT)
    if current_branch != "develop":
        raise RuntimeError(
            f"Refusing ship-prepare: {REPO_ROOT} is on {current_branch!r}, expected 'develop'"
        )

    if merge_prs:
        rc = cmd_merge_pr(merge_prs, mode=MergeMode.SQUASH.value, delete_branch=True, worktree=None)
        if rc != 0:
            return rc
    if cleanup_worktrees:
        rc = cmd_cleanup(cleanup_worktrees, delete_branches=delete_branches)
        if rc != 0:
            return rc
    rc = cmd_sync_develop()
    if rc != 0:
        return rc
    return cmd_bump(version, worktree)


def cmd_ship_finish(
    version: str,
    bump_worktree: str,
    notes_file: Path,
    ios_out: Path,
    *,
    host: str = "jupyter",
    cert_name: str = DEFAULT_CERT_NAME,
    cleanup_worktrees: list[str] | None = None,
    ci_timeout: int = 2400,
    poll_interval: int = 30,
) -> int:
    _validate_version(version)
    _validate_host(host)
    _validate_cert_name(cert_name)
    _validate_positive_int(ci_timeout, "ci-timeout")
    _validate_positive_int(poll_interval, "poll-interval")
    bump_wt_path = _validate_worktree_path(bump_worktree)
    if cleanup_worktrees:
        for raw_wt in cleanup_worktrees:
            _validate_worktree_path(raw_wt)
    if not notes_file.is_file():
        raise FileNotFoundError(f"Release notes file not found: {notes_file}")
    current_branch = _current_branch(REPO_ROOT)
    if current_branch != "develop":
        raise RuntimeError(
            f"Refusing ship-finish: {REPO_ROOT} is on {current_branch!r}, expected 'develop'"
        )

    bump_branch = f"chore/bump-v{version.replace('.', '-')}"
    with tempfile.TemporaryDirectory(prefix="seraph-ship-") as tmp:
        bump_body = Path(tmp) / "bump_pr.md"
        bump_body.write_text(f"Bump Seraph version manifests to `{version}`.\n", encoding="utf-8")
        bump_url = _pr_create_and_get_url(
            bump_wt_path,
            bump_branch,
            "develop",
            f"chore(release): bump version to {version}",
            f"chore(release): bump version to {version}",
            bump_body,
        )
    bump_pr = _extract_pr_number(bump_url)
    print(f"Bump PR: #{bump_pr} ({bump_url})", flush=True)

    _wait_for_pr_ci(bump_pr, ci_timeout, poll_interval)

    rc = cmd_merge_pr([bump_pr], mode=MergeMode.SQUASH.value, delete_branch=True, worktree=None)
    if rc != 0:
        return rc
    rc = cmd_cleanup([str(bump_wt_path)], delete_branches=False)
    if rc != 0:
        return rc
    rc = cmd_sync_develop()
    if rc != 0:
        return rc
    if cleanup_worktrees:
        rc = cmd_cleanup(cleanup_worktrees, delete_branches=False)
        if rc != 0:
            return rc

    release_url = _pr_create_and_get_url(
        REPO_ROOT,
        "develop",
        "main",
        None,
        f"release: Seraph v{version}",
        notes_file,
    )
    release_pr = _extract_pr_number(release_url)
    print(f"Release PR: #{release_pr} ({release_url})", flush=True)

    rc = cmd_sync_develop()
    if rc != 0:
        return rc
    rc = cmd_build_all(ios_out, cert_name)
    if rc != 0:
        return rc

    _wait_for_pr_ci(release_pr, ci_timeout, poll_interval)

    rc = cmd_release(release_pr, version, notes_file)
    if rc != 0:
        return rc
    return cmd_deploy(f"v{version}", host)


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

    p_ic = sub.add_parser("issue-close")
    p_ic.add_argument("num")
    p_ic.add_argument("--comment-file", required=True, type=Path)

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
    p_cln.add_argument("--force", action="store_true")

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
    p_ghr_issue.add_argument("--comments", action="store_true")

    p_ghr_checks = ghr_sub.add_parser(GhReadAction.CHECKS.value)
    p_ghr_checks.add_argument("pr")

    p_ghr_logs = ghr_sub.add_parser(GhReadAction.FAILED_LOGS.value)
    p_ghr_logs.add_argument("run_id")

    p_rerun = sub.add_parser("gh-rerun-failed")
    p_rerun.add_argument("run_id")

    p_sp = sub.add_parser("ship-prepare")
    p_sp.add_argument("--version", required=True)
    p_sp.add_argument("--worktree", required=True)
    p_sp.add_argument("--merge-prs", nargs="+", default=None)
    p_sp.add_argument("--cleanup-worktrees", nargs="+", default=None)
    p_sp.add_argument("--delete-branches", action="store_true")

    p_sf = sub.add_parser("ship-finish")
    p_sf.add_argument("--version", required=True)
    p_sf.add_argument("--bump-worktree", required=True)
    p_sf.add_argument("--notes-file", required=True, type=Path)
    p_sf.add_argument("--ios-out", required=True, type=Path)
    p_sf.add_argument("--host", default="jupyter")
    p_sf.add_argument("--cert-name", default=DEFAULT_CERT_NAME)
    p_sf.add_argument("--cleanup-worktrees", nargs="+", default=None)
    p_sf.add_argument("--ci-timeout", type=int, default=2400)
    p_sf.add_argument("--poll-interval", type=int, default=30)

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
        return cmd_build_all(args.ios_out, args.cert_name, relaunch=not args.no_relaunch)
    if args.cmd == "deploy":
        return cmd_deploy(args.tag, args.host)
    if args.cmd == "deploy-local":
        return cmd_deploy_local(args.tag)
    if args.cmd == "issue-batch":
        return cmd_issue_batch(args.file)
    if args.cmd == "issue-close":
        return cmd_issue_close(args.num, args.comment_file)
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
        return cmd_cleanup(args.worktrees, args.delete_branches, force=args.force)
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
        return cmd_gh_read(
            args.gh_action,
            target=target_val,
            comments=bool(getattr(args, "comments", False)),
        )
    if args.cmd == "gh-rerun-failed":
        return cmd_gh_rerun_failed(args.run_id)
    if args.cmd == "ship-prepare":
        return cmd_ship_prepare(
            args.version,
            args.worktree,
            merge_prs=args.merge_prs,
            cleanup_worktrees=args.cleanup_worktrees,
            delete_branches=args.delete_branches,
        )
    if args.cmd == "ship-finish":
        return cmd_ship_finish(
            args.version,
            args.bump_worktree,
            args.notes_file,
            args.ios_out,
            host=args.host,
            cert_name=args.cert_name,
            cleanup_worktrees=args.cleanup_worktrees,
            ci_timeout=args.ci_timeout,
            poll_interval=args.poll_interval,
        )
    if args.cmd == "worktree-add":
        return cmd_worktree_add(args.pairs, args.base)
    if args.cmd == "bump":
        return cmd_bump(args.version, args.worktree)
    if args.cmd == "release":
        return cmd_release(args.pr, args.version, args.notes_file)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

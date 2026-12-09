"""Finite managed package build/status and keyless owned-host lifecycle probe."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import os
import shutil
import signal
import subprocess
import sys

from .bridge import CordisHost
from .tree_channel import SpawnedTree
from .composition import (CHILD_ENV, CORDIS_VERSION, NODE_PROBE_LIVENESS_SECONDS, NPM_VERSION, PACKAGE_ROOT,
                          CompositionBlocked, _trusted_file, reviewed_composition, reviewed_node, version_manager_shim)


def _npm_env(node: Path) -> dict[str, str]:
    # npm loads configuration even for --version. Keep both commands private.
    return {**CHILD_ENV, "PATH": str(node.parent) + os.pathsep + os.defpath,
            "HOME": str(PACKAGE_ROOT / ".build-home"),
            "npm_config_userconfig": str(PACKAGE_ROOT / ".absent-user-npmrc"),
            "npm_config_globalconfig": str(PACKAGE_ROOT / ".absent-global-npmrc"),
            "npm_config_update_notifier": "false", "npm_config_audit": "false"}


def _check_npm_configuration() -> None:
    # --prefix fixes project lookup here; none of these config files is reviewed.
    # lstat also rejects broken symlinks; inspection errors must fail closed.
    for name in (".npmrc", ".absent-user-npmrc", ".absent-global-npmrc"):
        try:
            (PACKAGE_ROOT / name).lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise CompositionBlocked("npm_configuration_unreviewed") from exc
        raise CompositionBlocked("npm_configuration_unreviewed")


def reviewed_npm(node: Path) -> Path:
    """Prefer an exact bundled pin, then an independently installed trusted CLI."""
    _check_npm_configuration()
    bundled = node.parent.parent / "lib/node_modules/npm/bin/npm-cli.js"
    found = shutil.which("npm")
    candidates = [bundled, *([Path(found)] if found else [])]
    present = False
    seen: set[Path] = set()
    # npm versions that answered but are not the pin: the honest reason is a mismatch.
    other_versions: list[str] = []
    timed_out: list[Path] = []
    for candidate in candidates:
        try:
            npm = candidate.resolve(strict=True)
        except FileNotFoundError:
            continue
        if npm in seen:
            continue
        seen.add(npm)
        if version_manager_shim(candidate) or version_manager_shim(npm):
            # An asdf/mise/nodenv/volta shim needs the operator's shell: it is never run or counted.
            continue
        present = True
        _trusted_file(npm)
        if npm.suffix != ".js":
            raise CompositionBlocked("unreviewed_runtime_path")
        try:
            result = subprocess.run([str(node), str(npm), "--prefix", str(PACKAGE_ROOT), "--version"], env=_npm_env(node), cwd=PACKAGE_ROOT,
                                    close_fds=True, capture_output=True, check=True,
                                    timeout=NODE_PROBE_LIVENESS_SECONDS)
            version = result.stdout.decode("ascii").strip()
            if version == NPM_VERSION:
                return npm
            if version:
                other_versions.append(version)
        except subprocess.TimeoutExpired:
            timed_out.append(candidate)
        except (OSError, UnicodeError, subprocess.SubprocessError):
            continue
    if bundled in timed_out:
        # The preferred, bundled npm may well be the pin: its check, not a mismatch elsewhere, is the cause.
        raise CompositionBlocked("npm_check_timed_out", BUSY_DETAIL.format(step="npm --version"))
    if other_versions:
        found_versions = ", ".join(sorted(set(other_versions)))
        raise CompositionBlocked("npm_version_mismatch", NPM_MISMATCH_DETAIL.format(found=found_versions, node=node))
    if timed_out:
        raise CompositionBlocked("npm_check_timed_out", BUSY_DETAIL.format(step="npm --version"))
    raise CompositionBlocked("npm_unsupported" if present else "npm_missing")


# The exact npm pin is a reviewed supply-chain rule; the fix is a Node that bundles it.
NPM_MISMATCH_DETAIL = (f"npm {NPM_VERSION} is required to build the Cordis runtime; the Node at {{node}} bundles npm "
                       f"{{found}}. Fix: install Node 24.13.1 (it bundles npm {NPM_VERSION}) and set CORDIS_NODE_PATH "
                       "to its node binary (or pass it with --node).")


# A step that outlived its bound on a busy machine (#1454): say so, never a support verdict.
BUSY_DETAIL = ("{step} did not finish in time; the machine is probably too busy. Fix: rerun when the machine is "
               "less busy.")
# The TypeScript build's bound; past it the build is reported as build_timed_out.
BUILD_TIMEOUT_SECONDS = 60


def _run_build(node: Path, npm: Path) -> int:
    """``npm run build`` in its own process group, so a timeout or interrupt also stops the tsc it started."""
    # The group no longer gets the terminal's signals: a SIGTERM or SIGHUP to this CLI stops it too
    # (an ignored SIGHUP, e.g. under nohup, stays ignored).
    previous = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP)}
    for number, handler in previous.items():
        if handler is not signal.SIG_IGN:
            signal.signal(number, _stop_build)
    try:
        process = subprocess.Popen([str(node), str(npm), "--prefix", str(PACKAGE_ROOT), "run", "build"], cwd=PACKAGE_ROOT,
                                   env=_npm_env(node), close_fds=True, start_new_session=True)
        try:
            return process.wait(timeout=BUILD_TIMEOUT_SECONDS)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _stop_build(number: int, _frame: object) -> None:
    raise KeyboardInterrupt(f"signal {number}")


def build(node_path: Path | None) -> int:
    try:
        node, _ = reviewed_node(node_path)
        npm = reviewed_npm(node)
        # Build never installs dependencies or reads operator npm configuration.
        if not (PACKAGE_ROOT / "node_modules/typescript/bin/tsc").is_file():
            raise CompositionBlocked("build_dependencies_missing")
        _check_npm_configuration()
        returncode = _run_build(node, npm)
        if returncode:
            return returncode
        reviewed_composition(node_path=node)
        return 0
    except subprocess.TimeoutExpired:
        print(json.dumps({"state": "blocked", "reason": "build_timed_out",
                          "detail": BUSY_DETAIL.format(step=f"The Cordis build ({BUILD_TIMEOUT_SECONDS} s bound)")}))
        return 1
    except (CompositionBlocked, OSError, UnicodeError, subprocess.SubprocessError) as exc:
        blocked = {"state": "blocked", "reason": exc.reason if isinstance(exc, CompositionBlocked) else "build_failed"}
        if isinstance(exc, CompositionBlocked) and exc.detail:
            blocked["detail"] = exc.detail
        print(json.dumps(blocked))
        return 1


async def probe(node_path: Path | None) -> int:
    # A diagnostic: it runs bootstrap.js as its own program for one session, never inside the application (#1211).
    host = CordisHost(node_path=node_path, channel=SpawnedTree())
    try:
        if not await host.start():
            print(json.dumps(host.snapshot()))
            return 1
        await host.request()
    finally:
        await host.stop(preserve_blocked=host.state == "blocked")
    snapshot = host.snapshot()
    print(json.dumps(snapshot))
    return 0 if snapshot["cleanup"]["state"] == "clean" and snapshot["cleanup"]["process_reaped"] and snapshot["cleanup"]["cordis_disposal"] == "confirmed" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "build", "probe"))
    parser.add_argument("--node", type=Path, help="explicit reviewed Node executable; never persisted as configuration")
    args = parser.parse_args()
    if args.node is not None and not args.node.is_absolute():
        parser.error("--node must be an absolute path")
    if args.command == "build":
        return build(args.node)
    if args.command == "probe":
        return asyncio.run(probe(args.node))
    try:
        reviewed = reviewed_composition(node_path=args.node)
        print(json.dumps({"state": "available", "runtime_role": "lifecycle_host", "reason": None,
                          "cordis_version": CORDIS_VERSION, "node_version": reviewed.node_version,
                          "profile_id": reviewed.profile["profile_id"], "process_started": False,
                          "note": "Package preflight only; live readiness is /api/runtime/status.cordis_runtime"}))
        return 0
    except CompositionBlocked as exc:
        blocked = {"state": "blocked", "runtime_role": "lifecycle_host", "reason": exc.reason,
                   "cordis_version": CORDIS_VERSION, "process_started": False}
        if exc.detail:
            blocked["detail"] = exc.detail
        print(json.dumps(blocked))
        return 1


if __name__ == "__main__":
    sys.exit(main())

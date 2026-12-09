"""Native host production helpers for ``manage.sh -e prod host`` (#1138).

Dependency-free, like ``production_preflight.py`` and ``workspace_cli.py``:
``manage.sh`` runs it on the host before the backend exists, so it imports only
the standard library and the workspace owner-lease code.

- ``stamp-write`` / ``stamp-check``: the content-based build stamp written by
  ``host build``. It hashes the backend lockfile, the frontend lockfile and
  source tree, and the reviewed Cordis package inputs, so ``host up`` can tell
  that the installed environment and the built cockpit match this checkout.
  Nothing in the stamp is a time.
- ``lease``: exit 0 when free, 3 when held, 4 when unresolvable: whether the workspace owner lease (the lock that a running backend
  and backup/restore/rollback share) is free right now. A non-blocking try,
  released at once; it never waits.
- ``unit``: the systemd user unit text that ``host unit`` prints.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Iterable, Mapping, Sequence


STAMP_SCHEMA = "seraph.native-host-build.v1"
STAMP_NAME = ".seraph-host-build.json"
UNIT_NAME = "seraph-host.service"
REPO_ROOT = Path(__file__).resolve().parents[1]

# Frontend inputs that change the built bundle. Test files are included on
# purpose: a stale stamp only asks for a rebuild, it never serves old code.
FRONTEND_FILES = ("index.html", "package.json", "vite.config.ts", "tsconfig.json", "tsconfig.app.json",
                  "tsconfig.node.json", "tailwind.config.ts", "postcss.config.js")
FRONTEND_TREES = ("src", "public")
CORDIS_FILES = ("package.json", "package-lock.json", "profile.json", "tsconfig.json")
CORDIS_TREES = ("src",)


def _hash_files(root: Path, files: Iterable[str], trees: Iterable[str]) -> str:
    """sha256 over sorted (relative path, content) pairs; absent inputs count as absent."""
    entries: list[tuple[str, Path | None]] = []
    for name in files:
        path = root / name
        entries.append((name, path if path.is_file() else None))
    for tree in trees:
        base = root / tree
        if not base.is_dir():
            entries.append((tree + "/", None))
            continue
        for directory, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(name for name in dirnames if name != "node_modules")
            for filename in sorted(filenames):
                path = Path(directory) / filename
                entries.append((path.relative_to(root).as_posix(), path))
    digest = hashlib.sha256()
    for name, path in sorted(entries, key=lambda item: item[0]):
        digest.update(name.encode("utf-8") + b"\x00")
        if path is None:
            digest.update(b"absent\x00")
        else:
            digest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii") + b"\x00")
    return digest.hexdigest()


def build_inputs(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    """The content digests a native build depends on."""
    return {
        "backend_lockfile": _hash_files(repo_root / "backend", ("uv.lock", "pyproject.toml"), ()),
        "frontend_lockfile": _hash_files(repo_root / "frontend", ("package-lock.json",), ()),
        "frontend_source": _hash_files(repo_root / "frontend", FRONTEND_FILES, FRONTEND_TREES),
        "cordis_package": _hash_files(repo_root / "runtime" / "cordis", CORDIS_FILES, CORDIS_TREES),
    }


def stamp_path(repo_root: Path = REPO_ROOT) -> Path:
    # Inside the built bundle, so deleting or rebuilding dist drops the stamp
    # with it. The static cockpit server never serves dot files.
    return repo_root / "frontend" / "dist" / STAMP_NAME


def write_stamp(repo_root: Path = REPO_ROOT) -> Path:
    path = stamp_path(repo_root)
    if not (path.parent / "index.html").is_file():
        raise FileNotFoundError("frontend/dist/index.html is missing; the frontend build did not complete")
    payload = {"schema": STAMP_SCHEMA, "inputs": build_inputs(repo_root)}
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return path


def stamp_status(repo_root: Path = REPO_ROOT) -> tuple[str, str]:
    """("ready" | "missing" | "stale" | "invalid", operator detail). Names inputs, never contents."""
    path = stamp_path(repo_root)
    if not (repo_root / "frontend" / "dist" / "index.html").is_file():
        return "missing", "frontend/dist/index.html is missing; run ./manage.sh -e prod host build"
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "missing", "no native build stamp; run ./manage.sh -e prod host build"
    except (OSError, ValueError):
        return "invalid", "the native build stamp is unreadable; run ./manage.sh -e prod host build"
    if not isinstance(recorded, dict) or recorded.get("schema") != STAMP_SCHEMA or not isinstance(
            recorded.get("inputs"), dict):
        return "invalid", "the native build stamp has an unknown shape; run ./manage.sh -e prod host build"
    current = build_inputs(repo_root)
    changed = sorted(name for name, digest in current.items() if recorded["inputs"].get(name) != digest)
    if changed:
        return "stale", f"changed since the last host build: {', '.join(changed)}; run ./manage.sh -e prod host build"
    return "ready", "the backend environment and the built cockpit match this checkout"


def workspace_lease_free(env: Mapping[str, str], *, base_dir: Path = REPO_ROOT) -> tuple[bool, str]:
    """(free, reason). A non-blocking try of the owner lease, released at once."""
    from src.workspace.production import (DuplicateWorkspaceOwnerError, ProductionWorkspaceError,
                                          _open_fenced_lock, resolve_production_workspace)
    import fcntl

    try:
        workspace = resolve_production_workspace(env, base_dir=base_dir)
        descriptor = _open_fenced_lock(workspace, exclusive=True)
    except DuplicateWorkspaceOwnerError:
        return False, "production_workspace_owner_busy"
    except ProductionWorkspaceError as exc:
        return False, exc.reason_code
    try:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)
    return True, "free"


def _systemd_quote(value: str) -> str:
    """One systemd command-line word: double-quoted, with ``\\``, ``"`` and ``%`` escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _version_manager_shim(path: str) -> str | None:
    try:
        from src.runtime_plugins.composition import version_manager_shim
    except ImportError:  # a bare python3 without the backend environment: say nothing extra
        return None
    return version_manager_shim(Path(path))


def unit_text(repo_root: Path = REPO_ROOT, *, node_path: str | None = None) -> str:
    """The systemd user unit for ``host run``: no secrets, no environment lines.

    ``manage.sh`` reads ``.env.prod`` itself. Seraph adds no restart or stop
    timing of its own; systemd's defaults (stop timeout, start rate limit)
    stay in force. ``KillMode=mixed`` sends SIGTERM to the server only, like
    ``host down``, so it can stop agent commands and release the workspace in
    order; systemd then kills anything left in the unit. The repository path is quoted, so a path with spaces or
    ``%`` works. systemd's user ``PATH`` is short, so the header names the
    Node the Cordis runtime would use and how to pin it.
    """
    root = str(repo_root)
    node_line = (f"# Node found now: {node_path}. Pin it with CORDIS_NODE_PATH={node_path} in .env.prod."
                 if node_path else
                 "# No Node was found on PATH: set CORDIS_NODE_PATH (absolute) in .env.prod for the Cordis runtime.")
    manager = _version_manager_shim(node_path) if node_path else None
    if manager:
        # A shim cannot run under systemd; never suggest pinning it.
        which = "its `which node`" if manager == "version manager" else f"`{manager} which node`"
        node_line = (f"# Node on PATH ({node_path}) is a version-manager shim ({manager}), which cannot run here: set "
                     f"CORDIS_NODE_PATH in .env.prod to the real node (what {which} prints).")
    return "\n".join((
        f"# Seraph native production host (#1138). Save as ~/.config/systemd/user/{UNIT_NAME},",
        f"# then: systemctl --user daemon-reload && systemctl --user enable --now {UNIT_NAME}",
        "# Start on boot without a login also needs: loginctl enable-linger \"$USER\" (Seraph never runs it).",
        "# systemd's user PATH may not include your Node (asdf, nvm, Homebrew): Seraph then starts",
        "# management-only. Set CORDIS_NODE_PATH in .env.prod; manage.sh reads it there.",
        node_line,
        "[Unit]",
        "Description=Seraph (native production host)",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=exec",
        f"WorkingDirectory={root.replace('%', '%%')}",
        f"ExecStart={_systemd_quote(root + '/manage.sh')} -e prod host run",
        "KillMode=mixed",
        "KillSignal=SIGTERM",
        "Restart=on-failure",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("stamp-write", "stamp-check", "lease", "unit"))
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    if args.command == "stamp-write":
        try:
            write_stamp(args.repo_root)
        except (OSError, FileNotFoundError) as exc:
            print(f"native build stamp not written: {exc}", file=sys.stderr)
            return 1
        print("native build stamp written")
        return 0
    if args.command == "stamp-check":
        status, detail = stamp_status(args.repo_root)
        print(json.dumps({"status": status, "detail": detail}, sort_keys=True))
        return 0 if status == "ready" else 1
    if args.command == "lease":
        free, reason = workspace_lease_free(os.environ, base_dir=args.repo_root)
        print(json.dumps({"free": free, "reason": reason}, sort_keys=True))
        # 3: another owner holds it; 4: the workspace cannot be checked.
        return 0 if free else 3 if reason == "production_workspace_owner_busy" else 4
    node = os.environ.get("CORDIS_NODE_PATH") or shutil.which("node")
    sys.stdout.write(unit_text(args.repo_root, node_path=node))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

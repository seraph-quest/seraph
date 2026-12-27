#!/usr/bin/env python3
"""Decide which CI test suites a pull request's changed files can affect (#1493).

Reads the changed paths (one per line, or NUL-separated with ``--null``) on
standard input and prints GitHub Actions step outputs, ``name=true|false``:

``backend``
    The backend suites (16 shards, changed-test stress, quarantine lane,
    container sandbox, determinism check). True when any path is outside
    ``frontend/`` and ``docs/``.
``frontend``
    ``frontend-tests`` and ``pixel-ui-tests``. True when a path is under
    ``frontend/``, or is outside the areas the frontend tests are known not
    to read (``backend/``, ``docs/``, ``daemon/``, ``seraph-rs/``).
``daemon``
    ``daemon-tests``. True when a path is under ``daemon/`` or ``seraph-rs/``,
    or is outside ``backend/``, ``frontend/``, and ``docs/``.
``cross_read``
    The backend test files listed in ``backend/tests/cross_area_reads.txt``
    (those that read ``frontend/`` or ``docs/``). True when the backend suites
    do not run but ``frontend/`` or ``docs/`` changed.

Shared paths make every suite run: CI and workflow files (``.github/``),
root ``scripts/``, ``deploy/``, and dependency manifests, lockfiles and
toolchain settings anywhere (``pyproject.toml``, ``uv.lock``,
``package.json``, ``package-lock.json``, ``requirements*.txt``, ``.npmrc``,
``.nvmrc``, ``.node-version``, ``.python-version``, ``.tool-versions``). An
empty list also runs everything, and so does ``--all``, which the workflow
passes for pushes and for pull requests into ``main``. ``docs-contract`` always runs and is
not decided here.

A path that is in no known area is treated like a shared one, so a new
top-level directory runs everything until someone decides otherwise.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass

SHARED_PREFIXES = (".github/", "scripts/", "deploy/")
SHARED_NAMES = frozenset({
    "pyproject.toml", "uv.lock", "package.json", "package-lock.json",
    # Install and toolchain settings: backend CI installs frontend/'s packages too.
    ".npmrc", ".nvmrc", ".node-version", ".python-version", ".tool-versions",
})
# Directories whose changes are confined to their own suites.
AREAS = ("backend", "frontend", "docs", "daemon")
# Subtrees outside frontend/ whose TypeScript/React UI code is isolated from
# backend tests. ``packages/pixel-ui/`` is intentionally excluded (treated as
# shared) because backend contract tests (for example,
# ``test_near_tee_vertical_journeys.py::test_every_route_block_reason_has_work_board_text``)
# read ``packages/pixel-ui/src/lib/humanErrors.ts`` while
# ``backend/tests/support/cross_area_reads.py`` only tracks ``frontend/`` and ``docs/``.
FRONTEND_SUBTREES: tuple[str, ...] = ()
# Native Rust/Tauri workspace subtree tested by daemon-tests (and backend suites).
DAEMON_SUBTREES = (
    "seraph-rs/",
)


@dataclass(frozen=True)
class Selection:
    backend: bool
    frontend: bool
    daemon: bool
    cross_read: bool

    def outputs(self) -> str:
        return "".join(f"{name}={'true' if getattr(self, name) else 'false'}\n"
                       for name in ("backend", "frontend", "daemon", "cross_read"))


EVERYTHING = Selection(backend=True, frontend=True, daemon=True, cross_read=False)


def area_of(path: str) -> str:
    """``backend``, ``frontend``, ``docs``, ``daemon`` or ``shared``."""
    name = path.rsplit("/", 1)[-1]
    if (path.startswith(SHARED_PREFIXES) or name in SHARED_NAMES
            or (name.startswith("requirements") and name.endswith(".txt"))):
        return "shared"
    if path.startswith(FRONTEND_SUBTREES):
        return "frontend"
    if path.startswith(DAEMON_SUBTREES):
        return "daemon"
    top = path.split("/", 1)[0]
    if "/" in path and top in AREAS:
        return top
    return "shared"


def select(paths: list[str]) -> Selection:
    paths = [path.strip() for path in paths if path.strip()]
    if not paths:
        return EVERYTHING
    areas = {area_of(path) for path in paths}
    if "shared" in areas:
        return EVERYTHING
    backend = bool(areas - {"frontend", "docs"})
    return Selection(
        backend=backend,
        frontend="frontend" in areas,
        daemon="daemon" in areas,
        cross_read=not backend,
    )


def explain(paths: list[str], selection: Selection) -> str:
    lines = [f"{len(paths)} changed path(s)."]
    shared = sorted(path for path in paths if path.strip() and area_of(path.strip()) == "shared")
    if not paths:
        lines.append("No changed paths given: every suite runs.")
    elif shared:
        lines.append("Shared or unknown paths, so every suite runs: " + ", ".join(shared[:10])
                     + (" ..." if len(shared) > 10 else ""))
    for name, value in (("backend suites", selection.backend), ("frontend-tests", selection.frontend),
                        ("daemon-tests", selection.daemon)):
        lines.append(f"- {name}: {'run' if value else 'skip'}")
    cross = ("run" if selection.cross_read
             else "covered by the backend suites" if selection.backend else "skip")
    lines.append(f"- backend tests that read frontend/ or docs/ (backend-cross-read): {cross}")
    lines.append("- docs-contract: run (always)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--all", action="store_true",
                        help="run every suite (pushes, pull requests into main); ignore standard input")
    parser.add_argument("--null", action="store_true", help="paths on standard input are NUL-separated")
    parser.add_argument("--summary-file", help="append a Markdown explanation here (GITHUB_STEP_SUMMARY)")
    args = parser.parse_args(argv)
    if args.all:
        paths: list[str] = []
        selection = EVERYTHING
    else:
        data = sys.stdin.read()
        paths = [path for path in data.split("\0" if args.null else "\n") if path.strip()]
        selection = select(paths)
    text = "Every suite runs (a push, or a pull request into main)." if args.all else explain(paths, selection)
    sys.stdout.write(selection.outputs())
    sys.stderr.write(text + "\n")
    if args.summary_file:
        with open(args.summary_file, "a", encoding="utf-8") as summary:
            summary.write("### Suites selected by changed files\n\n" + text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

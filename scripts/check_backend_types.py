#!/usr/bin/env python3
"""Ratchet backend mypy type errors against a checked-in per-module baseline.

The check runs the pinned mypy invocation from ``backend/pyproject.toml``
(``[tool.mypy]``: ``files = ["src"]``, ``mypy_path = ["."]``,
``python_version = "3.12"``) with ``backend/`` as the working directory, so the
src-layout ``src.*`` imports resolve, and counts the type errors per module
(#1517). mypy is a locked dev dependency of the backend (`uv.lock`), so the
same mypy version runs locally and in CI; the invocation stays non-strict on
the existing code, and Ruff (lint) is deliberately not part of this gate.

The per-module counts must equal ``scripts/typecheck_baseline.json`` exactly,
so the numbers only go down, mirroring the determinism ratchet
(``scripts/check_test_determinism.py``, #1218). A module whose count is above
its baseline fails: fix the new type errors. A module whose count is below its
baseline also fails until the baseline is lowered with ``--update``, so a fix
lands as a reviewed baseline edit rather than silent drift. ``--update`` never
raises a count and refuses to write while mypy could not run or while any
module is above its baseline; accepting more errors than the baseline holds
requires a reviewed hand edit of the baseline file.

Baseline keys are module paths relative to ``backend/`` (e.g.
``src/api/operator.py``), and only modules with at least one error carry an
entry. A renamed module keeps its entry with ``--rename OLD NEW`` (backend-
relative paths, repeatable); a deleted module's entry leaves with ``--update``.

Exit codes: 0 when the counts match the baseline, 1 when a module is above or
below its baseline (or the baseline cannot be read), and 2 when the tooling
itself failed (mypy missing, mypy crashed, or the output could not be parsed
against mypy's own summary).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
BASELINE = ROOT / "scripts" / "typecheck_baseline.json"

# mypy diagnostic lines: ``src/foo.py:12: error: message [code]``; the line
# number is optional (module-level errors), and notes are follow-up context,
# not counted errors.
ERROR_LINE = re.compile(r"^(?P<path>[^:\n]+\.py)(?::(?P<line>\d+))?: error:(?P<message>.*)$")
# mypy pluralizes both summaries ("Found 1 error in 1 file"), and a blocked run
# ("errors prevented further checking") could not have checked everything, so
# it is a hard failure rather than a parsable count.
SUMMARY_ERRORS = re.compile(r"^Found (?P<errors>\d+) errors? in (?P<files>\d+) files?"
                            r"(?: \(checked (?P<checked>\d+) source files?\))?")
SUMMARY_BLOCKED = re.compile(r"^Found \d+ errors? in \d+ files? \(errors prevented further checking\)")
SUMMARY_CLEAN = re.compile(r"^Success: no issues found in (?P<checked>\d+) source files?")

BASELINE_DESCRIPTION = (
    "Per-module mypy type-error counts for scripts/check_backend_types.py (#1517). "
    "Counts may only go down: lower them with --update after fixing errors. "
    "Raising a count requires a reviewed hand edit of this file."
)
# The ratchet runs through the backend environment, so the documented update
# command is the one CI-equivalent environments can run without extra setup.
UPDATE_COMMAND = "uv run python ../scripts/check_backend_types.py --update (from backend/)"


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    message: str


@dataclass
class RunResult:
    findings: list[Finding]
    counts: dict[str, int]
    error_total: int | None
    file_total: int | None
    checked_total: int | None


def run_mypy(backend_dir: Path) -> RunResult:
    """Run the pinned mypy invocation and parse its diagnostics.

    Exit code 2 is returned by ``main`` as a hard failure; this function raises
    ``SystemExit(2)`` with the reason when the tooling itself is broken.
    """
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "mypy"],
            cwd=backend_dir,
            capture_output=True,
            text=True,
        )
    except OSError as error:
        print(f"backend typecheck: cannot run mypy: {error}", file=sys.stderr)
        raise SystemExit(2)
    if completed.returncode not in (0, 1):
        print(f"backend typecheck: mypy failed to run (exit {completed.returncode}); "
              f"stderr:\n{completed.stderr.strip()}", file=sys.stderr)
        raise SystemExit(2)

    findings: list[Finding] = []
    counts: dict[str, int] = {}
    error_total: int | None = None
    file_total: int | None = None
    checked_total: int | None = None
    for line in completed.stdout.splitlines():
        if SUMMARY_BLOCKED.match(line):
            print("backend typecheck: mypy could not finish checking the tree "
                  "(errors prevented further checking); the run is incomplete", file=sys.stderr)
            raise SystemExit(2)
        match = ERROR_LINE.match(line)
        if match:
            path = match["path"]
            counts[path] = counts.get(path, 0) + 1
            findings.append(Finding(path, int(match["line"] or 0), match["message"].strip()))
            continue
        summary = SUMMARY_ERRORS.match(line)
        if summary:
            error_total = int(summary["errors"])
            file_total = int(summary["files"])
            checked_total = int(summary["checked"]) if summary["checked"] else None
            continue
        clean = SUMMARY_CLEAN.match(line)
        if clean:
            checked_total = int(clean["checked"])

    # The parsed counts must agree with mypy's own summary, so a parser that
    # silently drops or double-counts diagnostics fails loudly instead of
    # ratcheting against wrong numbers.
    if completed.returncode == 0:
        if findings:
            print("backend typecheck: mypy reported success but produced error lines; "
                  "cannot trust the run", file=sys.stderr)
            raise SystemExit(2)
        return RunResult(findings, counts, 0, 0, checked_total)
    if error_total is None or file_total is None:
        tail = "\n".join(completed.stdout.splitlines()[-5:])
        print("backend typecheck: mypy reported errors but no parsable summary; "
              f"stdout tail:\n{tail}", file=sys.stderr)
        raise SystemExit(2)
    if error_total != len(findings) or file_total != len(counts):
        print(f"backend typecheck: parsed {len(findings)} errors in {len(counts)} files but mypy's "
              f"summary says {error_total} errors in {file_total} files; cannot trust the run",
              file=sys.stderr)
        raise SystemExit(2)
    return RunResult(findings, counts, error_total, file_total, checked_total)


def load_baseline(path: Path) -> dict[str, int]:
    data = json.loads(path.read_text(encoding="utf-8"))
    files = data.get("files")
    if not isinstance(files, dict):
        raise ValueError(f"{path}: missing 'files' mapping")
    for module, count in files.items():
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValueError(f"{path}: invalid entry for {module!r}")
    return files


def write_baseline(path: Path, counts: dict[str, int]) -> None:
    payload = {
        "description": BASELINE_DESCRIPTION,
        "files": dict(sorted(counts.items())),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def compare(current: dict[str, int], baseline: dict[str, int]
            ) -> tuple[list[tuple[str, int, int]], list[tuple[str, int, int]]]:
    above: list[tuple[str, int, int]] = []
    below: list[tuple[str, int, int]] = []
    for module in sorted(set(current) | set(baseline)):
        have = current.get(module, 0)
        allowed = baseline.get(module, 0)
        if have > allowed:
            above.append((module, have, allowed))
        elif have < allowed:
            below.append((module, have, allowed))
    return above, below


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend-dir", type=Path, default=BACKEND_DIR, help=argparse.SUPPRESS)
    parser.add_argument("--baseline", type=Path, default=BASELINE, help="baseline JSON path")
    parser.add_argument(
        "--update",
        action="store_true",
        help="lower baseline counts to the current counts (never raises one); creates a missing baseline",
    )
    parser.add_argument("--list", action="store_true", help="print every counted type error")
    parser.add_argument(
        "--rename", nargs=2, metavar=("OLD", "NEW"), action="append", default=[],
        help="move a renamed module's baseline entry (backend-relative paths, e.g. src/api/a.py); "
             "repeatable",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    backend_dir = args.backend_dir.resolve()
    if importlib.util.find_spec("mypy") is None:
        print("backend typecheck: mypy is not installed in this interpreter; install the backend "
              "dev environment first: cd backend && uv sync --locked --group dev", file=sys.stderr)
        return 2
    result = run_mypy(backend_dir)
    current = result.counts

    if args.list:
        for finding in result.findings:
            location = f"{finding.path}:{finding.line}" if finding.line else finding.path
            print(f"{location}: error: {finding.message}")

    if args.update and not args.baseline.exists():
        write_baseline(args.baseline, current)
        print(f"backend typecheck: wrote new baseline {args.baseline} ({len(result.findings)} errors)")
        return 0

    try:
        baseline = load_baseline(args.baseline)
    except (OSError, ValueError) as error:
        print(f"backend typecheck: cannot read baseline: {error}", file=sys.stderr)
        return 1
    if args.rename:
        for old, new in args.rename:
            if not (backend_dir / new).is_file():
                print(f"backend typecheck: --rename: {new} does not exist", file=sys.stderr)
                return 1
            if old not in baseline:
                print(f"backend typecheck: --rename: {old} has no baseline entry", file=sys.stderr)
                return 1
            if new in baseline:
                print(f"backend typecheck: --rename: {new} already has a baseline entry; "
                      f"merge by hand", file=sys.stderr)
                return 1
            baseline[new] = baseline.pop(old)
        write_baseline(args.baseline, dict(sorted(baseline.items())))
        print(f"backend typecheck: moved {len(args.rename)} baseline entr"
              f"{'y' if len(args.rename) == 1 else 'ies'}")

    above, below = compare(current, baseline)
    by_module: dict[str, list[Finding]] = {}
    for finding in result.findings:
        by_module.setdefault(finding.path, []).append(finding)
    for module, have, allowed in above:
        print(f"{module}: type-error count {have} is above the baseline {allowed}. "
              f"Fix the new type errors listed below; the baseline only goes down "
              f"({UPDATE_COMMAND} never raises a count, and accepting more requires a "
              f"reviewed hand edit of the baseline).", file=sys.stderr)
        for finding in by_module.get(module, []):
            location = f"{finding.path}:{finding.line}" if finding.line else finding.path
            print(f"  {location}: error: {finding.message}", file=sys.stderr)

    if args.update:
        if above:
            print("backend typecheck: --update never raises a count; fix the modules above first",
                  file=sys.stderr)
            return 1
        write_baseline(args.baseline, current)
        print(f"backend typecheck: baseline lowered for {len(below)} entr"
              f"{'y' if len(below) == 1 else 'ies'}")
        return 0

    missing = sorted({module for module, *_ in below if not (backend_dir / module).is_file()})
    for module, have, allowed in below:
        if module in missing:
            continue
        print(f"{module}: type-error count {have} is below the baseline {allowed}. "
              f"Lower the baseline: {UPDATE_COMMAND}", file=sys.stderr)
    for module in missing:
        print(f"{module}: has a baseline entry but no longer exists. If it was renamed: "
              f"uv run python ../scripts/check_backend_types.py --rename {module} <new path> "
              f"(from backend/). If it was deleted: {UPDATE_COMMAND}.", file=sys.stderr)
    if above or below:
        return 1
    checked = f" of {result.checked_total} modules" if result.checked_total else ""
    print(f"backend typecheck: ok ({result.error_total} type errors in {result.file_total}"
          f"{checked}; baseline matches exactly)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
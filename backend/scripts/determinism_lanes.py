"""Stress, classification and triage lanes for backend tests (#1220).

Run from ``backend/``. Every lane prints the seeds it used and never retries a
test to turn a job green: a rerun only classifies a failure that already
failed the job.

``stress``
    Run the test files a pull request touches ``--runs`` times (20 by default)
    under CPU contention (twice as many busy processes as cores), each run in
    a new seeded random order. Every run must pass. Failing nodes are then
    classified.
``classify``
    Read JUnit reports, rerun each failed node ``--runs`` times alone, and
    print ``deterministic`` or ``intermittent, k of N``. Always exits non-zero
    when there was a failure to classify.
``triage``
    The step before an issue is titled "Flaky": run one node ``--runs`` times
    (50 by default) alone and once in its original file order, and print the
    counts to record in the issue.
``stress-frontend``
    The frontend counterpart of ``stress`` (#1555): the frontend test files a
    pull request adds or changes run ``--runs`` times under the same CPU
    contention, each run a fresh vitest process with no retries. It stops at
    the first failing run and says which run it was.

``classify`` and ``stress`` can also write the verdicts they print as
``CLASSIFIED <node>: <verdict>`` to a small JSON file (``--report-json``), so
the daily workflow's report job can list them in its issue
(``scripts/determinism_report.py``).
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import json
import multiprocessing
import os
import random
import re
import signal
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
FRONTEND = BACKEND.parent / "frontend"
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    from scripts.backend_test_shards import load_measured_durations
    from scripts.run_backend_test_shard import pytest_invocations_for_target
except ModuleNotFoundError:  # pragma: no cover - CI script entrypoint fallback
    from backend_test_shards import load_measured_durations
    from run_backend_test_shard import pytest_invocations_for_target

TEST_FILE = re.compile(r"^backend/(tests/(?:.+/)?test_[^/]+\.py)$")
BACKEND_SOURCE_FILE = re.compile(r"^backend/(src/(?:.+/)?[^/]+\.py)$")
FRONTEND_TEST_FILE = re.compile(r"^frontend/((?:src/(?:.+/)?)?[^/]+\.test\.tsx?)$")
FRONTEND_SOURCE_FILE = re.compile(r"^frontend/((?:src/(?:.+/)?)?[^/]+\.tsx?)$")
FRONTEND_IMPORT_SPECIFIER = re.compile(
    r"""(?:(?:import|export)\s+(?:[^'"]*?\s+from\s+)?|import\s*\(\s*|vi\.mock\s*\(\s*)['"](\.[^'"]*)['"]"""
)
FRONTEND_SOURCE_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs")
DEFAULT_RUN_TIMEOUT_SECONDS = 900
# Placeholder cases the shard runner writes when pytest left no report.
SYNTHETIC_CASES = frozenset({"shard-runner-timeout", "invocation-crashed"})
# pytest exit codes that mean the node did not run (usage, internal, interrupted, none collected).
NOT_RUN_CODES = frozenset({2, 3, 4, 5})
NO_TESTS_COLLECTED = 5
# Below this many completed reruns a deadline-cut classification is reported
# as insufficient rather than as a verdict.
MIN_CLASSIFY_RUNS = 5
# The pyproject watchdogs (#1218). Under N x-core contention a healthy test runs
# up to N+1 times slower, so the stress lane scales them to stay liveness
# watchdogs, not gates.
WATCHDOG_TIMEOUT_SECONDS = 420
WATCHDOG_FAULTHANDLER_SECONDS = 240
# Measured per-invocation interpreter + collection start-up under contention,
# on top of the (uncontended) measured file duration x slowdown.
CONTENDED_STARTUP_SECONDS = 8.0
# Frontend files have no measured durations, so their cost is estimated from
# their size. On develop run 49030267362 (2026-12-12) the frontend-tests job ran
# 193 test files holding 3.38 MB in 310 s with --maxWorkers=1, about 10.9 kB a
# second; rounded down so the estimate errs long. Small files cost at least 1 s.
FRONTEND_BYTES_PER_SECOND = 10_000
FRONTEND_MIN_FILE_SECONDS = 1.0
# vitest's own defaults, used when vite.config.ts sets neither.
VITEST_DEFAULT_TEST_TIMEOUT_MS = 5_000
VITEST_DEFAULT_HOOK_TIMEOUT_MS = 10_000


def log(message: str) -> None:
    print(f"[determinism] {message}", flush=True)


def summary(message: str) -> None:
    """Also surface ``message`` where reviewers look: the job summary and a warning annotation."""
    log(message)
    print(f"::warning::{message}", flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"- {message}\n")


# -- CPU contention -----------------------------------------------------------------
def _burn() -> None:  # pragma: no cover - runs in a child process
    while True:
        pass


@contextlib.contextmanager
def cpu_contention(factor: int) -> Iterator[int]:
    """Keep ``factor`` x cores busy processes running for the duration."""
    count = max(0, factor) * (os.cpu_count() or 1)
    context = multiprocessing.get_context("spawn")
    workers = [context.Process(target=_burn, daemon=True) for _ in range(count)]
    for worker in workers:
        worker.start()
    log(f"CPU contention: {count} busy processes on {os.cpu_count()} cores")
    try:
        yield count
    finally:
        for worker in workers:
            worker.terminate()
        for worker in workers:
            worker.join()


# -- pytest invocation --------------------------------------------------------------
def pytest_command(args: list[str], *, seed: int | None = None, junit: Path | None = None,
                   watchdog_scale: int = 1) -> list[str]:
    command = [sys.executable, "-m", "pytest", "-q", "--no-cov", "-p", "no:cacheprovider",
               "-p", "scripts.pytest_quarantine", "--quarantine=exclude"]
    if watchdog_scale > 1:
        command += ["-o", f"timeout={WATCHDOG_TIMEOUT_SECONDS * watchdog_scale}",
                    "-o", f"faulthandler_timeout={WATCHDOG_FAULTHANDLER_SECONDS * watchdog_scale}"]
    if seed is not None:
        command += ["-p", "scripts.pytest_shuffle", f"--shuffle-seed={seed}"]
    if junit is not None:
        command += [f"--junitxml={junit}"]
    return [*command, *args]


def run_pytest(command: list[str], *, timeout: float) -> int:
    try:
        return subprocess.run(command, cwd=BACKEND, check=False, timeout=max(1.0, timeout)).returncode
    except subprocess.TimeoutExpired:
        log(f"pytest killed after {timeout}s: {' '.join(command)}")
        return 124


# -- changed files ------------------------------------------------------------------
def _changed_files(base: str, pattern: re.Pattern[str], area: str, repo_root: Path) -> list[str]:
    """Files under ``area`` matching ``pattern``, added, modified or renamed since
    the merge base with ``base``, relative to ``area``."""
    output = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=AMR", f"{base}...HEAD"],
        cwd=repo_root, check=True, capture_output=True, text=True,
    ).stdout
    files = []
    for line in output.splitlines():
        match = pattern.match(line.strip())
        if match and (repo_root / area / match.group(1)).is_file():
            files.append(match.group(1))
    return sorted(files)


def changed_test_files(base: str, repo_root: Path = BACKEND.parent) -> list[str]:
    """Backend test modules added, modified or renamed since the merge base with ``base``."""
    return _changed_files(base, TEST_FILE, "backend", repo_root)


def changed_source_modules(base: str, repo_root: Path = BACKEND.parent) -> list[str]:
    """Dotted module names for ``backend/src/**/*.py`` files changed since ``base``."""
    modules: list[str] = []
    for rel_path in _changed_files(base, BACKEND_SOURCE_FILE, "backend", repo_root):
        dotted = rel_path[:-3].replace("/", ".")
        if dotted.endswith(".__init__"):
            dotted = dotted[: -len(".__init__")]
        modules.append(dotted)
    return sorted(set(modules))


def test_files_importing_modules(modules: list[str], tests_dir: Path = BACKEND / "tests") -> list[str]:
    """Backend test files under ``tests_dir`` that directly import any module in ``modules``.

    Exact module matching is intentional: changing a package ``__init__.py``
    matches imports of that package directly rather than expanding the blast
    radius to every unrelated submodule import.
    Returns paths relative to ``tests_dir.parent`` (e.g. ``tests/test_foo.py``), sorted.
    """
    module_set = set(modules)
    if not module_set or not tests_dir.is_dir():
        return []
    matched: list[str] = []
    backend_dir = tests_dir.parent
    for path in sorted(tests_dir.rglob("test_*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError):
            continue
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name in module_set for alias in node.names):
                    found = True
                    break
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module in module_set or any(
                    alias.name != "*" and f"{node.module}.{alias.name}" in module_set for alias in node.names
                ):
                    found = True
                    break
        if found:
            matched.append(path.relative_to(backend_dir).as_posix())
    return matched


def changed_frontend_test_files(base: str, repo_root: Path = BACKEND.parent) -> list[str]:
    """Frontend test files (``src/**/*.test.ts(x)`` and root ``*.test.ts(x)``) added,
    modified or renamed since the merge base with ``base``, relative to ``frontend/``."""
    return _changed_files(base, FRONTEND_TEST_FILE, "frontend", repo_root)


def changed_frontend_source_files(base: str, repo_root: Path = BACKEND.parent) -> list[str]:
    """Frontend ``src/**/*.ts(x)`` and root ``*.ts(x)`` source files (excluding
    ``*.test.ts(x)``) changed since the merge base with ``base``, relative to ``frontend/``."""
    return [
        path for path in _changed_files(base, FRONTEND_SOURCE_FILE, "frontend", repo_root)
        if not path.endswith((".test.ts", ".test.tsx"))
    ]


def _resolve_relative_ts_import(test_path: Path, specifier: str, source_set: set[str], frontend_dir: Path) -> bool:
    """True if a relative import ``specifier`` in ``test_path`` resolves to any path in ``source_set``."""
    clean = specifier.split("#", 1)[0].split("?", 1)[0]
    if not clean.startswith("."):
        return False
    base = Path(os.path.normpath(str(test_path.parent / clean)))
    if clean in {".", ".."} or clean.endswith("/"):
        candidates = [base / "index.ts", base / "index.tsx"]
    else:
        candidates = [base]
        if base.suffix in {".js", ".jsx"}:
            stem_path = str(base)[: -len(base.suffix)]
            candidates.extend([Path(f"{stem_path}.ts"), Path(f"{stem_path}.tsx")])
        elif base.suffix == ".mjs":
            stem_path = str(base)[: -len(base.suffix)]
            candidates.append(Path(f"{stem_path}.mts"))
        elif base.suffix == ".cjs":
            stem_path = str(base)[: -len(base.suffix)]
            candidates.append(Path(f"{stem_path}.cts"))
        elif base.suffix not in FRONTEND_SOURCE_EXTENSIONS:
            candidates.extend(
                [
                    base.with_name(f"{base.name}.ts"),
                    base.with_name(f"{base.name}.tsx"),
                    base / "index.ts",
                    base / "index.tsx",
                ]
            )
    for candidate in candidates:
        try:
            rel = candidate.relative_to(frontend_dir).as_posix()
        except ValueError:
            continue
        if rel in source_set:
            return True
    return False


def _frontend_test_stem(filename: str) -> str:
    if filename.endswith(".test.tsx"):
        return filename[: -len(".test.tsx")]
    if filename.endswith(".test.ts"):
        return filename[: -len(".test.ts")]
    return filename


def frontend_test_files_importing_sources(sources: list[str], frontend_dir: Path = FRONTEND) -> list[str]:
    """Frontend ``*.test.ts(x)`` files matching any source file in ``sources``.

    Matches via resolved relative imports (including ``vi.mock`` and dynamic
    ``import()``) or colocated stem match (``Foo.tsx`` -> ``Foo.test.tsx`` /
    ``Foo.*.test.tsx``, including ``__tests__/``).
    """
    source_set = set(sources)
    if not source_set or not frontend_dir.is_dir():
        return []
    stems_by_dir: dict[Path, set[str]] = {}
    for rel in source_set:
        src_path = Path(rel)
        stems_by_dir.setdefault(src_path.parent, set()).add(src_path.stem)
    matched: list[str] = []
    for dirpath, dirnames, filenames in os.walk(frontend_dir):
        dirnames[:] = sorted(name for name in dirnames if name != "node_modules" and not name.startswith("."))
        for filename in sorted(filenames):
            if not filename.endswith((".test.ts", ".test.tsx")):
                continue
            test_path = Path(dirpath) / filename
            rel_path = test_path.relative_to(frontend_dir)
            test_stem = _frontend_test_stem(filename)
            candidate_dirs = [rel_path.parent]
            if rel_path.parent.name == "__tests__":
                candidate_dirs.append(rel_path.parent.parent)
            stem_hit = any(
                test_stem == stem or test_stem.startswith(f"{stem}.")
                for directory in candidate_dirs
                for stem in stems_by_dir.get(directory, ())
            )
            if stem_hit:
                matched.append(rel_path.as_posix())
                continue
            try:
                content = test_path.read_text(encoding="utf-8")
            except OSError:
                continue
            if any(
                _resolve_relative_ts_import(test_path, match.group(1), source_set, frontend_dir)
                for match in FRONTEND_IMPORT_SPECIFIER.finditer(content)
            ):
                matched.append(rel_path.as_posix())
    return sorted(matched)


def invocations_for(files: list[str], *, quiet: bool = False) -> list[tuple[str, list[str]]]:
    """The same split the shard runner applies in CI."""
    del quiet
    result = []
    for path in files:
        for label, args in pytest_invocations_for_target(path):
            result.append((label, list(args)))
    return result


def batched_stress_invocations(files: list[str]) -> list[tuple[str, list[str]]]:
    """Batch plain test files into one pytest process while keeping specialized targets separate.

    Cross-file shuffling inside the plain batch mirrors CI's ``--single-process`` shards.
    Duplicate paths are preserved only once.
    """
    unique_files = list(dict.fromkeys(files))
    plain: list[str] = []
    specialized: list[tuple[str, list[str]]] = []
    for path in unique_files:
        entries = invocations_for([path], quiet=True)
        if len(entries) == 1 and entries[0] == (path, [path]):
            plain.append(path)
        else:
            specialized.extend(entries)
    result: list[tuple[str, list[str]]] = []
    if len(plain) == 1:
        result.append((plain[0], [plain[0]]))
    elif plain:
        result.append(("changed-files", plain))
    result.extend(specialized)
    return result


# -- JUnit --------------------------------------------------------------------------
def node_id(classname: str, name: str, backend: Path = BACKEND) -> str:
    """Rebuild a pytest node id from a JUnit testcase (``tests.test_x.TestY`` + ``test_z``).

    A collection error has an empty classname and the module as its name; the
    node is then the module itself.
    """
    if not classname:
        classname, name = name, ""
    parts = classname.split(".")
    for split in range(len(parts), 0, -1):
        module = Path(*parts[:split]).with_suffix(".py")
        if (backend / module).is_file():
            return "::".join([module.as_posix(), *parts[split:], *([name] if name else [])])
    return "::".join([classname.replace(".", "/") + ".py", *([name] if name else [])])


def failed_nodes(junit_paths: list[Path]) -> list[str]:
    nodes: list[str] = []
    for path in junit_paths:
        try:
            root = ElementTree.parse(path).getroot()
        except (OSError, ElementTree.ParseError) as error:
            log(f"unreadable JUnit report {path}: {error}")
            continue
        for case in root.iter("testcase"):
            if case.find("failure") is None and case.find("error") is None:
                continue
            if case.get("name") in SYNTHETIC_CASES:
                log(f"{case.get('classname')}: {case.get('name')}; no single node to classify")
                continue
            node = node_id(case.get("classname", ""), case.get("name", ""))
            if node not in nodes:
                nodes.append(node)
    return nodes


# -- lanes --------------------------------------------------------------------------
@dataclass
class Classification:
    node: str
    failures: int
    runs: int
    not_run: int = 0
    under_load: bool = False
    planned: int | None = None

    @property
    def verdict(self) -> str:
        if self.runs == 0:
            return "not classified: no time left before the job deadline"
        if self.planned is not None and self.runs < self.planned:
            if self.runs < MIN_CLASSIFY_RUNS:
                return (f"insufficient runs: the job deadline allowed {self.runs} of {self.planned} "
                        f"({self.failures} failed); rerun with determinism_lanes.py triage")
            return f"{self._verdict()} (stopped at the job deadline after {self.runs} of {self.planned} runs)"
        return self._verdict()

    def _verdict(self) -> str:
        if self.not_run:
            return (f"not classifiable: pytest could not run the node in {self.not_run} of {self.runs} runs "
                    "(missing node, usage or collection error)")
        where = "alone under CPU contention" if self.under_load else "alone without added load"
        if self.failures == self.runs:
            return f"deterministic ({self.runs} of {self.runs} failed {where})"
        if self.failures == 0:
            return f"passed {self.runs} of {self.runs} {where} (fails only with its neighbours or under other load)"
        return f"intermittent, {self.failures} of {self.runs} {where}"


def classify_nodes(nodes: list[str], *, runs: int, timeout: float, under_load: bool = False,
                   deadline: float | None = None, watchdog_scale: int = 1) -> list[Classification]:
    """Rerun each node alone. Exit 1, a crash or a kill counts as a failure;
    exits 2-5 mean the node never ran and make the verdict "not classifiable".
    ``deadline`` (a ``time.monotonic()`` value) stops reruns in time for the job
    to report; the verdict then says how many runs it is based on."""
    results = []
    for node in nodes:
        failures = not_run = done = 0
        for attempt in range(1, runs + 1):
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining < 30:
                break
            cut_by_deadline = remaining is not None and remaining < timeout
            code = run_pytest(pytest_command([node], watchdog_scale=watchdog_scale),
                              timeout=timeout if remaining is None else min(timeout, remaining))
            if code == 124 and cut_by_deadline:
                log(f"classify {node}: run {attempt}/{runs} cut by the deadline; not counted")
                break
            done += 1
            if code in NOT_RUN_CODES:
                not_run += 1
            elif code != 0:
                failures += 1
            log(f"classify {node}: run {attempt}/{runs} -> {code}")
        result = Classification(node, failures, done, not_run, under_load, planned=runs)
        log(f"CLASSIFIED {node}: {result.verdict}")
        results.append(result)
    return results


def write_lane_report(path: str | None, *, job: str, classified: list[Classification],
                      not_classified: list[str], note: str | None = None) -> None:
    """Write the verdicts this lane printed as ``CLASSIFIED`` lines to ``path`` as JSON.

    The daily workflow uploads the file from each failing job, and its report
    job lists the verdicts in the red-run issue (#1555)."""
    if not path:
        return
    report = {
        "job": job,
        "classified": [{"node": item.node, "verdict": item.verdict} for item in classified],
        "not_classified": list(not_classified),
        "note": note,
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def lane_classify(args: argparse.Namespace) -> int:
    reports = sorted(Path(args.junit_dir).rglob("*.xml")) if Path(args.junit_dir).is_dir() else []
    nodes = failed_nodes(reports)
    if not nodes:
        log("no failed test case in the JUnit reports; nothing to classify")
        write_lane_report(args.report_json, job=args.report_job, classified=[], not_classified=[],
                          note="no failed test case in the JUnit reports (the lane failed outside a test, "
                               "or it was cut before writing one)")
        return 1 if args.expect_failure else 0
    if len(nodes) > args.max_nodes:
        log(f"{len(nodes)} failed nodes; classifying the first {args.max_nodes}: the rest are listed only")
        for node in nodes[args.max_nodes:]:
            log(f"NOT CLASSIFIED {node}")
    results = classify_nodes(nodes[: args.max_nodes], runs=args.runs, timeout=args.run_timeout_seconds,
                             deadline=time.monotonic() + args.deadline_minutes * 60)
    write_lane_report(args.report_json, job=args.report_job, classified=results,
                      not_classified=nodes[args.max_nodes:])
    log("classification never turns a job green: the original failure stands")
    return 1


def plan_stress(files: list[str], *, runs: int, contention: int, budget_seconds: float,
                durations: dict[str, float], plain_batched: bool = False
                ) -> tuple[list[str], list[tuple[str, float]], float]:
    """Choose files cheapest first within the budget.

    Cost per file = runs x (measured duration x (contention + 1) + start-up per
    invocation). A file whose own cost exceeds the budget is never admitted,
    even first. Returns (selected, [(skipped, cost)], estimated seconds).
    """
    unmeasured = statistics.median(durations.values()) if durations else 15.0
    slowdown = contention + 1

    unique_files = list(dict.fromkeys(files))
    cached_entries: dict[str, list[tuple[str, list[str]]]] = {
        path: invocations_for([path], quiet=True) for path in unique_files
    }

    def is_plain(path: str) -> bool:
        entries = cached_entries[path]
        return len(entries) == 1 and entries[0] == (path, [path])

    def cost(path: str, *, plain_batched: bool) -> float:
        startup_count = 0 if (is_plain(path) and plain_batched) else len(cached_entries[path])
        per_run = durations.get(path, unmeasured) * slowdown + startup_count * CONTENDED_STARTUP_SECONDS
        return per_run * runs

    selected: list[str] = []
    skipped: list[tuple[str, float]] = []
    estimate = 0.0
    batched = plain_batched
    remaining = list(unique_files)
    while remaining:
        remaining.sort(key=lambda item: (cost(item, plain_batched=batched), item))
        path = remaining.pop(0)
        item_cost = cost(path, plain_batched=batched)
        if estimate + item_cost > budget_seconds:
            # Record standalone cost since the warning suggests rerunning this file alone.
            skipped.append((path, cost(path, plain_batched=False)))
            continue
        selected.append(path)
        estimate += item_cost
        if is_plain(path):
            batched = True
    return selected, skipped, estimate


def _is_plain_backend_test(path: str) -> bool:
    entries = invocations_for([path], quiet=True)
    return len(entries) == 1 and entries[0] == (path, [path])


def lane_stress(args: argparse.Namespace) -> int:
    started_at = time.monotonic()
    # Hard stop for the stress runs; classification and reporting use the rest
    # of --deadline-minutes, which sits below the CI job timeout.
    deadline = started_at + args.deadline_minutes * 60
    runs_deadline = deadline - args.classify_reserve_minutes * 60
    budget_seconds = args.budget_minutes * 60
    durations = load_measured_durations()
    if args.files:
        direct_files = list(args.files)
        source_files: list[str] = []
    else:
        direct_files = changed_test_files(args.base)
        direct_set = set(direct_files)
        source_modules = changed_source_modules(args.base)
        source_files = [
            path for path in test_files_importing_modules(source_modules) if path not in direct_set
        ]
        log(f"direct changed backend test file(s): {', '.join(direct_files) or 'none'}")
        if source_modules:
            log(f"changed backend source module(s): {', '.join(source_modules)}")
            log(f"source-affected backend test file(s): {', '.join(source_files) or 'none'}")
    if not direct_files and not source_files:
        log(f"no backend test file changed since {args.base}; nothing to stress")
        return 0
    direct_selected, direct_skipped, direct_estimate = plan_stress(
        direct_files, runs=args.runs, contention=args.contention, budget_seconds=budget_seconds,
        durations=durations,
    )
    already_batched = any(_is_plain_backend_test(path) for path in direct_selected)
    source_selected, source_skipped, source_estimate = plan_stress(
        source_files, runs=args.runs, contention=args.contention,
        budget_seconds=max(0.0, budget_seconds - direct_estimate),
        durations=durations, plain_batched=already_batched,
    )
    selected = [*direct_selected, *source_selected]
    skipped = [*direct_skipped, *source_skipped]
    estimate = direct_estimate + source_estimate
    for path, cost in skipped:
        summary(f"NOT STRESSED {path}: estimated {cost / 60:.0f} min for {args.runs} runs, over the "
                f"{args.budget_minutes}-minute stress budget; it still runs once in its shard. "
                f"Stress it locally: determinism_lanes.py stress --files {path}")
    if not selected:
        log("no changed test file fits the stress budget; nothing stressed")
        return 0
    invocations = batched_stress_invocations(selected)
    scale = args.contention + 1
    base_seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1, 2**31)
    log(f"stressing {len(selected)} file(s), {args.runs} runs, base seed {base_seed} "
        f"(replay one run with --shuffle-seed=<base+run>), estimated {estimate / 60:.0f} min: {', '.join(selected)}")
    junit_dir = Path(args.junit_dir)
    junit_dir.mkdir(parents=True, exist_ok=True)
    failing_runs: list[tuple[int, str, int]] = []
    completed_runs = 0
    stopped = False
    run_timeout = max(args.run_timeout_seconds, WATCHDOG_TIMEOUT_SECONDS * scale + 60)
    with cpu_contention(args.contention):
        for run in range(1, args.runs + 1):
            seed = base_seed + run
            for label, invocation in invocations:
                remaining = runs_deadline - time.monotonic()
                if remaining < 60:
                    stopped = True
                    break
                report = junit_dir / f"run{run:02d}-{re.sub(r'[^A-Za-z0-9_.-]+', '_', label)}.xml"
                began = time.perf_counter()
                batch_size = len(invocation) if label == "changed-files" else 1
                invocation_timeout = run_timeout * max(1, batch_size)
                cut_by_deadline = remaining < invocation_timeout
                code = run_pytest(pytest_command(invocation, seed=seed, junit=report, watchdog_scale=scale),
                                  timeout=min(invocation_timeout, remaining))
                log(f"run {run}/{args.runs} seed {seed} {label} -> {code} ({time.perf_counter() - began:.1f}s)")
                if code == 124 and cut_by_deadline:
                    # Killed by the lane's own deadline, not the test's bound:
                    # this run did not happen; it is not a failure.
                    log(f"{label}: run {run} cut by the lane deadline; not counted")
                    report.unlink(missing_ok=True)
                    stopped = True
                    break
                if code == NO_TESTS_COLLECTED:
                    log(f"{label}: no test ran (all quarantined or none selected); not a failure")
                elif code != 0:
                    display_label = f"{label} [{', '.join(invocation)}]" if label == "changed-files" else label
                    failing_runs.append((run, display_label, seed))
            if stopped:
                break
            completed_runs = run
        if stopped:
            summary(f"STRESS STOPPED at the {args.deadline_minutes - args.classify_reserve_minutes}-minute limit "
                    f"after {completed_runs} complete run(s) of {args.runs}; runs {completed_runs + 1}-{args.runs} "
                    "did not run. The estimate was too low; this is not a full stress pass.")
        if not failing_runs:
            if not stopped:
                log(f"stress ok: {len(selected)} file(s) passed {args.runs} of {args.runs} runs")
            return 0
        for run, label, seed in failing_runs:
            log(f"FAILED run {run} {label} (replay: --shuffle-seed={seed})")
        nodes = failed_nodes(sorted(junit_dir.glob("*.xml")))
        for node in nodes[args.max_nodes:]:
            log(f"NOT CLASSIFIED {node}")
        results = classify_nodes(nodes[: args.max_nodes], runs=args.classify_runs, timeout=run_timeout,
                                 under_load=args.contention > 0, deadline=deadline, watchdog_scale=scale)
        write_lane_report(args.report_json, job=args.report_job, classified=results,
                          not_classified=nodes[args.max_nodes:],
                          note=None if nodes else "the failing runs left no failed test case in their JUnit reports")
    log(f"stress failed: {len(failing_runs)} failing run(s)")
    return 1


# -- frontend stress (#1555) -------------------------------------------------------
def frontend_file_seconds(path: str, frontend: Path = FRONTEND) -> float:
    """Estimated uncontended run time of one frontend test file, from its size."""
    size = (frontend / path).stat().st_size
    return max(FRONTEND_MIN_FILE_SECONDS, size / FRONTEND_BYTES_PER_SECOND)


def plan_frontend_stress(files: list[str], *, runs: int, contention: int, budget_seconds: float,
                         seconds: dict[str, float], include_startup: bool = True
                         ) -> tuple[list[str], list[tuple[str, float]], float]:
    """Choose frontend files cheapest first within the budget.

    Every run is one vitest process for all chosen files, so start-up is
    charged once per run (unless ``include_startup=False`` when extending an
    already-funded batch); each file costs runs x (estimate x (contention + 1)).
    A file whose own cost does not fit is never admitted, even first.
    Returns (selected, [(skipped, cost)], estimated seconds).
    """
    slowdown = contention + 1
    startup = CONTENDED_STARTUP_SECONDS * runs if include_startup else 0.0

    def cost(path: str) -> float:
        return seconds[path] * slowdown * runs

    selected: list[str] = []
    skipped: list[tuple[str, float]] = []
    estimate = startup
    for path in sorted(files, key=lambda item: (cost(item), item)):
        if estimate + cost(path) > budget_seconds:
            skipped.append((path, cost(path)))
            continue
        selected.append(path)
        estimate += cost(path)
    return selected, skipped, (estimate if selected else 0.0)


def vitest_timeouts(config_text: str) -> tuple[int, int]:
    """``test.testTimeout`` and ``test.hookTimeout`` from vite.config.ts, or vitest's defaults."""
    def read(name: str, default: int) -> int:
        match = re.search(rf"\b{name}\s*:\s*([0-9][0-9_]*)", config_text)
        return int(match.group(1).replace("_", "")) if match else default
    return (read("testTimeout", VITEST_DEFAULT_TEST_TIMEOUT_MS),
            read("hookTimeout", VITEST_DEFAULT_HOOK_TIMEOUT_MS))


def vitest_command(files: list[str], *, frontend: Path, test_timeout_ms: int, hook_timeout_ms: int,
                   scale: int, seed: int | None = None) -> list[str]:
    """One run: one vitest process, one worker as in CI, no retries, and the
    per-test timeouts scaled with contention so they stay liveness bounds.
    When ``seed`` is given, Vitest runs tests in that seeded random order.
    Timeouts the tests set for themselves (``waitFor`` and the like) are not
    touched: those are what this lane is meant to catch."""
    command = [str(frontend / "node_modules" / ".bin" / "vitest"), "run", "--maxWorkers=1", "--retry=0",
               f"--testTimeout={test_timeout_ms * scale}", f"--hookTimeout={hook_timeout_ms * scale}"]
    if seed is not None:
        command += ["--sequence.shuffle", f"--sequence.seed={seed}"]
    return [*command, *files]


def run_vitest(command: list[str], *, cwd: Path, timeout: float) -> int:
    """Run one vitest process in its own process group, as ``npm test`` would
    (same NODE_OPTIONS). On a timeout, or once it exits, anything left in the
    group (its forked workers) is killed and reaped. Returns 124 on a timeout."""
    environment = dict(os.environ)
    environment["NODE_OPTIONS"] = " ".join(
        part for part in (environment.get("NODE_OPTIONS", ""), "--experimental-require-module") if part)
    process = subprocess.Popen(command, cwd=cwd, env=environment, start_new_session=True)
    try:
        code = process.wait(timeout=max(1.0, timeout))
    except subprocess.TimeoutExpired:
        log(f"vitest killed after {timeout:.0f}s: {' '.join(command)}")
        code = 124
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    return code


def lane_stress_frontend(args: argparse.Namespace) -> int:
    started_at = time.monotonic()
    deadline = started_at + args.deadline_minutes * 60
    budget_seconds = args.budget_minutes * 60
    frontend = Path(args.frontend_dir)
    if args.files:
        direct_files = list(args.files)
        source_files: list[str] = []
    else:
        direct_files = changed_frontend_test_files(args.base)
        direct_set = set(direct_files)
        changed_sources = changed_frontend_source_files(args.base)
        source_files = [
            path for path in frontend_test_files_importing_sources(changed_sources, frontend)
            if path not in direct_set
        ]
        log(f"direct changed frontend test file(s): {', '.join(direct_files) or 'none'}")
        if changed_sources:
            log(f"changed frontend source file(s): {', '.join(changed_sources)}")
            log(f"source-affected frontend test file(s): {', '.join(source_files) or 'none'}")
    if not direct_files and not source_files:
        log(f"no frontend test file changed since {args.base}; nothing to stress")
        return 0
    direct_seconds = {path: frontend_file_seconds(path, frontend) for path in direct_files}
    direct_selected, direct_skipped, direct_estimate = plan_frontend_stress(
        direct_files, runs=args.runs, contention=args.contention, budget_seconds=budget_seconds,
        seconds=direct_seconds,
    )
    source_seconds = {path: frontend_file_seconds(path, frontend) for path in source_files}
    source_selected, source_skipped, source_estimate = plan_frontend_stress(
        source_files, runs=args.runs, contention=args.contention,
        budget_seconds=max(0.0, budget_seconds - direct_estimate),
        seconds=source_seconds, include_startup=not direct_selected,
    )
    selected = [*direct_selected, *source_selected]
    skipped = [*direct_skipped, *source_skipped]
    estimate = direct_estimate + source_estimate
    for path, cost in skipped:
        summary(f"NOT STRESSED frontend/{path}: estimated {cost / 60:.0f} min for {args.runs} runs, over the "
                f"{args.budget_minutes}-minute frontend stress budget; it still runs once in frontend-tests. "
                f"Stress it locally: determinism_lanes.py stress-frontend --files {path}")
    if not selected:
        log("no changed frontend test file fits the stress budget; nothing stressed")
        return 0
    config = frontend / "vite.config.ts"
    test_ms, hook_ms = vitest_timeouts(config.read_text(encoding="utf-8") if config.is_file() else "")
    scale = args.contention + 1
    base_seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1, 2**31)
    log(f"stressing {len(selected)} frontend file(s), {args.runs} runs, base seed {base_seed} "
        f"(replay one run with --sequence.shuffle --sequence.seed=<base+run>), each a fresh vitest process with no "
        f"retries; per-test timeout {test_ms * scale} ms ({test_ms} x {scale}); estimated {estimate / 60:.0f} min: "
        f"{', '.join(selected)}")
    stopped = False
    completed_runs = 0
    with cpu_contention(args.contention):
        for run in range(1, args.runs + 1):
            seed = base_seed + run
            command = vitest_command(selected, frontend=frontend, test_timeout_ms=test_ms, hook_timeout_ms=hook_ms,
                                     scale=scale, seed=seed)
            remaining = deadline - time.monotonic()
            if remaining < 60:
                stopped = True
                break
            cut_by_deadline = remaining < args.run_timeout_seconds
            began = time.perf_counter()
            code = run_vitest(command, cwd=frontend, timeout=min(args.run_timeout_seconds, remaining))
            log(f"run {run}/{args.runs} seed {seed} -> {code} ({time.perf_counter() - began:.1f}s)")
            if code == 124 and cut_by_deadline:
                # Killed by the lane's own deadline, not the run's bound: this
                # run did not happen; it is not a failure.
                log(f"run {run} cut by the lane deadline; not counted")
                stopped = True
                break
            if code != 0:
                how = (f"killed after {args.run_timeout_seconds} s without finishing" if code == 124
                       else f"vitest exit {code}")
                summary(f"FRONTEND STRESS FAILED on run {run} of {args.runs} ({how}), after {completed_runs} "
                        f"passing run(s) (replay: --sequence.shuffle --sequence.seed={seed}); the vitest output "
                        f"above that run's line shows the failing test. Files: {', '.join(selected)}")
                return 1
            completed_runs = run
    if stopped:
        summary(f"FRONTEND STRESS STOPPED at the {args.deadline_minutes}-minute limit after {completed_runs} "
                f"passing run(s) of {args.runs}; runs {completed_runs + 1}-{args.runs} did not run. The estimate "
                "was too low; this is not a full stress pass.")
        return 0
    log(f"frontend stress ok: {len(selected)} file(s) passed {args.runs} of {args.runs} runs")
    return 0


def junit_outcomes(junit_paths: list[Path]) -> list[tuple[str, str]]:
    """(node id, outcome) for every reported test case, collection errors included."""
    outcomes: list[tuple[str, str]] = []
    for path in junit_paths:
        try:
            root = ElementTree.parse(path).getroot()
        except (OSError, ElementTree.ParseError):
            outcomes.append((str(path), "unreadable report"))
            continue
        for case in root.iter("testcase"):
            outcome = next((kind for kind in ("failure", "error", "skipped") if case.find(kind) is not None), "passed")
            outcomes.append((node_id(case.get("classname", ""), case.get("name", "")), outcome))
    return outcomes


def lane_summarize(args: argparse.Namespace) -> int:
    """Write one line per reported node to the job summary, so a lane that broke
    at collection or setup is visible instead of an empty green-looking step."""
    directory = Path(args.junit_dir)
    outcomes = junit_outcomes(sorted(directory.rglob("*.xml")) if directory.is_dir() else [])
    lines = [f"### {args.title}", ""]
    if not outcomes:
        lines.append("No test case was reported: the lane failed before any test ran "
                     "(collection, setup or environment). See the step log.")
    else:
        lines += ["| Node | Outcome |", "| --- | --- |"]
        lines += [f"| `{node}` | {outcome} |" for node, outcome in outcomes]
    text = "\n".join(lines) + "\n"
    print(text, flush=True)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text)
    return 0


def lane_triage(args: argparse.Namespace) -> int:
    log(f"triage {args.node} at {current_commit()}: {args.runs} runs alone, then once in file order")
    isolated = classify_nodes([args.node], runs=args.runs, timeout=args.run_timeout_seconds)[0]
    module = args.node.split("::", 1)[0]
    file_order = run_pytest(pytest_command([module]),
                            timeout=args.run_timeout_seconds)
    summary = {
        "node": args.node,
        "commit": current_commit(),
        "alone": f"{isolated.failures} failed of {isolated.runs}"
                 + (f", {isolated.not_run} could not run" if isolated.not_run else ""),
        "file_order": "passed" if file_order == 0 else f"failed (exit {file_order})",
        "verdict": isolated.verdict,
    }
    print(json.dumps(summary, indent=2))
    log("record these counts in the issue before titling it Flaky")
    return 0


def current_commit() -> str:
    return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=BACKEND, capture_output=True,
                          text=True, check=False).stdout.strip() or "unknown"


def add_report_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--report-json", default=None,
                        help="also write the CLASSIFIED verdicts to this JSON file (for the daily report job)")
    parser.add_argument("--report-job", default="",
                        help="the CI job name to record in --report-json")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="lane", required=True)

    stress = sub.add_parser("stress", help="stress the test files a change touches")
    stress.add_argument("--base", default="origin/develop", help="diff base for changed files")
    stress.add_argument("--files", nargs="*", default=[], help="explicit test files (relative to backend/)")
    stress.add_argument("--runs", type=int, default=20)
    stress.add_argument("--contention", type=int, default=2, help="busy processes per core")
    stress.add_argument("--seed", type=int, default=None, help="base seed; run N uses base+N")
    stress.add_argument("--budget-minutes", type=int, default=50,
                        help="estimated stress time the chosen files may use")
    stress.add_argument("--deadline-minutes", type=int, default=95,
                        help="hard wall-clock limit for the whole lane, below the CI job timeout")
    stress.add_argument("--classify-reserve-minutes", type=int, default=20,
                        help="part of the deadline kept for classification and reporting")
    stress.add_argument("--classify-runs", type=int, default=20)
    stress.add_argument("--max-nodes", type=int, default=5)
    stress.add_argument("--junit-dir", default="test-results/stress")
    stress.add_argument("--run-timeout-seconds", type=int, default=DEFAULT_RUN_TIMEOUT_SECONDS)
    add_report_arguments(stress)
    stress.set_defaults(handler=lane_stress)

    classify = sub.add_parser("classify", help="classify failed nodes from JUnit reports")
    classify.add_argument("--junit-dir", required=True)
    classify.add_argument("--runs", type=int, default=20)
    classify.add_argument("--max-nodes", type=int, default=5)
    classify.add_argument("--expect-failure", action="store_true",
                          help="exit non-zero even when no failed test case is found (the job already failed)")
    classify.add_argument("--run-timeout-seconds", type=int, default=DEFAULT_RUN_TIMEOUT_SECONDS)
    classify.add_argument("--deadline-minutes", type=int, default=25,
                          help="stop rerunning after this long, inside the step timeout; the verdict says so")
    add_report_arguments(classify)
    classify.set_defaults(handler=lane_classify)

    frontend = sub.add_parser("stress-frontend", help="stress the frontend test files a change touches")
    frontend.add_argument("--base", default="origin/develop", help="diff base for changed files")
    frontend.add_argument("--files", nargs="*", default=[],
                          help="explicit test files (relative to the frontend directory)")
    frontend.add_argument("--frontend-dir", default=str(FRONTEND))
    frontend.add_argument("--runs", type=int, default=20)
    frontend.add_argument("--contention", type=int, default=2, help="busy processes per core")
    frontend.add_argument("--seed", type=int, default=None, help="base seed; run N uses base+N")
    frontend.add_argument("--budget-minutes", type=int, default=30,
                          help="estimated stress time the chosen files may use")
    frontend.add_argument("--deadline-minutes", type=int, default=45,
                          help="hard wall-clock limit for the whole lane, below the CI job timeout")
    frontend.add_argument("--run-timeout-seconds", type=int, default=600,
                          help="a run still going after this long is killed and counts as a failure")
    frontend.set_defaults(handler=lane_stress_frontend)

    summarize = sub.add_parser("summarize", help="write per-node outcomes from JUnit reports to the job summary")
    summarize.add_argument("--junit-dir", required=True)
    summarize.add_argument("--title", default="Test outcomes")
    summarize.set_defaults(handler=lane_summarize)

    triage = sub.add_parser("triage", help="the counts to record before titling an issue Flaky")
    triage.add_argument("node")
    triage.add_argument("--runs", type=int, default=50)
    triage.add_argument("--run-timeout-seconds", type=int, default=DEFAULT_RUN_TIMEOUT_SECONDS)
    triage.set_defaults(handler=lane_triage)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())

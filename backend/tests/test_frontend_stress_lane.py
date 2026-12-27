"""Contract tests for the changed-frontend-test stress lane (#1555).

``determinism_lanes.py stress-frontend`` runs the frontend test files a pull
request adds or changes 20 times under CPU contention, each run a fresh vitest
process with no retries, and stops at the first failing run.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import scripts.determinism_lanes as lanes


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def make_frontend(tmp_path: Path, files: dict[str, int], config: str = "test: { testTimeout: 20000 },\n") -> Path:
    """A scratch frontend directory: test files of the given sizes and a vite config."""
    frontend = tmp_path / "frontend"
    for path, size in files.items():
        target = frontend / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x" * size, encoding="utf-8")
    (frontend / "vite.config.ts").write_text(config, encoding="utf-8")
    return frontend


def test_changed_frontend_test_files_lists_added_and_changed_src_and_root_tests(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "ci@example.invalid")
    git(tmp_path, "config", "user.name", "ci")
    src = tmp_path / "frontend/src/components"
    src.mkdir(parents=True)
    (src / "Kept.test.tsx").write_text("a\n")
    (src / "Removed.test.ts").write_text("a\n")
    (src / "Untouched.test.ts").write_text("a\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "checkout", "-qb", "change")
    (src / "Kept.test.tsx").write_text("b\n")
    (src / "New.test.ts").write_text("a\n")
    (src / "Widget.tsx").write_text("a\n")            # not a test
    (src / "Widget.spec.ts").write_text("a\n")        # not the .test naming
    (tmp_path / "frontend/vite.proxy.test.ts").write_text("a\n")  # root-level frontend test
    (tmp_path / "backend/tests").mkdir(parents=True)
    (tmp_path / "backend/tests/test_x.py").write_text("x = 1\n")
    (src / "Removed.test.ts").unlink()
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "change")
    assert lanes.changed_frontend_test_files("main", repo_root=tmp_path) == [
        "src/components/Kept.test.tsx", "src/components/New.test.ts", "vite.proxy.test.ts"]
    # The backend lane's selection is unchanged by the shared helper.
    assert lanes.changed_test_files("main", repo_root=tmp_path) == ["tests/test_x.py"]


def test_file_estimate_comes_from_size_with_a_floor(tmp_path: Path) -> None:
    frontend = make_frontend(tmp_path, {"src/big.test.tsx": 50_000, "src/tiny.test.ts": 10})
    assert lanes.frontend_file_seconds("src/big.test.tsx", frontend) == 50_000 / lanes.FRONTEND_BYTES_PER_SECOND
    assert lanes.frontend_file_seconds("src/tiny.test.ts", frontend) == lanes.FRONTEND_MIN_FILE_SECONDS


def test_plan_charges_start_up_once_per_run_and_takes_the_cheapest_files_first() -> None:
    seconds = {"src/a.test.ts": 2.0, "src/b.test.ts": 1.0, "src/heavy.test.tsx": 60.0}
    # Start-up 8 s x 20 runs = 160 s; b costs 1 x 3 x 20 = 60 s, a 120 s, heavy 3600 s.
    selected, skipped, estimate = lanes.plan_frontend_stress(
        list(seconds), runs=20, contention=2, budget_seconds=600, seconds=seconds)
    assert selected == ["src/b.test.ts", "src/a.test.ts"]
    assert skipped == [("src/heavy.test.tsx", 3600.0)]
    assert estimate == 160 + 60 + 120


def test_plan_admits_nothing_when_no_file_fits_and_then_estimates_nothing() -> None:
    selected, skipped, estimate = lanes.plan_frontend_stress(
        ["src/a.test.ts"], runs=20, contention=2, budget_seconds=200, seconds={"src/a.test.ts": 1.0})
    # 160 s of start-up + 60 s for the file is over 200 s.
    assert (selected, skipped, estimate) == ([], [("src/a.test.ts", 60.0)], 0.0)


@pytest.mark.parametrize(
    ("config", "expected"),
    [("test: {\n  testTimeout: 20000,\n}", (20000, 10000)),
     ("test: { testTimeout: 20_000, hookTimeout: 15000 }", (20000, 15000)),
     ("test: { environment: 'jsdom' }", (lanes.VITEST_DEFAULT_TEST_TIMEOUT_MS, lanes.VITEST_DEFAULT_HOOK_TIMEOUT_MS))],
)
def test_vitest_timeouts_are_read_from_the_config_or_default(config: str, expected: tuple[int, int]) -> None:
    assert lanes.vitest_timeouts(config) == expected


def test_vitest_command_is_one_worker_no_retries_and_scaled_timeouts(tmp_path: Path) -> None:
    command = lanes.vitest_command(["src/a.test.ts"], frontend=tmp_path, test_timeout_ms=20000,
                                   hook_timeout_ms=10000, scale=3)
    assert command[0] == str(tmp_path / "node_modules" / ".bin" / "vitest")
    assert command[1:] == ["run", "--maxWorkers=1", "--retry=0", "--testTimeout=60000", "--hookTimeout=30000",
                           "src/a.test.ts"]
    seeded = lanes.vitest_command(["src/a.test.ts"], frontend=tmp_path, test_timeout_ms=20000,
                                  hook_timeout_ms=10000, scale=3, seed=42)
    assert seeded[1:] == ["run", "--maxWorkers=1", "--retry=0", "--testTimeout=60000", "--hookTimeout=30000",
                          "--sequence.shuffle", "--sequence.seed=42", "src/a.test.ts"]


def test_lane_with_no_changed_frontend_test_passes_and_says_so(monkeypatch, capsys) -> None:
    monkeypatch.setattr(lanes, "changed_frontend_test_files", lambda base: [])
    monkeypatch.setattr(lanes, "changed_frontend_source_files", lambda base: [])
    monkeypatch.setattr(lanes, "run_vitest", lambda *args, **kwargs: pytest.fail("nothing should run"))
    assert lanes.main(["stress-frontend", "--base", "origin/develop"]) == 0
    assert "no frontend test file changed since origin/develop; nothing to stress" in capsys.readouterr().out


def test_lane_runs_every_run_as_a_fresh_vitest_process_and_passes(tmp_path: Path, monkeypatch, capsys) -> None:
    frontend = make_frontend(tmp_path, {"src/a.test.ts": 100, "src/b.test.tsx": 100})
    calls: list[tuple[list[str], Path]] = []
    monkeypatch.setattr(lanes, "run_vitest",
                        lambda command, *, cwd, timeout: calls.append((list(command), cwd)) or 0)
    code = lanes.main(["stress-frontend", "--frontend-dir", str(frontend), "--files", "src/a.test.ts",
                       "src/b.test.tsx", "--contention", "0", "--seed", "100"])
    output = capsys.readouterr().out
    assert code == 0
    assert len(calls) == 20
    assert all(cwd == frontend for _, cwd in calls)
    assert [next(arg for arg in cmd if arg.startswith("--sequence.seed=")) for cmd, _ in calls] == [
        f"--sequence.seed={100 + run}" for run in range(1, 21)
    ]
    assert all("--sequence.shuffle" in cmd for cmd, _ in calls)
    assert all(
        [arg for arg in cmd if not arg.startswith("--sequence.seed=")]
        == [arg for arg in calls[0][0] if not arg.startswith("--sequence.seed=")]
        for cmd, _ in calls
    )
    assert calls[0][0][-2:] == ["src/a.test.ts", "src/b.test.tsx"]
    assert "--retry=0" in calls[0][0] and "--testTimeout=20000" in calls[0][0]
    assert "base seed 100" in output
    assert "frontend stress ok: 2 file(s) passed 20 of 20 runs" in output


def test_lane_scales_the_config_timeouts_with_contention(tmp_path: Path, monkeypatch) -> None:
    frontend = make_frontend(tmp_path, {"src/a.test.ts": 100})
    calls: list[list[str]] = []
    monkeypatch.setattr(lanes, "run_vitest", lambda command, *, cwd, timeout: calls.append(command) or 0)
    monkeypatch.setattr(lanes, "cpu_contention", lambda factor: __import__("contextlib").nullcontext(0))
    lanes.main(["stress-frontend", "--frontend-dir", str(frontend), "--files", "src/a.test.ts", "--runs", "1",
                "--contention", "2"])
    [command] = calls
    assert "--testTimeout=60000" in command and "--hookTimeout=30000" in command


def test_lane_stops_at_the_first_failing_run_and_names_it(tmp_path: Path, monkeypatch, capsys) -> None:
    frontend = make_frontend(tmp_path, {"src/a.test.ts": 100})
    codes = iter([0, 0, 1])
    calls: list[list[str]] = []
    monkeypatch.setattr(lanes, "run_vitest",
                        lambda command, *, cwd, timeout: calls.append(command) or next(codes))
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    code = lanes.main(["stress-frontend", "--frontend-dir", str(frontend), "--files", "src/a.test.ts",
                       "--contention", "0", "--seed", "50"])
    output = capsys.readouterr().out
    assert code == 1
    assert len(calls) == 3
    assert "FRONTEND STRESS FAILED on run 3 of 20 (vitest exit 1), after 2 passing run(s)" in output
    assert "replay: --sequence.shuffle --sequence.seed=53" in output
    assert "FRONTEND STRESS FAILED on run 3 of 20" in summary_file.read_text()


def test_a_run_that_hangs_past_its_own_bound_is_a_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    frontend = make_frontend(tmp_path, {"src/a.test.ts": 100})
    monkeypatch.setattr(lanes, "run_vitest", lambda command, *, cwd, timeout: 124)
    code = lanes.main(["stress-frontend", "--frontend-dir", str(frontend), "--files", "src/a.test.ts",
                       "--contention", "0", "--run-timeout-seconds", "600"])
    assert code == 1
    assert "FRONTEND STRESS FAILED on run 1 of 20 (killed after 600 s without finishing)" in capsys.readouterr().out


def test_a_run_cut_by_the_lane_deadline_is_not_a_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    frontend = make_frontend(tmp_path, {"src/a.test.ts": 100})
    # Start, then 5 minutes left of the 45-minute deadline: less than the run bound.
    readings = iter([0.0, 40 * 60.0])
    monkeypatch.setattr(lanes.time, "monotonic", lambda: next(readings))
    monkeypatch.setattr(lanes, "run_vitest", lambda command, *, cwd, timeout: 124)
    code = lanes.main(["stress-frontend", "--frontend-dir", str(frontend), "--files", "src/a.test.ts",
                       "--contention", "0"])
    output = capsys.readouterr().out
    assert code == 0
    assert "cut by the lane deadline; not counted" in output
    assert "FRONTEND STRESS STOPPED at the 45-minute limit after 0 passing run(s) of 20" in output
    assert "this is not a full stress pass" in output
    assert "FAILED" not in output


def test_files_over_the_budget_are_named_as_not_stressed(tmp_path: Path, monkeypatch, capsys) -> None:
    frontend = make_frontend(tmp_path, {"src/small.test.ts": 100, "src/huge.test.tsx": 2_000_000})
    calls: list[list[str]] = []
    monkeypatch.setattr(lanes, "run_vitest", lambda command, *, cwd, timeout: calls.append(command) or 0)
    monkeypatch.setattr(lanes, "cpu_contention", lambda factor: __import__("contextlib").nullcontext(0))
    # One run in a 60 s budget: start-up 8 s + small 1 s x 3 fit; huge (200 s x 3) does not.
    code = lanes.main(["stress-frontend", "--frontend-dir", str(frontend), "--files", "src/small.test.ts",
                       "src/huge.test.tsx", "--contention", "2", "--runs", "1", "--budget-minutes", "1"])
    output = capsys.readouterr().out
    assert code == 0
    assert "::warning::NOT STRESSED frontend/src/huge.test.tsx" in output
    assert calls and calls[0][-1] == "src/small.test.ts" and "src/huge.test.tsx" not in calls[0]


def test_run_vitest_reports_the_exit_code_and_sets_the_npm_test_node_options(tmp_path: Path) -> None:
    child = ("import os, sys; "
             "sys.exit(3 if '--experimental-require-module' in os.environ.get('NODE_OPTIONS', '') else 7)")
    assert lanes.run_vitest([sys.executable, "-c", child], cwd=tmp_path, timeout=120) == 3


def test_run_vitest_kills_and_reaps_a_run_past_its_bound(tmp_path: Path) -> None:
    # The child blocks until a signal arrives; only the kill ends it.
    child = "import signal; signal.pause()"
    assert lanes.run_vitest([sys.executable, "-c", child], cwd=tmp_path, timeout=1) == 124

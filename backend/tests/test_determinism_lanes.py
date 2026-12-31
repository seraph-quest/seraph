"""Contract tests for the #1220 stress, order, quarantine and classification lanes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import scripts.determinism_lanes as lanes

BACKEND = Path(__file__).resolve().parents[1]


def run_plugin_pytest(tmp_path: Path, source: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run pytest on a scratch module with only this repo's lane plugins importable."""
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    quarantine(issue): quarantined\n", encoding="utf-8"
    )
    (tmp_path / "test_scratch.py").write_text(textwrap.dedent(source), encoding="utf-8")
    environment = {**os.environ, "PYTHONPATH": str(BACKEND)}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-v", "-rs", "test_scratch.py", *args],
        cwd=tmp_path, env=environment, capture_output=True, text=True, check=False,
    )


ORDERED = "".join(f"def test_{index:02d}():\n    pass\n\n" for index in range(12))


def collected_order(output: str) -> list[str]:
    return [line.split("::", 1)[1].split()[0] for line in output.splitlines()
            if line.startswith("test_scratch.py::")]


def test_shuffle_seed_is_printed_and_replays_the_same_order(tmp_path: Path) -> None:
    first = run_plugin_pytest(tmp_path, ORDERED, "-p", "scripts.pytest_shuffle", "--shuffle-seed=7")
    again = run_plugin_pytest(tmp_path, ORDERED, "-p", "scripts.pytest_shuffle", "--shuffle-seed=7")
    other = run_plugin_pytest(tmp_path, ORDERED, "-p", "scripts.pytest_shuffle", "--shuffle-seed=8")
    plain = run_plugin_pytest(tmp_path, ORDERED, "-p", "scripts.pytest_shuffle")

    assert first.returncode == again.returncode == other.returncode == plain.returncode == 0
    assert "shuffle seed: 7 (replay with --shuffle-seed=7)" in first.stdout
    assert collected_order(first.stdout) == collected_order(again.stdout)
    assert collected_order(first.stdout) != collected_order(other.stdout)
    assert collected_order(plain.stdout) == [f"test_{index:02d}" for index in range(12)]
    assert sorted(collected_order(first.stdout)) == collected_order(plain.stdout)


QUARANTINED = """
    import pytest

    @pytest.mark.quarantine(issue=1234)
    def test_quarantined():
        assert False, "intermittent"

    def test_ordinary():
        pass
"""


def test_quarantine_exclude_skips_with_the_issue_and_runs_everything_else(tmp_path: Path) -> None:
    result = run_plugin_pytest(tmp_path, QUARANTINED, "-p", "scripts.pytest_quarantine", "--quarantine=exclude")
    assert result.returncode == 0, result.stdout
    assert "test_ordinary PASSED" in result.stdout
    assert "quarantined (#1234); runs in the non-blocking quarantine lane" in result.stdout


def test_quarantine_only_runs_just_the_quarantined_tests(tmp_path: Path) -> None:
    result = run_plugin_pytest(tmp_path, QUARANTINED, "-p", "scripts.pytest_quarantine", "--quarantine=only")
    assert result.returncode == 1
    assert "test_quarantined FAILED" in result.stdout
    assert "test_ordinary" not in result.stdout.split("short test summary")[0].replace("deselected", "")
    assert "1 deselected" in result.stdout


def test_without_a_mode_quarantined_tests_run_like_any_other(tmp_path: Path) -> None:
    result = run_plugin_pytest(tmp_path, QUARANTINED, "-p", "scripts.pytest_quarantine")
    assert result.returncode == 1
    assert "test_quarantined FAILED" in result.stdout and "test_ordinary PASSED" in result.stdout


def test_quarantine_without_an_issue_is_a_usage_error(tmp_path: Path) -> None:
    source = "import pytest\n\n@pytest.mark.quarantine\ndef test_a():\n    pass\n"
    result = run_plugin_pytest(tmp_path, source, "-p", "scripts.pytest_quarantine", "--quarantine=exclude")
    assert result.returncode == 4
    assert "pytest.mark.quarantine requires issue=<number>" in result.stderr + result.stdout


def test_node_id_rebuilds_module_class_and_parameter() -> None:
    assert lanes.node_id("tests.test_check_test_determinism", "test_sleep_rules") == (
        "tests/test_check_test_determinism.py::test_sleep_rules"
    )
    assert lanes.node_id("tests.test_chat_api.TestChatAPI", "test_x[a-b]") == (
        "tests/test_chat_api.py::TestChatAPI::test_x[a-b]"
    )


def test_failed_nodes_reads_failures_and_errors_once_and_skips_runner_kills(tmp_path: Path) -> None:
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuites><testsuite name="s">'
        '<testcase classname="tests.test_chat_api.TestChatAPI" name="test_a"><failure message="x"/></testcase>'
        '<testcase classname="tests.test_chat_api.TestChatAPI" name="test_a"><error message="teardown"/></testcase>'
        '<testcase classname="tests.test_chat_api" name="test_ok"/>'
        '<testcase classname="tests/test_slow.py" name="shard-runner-timeout"><error message="killed"/></testcase>'
        '<testcase classname="tests/test_capabilities_api.py" name="invocation-crashed"><error message="x"/></testcase>'
        '<testcase classname="" name="tests.test_chat_api"><error message="collection error"/></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    assert lanes.failed_nodes([report]) == ["tests/test_chat_api.py::TestChatAPI::test_a", "tests/test_chat_api.py"]


@pytest.mark.parametrize(
    ("failures", "not_run", "under_load", "verdict"),
    [(20, 0, False, "deterministic (20 of 20 failed alone without added load)"),
     (3, 0, True, "intermittent, 3 of 20 alone under CPU contention"),
     (0, 0, False, "passed 20 of 20 alone without added load (fails only with its neighbours or under other load)"),
     (0, 20, False, "not classifiable: pytest could not run the node in 20 of 20 runs "
                    "(missing node, usage or collection error)")],
)
def test_classification_verdicts(failures: int, not_run: int, under_load: bool, verdict: str) -> None:
    assert lanes.Classification("tests/test_a.py::test_a", failures, 20, not_run, under_load).verdict == verdict


def test_classify_counts_only_real_failures(monkeypatch) -> None:
    codes = iter([1, 124, -9, 0, 4])
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: next(codes))
    [result] = lanes.classify_nodes(["tests/test_a.py::test_a"], runs=5, timeout=1)
    assert (result.failures, result.not_run) == (3, 1)
    assert result.verdict.startswith("not classifiable")


def test_classify_reruns_each_node_alone_and_never_turns_the_job_green(tmp_path: Path, monkeypatch, capsys) -> None:
    (tmp_path / "r.xml").write_text(
        '<testsuites><testsuite name="s"><testcase classname="tests.test_chat_api" name="test_a">'
        '<failure message="x"/></testcase></testsuite></testsuites>',
        encoding="utf-8",
    )
    codes = iter([1, 0, 1, 0, 0])
    commands: list[list[str]] = []

    def fake_run(command: list[str], *, timeout: int) -> int:
        commands.append(command)
        return next(codes)

    monkeypatch.setattr(lanes, "run_pytest", fake_run)
    assert lanes.main(["classify", "--junit-dir", str(tmp_path), "--runs", "5"]) == 1
    assert len(commands) == 5
    assert all(command[-1] == "tests/test_chat_api.py::test_a" for command in commands)
    assert "CLASSIFIED tests/test_chat_api.py::test_a: intermittent, 2 of 5 alone without added load" in (
        capsys.readouterr().out)


def test_classify_with_no_failed_case_keeps_an_already_failed_job_red(tmp_path: Path) -> None:
    assert lanes.main(["classify", "--junit-dir", str(tmp_path), "--expect-failure"]) == 1
    assert lanes.main(["classify", "--junit-dir", str(tmp_path)]) == 0


def test_stress_runs_every_file_n_times_with_printed_seeds_and_fails_on_one_red_run(
        tmp_path: Path, monkeypatch, capsys) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], *, timeout: int) -> int:
        calls.append(command)
        return 1 if len(calls) == 3 else 0

    monkeypatch.setattr(lanes, "run_pytest", fake_run)
    monkeypatch.setattr(lanes, "failed_nodes", lambda reports: [])
    code = lanes.main(["stress", "--files", "tests/test_check_test_determinism.py", "--runs", "4",
                       "--seed", "100", "--contention", "0", "--junit-dir", str(tmp_path)])
    output = capsys.readouterr().out
    assert code == 1
    assert len(calls) == 4
    assert [next(arg for arg in call if arg.startswith("--shuffle-seed=")) for call in calls] == [
        "--shuffle-seed=101", "--shuffle-seed=102", "--shuffle-seed=103", "--shuffle-seed=104"]
    assert all("--quarantine=exclude" in call for call in calls)
    assert "base seed 100" in output
    assert "FAILED run 3 tests/test_check_test_determinism.py (replay: --shuffle-seed=103)" in output


def test_stress_with_no_changed_test_file_passes(monkeypatch, capsys) -> None:
    monkeypatch.setattr(lanes, "changed_test_files", lambda base: [])
    monkeypatch.setattr(lanes, "changed_source_modules", lambda base: [])
    assert lanes.main(["stress", "--base", "origin/develop"]) == 0
    assert "nothing to stress" in capsys.readouterr().out


def test_changed_source_modules_maps_paths_and_strips_init(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "ci@example.invalid")
    git("config", "user.name", "ci")
    src = tmp_path / "backend/src"
    (src / "foo").mkdir(parents=True)
    (src / "foo/old.py").write_text("x = 1\n")
    (src / "foo/removed.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "change")
    (src / "__init__.py").write_text("")
    (src / "foo/__init__.py").write_text("")
    (src / "foo/bar.py").write_text("x = 2\n")
    (src / "foo/removed.py").unlink()
    (tmp_path / "backend/tests").mkdir(parents=True)
    (tmp_path / "backend/tests/test_x.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "change")
    assert lanes.changed_source_modules("main", repo_root=tmp_path) == ["src", "src.foo", "src.foo.bar"]


def test_test_files_importing_modules_matches_all_import_forms(tmp_path: Path) -> None:
    tests = tmp_path / "backend/tests"
    tests.mkdir(parents=True)
    (tests / "test_direct_import.py").write_text("import src.foo.bar\n")
    (tests / "test_from_module.py").write_text("from src.foo.bar import Helper\n")
    (tests / "test_from_package.py").write_text("from src.foo import bar\n")
    (tests / "test_unrelated.py").write_text("from src.other import baz\n")
    (tests / "test_relative.py").write_text("from .foo import bar\n")
    (tests / "test_broken.py").write_text("def broken(:\n")
    assert lanes.test_files_importing_modules(["src.foo.bar"], tests_dir=tests) == [
        "tests/test_direct_import.py",
        "tests/test_from_module.py",
        "tests/test_from_package.py",
    ]


def test_lane_stress_prioritizes_direct_tests_ahead_of_source_affected_tests(
        tmp_path: Path, monkeypatch, capsys) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(lanes, "changed_test_files", lambda base: ["tests/test_direct.py"])
    monkeypatch.setattr(lanes, "changed_source_modules", lambda base: ["src.foo.bar"])
    monkeypatch.setattr(
        lanes, "test_files_importing_modules",
        lambda modules: ["tests/test_direct.py", "tests/test_small_affected.py", "tests/test_big_affected.py"],
    )
    monkeypatch.setattr(
        lanes, "load_measured_durations",
        lambda: {
            "tests/test_direct.py": 20.0,
            "tests/test_small_affected.py": 1.0,
            "tests/test_big_affected.py": 200.0,
        },
    )
    monkeypatch.setattr(lanes, "invocations_for", lambda files, **_: [(path, [path]) for path in files])
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: calls.append(command) or 0)
    monkeypatch.setattr(lanes, "cpu_contention", lambda factor: __import__("contextlib").nullcontext(0))

    # Budget 600s with runs=10, contention=0:
    # direct: (20 + 8) * 10 = 280s (admitted FIRST even though small_affected is cheaper!)
    # remaining: 320s; small_affected (already batched): 1 * 10 = 10s (admitted)
    # big_affected: 200 * 10 = 2000s (skipped)
    code = lanes.main(["stress", "--base", "origin/develop", "--runs", "10", "--contention", "0",
                       "--budget-minutes", "10", "--seed", "1", "--junit-dir", str(tmp_path)])
    output = capsys.readouterr().out
    assert code == 0
    assert "direct changed backend test file(s): tests/test_direct.py" in output
    assert "changed backend source module(s): src.foo.bar" in output
    assert "source-affected backend test file(s): tests/test_small_affected.py, tests/test_big_affected.py" in output
    assert "NOT STRESSED tests/test_big_affected.py" in output
    assert calls[0][-2:] == ["tests/test_direct.py", "tests/test_small_affected.py"]


def test_changed_frontend_source_files_and_import_discovery(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "ci@example.invalid")
    git("config", "user.name", "ci")
    frontend = tmp_path / "frontend"
    components = frontend / "src/components"
    components.mkdir(parents=True)
    (components / "Foo.tsx").write_text("export const Foo = () => null;\n")
    (components / "Helper.ts").write_text("export const h = 1;\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "change")
    (components / "Foo.tsx").write_text("export const Foo = () => 1;\n")
    (components / "Foo.test.tsx").write_text("export {};\n")
    (components / "Foo.tabs.test.tsx").write_text("export {};\n")
    (components / "Helper.ts").write_text("export const h = 2;\n")
    (components / "Consumer.test.ts").write_text('import { h } from "./Helper";\n')
    (components / "Dynamic.test.ts").write_text('const load = () => import("./Helper.js");\n')
    (components / "Mocked.test.ts").write_text('vi.mock("../components/Helper", () => ({}));\n')
    (components / "Unrelated.test.ts").write_text('import { x } from "./Other";\n')
    (components / "homeContinuation.fixture.ts").write_text("export const fix = 1;\n")
    (components / "homeContinuation.ts").write_text("export const wrong = 1;\n")
    (components / "Dotted.test.ts").write_text('import { fix } from "./homeContinuation.fixture";\n')
    (components / "Raw.test.ts").write_text('import src from "../components/Foo.tsx?raw";\n')
    lib = frontend / "src/lib"
    lib.mkdir(parents=True)
    (lib / "index.ts").write_text("export const lib = 1;\n")
    (frontend / "src/lib.ts").write_text("export const sibling = 1;\n")
    (lib / "BarrelSelf.test.ts").write_text('import { lib } from ".";\n')
    sub = lib / "sub"
    sub.mkdir()
    (sub / "BarrelParent.test.ts").write_text('import { lib } from "..";\n')
    (frontend / "vite.config.ts").write_text("export default {};\n")
    (frontend / "vite.proxy.test.ts").write_text('import config from "./vite.config";\n')
    nm = frontend / "node_modules/pkg"
    nm.mkdir(parents=True)
    (nm / "Foo.test.ts").write_text('import "./Helper";\n')
    tests_dir = components / "__tests__"
    tests_dir.mkdir()
    (tests_dir / "Foo.test.tsx").write_text("export {};\n")
    git("add", "-A")
    git("commit", "-qm", "change")

    changed = lanes.changed_frontend_source_files("main", repo_root=tmp_path)
    assert changed == [
        "src/components/Foo.tsx",
        "src/components/Helper.ts",
        "src/components/homeContinuation.fixture.ts",
        "src/components/homeContinuation.ts",
        "src/lib.ts",
        "src/lib/index.ts",
        "vite.config.ts",
    ]
    assert lanes.frontend_test_files_importing_sources(
        ["src/components/Foo.tsx", "src/components/Helper.ts"], frontend_dir=frontend
    ) == [
        "src/components/Consumer.test.ts",
        "src/components/Dynamic.test.ts",
        "src/components/Foo.tabs.test.tsx",
        "src/components/Foo.test.tsx",
        "src/components/Mocked.test.ts",
        "src/components/Raw.test.ts",
        "src/components/__tests__/Foo.test.tsx",
    ]
    # Dotted basename matches .fixture.ts, not sibling homeContinuation.ts.
    assert lanes.frontend_test_files_importing_sources(
        ["src/components/homeContinuation.ts"], frontend_dir=frontend
    ) == []
    assert lanes.frontend_test_files_importing_sources(
        ["src/components/homeContinuation.fixture.ts"], frontend_dir=frontend
    ) == ["src/components/Dotted.test.ts"]
    # Directory imports "." and ".." match index.ts, not sibling src/lib.ts.
    assert lanes.frontend_test_files_importing_sources(["src/lib.ts"], frontend_dir=frontend) == []
    assert lanes.frontend_test_files_importing_sources(["src/lib/index.ts"], frontend_dir=frontend) == [
        "src/lib/BarrelSelf.test.ts",
        "src/lib/sub/BarrelParent.test.ts",
    ]
    # Root-level source file matches root-level test.
    assert lanes.frontend_test_files_importing_sources(["vite.config.ts"], frontend_dir=frontend) == [
        "vite.proxy.test.ts"
    ]


def test_lane_stress_frontend_prioritizes_direct_tests_ahead_of_source_affected_tests(
        tmp_path: Path, monkeypatch, capsys) -> None:
    frontend = tmp_path / "frontend"
    src = frontend / "src"
    src.mkdir(parents=True)
    (src / "direct.test.ts").write_text("x" * 200_000)         # 20s
    (src / "small_affected.test.ts").write_text("x" * 10_000)  # 1s
    (src / "big_affected.test.ts").write_text("x" * 1_000_000) # 100s
    (frontend / "vite.config.ts").write_text("test: { testTimeout: 20000 }\n")

    monkeypatch.setattr(lanes, "changed_frontend_test_files", lambda base: ["src/direct.test.ts"])
    monkeypatch.setattr(lanes, "changed_frontend_source_files", lambda base: ["src/foo.ts"])
    monkeypatch.setattr(
        lanes, "frontend_test_files_importing_sources",
        lambda sources, fe_dir: [
            "src/direct.test.ts", "src/small_affected.test.ts", "src/big_affected.test.ts"
        ],
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(lanes, "run_vitest", lambda command, *, cwd, timeout: calls.append(command) or 0)
    monkeypatch.setattr(lanes, "cpu_contention", lambda factor: __import__("contextlib").nullcontext(0))

    # runs=1, contention=0, budget=60s:
    # direct: startup 8s + 20s = 28s (admitted FIRST)
    # remaining: 32s; small_affected (include_startup=False): 1s (admitted)
    # big_affected: 100s (skipped)
    code = lanes.main(["stress-frontend", "--frontend-dir", str(frontend), "--base", "origin/develop",
                       "--runs", "1", "--contention", "0", "--budget-minutes", "1", "--seed", "7"])
    output = capsys.readouterr().out
    assert code == 0
    assert "direct changed frontend test file(s): src/direct.test.ts" in output
    assert "changed frontend source file(s): src/foo.ts" in output
    assert "NOT STRESSED frontend/src/big_affected.test.ts" in output
    assert calls[0][-2:] == ["src/direct.test.ts", "src/small_affected.test.ts"]


def test_stress_uses_the_shard_runner_split() -> None:
    invocations = lanes.invocations_for(["tests/test_operator_api.py"])
    labels = [label for label, _ in invocations]
    assert labels
    assert all(label.startswith("tests/test_operator_api.py") for label in labels)
    assert not any(arg.startswith("--deselect=") for _, args in invocations for arg in args)


def test_changed_test_files_lists_added_and_modified_backend_tests_only(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "ci@example.invalid")
    git("config", "user.name", "ci")
    tests = tmp_path / "backend/tests"
    tests.mkdir(parents=True)
    (tests / "test_kept.py").write_text("x = 1\n")
    (tests / "test_removed.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "change")
    (tests / "test_kept.py").write_text("x = 2\n")
    (tests / "test_new.py").write_text("x = 1\n")
    (tests / "helper.py").write_text("x = 1\n")
    (tests / "test_removed.py").unlink()
    git("add", "-A")
    git("commit", "-qm", "change")
    assert lanes.changed_test_files("main", repo_root=tmp_path) == ["tests/test_kept.py", "tests/test_new.py"]


def test_cpu_contention_starts_and_stops_its_busy_processes() -> None:
    with lanes.cpu_contention(0) as count:
        assert count == 0


def test_stress_budget_accounts_for_contention_and_reports_skipped_files(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(lanes, "load_measured_durations", lambda: {"tests/test_a.py": 30.0, "tests/test_b.py": 30.0})
    monkeypatch.setattr(lanes, "invocations_for", lambda files, **_: [(path, [path]) for path in files])
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: 0)
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    # (30 s x (2 + 1) + 8 s start-up) x 20 runs = 33 minutes per file: the second exceeds 45.
    code = lanes.main(["stress", "--files", "tests/test_a.py", "tests/test_b.py", "--budget-minutes", "45",
                       "--contention", "2", "--seed", "1", "--junit-dir", str(tmp_path / "j")])
    output = capsys.readouterr().out
    assert code == 0
    assert "::warning::NOT STRESSED tests/test_b.py" in output
    assert "NOT STRESSED tests/test_b.py" in summary_file.read_text()


def test_stress_budget_stresses_the_cheapest_files_first(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(lanes, "load_measured_durations",
                        lambda: {"tests/test_heavy.py": 600.0, "tests/test_light.py": 5.0, "tests/test_mid.py": 10.0})
    monkeypatch.setattr(lanes, "invocations_for", lambda files, **_: [(path, [path]) for path in files])
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: 0)
    code = lanes.main(["stress", "--files", "tests/test_heavy.py", "tests/test_light.py", "tests/test_unmeasured.py",
                       "--budget-minutes", "60", "--contention", "2", "--seed", "1", "--junit-dir", str(tmp_path)])
    output = capsys.readouterr().out
    assert code == 0
    # light: (5 x 3 + 8) x 20 = 8 min; unmeasured uses the median (10 s): 13 min; heavy: 600 min.
    assert "stressing 2 file(s)" in output and "tests/test_light.py, tests/test_unmeasured.py" in output
    assert "NOT STRESSED tests/test_heavy.py" in output


def test_a_file_bigger_than_the_whole_budget_is_never_admitted_even_first(monkeypatch) -> None:
    monkeypatch.setattr(lanes, "invocations_for", lambda files, **_: [(path, [path]) for path in files])
    selected, skipped, estimate = lanes.plan_stress(
        ["tests/test_repo_work_task_publication.py"], runs=20, contention=2, budget_seconds=50 * 60,
        durations={"tests/test_repo_work_task_publication.py": 410.0},
    )
    assert selected == [] and estimate == 0.0
    assert skipped == [("tests/test_repo_work_task_publication.py", (410.0 * 3 + 8.0) * 20)]


def test_start_up_is_charged_per_invocation(monkeypatch) -> None:
    monkeypatch.setattr(lanes, "invocations_for",
                        lambda files, **_: [(f"{path}::{part}", [path]) for path in files for part in "abc"])
    _, _, estimate = lanes.plan_stress(["tests/test_a.py"], runs=20, contention=2, budget_seconds=10**6,
                                       durations={"tests/test_a.py": 10.0})
    assert estimate == (10.0 * 3 + 3 * 8.0) * 20


def test_stress_stops_at_the_wall_clock_limit_and_says_what_did_not_run(tmp_path: Path, monkeypatch, capsys) -> None:
    clock = iter(range(0, 10**6, 1000))  # every reading is 1000 s later
    monkeypatch.setattr(lanes.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: 0)
    code = lanes.main(["stress", "--files", "tests/test_check_test_determinism.py", "--runs", "20",
                       "--contention", "0", "--seed", "1", "--deadline-minutes", "95",
                       "--classify-reserve-minutes", "20", "--junit-dir", str(tmp_path)])
    output = capsys.readouterr().out
    assert code == 0
    assert "::warning::STRESS STOPPED at the 75-minute limit" in output
    assert "this is not a full stress pass" in output
    assert "stress ok" not in output


def test_stress_treats_no_tests_collected_as_not_a_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: lanes.NO_TESTS_COLLECTED)
    code = lanes.main(["stress", "--files", "tests/test_check_test_determinism.py", "--runs", "2",
                       "--contention", "0", "--seed", "1", "--junit-dir", str(tmp_path)])
    assert code == 0
    assert "no test ran (all quarantined or none selected)" in capsys.readouterr().out


def test_stress_scales_the_watchdogs_with_contention(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[list[str], float]] = []
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: calls.append((command, timeout)) or 0)
    monkeypatch.setattr(lanes, "cpu_contention", lambda factor: __import__("contextlib").nullcontext(0))
    lanes.main(["stress", "--files", "tests/test_check_test_determinism.py", "--runs", "1",
                "--contention", "2", "--seed", "1", "--junit-dir", str(tmp_path)])
    [(command, timeout)] = calls
    assert command[command.index("-o") + 1] == "timeout=1260"
    assert "faulthandler_timeout=720" in command
    # The per-invocation kill sits above the scaled pytest-timeout (900 s default
    # raised to 1260 + 60), well inside the 75-minute run window.
    assert timeout == 1320


def test_classification_stops_at_its_deadline_and_says_so(monkeypatch) -> None:
    clock = iter([0, 10**6])  # one reading per attempt
    monkeypatch.setattr(lanes.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: 1)
    [result] = lanes.classify_nodes(["tests/test_a.py::test_a"], runs=20, timeout=60, deadline=600)
    assert result.runs == 1
    assert result.verdict == ("insufficient runs: the job deadline allowed 1 of 20 (1 failed); "
                              "rerun with determinism_lanes.py triage")


def test_summarize_lists_each_node_and_flags_a_lane_that_reported_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))
    empty = tmp_path / "empty"
    assert lanes.main(["summarize", "--junit-dir", str(empty), "--title", "Quarantine lane"]) == 0
    assert "No test case was reported" in summary_file.read_text()

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "q.xml").write_text(
        '<testsuites><testsuite name="s">'
        '<testcase classname="tests.test_chat_api" name="test_a"><failure message="x"/></testcase>'
        '<testcase classname="tests.test_chat_api" name="test_b"/>'
        '<testcase classname="" name="tests.test_chat_api"><error message="collection"/></testcase>'
        "</testsuite></testsuites>", encoding="utf-8")
    assert lanes.main(["summarize", "--junit-dir", str(reports), "--title", "Quarantine lane"]) == 0
    text = summary_file.read_text()
    assert "| `tests/test_chat_api.py::test_a` | failure |" in text
    assert "| `tests/test_chat_api.py::test_b` | passed |" in text
    assert "| `tests/test_chat_api.py` | error |" in text


def test_a_run_cut_by_the_lane_deadline_is_not_a_failure(tmp_path: Path, monkeypatch, capsys) -> None:
    readings = iter([0.0, 75 * 60 - 120.0])  # start, then 2 min left in the run window
    monkeypatch.setattr(lanes.time, "monotonic", lambda: next(readings, 10**6))
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: 124)
    code = lanes.main(["stress", "--files", "tests/test_check_test_determinism.py", "--runs", "20",
                       "--contention", "0", "--seed", "1", "--junit-dir", str(tmp_path)])
    output = capsys.readouterr().out
    assert code == 0
    assert "cut by the lane deadline; not counted" in output
    assert "STRESS STOPPED" in output and "FAILED run" not in output


def test_classification_does_not_count_a_deadline_kill(monkeypatch) -> None:
    readings = iter([0.0, 500.0])  # 100 s left of a 600 s deadline on the second attempt
    monkeypatch.setattr(lanes.time, "monotonic", lambda: next(readings))
    codes = iter([1, 124])
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: next(codes))
    [result] = lanes.classify_nodes(["tests/test_a.py::test_a"], runs=20, timeout=450, deadline=600)
    assert (result.runs, result.failures) == (1, 1)


def test_lanes_carry_no_leak_warning_exception() -> None:
    # #1235: the formerly tracked file is stressed and classified like any other.
    for path in ("tests/test_check_test_determinism.py", "tests/test_repo_repair_executors.py"):
        invocations = lanes.invocations_for([path])
        assert invocations
        assert not any(arg.startswith("-W") for _, args in invocations for arg in args)


def test_classify_writes_its_verdicts_for_the_daily_report(tmp_path: Path, monkeypatch) -> None:
    junit = tmp_path / "junit"
    junit.mkdir()
    (junit / "r.xml").write_text(
        '<testsuites><testsuite name="s">'
        '<testcase classname="tests.test_chat_api" name="test_a"><failure message="x"/></testcase>'
        '<testcase classname="tests.test_chat_api" name="test_b"><failure message="x"/></testcase>'
        "</testsuite></testsuites>", encoding="utf-8")
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: 1)
    report = tmp_path / "lane-report" / "report.json"
    assert lanes.main(["classify", "--junit-dir", str(junit), "--runs", "2", "--max-nodes", "1",
                       "--report-json", str(report), "--report-job", "lanes (timezone, 4)"]) == 1
    assert json.loads(report.read_text(encoding="utf-8")) == {
        "job": "lanes (timezone, 4)",
        "classified": [{"node": "tests/test_chat_api.py::test_a",
                        "verdict": "deterministic (2 of 2 failed alone without added load)"}],
        "not_classified": ["tests/test_chat_api.py::test_b"],
        "note": None,
    }


def test_classify_with_nothing_to_classify_still_writes_a_report_that_says_so(tmp_path: Path) -> None:
    report = tmp_path / "report.json"
    assert lanes.main(["classify", "--junit-dir", str(tmp_path / "absent"), "--expect-failure",
                       "--report-json", str(report), "--report-job", "lanes (random-order, 1)"]) == 1
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["classified"] == [] and data["not_classified"] == []
    assert data["note"].startswith("no failed test case in the JUnit reports")


def test_classify_without_report_json_writes_nothing(tmp_path: Path) -> None:
    assert lanes.main(["classify", "--junit-dir", str(tmp_path), "--expect-failure"]) == 1
    assert list(tmp_path.iterdir()) == []


def test_a_failing_stress_run_writes_its_verdicts_for_the_daily_report(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], *, timeout: int) -> int:
        calls.append(command)
        return 1

    monkeypatch.setattr(lanes, "run_pytest", fake_run)
    monkeypatch.setattr(lanes, "failed_nodes", lambda reports: ["tests/test_a.py::test_x"])
    report = tmp_path / "report.json"
    code = lanes.main(["stress", "--files", "tests/test_check_test_determinism.py", "--runs", "1",
                       "--seed", "1", "--contention", "0", "--classify-runs", "3",
                       "--junit-dir", str(tmp_path / "junit"),
                       "--report-json", str(report), "--report-job", "realtime-under-contention"])
    assert code == 1
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["job"] == "realtime-under-contention"
    assert data["classified"] == [{"node": "tests/test_a.py::test_x",
                                   "verdict": "deterministic (3 of 3 failed alone without added load)"}]


def test_a_passing_stress_run_writes_no_report(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(lanes, "run_pytest", lambda command, *, timeout: 0)
    report = tmp_path / "report.json"
    assert lanes.main(["stress", "--files", "tests/test_check_test_determinism.py", "--runs", "1",
                       "--seed", "1", "--contention", "0", "--junit-dir", str(tmp_path / "junit"),
                       "--report-json", str(report)]) == 0
    assert not report.exists()


def test_batched_stress_invocations_groups_plain_files_and_keeps_specialized_separate() -> None:
    invocations = lanes.batched_stress_invocations([
        "tests/test_alpha.py",
        "tests/test_capabilities_api.py",
        "tests/test_beta.py",
        "tests/test_alpha.py",
    ])
    assert invocations[0] == ("changed-files", ["tests/test_alpha.py", "tests/test_beta.py"])
    assert len(invocations) > 1
    assert all(label.startswith("tests/test_capabilities_api.py") for label, _ in invocations[1:])


def test_plan_stress_charges_startup_once_for_batched_plain_files(monkeypatch) -> None:
    monkeypatch.setattr(lanes, "invocations_for", lambda files, **_: [(path, [path]) for path in files])
    selected, skipped, estimate = lanes.plan_stress(
        ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_a.py"],
        runs=20,
        contention=2,
        budget_seconds=10**6,
        durations={"tests/test_a.py": 10.0, "tests/test_b.py": 10.0, "tests/test_c.py": 10.0},
    )
    assert skipped == []
    assert selected == ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    assert estimate == (3 * 10.0 * 3 + lanes.CONTENDED_STARTUP_SECONDS) * 20


def test_plan_stress_resorts_using_marginal_batched_cost_and_reports_standalone_skip_cost(monkeypatch) -> None:
    def fake_invocations(files, **_):
        out = []
        for path in files:
            if path == "tests/test_spec.py":
                out.extend([("tests/test_spec.py::a", [path, "-k", "a"]), ("tests/test_spec.py::b", [path, "-k", "b"])])
            else:
                out.append((path, [path]))
        return out

    monkeypatch.setattr(lanes, "invocations_for", fake_invocations)
    # runs=20, contention=2 => slowdown=3, startup*runs=160.
    # plain_a: 1s => 220 unbatched, 60 marginal.
    # spec: 2 inv, 4s => 560.
    # plain_c: 8s => 640 unbatched, 480 marginal.
    # Budget 1000 fits [plain_a, plain_c] (700) and skips spec (560 standalone).
    selected, skipped, estimate = lanes.plan_stress(
        ["tests/test_plain_a.py", "tests/test_spec.py", "tests/test_plain_c.py"],
        runs=20,
        contention=2,
        budget_seconds=1000,
        durations={"tests/test_plain_a.py": 1.0, "tests/test_spec.py": 4.0, "tests/test_plain_c.py": 8.0},
    )
    assert selected == ["tests/test_plain_a.py", "tests/test_plain_c.py"]
    assert estimate == 700.0
    assert skipped == [("tests/test_spec.py", 560.0)]


def test_lane_stress_batches_plain_files_scales_timeout_and_keeps_specialized_separate(
        tmp_path: Path, monkeypatch, capsys) -> None:
    calls: list[tuple[list[str], float]] = []

    def fake_run(command: list[str], *, timeout: int) -> int:
        calls.append((command, timeout))
        return 1 if len(calls) == 1 else 0

    def fake_invocations(files, **_):
        out = []
        for path in files:
            if path == "tests/test_spec.py":
                out.append(("tests/test_spec.py::only", [path, "-k", "only"]))
            else:
                out.append((path, [path]))
        return out

    monkeypatch.setattr(lanes, "load_measured_durations",
                        lambda: {"tests/test_a.py": 1.0, "tests/test_b.py": 1.0, "tests/test_spec.py": 1.0})
    monkeypatch.setattr(lanes, "invocations_for", fake_invocations)
    monkeypatch.setattr(lanes, "run_pytest", fake_run)
    monkeypatch.setattr(lanes, "failed_nodes", lambda reports: [])
    code = lanes.main(["stress", "--files", "tests/test_a.py", "tests/test_b.py", "tests/test_spec.py",
                       "--runs", "2", "--seed", "40", "--contention", "0", "--run-timeout-seconds", "500",
                       "--junit-dir", str(tmp_path)])
    output = capsys.readouterr().out
    assert code == 1
    assert len(calls) == 4  # 2 runs x (1 batched plain + 1 specialized)
    assert calls[0][0][-2:] == ["tests/test_a.py", "tests/test_b.py"]
    assert calls[0][1] == 1000  # scaled by 2 batched plain files
    assert calls[1][1] == 500   # single specialized invocation
    assert "FAILED run 1 changed-files [tests/test_a.py, tests/test_b.py] (replay: --shuffle-seed=41)" in output

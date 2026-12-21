"""The manifest of backend tests that read frontend/ or docs/ stays exact (#1493).

CI runs only the files in ``tests/cross_area_reads.txt`` for a pull request
that changes only ``frontend/`` and ``docs/``. The runtime half of the check
lives in ``tests/support/cross_area_reads.py`` and runs in every backend test
run; the meta-tests below drive it in a pytester subprocess against a
synthetic checkout, each failing case with a passing twin.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support import cross_area_reads as plugin

pytest_plugins = ["pytester"]

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = BACKEND_ROOT / "tests" / "cross_area_reads.txt"


# ── The checked-in manifest ────────────────────────────


def test_manifest_lists_every_static_reader():
    listed = set(plugin.load_manifest(MANIFEST))
    missing = {name: why for name, why in plugin.static_readers(BACKEND_ROOT).items() if name not in listed}
    assert not missing, f"not in tests/cross_area_reads.txt: {missing}"


def test_manifest_entries_are_existing_test_files_sorted_once():
    entries = plugin.load_manifest(MANIFEST)
    assert entries == sorted(set(entries))
    for entry in entries:
        assert entry.startswith("tests/") and Path(entry).name.startswith("test_") and entry.endswith(".py")
        assert (BACKEND_ROOT / entry).is_file(), entry


# ── Static detection ───────────────────────────────────


@pytest.mark.parametrize("source", [
    'ROOT / "frontend" / "src"',
    "Path(__file__).parents[2]/'docs'",
    'os.path.join(root, "docs")',
    'root.joinpath("frontend", "src")',
    '_read("docs/implementation/STATUS.md")',
    '"../frontend/src/App.tsx"',
    '"./docs/x.md"',
    'Path("../docs")',
    'Path(ROOT, "docs")',
    'f"{ROOT}/docs/x.md"',
    'ROOT / "frontend" / "dist"',
])
def test_static_reason_finds_named_paths(source):
    assert plugin.static_reason(source) is not None


@pytest.mark.parametrize("source", [
    '"frontend/node_modules/typescript"',
    '"docs/node_modules/x"',
    '"frontend/dist"',
    '{"value": "docs"}',
    '"/docs/oauth2-redirect"',
    '"https://example.com/docs/x"',
    "frontend detection without a path",
    'fake / "frontend-x"',
])
def test_static_reason_ignores_non_paths_and_build_output(source):
    assert plugin.static_reason(source) is None


def test_static_detection_follows_test_helper_imports(tmp_path):
    (tmp_path / "tests" / "support").mkdir(parents=True)
    for package in ("tests", "tests/support"):
        (tmp_path / package / "__init__.py").write_text("")
    (tmp_path / "tests/support/reader.py").write_text('PANEL = ROOT / "frontend" / "x.tsx"\n')
    (tmp_path / "tests/test_uses_helper.py").write_text("from tests.support.reader import PANEL\n")
    (tmp_path / "tests/test_relative.py").write_text("from .support import reader\n")
    (tmp_path / "tests/test_plain.py").write_text("import os\n")
    found = plugin.static_readers(tmp_path)
    assert set(found) == {"tests/test_uses_helper.py", "tests/test_relative.py"}
    assert "tests/support/reader.py" in found["tests/test_uses_helper.py"]


# ── Runtime path rules ─────────────────────────────────


@pytest.fixture
def checkout(tmp_path):
    for directory in ("frontend/src", "frontend/node_modules/x", "docs/implementation", "scripts", "backend"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "manage.sh").write_text("")
    return tmp_path


def test_area_path(checkout):
    paths = plugin.AreaPaths(checkout)
    assert paths.area_path(checkout / "docs" / "implementation" / "a.md") == "docs/implementation/a.md"
    assert paths.area_path(str(checkout / "frontend")) == "frontend"
    assert paths.area_path(os.fsencode(checkout / "frontend" / "src" / "a.ts")) == "frontend/src/a.ts"
    assert paths.area_path("src/a.ts", cwd=str(checkout / "frontend")) == "frontend/src/a.ts"
    assert paths.area_path(checkout / "backend" / "x.py") is None
    assert paths.area_path(checkout / "frontend" / "node_modules" / "x") is None
    assert paths.area_path(checkout.parent / "frontend") is None
    assert paths.area_path(3) is None


def test_child_process_reasons(checkout):
    paths = plugin.AreaPaths(checkout)
    backend = str(checkout / "backend")
    assert paths.child_process_reason(["git", "status"], str(checkout)) is not None
    assert paths.child_process_reason(["npm", "test"], str(checkout / "frontend")) is not None
    assert paths.child_process_reason(["git", "-C", str(checkout), "ls-files"], backend) is not None
    assert paths.child_process_reason(["python", "../scripts/check.py"], backend) is not None
    assert paths.child_process_reason(["bash", str(checkout / "manage.sh")], backend) is not None
    assert paths.child_process_reason(["cat", str(checkout / "docs" / "a.md")], backend) is not None
    assert paths.child_process_reason(["python", "-m", "pytest", "tests/test_x.py"], backend) is None
    assert paths.child_process_reason(["node", str(checkout / "frontend" / "node_modules" / "x")], backend) is None
    assert paths.child_process_reason(["ls", str(checkout / "backend")], backend) is None
    assert paths.child_process_reason("echo hi", backend) is None
    # Shell strings are split into words, and --option=value at the "=".
    assert paths.child_process_reason(f"cd {checkout / 'docs'} && ls", backend) is not None
    assert paths.child_process_reason(["tool", f"--docs-dir={checkout / 'docs'}"], backend) is not None
    assert paths.child_process_reason(["tool", "--level=3"], backend) is None


# ── Enforcement, in a pytester subprocess ──────────────

READERS = '''
import os, subprocess, sys
from pathlib import Path
import pytest

CHECKOUT = Path(os.environ["SERAPH_CROSS_AREA_REPO_ROOT"])
AREA = "do" + "cs"  # built at runtime, so only the runtime check can see it

def read_doc():
    return (CHECKOUT / AREA / "a.md").read_text()

def test_reads_a_doc():
    assert read_doc() == "doc"

def test_lists_docs():
    assert os.listdir(CHECKOUT / AREA) == ["a.md"]

def test_runs_a_child_in_the_checkout_root():
    subprocess.run([sys.executable, "-c", "pass"], cwd=CHECKOUT, check=True)

def test_globs_docs():
    import glob
    assert glob.glob("*.md", root_dir=CHECKOUT / AREA) == ["a.md"]

def test_path_globs_docs():
    assert [p.name for p in (CHECKOUT / AREA).rglob("*.md")] == ["a.md"]

def test_walks_docs():
    assert [files for _, _, files in os.walk(CHECKOUT / AREA)] == [["a.md"]]

def test_scans_docs():
    assert [entry.name for entry in os.scandir(CHECKOUT / AREA)] == ["a.md"]

def test_child_names_a_doc():
    subprocess.run([sys.executable, "-c", "pass", str(CHECKOUT / AREA / "a.md")], check=True)

def test_shell_child_in_docs():
    subprocess.run(f"cd {CHECKOUT / AREA} && true", shell=True, check=True)

def test_reads_nothing():
    assert True
'''

QUIET = '''
def test_one():
    assert True

def test_two():
    assert True
'''

QUIET_WITH_SKIP = QUIET + '''
import pytest

@pytest.mark.skip(reason="not here")
def test_skipped():
    pass
'''


@pytest.fixture
def area_pytester(pytester, monkeypatch):
    checkout = pytester.path / "checkout"
    (checkout / "docs").mkdir(parents=True)
    (checkout / "docs" / "a.md").write_text("doc")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(BACKEND_ROOT), os.environ.get("PYTHONPATH", "")]))
    monkeypatch.setenv(plugin.REPO_ROOT_ENV, str(checkout))
    monkeypatch.setenv(plugin.MANIFEST_ENV, str(pytester.path / "manifest.txt"))
    # CI sets it for the outer run; each meta-test decides for the inner one.
    monkeypatch.delenv(plugin.REPORT_DIR_ENV, raising=False)
    return pytester


def _run(pytester: pytest.Pytester, files: dict[str, str], listed: list[str], *extra: str):
    pytester.makepyfile(**files)
    (pytester.path / "manifest.txt").write_text("# comment\n\n" + "".join(f"{name}\n" for name in listed))
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-p", "no:randomly", "-q", "-rA",
                                         "-p", "tests.support.cross_area_reads", *extra)


def test_an_unlisted_reader_fails_once_naming_the_path(area_pytester):
    result = _run(area_pytester, {"test_readers": READERS}, [])
    result.assert_outcomes(passed=10, errors=1)
    result.stdout.fnmatch_lines([
        "*ERROR at teardown of test_reads_a_doc*",
        "*test_readers.py reads frontend/ or docs/ (open docs/a.md) but is not listed*",
        "*[[]cross-area-reads[]] test_readers.py: open docs/a.md (NOT LISTED)*",
    ])


def test_a_listed_reader_passes(area_pytester):
    result = _run(area_pytester, {"test_readers": READERS}, ["test_readers.py"])
    result.assert_outcomes(passed=10)
    result.stdout.fnmatch_lines(["*[[]cross-area-reads[]] test_readers.py: open docs/a.md (listed)*"])


@pytest.mark.parametrize(("test", "evidence"), [
    ("test_lists_docs", "os.listdir docs"),
    ("test_runs_a_child_in_the_checkout_root", "starts a child process in the checkout root"),
    ("test_globs_docs", "glob.glob/2 docs"),
    ("test_path_globs_docs", "os.scandir docs"),
    ("test_walks_docs", "os.walk docs"),
    ("test_scans_docs", "os.scandir docs"),
    ("test_child_names_a_doc", "starts a child process on docs/a.md"),
    ("test_shell_child_in_docs", "starts a child process on docs"),
])
def test_listing_and_child_processes_count_as_reads(area_pytester, test, evidence):
    result = _run(area_pytester, {"test_readers": READERS}, [], f"test_readers.py::{test}")
    result.assert_outcomes(errors=1, passed=1)
    result.stdout.fnmatch_lines([f"*({evidence}) but is not listed*"])


def test_a_read_at_import_time_is_blamed_on_the_module(area_pytester):
    source = READERS.replace("def test_reads_a_doc():", "IMPORTED = read_doc()\n\ndef test_reads_a_doc():")
    result = _run(area_pytester, {"test_readers": source}, [], "-k", "test_reads_nothing")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*ERROR at teardown of test_reads_nothing*", "*(open docs/a.md) but is not listed*"])


def test_a_listed_file_that_reads_nothing_never_fails_a_run(area_pytester):
    # Even a whole file run alone: only the full-suite check may judge it.
    result = _run(area_pytester, {"test_quiet": QUIET}, ["test_quiet.py"])
    result.assert_outcomes(passed=2)
    assert result.ret == 0


def test_an_unlisted_file_that_reads_nothing_passes(area_pytester):
    # The synthetic checkout sits under pytest's root directory here, so this
    # also shows that pytest walking docs/ to collect is not a read.
    result = _run(area_pytester, {"test_quiet": QUIET}, [])
    result.assert_outcomes(passed=2)
    assert result.ret == 0 and "cross-area-reads" not in result.stdout.str()


QUIET_WITH_FAILURE = QUIET + '''
def test_fails_before_reading():
    assert False
'''


def _reports(directory: Path) -> list[dict]:
    return [json.loads(path.read_text()) for path in sorted(directory.glob("cross-area-*.json"))]


def test_each_run_writes_a_report_when_asked(area_pytester, monkeypatch):
    reports = area_pytester.path / "reports"
    monkeypatch.setenv(plugin.REPORT_DIR_ENV, str(reports))
    _run(area_pytester, {"test_readers": READERS, "test_quiet": QUIET_WITH_SKIP}, ["test_readers.py"],
         "-k", "not test_lists_docs")
    [report] = _reports(reports)
    assert report["files"]["test_readers.py"] == {
        "tests": 9, "deselected": 1, "stopped": False, "read": "open docs/a.md"}
    assert report["files"]["test_quiet.py"] == {"tests": 3, "deselected": 0, "stopped": True, "read": None}


def test_a_failing_test_marks_its_file_stopped(area_pytester, monkeypatch):
    reports = area_pytester.path / "reports"
    monkeypatch.setenv(plugin.REPORT_DIR_ENV, str(reports))
    _run(area_pytester, {"test_quiet": QUIET_WITH_FAILURE}, []).assert_outcomes(passed=2, failed=1)
    assert _reports(reports)[0]["files"]["test_quiet.py"]["stopped"] is True


def test_a_relative_report_dir_is_resolved_at_start(area_pytester, monkeypatch):
    # As in CI: a relative directory, and a test that changes the working directory.
    monkeypatch.setenv(plugin.REPORT_DIR_ENV, "reports")
    moves = QUIET + '''
def test_moves(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
'''
    _run(area_pytester, {"test_quiet": moves}, []).assert_outcomes(passed=3)
    assert len(_reports(area_pytester.path / "reports")) == 1


def test_collect_only_writes_no_report(area_pytester, monkeypatch):
    monkeypatch.setenv(plugin.REPORT_DIR_ENV, str(area_pytester.path / "reports"))
    _run(area_pytester, {"test_quiet": QUIET}, [], "--collect-only")
    assert not (area_pytester.path / "reports").exists()


def test_a_read_while_a_class_is_collected_is_blamed_on_its_module(area_pytester):
    source = READERS + '''
def pytest_generate_tests(metafunc):
    if metafunc.cls is not None:
        read_doc()
        metafunc.parametrize("n", [1])

class TestReads:
    def test_param(self, n):
        assert n == 1
'''
    result = _run(area_pytester, {"test_readers": source}, [], "test_readers.py::TestReads")
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*test_readers.py reads frontend/ or docs/ (open docs/a.md)*"])


def test_os_system_and_posix_spawn_count_as_child_processes(area_pytester):
    source = READERS + '''
def test_system():
    assert os.system(f"true {CHECKOUT / AREA}") == 0

def test_posix_spawn():
    pid = os.posix_spawn("/bin/true", ["true", str(CHECKOUT / AREA)], dict(os.environ))
    assert os.waitpid(pid, 0)[1] == 0
'''
    for test in ("test_system", "test_posix_spawn"):
        result = _run(area_pytester, {"test_readers": source}, [], f"test_readers.py::{test}")
        result.assert_outcomes(passed=1, errors=1)
        result.stdout.fnmatch_lines(["*(starts a child process on docs) but is not listed*"])


def test_a_hook_error_fails_the_run_instead_of_passing_silently(area_pytester):
    area_pytester.makeconftest('''
import tests.support.cross_area_reads as plugin

def pytest_collection_finish(session):
    def broken(event, args):
        raise RuntimeError("boom")
    plugin._recorder.on_event = broken
''')
    result = _run(area_pytester, {"test_readers": READERS}, ["test_readers.py"], "test_readers.py::test_reads_a_doc")
    assert result.ret == 1
    result.stdout.fnmatch_lines(["*cross-area audit hook failed*RuntimeError: boom*"])


def test_a_nested_run_hands_recording_back(monkeypatch, tmp_path):
    (tmp_path / "docs").mkdir()
    monkeypatch.setenv(plugin.REPO_ROOT_ENV, str(tmp_path))
    outer = plugin._recorder
    config = SimpleNamespace(rootpath=BACKEND_ROOT, args=[], option=SimpleNamespace(collectonly=False),
                             pluginmanager=SimpleNamespace(register=lambda *_: None))
    plugin.pytest_configure(config)
    try:
        assert plugin._recorder is not outer
    finally:
        plugin.pytest_unconfigure(config)
    assert plugin._recorder is outer


def test_a_backend_copy_without_frontend_or_docs_records_nothing(area_pytester, monkeypatch):
    # The container image: the backend is /app, so the parent is / and every
    # child process started there would otherwise look like a checkout-root read.
    bare = area_pytester.path / "bare-root"
    bare.mkdir()
    monkeypatch.delenv(plugin.REPO_ROOT_ENV)
    monkeypatch.setenv(plugin.REPORT_DIR_ENV, str(area_pytester.path / "reports"))
    area_pytester.makeconftest(f"""
from pathlib import Path
import tests.support.cross_area_reads as plugin
plugin.DEFAULT_REPO_ROOT = Path({str(bare)!r})
""")
    result = _run(area_pytester, {"test_child": f"""
import subprocess, sys
def test_child_at_root():
    subprocess.run([sys.executable, "-c", "pass"], cwd={str(bare)!r}, check=True)
"""}, [])
    result.assert_outcomes(passed=1)
    result.stderr.fnmatch_lines([f"[[]cross-area-reads[]] off: {bare} has neither frontend/ nor docs/"])
    assert "NOT LISTED" not in result.stdout.str()
    assert not (area_pytester.path / "reports").exists()


def test_an_explicit_root_without_frontend_or_docs_is_a_usage_error(area_pytester, monkeypatch):
    bare = area_pytester.path / "typo-root"
    monkeypatch.setenv(plugin.REPO_ROOT_ENV, str(bare))
    result = _run(area_pytester, {"test_quiet": QUIET}, [])
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines([f"*{plugin.REPO_ROOT_ENV}={bare} has neither frontend/ nor docs/*"])


def test_a_checkout_with_only_frontend_still_records(area_pytester, monkeypatch):
    checkout = area_pytester.path / "frontend-only"
    (checkout / "frontend").mkdir(parents=True)
    (checkout / "frontend" / "a.js").write_text("js")
    monkeypatch.setenv(plugin.REPO_ROOT_ENV, str(checkout))
    result = _run(area_pytester, {"test_fe": f"""
from pathlib import Path
def test_reads_frontend():
    assert (Path({str(checkout)!r}) / ("front" + "end") / "a.js").read_text() == "js"
"""}, [])
    result.stdout.fnmatch_lines(["*test_fe.py*NOT LISTED*"])
    assert result.ret != 0


def test_a_backend_copy_without_area_trees_keeps_nested_runs_balanced(monkeypatch, tmp_path):
    outer = plugin._recorder
    monkeypatch.delenv(plugin.REPO_ROOT_ENV, raising=False)
    monkeypatch.setattr(plugin, "DEFAULT_REPO_ROOT", tmp_path)
    config = SimpleNamespace(rootpath=BACKEND_ROOT, args=[], option=SimpleNamespace(collectonly=False),
                             pluginmanager=SimpleNamespace(register=lambda *_: None))
    plugin.pytest_configure(config)
    try:
        assert plugin._recorder is None
    finally:
        plugin.pytest_unconfigure(config)
    assert plugin._recorder is outer


def test_no_report_unless_asked(area_pytester):
    _run(area_pytester, {"test_quiet": QUIET}, [])
    assert not list(area_pytester.path.rglob("cross-area-*.json"))


def test_a_read_outside_any_test_fails_the_run(area_pytester):
    area_pytester.makeconftest('''
import os
from pathlib import Path

def pytest_collection_finish(session):
    (Path(os.environ["SERAPH_CROSS_AREA_REPO_ROOT"]) / "docs" / "a.md").read_text()
''')
    result = _run(area_pytester, {"test_quiet": QUIET}, [])
    result.assert_outcomes(passed=2)
    assert result.ret == 1
    result.stdout.fnmatch_lines(["*read outside any test*open docs/a.md*"])


def test_write_report_uses_unique_filenames_within_same_process(monkeypatch, tmp_path):
    report_dir = tmp_path / "cross-area"
    monkeypatch.setenv(plugin.REPORT_DIR_ENV, str(report_dir))
    config = SimpleNamespace(
        rootpath=BACKEND_ROOT,
        args=[],
        option=SimpleNamespace(collectonly=False),
    )
    monkeypatch.setattr(plugin, "_repo_root", lambda: (BACKEND_ROOT.parent, False))
    monkeypatch.setattr(plugin, "load_manifest", lambda *_: [])
    instance = plugin.CrossAreaReads(config)
    instance.write_report()
    instance.write_report()
    reports = sorted(report_dir.glob("cross-area-*.json"))
    assert len(reports) == 2
    assert reports[0].name != reports[1].name

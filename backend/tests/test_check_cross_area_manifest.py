"""scripts/check_cross_area_manifest.py: stale manifest entries over a full run (#1493)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts import check_cross_area_manifest as check

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def write(directory: Path, name: str, files: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"cross-area-{name}.json").write_text(json.dumps({"files": files}))


def entry(tests=1, deselected=0, stopped=False, read=None) -> dict:
    return {"tests": tests, "deselected": deselected, "stopped": stopped, "read": read}


def tree(tmp_path: Path, sources: dict[str, str]) -> Path:
    (tmp_path / "tests").mkdir(parents=True)
    for name, source in sources.items():
        (tmp_path / name).write_text(source)
    return tmp_path


def test_merges_split_invocations_across_shards(tmp_path):
    # test_a.py: four tests split 1 + 3 across two -k invocations, one of which read.
    write(tmp_path / "shard-1" / "cross-area", "1", {"tests/test_a.py": entry(tests=1, deselected=3)})
    write(tmp_path / "shard-2" / "cross-area", "2", {"tests/test_a.py": entry(tests=3, deselected=1,
                                                                            read="open docs/x.md")})
    assert check.merge_reports(tmp_path) == {"tests/test_a.py": {"ran": True, "read": "open docs/x.md",
                                                                 "stopped": False}}


def test_a_file_whose_splits_missed_a_test_did_not_run_in_full(tmp_path):
    write(tmp_path, "1", {"tests/test_a.py": entry(tests=1, deselected=3)})
    write(tmp_path, "2", {"tests/test_a.py": entry(tests=2, deselected=2)})
    assert check.merge_reports(tmp_path)["tests/test_a.py"]["ran"] is False


def test_stale_only_when_run_in_full_without_a_read_or_a_named_path(tmp_path):
    root = tree(tmp_path / "backend", {
        "tests/test_stale.py": "def test(): pass\n",
        "tests/test_reads.py": "def test(): pass\n",
        "tests/test_stopped.py": "def test(): pass\n",
        "tests/test_static.py": 'PANEL = "docs/a.md"\n',
        "tests/test_retired.py": "def test(): pass\n",
        "tests/test_not_run.py": "def test(): pass\n",
    })
    merged = {
        "tests/test_stale.py": {"ran": True, "read": None, "stopped": False},
        "tests/test_reads.py": {"ran": True, "read": "os.scandir docs", "stopped": False},
        "tests/test_stopped.py": {"ran": True, "read": None, "stopped": True},
        "tests/test_static.py": {"ran": True, "read": None, "stopped": False},
        "tests/test_retired.py": {"ran": True, "read": None, "stopped": False},
    }
    manifest = sorted(merged) + ["tests/test_not_run.py"]
    assert check.stale_entries(manifest, merged, root, retired=frozenset({"tests/test_retired.py"})) == [
        "tests/test_stale.py"]


def test_retired_eval_files_are_never_judged():
    assert "tests/test_eval_harness.py" in check.FULLY_RETIRED_FILES
    merged = {"tests/test_eval_harness.py": {"ran": True, "read": None, "stopped": False}}
    assert check.stale_entries(["tests/test_eval_harness.py"], merged) == []


def run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "scripts/check_cross_area_manifest.py", *args],
                          cwd=BACKEND_ROOT, check=False, capture_output=True, text=True)


def test_cli(tmp_path):
    root = tree(tmp_path / "backend", {"tests/test_names.py": 'PANEL = ROOT / "frontend"\n',
                                       "tests/test_quiet.py": "def test(): pass\n"})
    manifest = tmp_path / "manifest.txt"
    manifest.write_text("# header\ntests/test_names.py\ntests/test_quiet.py\n")
    reports = tmp_path / "reports"
    write(reports, "1", {"tests/test_names.py": entry(), "tests/test_quiet.py": entry()})
    common = ("--manifest", str(manifest), "--backend-root", str(root))
    result = run("--report-dir", str(reports), *common)
    # The first names a frontend path in its source; the second does not and read nothing.
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout.split("remove them:")[1].split() == ["tests/test_quiet.py"]
    write(reports, "2", {"tests/test_quiet.py": entry(read="open frontend/x.ts")})
    assert run("--report-dir", str(reports), *common).returncode == 0
    assert run("--report-dir", str(tmp_path / "empty"), *common).returncode == 2

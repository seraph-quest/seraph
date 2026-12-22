"""Contract tests for scripts/ci_changed_areas.py (#1493): which CI suites a diff selects."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_changed_areas.py"


def load_script():
    spec = importlib.util.spec_from_file_location("ci_changed_areas", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


areas = load_script()
ALL = {"backend": True, "frontend": True, "daemon": True, "cross_read": False}


def selected(*paths: str) -> dict[str, bool]:
    selection = areas.select(list(paths))
    return {name: getattr(selection, name) for name in ("backend", "frontend", "daemon", "cross_read")}


@pytest.mark.parametrize(("paths", "expected"), [
    # Frontend only: frontend-tests and the backend tests that read frontend/ or docs/.
    (["frontend/src/components/cockpit/WorkBoardPanel.tsx", "frontend/src/App.test.tsx"],
     {"backend": False, "frontend": True, "daemon": False, "cross_read": True}),
    (["packages/pixel-ui/src/components/ConnectorsTab.tsx"],
     {"backend": False, "frontend": True, "daemon": False, "cross_read": True}),
    # Docs only: only the cross-reading backend tests (docs-contract always runs).
    (["docs/implementation/STATUS.md"], {"backend": False, "frontend": False, "daemon": False, "cross_read": True}),
    (["frontend/src/main.tsx", "docs/implementation/12-current-app-guide.md"],
     {"backend": False, "frontend": True, "daemon": False, "cross_read": True}),
    # Backend only: no frontend-tests or daemon-tests.
    (["backend/src/api/chat.py", "backend/tests/test_chat_api.py"],
     {"backend": True, "frontend": False, "daemon": False, "cross_read": False}),
    (["backend/src/api/chat.py", "docs/implementation/STATUS.md"],
     {"backend": True, "frontend": False, "daemon": False, "cross_read": False}),
    (["backend/src/api/chat.py", "frontend/src/main.tsx"],
     {"backend": True, "frontend": True, "daemon": False, "cross_read": False}),
    # Daemon & Rust workspace: outside frontend/ and docs/, so the backend suites run too.
    (["daemon/main.py"], {"backend": True, "frontend": False, "daemon": True, "cross_read": False}),
    (["seraph-rs/crates/seraph-daemon/src/main.rs"],
     {"backend": True, "frontend": False, "daemon": True, "cross_read": False}),
    # Shared: workflows, CI scripts, deployment files and dependency files run everything.
    (["packages/pixel-ui/package.json"], ALL),
    ([".github/workflows/test.yml"], ALL),
    ([".github/actions/backend-test-env/action.yml"], ALL),
    (["scripts/check_docs_contract.py"], ALL),
    (["deploy/apparmor/load.sh"], ALL),
    (["backend/pyproject.toml"], ALL),
    (["backend/uv.lock"], ALL),
    (["frontend/package.json"], ALL),
    (["frontend/package-lock.json"], ALL),
    (["docs/package-lock.json"], ALL),
    (["daemon/requirements.txt"], ALL),
    (["frontend/.npmrc"], ALL),
    (["frontend/.nvmrc"], ALL),
    (["backend/.python-version"], ALL),
    (["frontend/src/main.tsx", "frontend/package-lock.json"], ALL),
    # Unknown or root paths run everything.
    (["manage.sh"], ALL),
    (["AGENTS.md"], ALL),
    (["runtime/cordis/src/index.ts"], ALL),
    (["mcp-servers/things/server.py"], ALL),
    (["frontend"], ALL),
    (["docs/x.md", "README.md"], ALL),
    # Nothing given: everything.
    ([], ALL),
    (["", "  "], ALL),
])
def test_selection(paths, expected):
    assert selected(*paths) == expected


def test_a_rename_lists_both_sides_so_a_move_out_of_the_backend_still_runs_it():
    # The workflow passes --no-renames: a rename appears as a deletion plus an addition.
    assert selected("backend/src/x.py", "frontend/src/x.ts")["backend"] is True


def run(*args: str, stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, cwd=ROOT,
                          check=True, capture_output=True, text=True)


def test_cli_prints_step_outputs_for_nul_separated_paths(tmp_path):
    summary = tmp_path / "summary.md"
    result = run("--null", "--summary-file", str(summary),
                 stdin="frontend/src/App.tsx\0docs/implementation/STATUS.md\0")
    assert result.stdout == "backend=false\nfrontend=true\ndaemon=false\ncross_read=true\n"
    assert "- backend suites: skip" in result.stderr
    assert "- frontend-tests: run" in result.stderr
    assert "- docs-contract: run (always)" in summary.read_text(encoding="utf-8")


def test_cli_newline_paths_and_push_mode():
    assert run(stdin="backend/src/a.py\n").stdout == "backend=true\nfrontend=false\ndaemon=false\ncross_read=false\n"
    assert run("--all", stdin="frontend/src/a.ts\n").stdout == (
        "backend=true\nfrontend=true\ndaemon=true\ncross_read=false\n")


def test_a_path_with_spaces_or_newline_survives_nul_separation():
    result = run("--null", stdin="frontend/src/odd\nname.ts\0")
    assert result.stdout.startswith("backend=false\n")


def test_step_summary_says_when_the_full_shards_cover_the_cross_reading_tests():
    assert "backend-cross-read): covered by the backend suites" in run(stdin="backend/src/a.py\n").stderr
    assert "backend-cross-read): run" in run(stdin="docs/a.md\n").stderr


WORKFLOW = ROOT / ".github/workflows/test.yml"


def test_workflow_gates_use_only_outputs_the_changes_job_sets():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    outputs = set(jobs["changes"]["outputs"])
    assert outputs == {"backend", "frontend", "daemon", "cross_read"}
    assert outputs == set(areas.Selection.__dataclass_fields__)
    used = set(re.findall(r"needs\.changes\.outputs\.(\w+)", WORKFLOW.read_text(encoding="utf-8")))
    assert used == outputs
    def needs(job: dict) -> list[str]:
        value = job.get("needs", [])
        return [value] if isinstance(value, str) else value

    gates = {name: job.get("if", "") for name, job in jobs.items() if "changes" in needs(job)}
    for name in ("test-determinism", "backend-tests", "stress-changed-tests", "container-process-sandbox"):
        assert "needs.changes.outputs.backend != 'false'" in gates[name], name
    assert "needs.changes.outputs.frontend != 'false'" in gates["frontend-tests"]
    # The frontend stress lane (#1555) follows frontend-tests' gate, on pull requests, and blocks.
    assert "needs.changes.outputs.frontend != 'false'" in gates["stress-changed-frontend-tests"]
    assert "github.event_name == 'pull_request'" in gates["stress-changed-frontend-tests"]
    assert "continue-on-error" not in jobs["stress-changed-frontend-tests"]
    assert "needs.changes.outputs.daemon != 'false'" in gates["daemon-tests"]
    assert "needs.changes.outputs.cross_read == 'true'" in gates["backend-cross-read"]
    # docs-contract always runs.
    assert "needs" not in jobs["docs-contract"] and "if" not in jobs["docs-contract"]


def test_pull_requests_into_main_run_everything():
    # main's ruleset requires every backend-tests (N) check; a skipped matrix never reports them.
    step = next(step for step in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["changes"]["steps"]
                if step.get("id") == "areas")
    assert '[ "$BASE_REF" != main ]' in step["run"] and "--all" in step["run"]


def test_the_full_run_check_reads_every_shards_reports():
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    manifest_job = jobs["cross-area-manifest"]
    assert manifest_job["needs"] == "backend-tests"
    assert "needs.backend-tests.result == 'success'" in manifest_job["if"]
    shard = next(step for step in jobs["backend-tests"]["steps"] if step.get("id") == "shard")
    upload = next(step for step in jobs["backend-tests"]["steps"] if step.get("name") == "Upload JUnit report")
    report_dir = shard["env"]["SERAPH_CROSS_AREA_REPORT_DIR"]
    # Relative to backend/, inside the uploaded directory.
    assert ("backend/" + report_dir).startswith(upload["with"]["path"])
    download = next(step for step in manifest_job["steps"] if "download-artifact" in step.get("uses", ""))
    assert download["with"]["pattern"] == upload["with"]["name"].replace("${{ matrix.shard }}", "*")
    run = next(step["run"] for step in manifest_job["steps"] if "check_cross_area_manifest" in step.get("run", ""))
    assert download["with"]["path"].removeprefix("backend/") in run

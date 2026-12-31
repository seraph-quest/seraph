"""Contract tests for the daily determinism run's red-run issue (#1555).

``scripts/determinism_report.py`` builds the text and picks the action from the
run's results without network; ``gh`` is replaced by a recording fake here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

import scripts.determinism_report as report

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/test-determinism-scheduled.yml"
RUN_URL = "https://github.com/seraph-quest/seraph/actions/runs/42"
RED_NEEDS = {"commit": {"result": "success"}, "lanes": {"result": "failure"},
             "realtime-under-contention": {"result": "success"}}
GREEN_NEEDS = {"commit": {"result": "success"}, "lanes": {"result": "success"},
               "realtime-under-contention": {"result": "success"}}
JOBS = ("commit\tsuccess\thttps://x/1\n"
        "lanes (random-order, 3)\tfailure\thttps://x/2\n"
        "lanes (timezone, 7)\ttimed_out\thttps://x/3\n"
        "lanes (timezone, 8)\tsuccess\thttps://x/4\n"
        "realtime-under-contention\tsuccess\thttps://x/5\n"
        "report\t\thttps://x/6\n")


def write_report(directory: Path, artifact: str, data: dict) -> None:
    (directory / artifact).mkdir(parents=True)
    (directory / artifact / "report.json").write_text(json.dumps(data), encoding="utf-8")


class FakeGh:
    """Answers ``gh`` calls from canned issues and records every call."""

    def __init__(self, issues: list[dict] | None = None, history: dict | None = None) -> None:
        self.issues = issues or []
        self.history = history or {"body": "", "comments": []}
        self.calls: list[list[str]] = []
        self.bodies: list[str] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        if "--body-file" in args:
            self.bodies.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
        if args[:2] == ["issue", "list"]:
            return json.dumps(self.issues)
        if args[:2] == ["issue", "view"]:
            return json.dumps(self.history)
        if args[:2] == ["issue", "create"]:
            return "https://github.com/seraph-quest/seraph/issues/900\n"
        return ""

    def kinds(self) -> list[str]:
        return [" ".join(call[:2]) for call in self.calls]


def run(tmp_path: Path, gh: FakeGh, needs: dict, jobs: str | None = JOBS, download: str = "success") -> int:
    reports = tmp_path / "lane-reports"
    reports.mkdir(exist_ok=True)
    jobs_file = tmp_path / "jobs.tsv"
    if jobs is not None:
        jobs_file.write_text(jobs, encoding="utf-8")
    args = report.parse_args(["--repo", "seraph-quest/seraph", "--run-url", RUN_URL, "--commit", "abc123",
                              "--needs", json.dumps(needs), "--jobs", str(jobs_file), "--reports", str(reports),
                              "--download-outcome", download])
    return report.run(args, gh=gh)


@pytest.mark.parametrize(
    ("results", "state"),
    [({"a": "success", "b": "failure"}, "red"),
     ({"a": "success", "b": "cancelled"}, "red"),
     ({"a": "success", "b": "success"}, "green"),
     ({"a": "success", "b": "skipped"}, None),
     ({}, None)],
)
def test_run_state_is_red_on_any_failure_and_green_only_when_all_succeeded(results: dict, state: str | None) -> None:
    assert report.run_state(results) == state


def test_parse_jobs_reads_name_conclusion_and_url_and_tolerates_an_unfinished_job() -> None:
    jobs = report.parse_jobs(JOBS)
    assert jobs[1] == report.Job("lanes (random-order, 3)", "failure", "https://x/2")
    assert jobs[-1] == report.Job("report", "", "https://x/6")
    assert [job.name for job in report.failing_jobs(jobs)] == ["lanes (random-order, 3)", "lanes (timezone, 7)"]


def test_red_body_lists_run_commit_each_failing_job_and_its_verdicts() -> None:
    body = report.red_body(
        run_url=RUN_URL, commit="abc123", results={"lanes": "failure", "commit": "success"},
        jobs=report.parse_jobs(JOBS),
        reports=[report.LaneReport("lanes (random-order, 3)",
                                   classified=[("tests/test_a.py::test_x", "intermittent, 3 of 20 alone without added load")],
                                   not_classified=["tests/test_a.py::test_y"])],
        problems=[])
    assert body.startswith(report.RED_MARK)
    assert RUN_URL in body and "`abc123`" in body
    assert "- Job results: commit success, lanes failure" in body
    assert "- **lanes (random-order, 3)**: failure ([log](https://x/2))" in body
    assert "  - `tests/test_a.py::test_x`: intermittent, 3 of 20 alone without added load" in body
    assert "  - `tests/test_a.py::test_y`: not classified (over the job's limit of classified nodes)" in body
    # A failing job without a report is named, with why it has no verdict.
    timezone = body.split("**lanes (timezone, 7)**: timed_out")[1]
    assert timezone.splitlines()[1].startswith("  - No classified test node")
    assert "lanes (timezone, 8)" not in body
    assert "determinism_lanes.py triage <node>" in body
    assert "close this issue by hand" in body


def test_red_body_keeps_a_report_whose_job_was_not_listed_and_names_problems() -> None:
    body = report.red_body(run_url=RUN_URL, commit="", results={"lanes": "failure"}, jobs=[],
                           reports=[report.LaneReport("lanes (single-process, 2)", note="no failed test case")],
                           problems=["the job list could not be read: missing"])
    assert "`unknown`" in body
    assert "The job list named no failing job" in body
    assert "### Other classification reports" in body and "  - no failed test case" in body
    assert "- the job list could not be read: missing" in body


def test_load_reports_reads_every_artifact_and_names_unreadable_ones(tmp_path: Path) -> None:
    write_report(tmp_path, "lane-report-timezone-7", {
        "job": "lanes (timezone, 7)", "classified": [{"node": "n", "verdict": "v"}],
        "not_classified": ["m"], "note": None})
    (tmp_path / "lane-report-broken").mkdir()
    (tmp_path / "lane-report-broken" / "report.json").write_text("{", encoding="utf-8")
    reports, unreadable = report.load_reports(tmp_path)
    assert reports == [report.LaneReport("lanes (timezone, 7)", [("n", "v")], ["m"], None)]
    assert len(unreadable) == 1 and unreadable[0].startswith("lane-report-broken/report.json")
    assert report.load_reports(tmp_path / "absent") == ([], [])


@pytest.mark.parametrize(
    ("texts", "mark"),
    [([], None),
     (["no marks"], None),
     ([report.RED_MARK], "red"),
     ([report.RED_MARK, "a person's note", report.GREEN_MARK], "green"),
     ([report.RED_MARK, report.GREEN_MARK, report.RED_MARK + " again"], "red")],
)
def test_last_mark_is_the_most_recent_report(texts: list[str], mark: str | None) -> None:
    assert report.last_mark(texts) == mark


@pytest.mark.parametrize(
    ("state", "issue", "history", "kind"),
    [("red", None, [], "create"),
     ("red", 7, [report.RED_MARK], "comment"),
     ("red", 7, [report.RED_MARK, report.GREEN_MARK], "comment"),
     ("green", None, [], "none"),
     ("green", 7, [report.RED_MARK], "comment"),
     ("green", 7, [report.RED_MARK, report.GREEN_MARK], "none"),
     (None, 7, [report.RED_MARK], "none")],
)
def test_decide(state: str | None, issue: int | None, history: list[str], kind: str) -> None:
    action = report.decide(state, issue=issue, history=history, red="RED", green="GREEN")
    assert action.kind == kind
    if kind == "comment":
        assert action.issue == 7
        assert action.body == ("RED" if state == "red" else "GREEN")


def test_a_red_run_with_no_open_issue_opens_one_with_the_verdicts(tmp_path: Path, capsys) -> None:
    gh = FakeGh(issues=[{"number": 5, "title": "Something else"}])
    write_report(tmp_path / "lane-reports", "lane-report-random-order-3", {
        "job": "lanes (random-order, 3)",
        "classified": [{"node": "tests/test_a.py::test_x", "verdict": "deterministic (5 of 5 failed alone)"}],
        "not_classified": [], "note": None})
    assert run(tmp_path, gh, RED_NEEDS) == 0
    assert gh.kinds() == ["issue list", "issue create"]
    create = gh.calls[-1]
    assert create[create.index("--title") + 1] == report.TITLE
    assert "  - `tests/test_a.py::test_x`: deterministic (5 of 5 failed alone)" in gh.bodies[0]
    assert "opened https://github.com/seraph-quest/seraph/issues/900" in capsys.readouterr().out


def test_a_red_run_comments_on_the_oldest_open_issue_with_the_title(tmp_path: Path) -> None:
    gh = FakeGh(issues=[{"number": 12, "title": report.TITLE + " (since Monday)"},
                        {"number": 9, "title": report.TITLE}, {"number": 3, "title": "Unrelated"}])
    assert run(tmp_path, gh, RED_NEEDS) == 0
    assert gh.kinds() == ["issue list", "issue comment"]
    assert gh.calls[-1][2] == "9"
    assert gh.bodies[0].startswith(report.RED_MARK)


def test_a_green_run_comments_once_and_leaves_the_issue_open(tmp_path: Path) -> None:
    issue = [{"number": 9, "title": report.TITLE}]
    gh = FakeGh(issues=issue, history={"body": report.RED_MARK, "comments": [{"body": "looking into it"}]})
    assert run(tmp_path, gh, GREEN_NEEDS) == 0
    assert gh.kinds() == ["issue list", "issue view", "issue comment"]
    assert gh.bodies[0].startswith(report.GREEN_MARK) and "green again" in gh.bodies[0]

    already = FakeGh(issues=issue, history={"body": report.RED_MARK, "comments": [{"body": gh.bodies[0]}]})
    assert run(tmp_path, already, GREEN_NEEDS) == 0
    assert already.kinds() == ["issue list", "issue view"]
    # Nothing ever closes the issue.
    assert not any(call[:2] == ["issue", "close"] for call in gh.calls + already.calls)


def test_a_green_run_with_no_open_issue_does_nothing(tmp_path: Path) -> None:
    gh = FakeGh()
    assert run(tmp_path, gh, GREEN_NEEDS) == 0
    assert gh.kinds() == ["issue list"]


def test_a_missing_job_list_or_failed_download_still_opens_the_issue_and_says_so(tmp_path: Path) -> None:
    gh = FakeGh()
    assert run(tmp_path, gh, RED_NEEDS, jobs=None, download="failure") == 0
    assert gh.kinds() == ["issue list", "issue create"]
    assert "the job list could not be read" in gh.bodies[0]
    assert "downloading the classification reports ended with 'failure'" in gh.bodies[0]


def test_the_workflow_reports_only_scheduled_runs_with_the_narrowest_permissions() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    job = jobs["report"]
    assert set(job["needs"]) == set(jobs) - {"report"}
    assert job["if"] == "${{ !cancelled() && github.event_name == 'schedule' }}"
    assert job["permissions"] == {"contents": "read", "actions": "read", "issues": "write"}
    for name, other in jobs.items():
        if name != "report":
            assert "issues" not in other.get("permissions", {}), name
    step = next(step for step in job["steps"] if "determinism_report.py" in step.get("run", ""))
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["env"]["NEEDS"] == "${{ toJSON(needs) }}"


def test_every_lane_tests_the_one_resolved_commit_and_uploads_its_report() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    report_job = jobs["report"]
    download = next(step for step in report_job["steps"] if "download-artifact" in step.get("uses", ""))
    for name in ("lanes", "realtime-under-contention"):
        job = jobs[name]
        assert job["needs"] == "commit", name
        checkout = next(step for step in job["steps"] if "checkout" in step.get("uses", ""))
        assert checkout["with"]["ref"] == "${{ needs.commit.outputs.sha }}", name
        upload = next(step for step in job["steps"] if step.get("name") == "Upload lane report")
        assert upload["if"] == "failure()"
        assert upload["with"]["name"].startswith("lane-report-")
        assert upload["with"]["path"] == "backend/test-results/lane-report/"
        writer = next(step["run"] for step in job["steps"] if "--report-json" in step.get("run", ""))
        assert "--report-json test-results/lane-report/report.json" in writer
    assert download["with"]["pattern"] == "lane-report-*"
    # The report's job names must match the names GitHub lists for the lanes.
    assert jobs["lanes"]["name"] == "lanes (${{ matrix.lane }}, ${{ matrix.shard }})"
    classify = next(step for step in jobs["lanes"]["steps"] if "classify" in step.get("run", ""))
    assert '--report-job "lanes ($LANE, $SHARD)"' in classify["run"]
    realtime = next(step["run"] for step in jobs["realtime-under-contention"]["steps"]
                    if "--report-json" in step.get("run", ""))
    assert "--report-job realtime-under-contention" in realtime


def test_frontend_random_order_job_is_wired_to_commit_and_report() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    assert "frontend-random-order" in jobs
    assert "frontend-random-order" in jobs["report"]["needs"]
    job = jobs["frontend-random-order"]
    assert job["needs"] == "commit"
    assert job["defaults"]["run"]["working-directory"] == "frontend"
    checkout = next(step for step in job["steps"] if "checkout" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ needs.commit.outputs.sha }}"
    run_step = next(step for step in job["steps"] if "vitest" in step.get("run", ""))
    assert "--maxWorkers=1" in run_step["run"]
    assert "--retry=0" in run_step["run"]
    assert "--sequence.shuffle" in run_step["run"]
    assert '--sequence.seed="$RUN_ID"' in run_step["run"]
    assert "GITHUB_STEP_SUMMARY" in run_step["run"]


def test_red_body_reports_frontend_random_order_failure(tmp_path: Path) -> None:
    gh = FakeGh()
    needs = {
        "commit": {"result": "success"},
        "lanes": {"result": "success"},
        "realtime-under-contention": {"result": "success"},
        "frontend-random-order": {"result": "failure"},
    }
    jobs = (
        "commit\tsuccess\thttps://x/1\n"
        "frontend-random-order\tfailure\thttps://x/9\n"
    )
    assert run(tmp_path, gh, needs, jobs=jobs) == 0
    assert "- **frontend-random-order**: failure ([log](https://x/9))" in gh.bodies[0]

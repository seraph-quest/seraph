"""Open or update the issue for a red daily determinism run (#1555).

The daily workflow (``.github/workflows/test-determinism-scheduled.yml``) runs
this in its last job, on the schedule only. A red run opens one issue titled
``Daily determinism run is red``, or comments on the open one. The issue lists
the run, the commit, each failing job (lane and shard) and the verdicts its
classification printed as ``CLASSIFIED <node>: <verdict>``. Those verdicts reach
this job as small JSON files that ``determinism_lanes.py --report-json`` writes
in each failing job and the workflow uploads as ``lane-report-*`` artifacts.

A fully green run comments once on the open issue that the run is green
again. Closing the issue is left to a person.

The building of the text and the choice of action are pure functions, tested
without network; ``main`` wires them to ``gh``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

TITLE = "Daily determinism run is red"
RED_MARK = "<!-- seraph-daily-determinism: red -->"
GREEN_MARK = "<!-- seraph-daily-determinism: green -->"
# GitHub job conclusions that mean the job did not pass.
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure"})
# The ``needs.<job>.result`` values a fully green run has.
GREEN_RESULT = "success"
RED_RESULTS = frozenset({"failure", "cancelled"})

Gh = Callable[[list[str]], str]


@dataclass(frozen=True)
class Job:
    name: str
    conclusion: str
    url: str = ""


@dataclass
class LaneReport:
    job: str
    classified: list[tuple[str, str]] = field(default_factory=list)
    not_classified: list[str] = field(default_factory=list)
    note: str | None = None


@dataclass(frozen=True)
class Action:
    kind: str  # "create", "comment" or "none"
    body: str = ""
    issue: int | None = None
    reason: str = ""


# -- reading inputs -----------------------------------------------------------------
def parse_jobs(text: str) -> list[Job]:
    """Jobs from ``gh api .../jobs --jq '.jobs[] | [.name, .conclusion, .html_url] | @tsv'``."""
    jobs = []
    for line in text.splitlines():
        if not line.strip():
            continue
        name, conclusion, url = (line.split("\t") + ["", ""])[:3]
        jobs.append(Job(name=name, conclusion=conclusion, url=url))
    return jobs


def load_reports(directory: Path) -> tuple[list[LaneReport], list[str]]:
    """Every ``*.json`` lane report under ``directory``, and the files that could not be read."""
    reports: list[LaneReport] = []
    unreadable: list[str] = []
    if not directory.is_dir():
        return reports, unreadable
    for path in sorted(directory.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            reports.append(LaneReport(
                job=str(data.get("job") or path.parent.name),
                classified=[(str(item["node"]), str(item["verdict"])) for item in data.get("classified", [])],
                not_classified=[str(node) for node in data.get("not_classified", [])],
                note=data.get("note"),
            ))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            unreadable.append(f"{path.relative_to(directory).as_posix()}: {error}")
    return reports, unreadable


def run_state(results: dict[str, str]) -> str | None:
    """``red``, ``green`` or None from the ``needs.<job>.result`` values.

    Red when any job failed or was cancelled; green only when every job
    succeeded; None otherwise (for example everything skipped), which does
    nothing."""
    if any(result in RED_RESULTS for result in results.values()):
        return "red"
    if results and all(result == GREEN_RESULT for result in results.values()):
        return "green"
    return None


def failing_jobs(jobs: list[Job]) -> list[Job]:
    return [job for job in jobs if job.conclusion in FAILED_CONCLUSIONS]


# -- building text ------------------------------------------------------------------
def red_body(*, run_url: str, commit: str, results: dict[str, str], jobs: list[Job],
             reports: list[LaneReport], problems: list[str]) -> str:
    """The issue body, or comment, for a red run."""
    lines = [
        RED_MARK,
        f"The daily determinism run is red: {run_url}",
        "",
        f"- Commit: `{commit or 'unknown'}`",
        "- Job results: " + ", ".join(f"{name} {result}" for name, result in sorted(results.items())),
        "",
        "### Failing jobs",
        "",
    ]
    by_job: dict[str, list[LaneReport]] = {}
    for report in reports:
        by_job.setdefault(report.job, []).append(report)
    failing = failing_jobs(jobs)
    if not failing:
        lines.append("The job list named no failing job; see the run for which lane failed.")
    for job in failing:
        link = f" ([log]({job.url}))" if job.url else ""
        lines.append(f"- **{job.name}**: {job.conclusion}{link}")
        lines += _report_lines(by_job.pop(job.name, []))
    if by_job:
        lines += ["", "### Other classification reports", ""]
        for name in sorted(by_job):
            lines.append(f"- **{name}**")
            lines += _report_lines(by_job[name])
    if problems:
        lines += ["", "### Problems reading this run", ""]
        lines += [f"- {problem}" for problem in problems]
    lines += [
        "",
        "Each verdict comes from rerunning the failed node alone; classification never turns a job green. "
        "Before titling an issue Flaky or quarantining a test, run "
        "`uv run python scripts/determinism_lanes.py triage <node>` from `backend/` at this commit and record "
        "both counts (#1220).",
        "",
        "A later green run comments here once; close this issue by hand when the cause is fixed.",
    ]
    return "\n".join(lines) + "\n"


def _report_lines(reports: list[LaneReport]) -> list[str]:
    if not reports:
        return ["  - No classified test node: the job failed before a test failed (setup, collection or a "
                "lane timeout), or its classification step did not run. See the log."]
    lines: list[str] = []
    for report in reports:
        lines += [f"  - `{node}`: {verdict}" for node, verdict in report.classified]
        lines += [f"  - `{node}`: not classified (over the job's limit of classified nodes)"
                  for node in report.not_classified]
        if report.note:
            lines.append(f"  - {report.note}")
        if not report.classified and not report.not_classified and not report.note:
            lines.append("  - The classification report named no node.")
    return lines


def green_body(*, run_url: str, commit: str) -> str:
    return (f"{GREEN_MARK}\nThe daily determinism run is green again: {run_url} "
            f"(commit `{commit or 'unknown'}`). This issue stays open until a person closes it.\n")


# -- deciding -----------------------------------------------------------------------
def last_mark(texts: list[str]) -> str | None:
    """``red`` or ``green``: the most recent report mark in the issue body and
    its comments, given oldest first."""
    for text in reversed(texts):
        if GREEN_MARK in text:
            return "green"
        if RED_MARK in text:
            return "red"
    return None


def decide(state: str | None, *, issue: int | None, history: list[str], red: str, green: str) -> Action:
    """What to do for this run, given the open issue (if any) and its body and comments."""
    if state == "red":
        if issue is None:
            return Action("create", body=red)
        return Action("comment", body=red, issue=issue)
    if state == "green":
        if issue is None:
            return Action("none", reason="the run is green and no red-run issue is open")
        if last_mark(history) == "red":
            return Action("comment", body=green, issue=issue)
        return Action("none", reason=f"the run is green and #{issue} already says so")
    return Action("none", reason="the run is neither red nor fully green (jobs skipped); nothing to report")


# -- GitHub ---------------------------------------------------------------------------
def gh_cli(args: list[str]) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def find_open_issue(gh: Gh, repo: str) -> int | None:
    """The oldest open issue whose title starts with ``TITLE``. Listing (not
    search) so an issue opened minutes ago is found too."""
    listed = json.loads(gh(["issue", "list", "--repo", repo, "--state", "open", "--limit", "1000",
                            "--json", "number,title"]) or "[]")
    numbers = sorted(item["number"] for item in listed if str(item.get("title", "")).startswith(TITLE))
    return numbers[0] if numbers else None


def issue_history(gh: Gh, repo: str, issue: int) -> list[str]:
    data = json.loads(gh(["issue", "view", str(issue), "--repo", repo, "--json", "body,comments"]))
    return [data.get("body") or "", *[comment.get("body") or "" for comment in data.get("comments", [])]]


def apply(action: Action, gh: Gh, repo: str) -> str:
    if action.kind == "none":
        return action.reason
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as handle:
        handle.write(action.body)
        body_file = handle.name
    try:
        if action.kind == "create":
            url = gh(["issue", "create", "--repo", repo, "--title", TITLE, "--body-file", body_file]).strip()
            return f"opened {url}"
        gh(["issue", "comment", str(action.issue), "--repo", repo, "--body-file", body_file])
        return f"commented on #{action.issue}"
    finally:
        Path(body_file).unlink(missing_ok=True)


def run(args: argparse.Namespace, gh: Gh = gh_cli) -> int:
    results = {name: str(value.get("result", "")) for name, value in json.loads(args.needs).items()}
    state = run_state(results)
    problems: list[str] = []
    jobs: list[Job] = []
    if args.jobs:
        try:
            jobs = parse_jobs(Path(args.jobs).read_text(encoding="utf-8"))
        except OSError as error:
            problems.append(f"the job list could not be read: {error}")
    if args.download_outcome and args.download_outcome != "success":
        problems.append(f"downloading the classification reports ended with '{args.download_outcome}'; "
                        "verdicts may be missing")
    reports, unreadable = load_reports(Path(args.reports))
    problems += [f"unreadable classification report {item}" for item in unreadable]
    red = red_body(run_url=args.run_url, commit=args.commit, results=results, jobs=jobs, reports=reports,
                   problems=problems)
    green = green_body(run_url=args.run_url, commit=args.commit)
    issue = find_open_issue(gh, args.repo) if state is not None else None
    history = issue_history(gh, args.repo, issue) if issue is not None and state == "green" else []
    action = decide(state, issue=issue, history=history, red=red, green=green)
    print(f"[determinism-report] run is {state or 'neither red nor green'}: {apply(action, gh, args.repo)}",
          flush=True)
    if action.kind != "none":
        print(action.body, flush=True)
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--commit", default="")
    parser.add_argument("--needs", required=True, help="the workflow's needs context as JSON")
    parser.add_argument("--jobs", default="", help="tab-separated name, conclusion and URL of each job")
    parser.add_argument("--reports", default="lane-reports", help="directory holding the lane-report artifacts")
    parser.add_argument("--download-outcome", default="", help="outcome of the artifact download step")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    return run(parse_args(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    raise SystemExit(main())

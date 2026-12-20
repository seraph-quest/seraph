"""Find entries of tests/cross_area_reads.txt that no longer read frontend/ or docs/ (#1493).

Run from ``backend/`` over the JSON reports that ``tests/support/cross_area_reads.py``
writes for every pytest run when ``SERAPH_CROSS_AREA_REPORT_DIR`` is set. Only a
complete, passing run of the whole suite (all 16 CI shards) can show that a
file reads nothing, so CI runs this only after every shard passed.

A listed file is stale when all of these hold:

* its source (and the tests/ helpers it imports) names no frontend/docs path;
* every one of its tests ran in some report (a file split into ``-k``
  invocations counts when the invocations together ran all its tests), and no
  report saw it read either directory;
* none of its tests was skipped or failed (it may have stopped before reading);
* CI does not retire any of its tests as cancelled eval consumers (a retired
  test may be the one that reads; local runs still run it).

Files with retired tests are therefore never judged stale. They stay listed
because a local run still runs those tests (and would fail if they read
frontend/ or docs/ unlisted). Exit status 1 lists the stale entries; 0
otherwise.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts.run_backend_test_shard import CANCELLED_EVAL_CONSUMER_NODES  # noqa: E402
from tests.support.cross_area_reads import DEFAULT_MANIFEST, load_manifest, static_reader_reason  # noqa: E402

FULLY_RETIRED_FILES = frozenset({"tests/test_eval_harness.py"})


def merge_reports(report_dir: Path) -> dict[str, dict]:
    """Per file: ran (all its tests, over all invocations), read (first evidence or None), stopped."""
    totals: dict[str, dict] = {}
    for path in sorted(report_dir.rglob("cross-area-*.json")):
        for name, entry in json.loads(path.read_text(encoding="utf-8"))["files"].items():
            state = totals.setdefault(name, {"run": 0, "collected": 0, "read": None, "stopped": False})
            state["run"] += entry["tests"]
            state["collected"] = max(state["collected"], entry["tests"] + entry["deselected"])
            state["read"] = state["read"] or entry["read"]
            state["stopped"] = state["stopped"] or entry["stopped"]
    return {name: {"ran": state["run"] > 0 and state["run"] >= state["collected"], "read": state["read"],
                   "stopped": state["stopped"]}
            for name, state in totals.items()}


def stale_entries(manifest: list[str], merged: dict[str, dict], backend_root: Path = BACKEND_ROOT,
                  retired: frozenset[str] | None = None) -> list[str]:
    if retired is None:
        retired = frozenset(CANCELLED_EVAL_CONSUMER_NODES) | FULLY_RETIRED_FILES
    stale = []
    for name in manifest:
        state = merged.get(name)
        if state is None or not state["ran"] or state["read"] or state["stopped"] or name in retired:
            continue
        path = backend_root / name
        if path.is_file() and static_reader_reason(path, backend_root) is not None:
            continue
        stale.append(name)
    return stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--backend-root", type=Path, default=BACKEND_ROOT,
                        help="where the listed files are read for the static check (tests use a copy)")
    args = parser.parse_args(argv)
    merged = merge_reports(args.report_dir)
    if not merged:
        print(f"no cross-area reports under {args.report_dir}", file=sys.stderr)
        return 2
    stale = stale_entries(load_manifest(args.manifest), merged, args.backend_root)
    readers = sorted(name for name, state in merged.items() if state["read"])
    print(f"{len(merged)} test files in the reports; {len(readers)} read frontend/ or docs/ at runtime.")
    if stale:
        print("Listed in backend/tests/cross_area_reads.txt, but ran in full without reading frontend/ or docs/ "
              "and name no such path; remove them:")
        for name in stale:
            print(f"  {name}")
        return 1
    print("cross-area manifest: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

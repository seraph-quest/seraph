"""Retired benchmark harness shim (#1521).

The cancelled ``src.evals`` harness has been deleted. Out-of-scope domain
report builders keep their module contracts by calling
``run_retired_benchmark_suites``, which performs no eval execution, no
inference, and no process-global mutation.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class RetiredBenchmarkReason(StrEnum):
    """Deterministic reason code returned by the retired benchmark shim (#1521)."""

    EVAL_HARNESS_RETIRED = "eval_harness_retired_1521"


@dataclass(frozen=True, slots=True)
class RetiredBenchmarkSummary:
    """Deterministic empty summary returned after retiring ``src.evals`` (#1521)."""

    results: tuple[Any, ...] = ()
    duration_ms: int = 0
    retired: bool = True
    reason: RetiredBenchmarkReason = RetiredBenchmarkReason.EVAL_HARNESS_RETIRED

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return 0

    @property
    def failed(self) -> int:
        return 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "duration_ms": self.duration_ms,
            "results": list(self.results),
            "retired": self.retired,
            "reason": self.reason.value,
        }


async def run_retired_benchmark_suites(
    selected_suite_names: Sequence[str] | None = None,
) -> RetiredBenchmarkSummary:
    """Return a deterministic retired-harness summary without executing evals or inference."""
    del selected_suite_names
    return RetiredBenchmarkSummary()


__all__ = [
    "RetiredBenchmarkReason",
    "RetiredBenchmarkSummary",
    "run_retired_benchmark_suites",
]

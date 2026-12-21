"""Fail-closed retired benchmark harness shim (#1521).

The cancelled eval harness has been deleted. Callers that still
invoke ``run_retired_benchmark_suites`` fail closed with
``EvalHarnessRetiredError`` (HTTP 410) instead of returning synthetic passing
results.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import NoReturn


class RetiredBenchmarkReason(StrEnum):
    """Deterministic reason code returned by the retired benchmark shim (#1521)."""

    EVAL_HARNESS_RETIRED = "eval_harness_retired_1521"


DEFAULT_RETIRED_MESSAGE = (
    "The cancelled eval benchmark harness has been removed (#1521)."
)


class EvalHarnessRetiredError(RuntimeError):
    """Raised when a retired benchmark suite is invoked (#1521)."""

    code: RetiredBenchmarkReason = RetiredBenchmarkReason.EVAL_HARNESS_RETIRED
    status_code: int = 410

    def __init__(
        self,
        message: str = DEFAULT_RETIRED_MESSAGE,
        *,
        code: RetiredBenchmarkReason = RetiredBenchmarkReason.EVAL_HARNESS_RETIRED,
        status_code: int = 410,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.message = message
        super().__init__(message)


async def run_retired_benchmark_suites(
    selected_suite_names: Sequence[str] | None = None,
) -> NoReturn:
    """Always fail closed because the eval harness is retired (#1521)."""
    del selected_suite_names
    raise EvalHarnessRetiredError()


__all__ = [
    "DEFAULT_RETIRED_MESSAGE",
    "EvalHarnessRetiredError",
    "RetiredBenchmarkReason",
    "run_retired_benchmark_suites",
]

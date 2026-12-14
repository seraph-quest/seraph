"""Benchmark suites run offline, never inside a serving backend (#1026).

The deterministic benchmark suites (``src.evals.harness``) patch process
globals while they run, and some scenarios compose a second application with
``TestClient``. Inside a serving backend that would replace the live provider
worker, close its state gate and clear its booted profile on exit, and swap the
session factory and workspace for the whole process while it ran. So the
suites run only in a process that holds no runtime composition: the harness's
own command line and the tests. A serving backend always holds one (only
``compose_application`` serves an application), so its benchmark routes report
that the proof is run offline instead.

The harness is retired product-wise (#1521); this module only refuses, it adds
nothing to it. Importing it starts nothing.
"""
from __future__ import annotations

OFFLINE_PROOF_REASON = "benchmark_proof_offline_only"
OFFLINE_PROOF_COMMAND = "cd backend && uv run python -m src.evals.harness --benchmark-suite <suite>"
OFFLINE_PROOF_RECOVERY = (
    "Benchmarks run offline, not inside the running app (they would replace its runtime state). "
    f"Run: {OFFLINE_PROOF_COMMAND}")


class BenchmarkProofOfflineOnly(RuntimeError):
    """A benchmark suite was asked to run while a runtime composition is live in this process."""

    reason_code = OFFLINE_PROOF_REASON
    recovery = OFFLINE_PROOF_RECOVERY

    def __init__(self) -> None:
        super().__init__(f"{OFFLINE_PROOF_REASON}: {OFFLINE_PROOF_RECOVERY}")


def composition_live() -> bool:
    """Whether this process holds a runtime composition (its provider worker is attached)."""
    from src.runtime_plugins.worker import current_worker
    return current_worker() is not None


def refuse_in_serving_process() -> None:
    """Raise ``BenchmarkProofOfflineOnly`` while a runtime composition is live in this process."""
    if composition_live():
        raise BenchmarkProofOfflineOnly()


__all__ = ["OFFLINE_PROOF_COMMAND", "OFFLINE_PROOF_REASON", "OFFLINE_PROOF_RECOVERY", "BenchmarkProofOfflineOnly", "composition_live",
           "refuse_in_serving_process"]

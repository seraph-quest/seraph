"""Fail-closed contract tests for the retired eval harness (#1521)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from src.cockpit.efficiency_benchmark import (
    cockpit_efficiency_policy_payload,
    cockpit_efficiency_scorecard,
    cockpit_efficiency_scripted_tasks,
)
from src.memory.benchmark import build_guardian_memory_benchmark_report
from src.operator.retired_benchmark_harness import (
    EvalHarnessRetiredError,
    RetiredBenchmarkReason,
    run_retired_benchmark_suites,
)


@pytest.mark.asyncio
async def test_run_retired_benchmark_suites_always_fails_closed():
    with pytest.raises(EvalHarnessRetiredError) as exc_info:
        await run_retired_benchmark_suites(["any_suite"])
    error = exc_info.value
    assert error.code is RetiredBenchmarkReason.EVAL_HARNESS_RETIRED
    assert error.code.value == "eval_harness_retired_1521"
    assert error.status_code == 410
    assert error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/operator/m6-memory-superiority-benchmark",
        "/api/operator/full-browser-parity",
    ],
)
async def test_app_maps_eval_harness_retired_error_to_http_410(client, path):
    response = await client.get(path)
    assert response.status_code == 410
    assert response.headers.get("cache-control") == "no-store"
    payload = response.json()
    assert payload["code"] == "eval_harness_retired_1521"
    assert payload["retired"] is True
    assert payload["detail"]


@pytest.mark.asyncio
async def test_app_exception_handler_maps_eval_harness_retired_error_to_http_410(client):
    with patch(
        "src.api.operator.build_guardian_memory_benchmark_report",
        AsyncMock(side_effect=EvalHarnessRetiredError()),
    ):
        response = await client.get("/api/operator/memory-benchmark")
    assert response.status_code == 410
    assert response.headers.get("cache-control") == "no-store"
    payload = response.json()
    assert payload["code"] == RetiredBenchmarkReason.EVAL_HARNESS_RETIRED.value
    assert payload["retired"] is True
    assert payload["detail"]


@pytest.mark.asyncio
async def test_all_declarative_retired_eval_routes_fail_closed_with_410(client):
    from src.api.operator import RETIRED_EVAL_ROUTES

    assert len(RETIRED_EVAL_ROUTES) == 68
    for method, path in RETIRED_EVAL_ROUTES:
        response = await client.request(method.value, f"/api{path}")
        assert response.status_code == 410, f"{method.value} /api{path} returned {response.status_code}"
        assert response.headers.get("cache-control") == "no-store"
        payload = response.json()
        assert payload["code"] == RetiredBenchmarkReason.EVAL_HARNESS_RETIRED.value
        assert payload["retired"] is True
        assert payload["detail"]


@pytest.mark.asyncio
async def test_guardian_memory_benchmark_report_defaults_to_not_run_and_fails_closed_when_requested():
    reconciliation = {
        "state": "steady",
        "archived_count": 0,
        "superseded_count": 0,
        "recent_conflicts": [],
        "recent_archivals": [],
    }
    report = await build_guardian_memory_benchmark_report(reconciliation=reconciliation)
    assert report["summary"]["benchmark_posture"] == "suite_contract_visible_not_run"
    assert report["latest_run"]["executed"] is False
    assert report["latest_run"]["total"] is None

    with pytest.raises(EvalHarnessRetiredError):
        await build_guardian_memory_benchmark_report(run_suite=True, reconciliation=reconciliation)


@pytest.mark.asyncio
async def test_operator_memory_benchmark_route_returns_not_run_payload(client):
    response = await client.get("/api/operator/memory-benchmark")
    assert response.status_code == 200
    payload = response.json()
    assert payload["summary"]["benchmark_posture"] == "suite_contract_visible_not_run"
    assert payload["latest_run"]["executed"] is False


def test_cockpit_efficiency_pure_helpers_remain_available():
    tasks = cockpit_efficiency_scripted_tasks()
    scorecard = cockpit_efficiency_scorecard()
    policy = cockpit_efficiency_policy_payload()
    assert tasks
    assert isinstance(scorecard, dict) and scorecard
    assert isinstance(policy, dict) and policy.get("claim_boundary")

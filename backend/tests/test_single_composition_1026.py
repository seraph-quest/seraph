"""One runtime composition per process (#1026).

The operator benchmark routes once ran eval-harness scenarios inside the
serving backend; one of them composed a second application, whose exit
detached the live provider worker, closed the state gate and cleared the
booted profile. These tests run the real composition and the real routes.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from src.runtime_plugins.bridge import CordisHost

pytestmark = pytest.mark.asyncio


def _isolated_composition(monkeypatch, tmp_path):
    """The real ``compose_application`` with unrelated startup owners stubbed, as tests/test_app.py does."""
    import src.runtime_plugins.application as app_module
    from src.runtime_plugins import cutover as cutover_module
    from tests.test_app import _isolate_unrelated_app_startup
    host = CordisHost(node_path=tmp_path / "absent-node")
    monkeypatch.setattr(app_module, "cordis_host", host)
    monkeypatch.setattr("src.app.cordis_host", host)
    _isolate_unrelated_app_startup(app_module, monkeypatch, tmp_path)
    # Every domain keeps its seeded legacy owner, so the operator routes are served.
    monkeypatch.setattr(cutover_module, "run_boot_cutover", AsyncMock(return_value=[]))
    return app_module


def _live_state():
    from src.db.engine import state_gate
    from src.runtime_plugins.profiles import booted_profile
    from src.runtime_plugins.worker import current_worker
    return current_worker(), state_gate(), booted_profile()


def _no_scenario(monkeypatch) -> list[str]:
    from src.evals import harness
    ran: list[str] = []

    async def run_scenario(scenario):
        ran.append(scenario.name)
        raise AssertionError("a harness scenario ran inside the serving backend")
    monkeypatch.setattr(harness, "_run_scenario", run_scenario)
    return ran


async def test_the_benchmark_routes_run_no_scenario_and_leave_the_live_composition_alone(
        client, monkeypatch, tmp_path):
    from src.evals.benchmark_catalog import benchmark_suite_report
    from src.evals.offline_proof import OFFLINE_PROOF_REASON
    app_module = _isolated_composition(monkeypatch, tmp_path)
    ran = _no_scenario(monkeypatch)
    async with app_module.compose_application(client._transport.app):
        worker, gate, profile = _live_state()
        assert worker is not None and profile is not None
        proof = await client.get("/api/operator/benchmark-proof")
        trust = await client.get("/api/operator/trust-boundary-benchmark")
        after = _live_state()
        assert after[0] is worker and after[1] == gate and after[2] is profile
    assert ran == []
    # The cockpit's shape, from the static catalogue, saying the proof runs offline.
    assert proof.status_code == 200
    payload = proof.json()
    assert payload["summary"]["benchmark_posture"] == OFFLINE_PROOF_REASON
    assert payload["summary"]["reason"] == OFFLINE_PROOF_REASON
    assert "python -m src.evals.harness" in payload["summary"]["recovery"]
    assert payload["summary"]["suite_count"] == len(benchmark_suite_report()) > 0
    assert payload["summary"]["scenario_count"] > 0
    assert payload["suites"] == benchmark_suite_report()
    governed = payload["governed_improvement"]
    assert governed["gate_policy"]["required_benchmark_suites"]
    assert governed["required_suite_count"] == len(set(governed["gate_policy"]["required_benchmark_suites"]))
    assert governed["summary"] is None and governed["recent_receipts"] == []
    assert "trust_boundary_benchmark" not in payload and "memory_benchmark" not in payload
    # Every other benchmark route answers the typed refusal instead of running its suite.
    assert trust.status_code == 409
    assert trust.json()["detail"]["code"] == OFFLINE_PROOF_REASON
    assert trust.json()["detail"]["recovery_action"] == "run_benchmark_suites_offline"


async def test_the_harness_entry_points_refuse_while_a_composition_is_live(client, monkeypatch, tmp_path):
    from src.evals import harness
    from src.evals.offline_proof import BenchmarkProofOfflineOnly, refuse_in_serving_process
    from src.security.benchmark import TRUST_BOUNDARY_BENCHMARK_SUITE_NAME
    app_module = _isolated_composition(monkeypatch, tmp_path)
    ran = _no_scenario(monkeypatch)
    async with app_module.compose_application(client._transport.app):
        with pytest.raises(BenchmarkProofOfflineOnly):
            await harness.run_benchmark_suites([TRUST_BOUNDARY_BENCHMARK_SUITE_NAME])
        with pytest.raises(BenchmarkProofOfflineOnly):
            await harness.run_runtime_evals(["tool_policy_guardrails_behavior"])
    assert ran == []
    refuse_in_serving_process()  # no composition left: the harness command line and the tests may run


async def test_a_second_composition_is_refused_and_changes_nothing(client, monkeypatch, tmp_path):
    from src.runtime_plugins.application import COMPOSITION_ALREADY_RUNNING, CompositionAlreadyRunning
    app_module = _isolated_composition(monkeypatch, tmp_path)
    second = FastAPI()
    second.state.composition = None
    async with app_module.compose_application(client._transport.app):
        worker, gate, profile = _live_state()
        with pytest.raises(CompositionAlreadyRunning) as refused:
            async with app_module.compose_application(second):
                pytest.fail("a second composition must not start")
        assert refused.value.reason_code == COMPOSITION_ALREADY_RUNNING
        after = _live_state()
        assert after[0] is worker and after[1] == gate and after[2] is profile
        assert second.state.composition is None and not hasattr(second.state, "provider_worker")
        assert (await client.get("/health")).json() == {"status": "ok"}
    assert _live_state()[0] is None


async def test_a_composition_starting_on_another_thread_before_any_worker_attaches_is_refused():
    """The claim, not the attached worker, decides: two compositions starting on two threads cannot both pass."""
    import asyncio
    import threading
    from src.runtime_plugins import application
    from src.runtime_plugins.worker import current_worker
    outcome: list[BaseException | None] = []

    async def second():
        async with application.compose_application(FastAPI()):
            pytest.fail("a second composition must not start")

    def on_another_thread():
        try:
            asyncio.run(second())
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            outcome.append(exc)

    application._claim_composition()  # the first composition passed its check; its worker is not attached yet
    try:
        assert current_worker() is None
        thread = threading.Thread(target=on_another_thread, name="second-composition")
        thread.start()
        thread.join()
        assert len(outcome) == 1 and isinstance(outcome[0], application.CompositionAlreadyRunning)
        assert application._COMPOSING == [True]  # a refused composition never clears the first one's claim
        assert current_worker() is None
    finally:
        application._release_composition()
    assert application._COMPOSING == [False]


async def test_a_composition_releases_its_claim_however_it_ends(client, monkeypatch, tmp_path):
    from src.runtime_plugins import application
    from src.runtime_plugins.profiles import CompositionProfileInvalid
    app_module = _isolated_composition(monkeypatch, tmp_path)
    async with app_module.compose_application(client._transport.app):
        assert application._COMPOSING == [True]
    assert application._COMPOSING == [False]

    def refused_profile():
        raise CompositionProfileInvalid("planted")
    monkeypatch.setattr("src.runtime_plugins.profiles.boot_profile", refused_profile)
    with pytest.raises(CompositionProfileInvalid):
        async with app_module.compose_application(FastAPI()):
            pytest.fail("an invalid profile never boots")
    assert application._COMPOSING == [False]

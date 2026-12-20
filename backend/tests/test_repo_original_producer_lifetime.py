"""Completed original-producer iterations are collectable in a long-lived process.

The original producer's private maps used to be ``WeakKeyDictionary``s. Their
values reach other maps' keys (a live completion's result holds its ready
record, whose entry holds the owner, whose entry holds that result), so no
entry ever died: a long-running server kept every completed iteration with its
outputs, and the Source service kept every finished iteration's task handle.
These tests count live iteration objects with ``gc`` and ``weakref`` only.
"""
from __future__ import annotations

import copy
import gc
import weakref

import pytest

from src.execution import repo_original_producer as producer
from tests.test_general_task_planner import accounting_db, forbid_external_inference
from tests.repository_admission_lifecycle import repository_admission_signer


class _Service:
    """Stands in for the long-lived Source service (never collected here)."""

    def __init__(self):
        self.jobs = object()
        self.retained = []


def _complete_iteration(service, index):
    """The exact reference graph one live original iteration leaves behind.

    Mirrors issue_original_producer_owner, run_original_producer (READY,
    one authorized command, live completion) and a physical staging scope.
    """
    owner = producer.OriginalProducerOwner(f"job-{index}", f"iteration-{index}", -1,
        lambda ready: None, lambda command: True, lambda: None)
    producer._OWNERS[owner] = (service, service.jobs, "/guard", "/workspace", producer.PROFILE_V2,
        "2026-01-01T00:00:00+00:00", None)
    ready = producer.OriginalProducerReady("a" * 64, "key", "n" * 64, 1000 + index, "start", "boot",
        (1, index), (2, index))
    producer._READIES[ready] = (owner, producer.OriginalProducerObservation(
        "/directory", "{}", "/guard", "{}", -1))
    producer._OWNERS[owner] = (*producer._OWNERS[owner][:6], b"{}")
    command = producer.OriginalProducerCommand("r" * 64, 1, "c" * 64)
    producer._COMMANDS[command] = owner
    result = {"outputs": {"pytest.stdout": b"x" * 4096}, "original_producer_ready": ready,
        "original_producer_completion": {"outcome": "completed_requested_checks"}}
    producer._LIVE_COMPLETIONS[owner] = (result, "d" * 64, "{}")
    witness = producer._OriginalProducerPhysicalCompletion()
    producer._PHYSICAL_COMPLETIONS[witness] = (-1, ready.guard_identity, result, "d" * 64, {}, b"{}")
    producer._PHYSICAL_SCOPES[witness] = {"owner": owner, "members": weakref.WeakSet([witness])}
    producer._PHYSICAL_GROUPS[witness] = weakref.ref(witness)
    # Every map resolves while the iteration is referenced.
    assert producer._READIES[ready][0] is owner and producer._COMMANDS.get(command) is owner
    assert producer._LIVE_COMPLETIONS[owner][0] is result
    for scope in (producer._PHYSICAL_SCOPES.pop(witness, None),):
        for member in list(scope["members"]):
            producer._PHYSICAL_COMPLETIONS.pop(member, None)
            producer._PHYSICAL_GROUPS.pop(member, None)
    return [weakref.ref(item) for item in (owner, ready, command, witness)]


def test_many_completed_iterations_leave_no_live_iteration_objects():
    service = _Service()
    producer._ENABLED_SERVICES[service] = service.jobs
    live_after = []
    for batch in range(4):
        references = [reference for index in range(batch * 50, batch * 50 + 50)
            for reference in _complete_iteration(service, index)]
        gc.collect()
        live_after.append(sum(reference() is not None for reference in references))
    # Flat: no batch of 50 iterations leaves a live owner, ready, command or witness.
    assert live_after == [0, 0, 0, 0]
    assert len(producer._OWNERS) == len(producer._READIES) == len(producer._LIVE_COMPLETIONS) == 0
    assert len(producer._COMMANDS) == len(producer._PHYSICAL_COMPLETIONS) == 0
    # The long-lived service itself stays enabled throughout.
    assert producer._ENABLED_SERVICES.get(service) is service.jobs


def test_key_owned_map_is_identity_bound_and_releases_with_its_key():
    entries = producer.KeyOwnedMap("probe")
    owner = producer.OriginalProducerOwner("job", "iteration", -1, lambda _: None, lambda _: True)
    entries[owner] = ("value", owner)
    assert owner in entries and entries[owner] == ("value", owner) and entries.get(owner)[0] == "value"
    for duplicate in (copy.copy(owner), copy.deepcopy(owner)):
        assert duplicate not in entries and entries.get(duplicate) is None
        with pytest.raises(KeyError):
            entries[duplicate]
    assert entries.get(object()) is None and object() not in entries
    assert entries.items() == [(owner, ("value", owner))]
    assert entries.pop(owner) == ("value", owner) and owner not in entries and len(entries) == 0
    entries[owner] = "again"
    reference = weakref.ref(owner)
    del owner
    gc.collect()
    assert reference() is None and len(entries) == 0 and entries.items() == []


def test_key_owned_map_gives_a_copied_dict_key_its_own_state():
    entries = producer.KeyOwnedMap("probe")
    service = _Service()
    entries[service] = "original"
    duplicate = copy.copy(service)  # shares the original's __dict__ values
    assert duplicate not in entries and entries.get(duplicate) is None
    entries[duplicate] = "copy"
    assert entries[service] == "original" and entries[duplicate] == "copy"
    assert entries.pop(duplicate) == "copy" and entries.get(service) == "original"


@pytest.mark.asyncio
async def test_released_root_drops_an_unfinished_handle_once_it_finishes():
    import asyncio
    from types import SimpleNamespace
    from src.workflows.repo_repair_source import (release_repository_iteration_handles,
        iteration_identity, _source_digest)
    original = {"repository_attempt_id": "attempt", "original_input": {"goal": "probe"}}
    work = SimpleNamespace(limits=SimpleNamespace(max_iterations=2))
    first, second = (iteration_identity("root", "attempt", _source_digest(original["original_input"]), index)
        for index in (1, 2))
    loop = asyncio.get_running_loop()
    finished, running, model = loop.create_future(), loop.create_future(), loop.create_future()
    finished.set_result({"outputs": {}})
    model.set_result("response")
    other = loop.create_future()
    other.set_result(None)
    service = SimpleNamespace(
        _iterative_process_callbacks={first: finished, second: running, "foreign": other},
        _iterative_process_jobs={first: "job-1", second: "job-2", "foreign": "job-3"},
        _iterative_model_callbacks={first: model})
    release_repository_iteration_handles(service, job_id="root", original=original, work=work)
    # Finished handles go now; the running one stays referenced; another root's stays.
    assert service._iterative_process_callbacks == {second: running, "foreign": other}
    assert service._iterative_process_jobs == {second: "job-2", "foreign": "job-3"}
    assert service._iterative_model_callbacks == {}
    # Done callbacks run in registration order, so this one runs after the release's.
    observed = asyncio.Event()
    running.add_done_callback(lambda _: observed.set())
    running.set_result({"outputs": {}})
    await observed.wait()
    assert service._iterative_process_callbacks == {"foreign": other}
    assert service._iterative_process_jobs == {"foreign": "job-3"}


@pytest.mark.asyncio
async def test_actual_three_iteration_root_releases_every_iteration_with_service_alive(
        accounting_db, monkeypatch, repository_admission_signer):
    from tests.test_repo_work_task_publication import _actual_source_callback_journey
    issued, readies = [], []
    original_issue = producer.issue_original_producer_owner
    original_run = producer.run_original_producer

    async def observe_issue(*args, **kwargs):
        owner = await original_issue(*args, **kwargs)
        issued.append(weakref.ref(owner))
        return owner

    def observe_run(*args, **kwargs):
        result = original_run(*args, **kwargs)
        readies.append(weakref.ref(result["original_producer_ready"]))
        return result

    monkeypatch.setattr(producer, "issue_original_producer_owner", observe_issue)
    monkeypatch.setattr(producer, "run_original_producer", observe_run)
    flow = await _actual_source_callback_journey(accounting_db, monkeypatch, True, "test_python")
    source = flow["service"].repository_source_service
    assert len(issued) == len(readies) == 3
    # The root is closed; its long-lived Source service is still referenced.
    assert flow["root_id"] not in source._iterative_lanes
    assert source._iterative_process_callbacks == {} and source._iterative_process_jobs == {}
    assert source._iterative_model_callbacks == {}
    gc.collect()
    assert [reference() for reference in issued] == [None] * 3
    assert [reference() for reference in readies] == [None] * 3
    assert producer._ENABLED_SERVICES.get(source) is flow["jobs"]

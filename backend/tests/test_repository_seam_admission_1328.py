"""#1328 review (B1-T): the repository seam's iteration admission checks, off Linux too.

Uses the native original-source harness of ``test_repository_work_lane_release``
(real Source admission, consent, NEAR-intercepted proposal and approval). The
native iterative supervisor is a Linux prerequisite of the *launch*, which these
tests never reach, so the executor's iterative preflight reports a simulated
ready posture and the producer's native preflight is skipped. Each test closes
the seam with a hook on the step just before one admission check (never a
sleep) and asserts that the refusal left nothing behind: the approval stays
``approved``, no intent is written, nothing is reserved or quarantined, and the
root stays running and resumable.
"""
from __future__ import annotations

import pytest

from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.ownership import REPOSITORY_DOMAIN
from src.runtime_plugins.repository_seam import UNAVAILABLE_CODE, repository_seam
from tests.repository_admission_lifecycle import repository_admission_signer  # noqa: F401 - fixture
from tests.test_general_task_planner import accounting_db, forbid_external_inference  # noqa: F401 - fixtures
from tests.test_repository_seam_iteration_1328 import _consented_and_approved, _execute
from tests.test_repository_work_lane_release import _original


def _block():
    repository_seam.phase = "attached"
    repository_seam.block = SeamBlock(REPOSITORY_DOMAIN, "Repository work", "blocked", "capability_owner_blocked")


def _simulate_native_supervision(monkeypatch):
    """A ready iterative posture without the Linux supervisor; the launch is never reached."""
    from src.execution import repo_sandbox

    def iterative_preflight(self, authority=None, *, deadline_at=None):
        ordinary = self.preflight(authority, deadline_at=deadline_at)
        if not ordinary.ok:
            return ordinary
        posture = {**ordinary.posture, "process_supervision": "simulated_for_admission_tests",
                   "iterative_python": True}
        return repo_sandbox.RepoSandboxPreflight(True, "ready", "simulated", info=dict(ordinary.info),
            executor_kind="local", posture=posture, posture_digest=repo_sandbox.executor_posture_digest(posture))

    monkeypatch.setattr(repo_sandbox.LocalRepoRepairExecutor, "iterative_preflight", iterative_preflight)
    monkeypatch.setattr("src.execution.repo_original_producer.original_producer_preflight", lambda executor: None)


def _close_before(monkeypatch, target, name):
    """Close the seam when ``target.name`` is next called (once), then delegate."""
    real = getattr(target, name)
    closed = []

    def hooked(*args, **kwargs):
        if not closed:
            _block()
            closed.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, hooked)
    return closed


async def _flow(accounting_db, monkeypatch):
    _simulate_native_supervision(monkeypatch)
    return await _original(accounting_db, monkeypatch)


async def _root(flow):
    async with flow["factory"]() as db:
        return await flow["jobs"]._fetch(db, flow["root_id"])


async def _assert_iteration_untouched(flow, proposal, iteration_id):
    from src.approval.repository import approval_repository
    from src.workflows.repair_capacity import _QUARANTINED_LANES
    from src.workflows.repo_repair_source import _repository_record
    assert (await approval_repository.get(proposal.approval_id)).status == "approved"
    root = await _root(flow)
    assert root.status == "running"
    assert _repository_record(root, "repository:execution:" + iteration_id) is None
    assert not _QUARANTINED_LANES


@pytest.mark.asyncio
async def test_the_approval_cas_writer_refuses_with_the_approval_unconsumed(
        accounting_db, monkeypatch, repository_admission_signer):
    """Gate: inside the BEGIN IMMEDIATE writer, just before the approval compare-and-set."""
    from src.workflows import repo_repair_source as module
    from src.workflows.repo_repair import RepoRepairError
    flow = await _flow(accounting_db, monkeypatch)
    proposal, iteration_id = await _consented_and_approved(flow)
    # The executor posture preflight is the step after the lane reservation and before the writer.
    closed = _close_before(monkeypatch, module, "_iterative_executor_preflight")
    with pytest.raises(RepoRepairError) as refused:
        await _execute(flow, proposal)
    assert closed == [True]
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    await _assert_iteration_untouched(flow, proposal, iteration_id)
    # Resumable: the lane is still the root's own hold, never quarantined.
    assert flow["root_id"] in flow["service"].repository_source_service._iterative_lanes


@pytest.mark.asyncio
async def test_the_pre_reservation_check_refuses_before_the_lane_is_reserved(
        accounting_db, monkeypatch, repository_admission_signer):
    """Gate: first step under the configuration lock, before ``_reserve_repo_repair_execution_capacity``."""
    from src.model_fabric import effective_policy
    from src.workflows.repo_repair import RepoRepairError
    flow = await _flow(accounting_db, monkeypatch)
    proposal, iteration_id = await _consented_and_approved(flow)
    lanes = flow["service"].repository_source_service._iterative_lanes
    # As after a restart: this process holds no lane for the root, so execution would reserve one.
    lanes.pop(flow["root_id"]).release()
    real_lock = effective_policy.configuration_mutation_lock

    class ClosingLock:
        async def __aenter__(self):
            _block()
            return await real_lock.__aenter__()

        async def __aexit__(self, *exc):
            return await real_lock.__aexit__(*exc)

        def locked(self):
            return real_lock.locked()

    monkeypatch.setattr(effective_policy, "configuration_mutation_lock", ClosingLock())
    with pytest.raises(RepoRepairError) as refused:
        await _execute(flow, proposal)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert flow["root_id"] not in lanes  # nothing reserved
    await _assert_iteration_untouched(flow, proposal, iteration_id)


@pytest.mark.asyncio
async def test_the_pre_wake_check_refuses_before_the_child_wait_is_woken(
        accounting_db, monkeypatch, repository_admission_signer):
    """Gate: after the entry check and the owner reads, before the waiting child is woken."""
    from src.auth import service as auth_service
    from src.workflows.repo_repair import RepoRepairError
    flow = await _flow(accounting_db, monkeypatch)
    proposal, iteration_id = await _consented_and_approved(flow)
    async with flow["factory"]() as db:
        child_before = (await flow["jobs"]._fetch(db, flow["binding"].invocation_id)).status
    real = auth_service.authenticate_principal

    async def closing_authenticate(*args, **kwargs):
        result = await real(*args, **kwargs)
        _block()
        return result

    monkeypatch.setattr(auth_service, "authenticate_principal", closing_authenticate)
    with pytest.raises(RepoRepairError) as refused:
        await _execute(flow, proposal)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    async with flow["factory"]() as db:
        assert (await flow["jobs"]._fetch(db, flow["binding"].invocation_id)).status == child_before == "paused"
    await _assert_iteration_untouched(flow, proposal, iteration_id)


@pytest.mark.asyncio
async def test_the_consent_writer_refuses_before_the_callback_start_intent(
        accounting_db, monkeypatch, repository_admission_signer):
    """Gate: inside the consent writer, before the consent row and the callback-start intent."""
    from sqlalchemy import select
    from src.db.models import RepoRepairEgressConsent
    from src.workflows import repo_repair_source as module
    from src.workflows.repo_repair import RepoRepairError
    flow = await _flow(accounting_db, monkeypatch)
    # The posture preflight is the consent path's last step before its writer.
    closed = _close_before(monkeypatch, module, "_iterative_executor_preflight")
    with pytest.raises(RepoRepairError) as refused:
        await _consented_and_approved(flow)
    assert closed == [True]
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    root = await _root(flow)
    assert root.status == "running"
    assert not _record_keys(root, "repository:callback-start:")
    assert _record_keys(root, "repository:prepared:")  # the preparation itself is intact
    async with flow["factory"]() as db:
        assert (await db.execute(select(RepoRepairEgressConsent).where(
            RepoRepairEgressConsent.workflow_run_id == flow["root_id"]))).scalars().all() == []
    # Resumable: once the seam is active the same consent goes through.
    repository_seam.phase, repository_seam.block = "unmanaged", None
    proposal, _iteration = await _consented_and_approved(flow)
    assert proposal.approval_id


def _record_keys(root, prefix):
    from src.workflows.general_task_guard import _history
    return [item.get("checkpoint_id") for item in _history(root)
            if str(item.get("checkpoint_id") or "").startswith(prefix)]

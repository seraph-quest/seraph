"""#1328 review (B2, N5): the repository seam deferring an approved WorkBoard repair.

Uses the local native repair harness of ``test_repo_repair_local_vertical``
(its ``async_db`` override, a real board, dispatcher and approval). A seam lost
between the approved resume and the dispatcher's capacity reservation defers
the same root with nothing reserved, consumed or quarantined; once the seam
returns, the same root and approval re-dispatch. No sleeps: each step is one
dispatcher pass.
"""
from __future__ import annotations

import pytest

from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.ownership import REPOSITORY_DOMAIN
from src.runtime_plugins.repository_seam import repository_seam
from tests.test_repo_repair_local_vertical import accounting_db, async_db  # noqa: F401 - harness fixtures


def _block():
    repository_seam.phase = "attached"
    repository_seam.block = SeamBlock(REPOSITORY_DOMAIN, "Repository work", "blocked", "capability_owner_blocked")


def _open():
    """Back to the never-attached (open) seam, as a returning owner would be."""
    repository_seam.phase, repository_seam.block = "unmanaged", None


async def _approved_native_repair(client, async_db, tmp_path, monkeypatch):
    """A WorkBoard repair root whose proposal is approved and resumed (queued for the dispatcher)."""
    from tests.test_repo_repair_local_vertical import _prepare_native_flow
    flow = await _prepare_native_flow(client, async_db, tmp_path, monkeypatch)
    job_id, packet = flow["job_id"], flow["packet"]
    consent = await client.post(f"/api/workflows/repo-repair/{job_id}/code-egress-consent", json={
        "expected_job_revision": int(flow["job"]["revision"]), "source_packet_digest": packet.artifact_sha256,
        "expected_source_manifest_digest": packet.source_manifest_digest, "expected_profile_id": "near_tee.text",
        "acknowledged_selected_source": True, "idempotency_key": "seam-egress-consent"},
        headers={"Origin": "http://localhost:3001"})
    assert consent.status_code == 200, consent.text
    await flow["dispatcher"].run_pass()
    pending = (await client.get(f"/api/workflows/repo-repair/{job_id}")).json()
    proposal = pending["proposal"]
    approved = await client.post(f"/api/approvals/{proposal['approval_id']}/approve",
                                 headers={"Origin": "http://localhost:3001"})
    assert approved.status_code == 200, approved.text
    resume = await client.post(f"/api/workflows/repo-repair/{job_id}/resume", json={
        "expected_job_revision": int(pending["revision"]), "expected_proposal_revision": int(proposal["revision"]),
        "proposal_id": proposal["proposal_id"], "approval_id": proposal["approval_id"],
        "idempotency_key": "seam-resume"}, headers={"Origin": "http://localhost:3001"})
    assert resume.status_code == 200, resume.text
    return flow, proposal


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_an_approved_repair_waits_untouched_while_the_seam_is_down_and_re_dispatches_once_it_returns(
        client, async_db, tmp_path, monkeypatch):
    from src.db.models import RepoRepairProposal as ProposalRow
    from src.workflows.job_runtime import durable_job_repository
    from src.workflows.repair_capacity import _QUARANTINED_LANES
    flow, proposal = await _approved_native_repair(client, async_db, tmp_path, monkeypatch)
    job_id = flow["job_id"]
    queued = await durable_job_repository.get_job(job_id)
    assert queued["status"] == "queued"

    # The seam is lost after the approved resume queued the root: each pass decides the seam
    # before the claim, so the root is never claimed, reserved, contacted or launched.
    _block()
    for _ in range(2):
        await flow["dispatcher"].run_pass()
        waiting = await durable_job_repository.get_job(job_id)
        assert (waiting["status"], waiting["revision"]) == ("queued", queued["revision"])
    checkpoint_ids = {item.get("checkpoint_id") for item in waiting["checkpoints"] if isinstance(item, dict)}
    assert "repo-repair-execution-reservation" not in checkpoint_ids
    assert waiting["effects"] == queued["effects"] and not _QUARANTINED_LANES
    async with async_db() as db:
        assert (await db.get(ProposalRow, proposal["proposal_id"])).status == "approved"

    # The seam returns: the same root and the same approval re-dispatch, with no new approval.
    # It closes again right after the claim (a hook on the step before the reservation, no
    # sleep): the claimed root is admitted work, so it is neither refused nor left unknown.
    _open()
    from src.work_board import dispatcher as module
    deadline = module._repo_repair_execution_deadline_at
    closed = []

    def close_then_deadline(**kwargs):
        _block()
        closed.append(True)
        return deadline(**kwargs)

    monkeypatch.setattr(module, "_repo_repair_execution_deadline_at", close_then_deadline)
    await flow["dispatcher"].run_pass()
    assert closed == [True]
    final = await durable_job_repository.get_job(job_id)
    phases = {item.get("checkpoint_id") for item in final["checkpoints"] if isinstance(item, dict)}
    # It crossed the reservation and the dispatch boundary under the same approval: the seam's
    # later loss neither refused it nor left it unknown. (Whether the worker then succeeds is the
    # executor's own platform matter: Linux succeeds; macOS lacks process-group inspection.)
    assert {"repo-repair-execution-reservation", "approved", "executor_dispatch_reserved"} <= phases
    assert final["status"] != "unknown_external_effect"
    assert final["failure_reason"] != "repository_capability_unavailable"

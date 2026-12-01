"""#1328 review (B1): the repository seam lost between an iteration's entry gate and its launch.

Uses the native original-source harness of ``test_repository_work_lane_release``
(real Source admission, consent, approval and the original producer; it needs
native Linux supervision, so it runs on CI). The seam is closed by a hook on
the executor posture preflight, the last step before the approval
compare-and-set, never by waiting. The refusal comes from inside that
compare-and-set's transaction: the approval stays unconsumed, no process
intent is written, the lane is not quarantined and the root stays running.
Once the seam returns, the same approval runs the iteration.
"""
from __future__ import annotations

import json

import pytest

from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.ownership import REPOSITORY_DOMAIN
from src.runtime_plugins.repository_seam import UNAVAILABLE_CODE, repository_seam
from tests.repository_admission_lifecycle import repository_admission_signer  # noqa: F401 - fixture
from tests.near_tee_support import script_repository_iteration
from tests.test_general_task_planner import accounting_db, forbid_external_inference  # noqa: F401 - fixtures
from tests.test_repository_work_lane_release import _original

_PATCH = ("--- a/calculator.py\n+++ b/calculator.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n"
          "-    return a - b\n+    return a + b\n")


def _block():
    repository_seam.phase = "attached"
    repository_seam.block = SeamBlock(REPOSITORY_DOMAIN, "Repository work", "blocked", "capability_owner_blocked")


async def _consented_and_approved(flow):
    from src.api.workflows import RepoRepairEgressConsentRequest
    from src.approval.repository import approval_decision_digest, approval_repository
    from src.db.models import RepoRepairProposal
    from src.workflows.repo_repair_source import grant_repository_iteration_consent, repository_source_preview
    service, jobs, owner, root_id = flow["service"], flow["jobs"], flow["owner"], flow["root_id"]
    preview = await repository_source_preview(service.repository_source_service, jobs, job_id=root_id, owner=owner)
    review, egress, packet = preview["repository_review"], preview["egress"], preview["source_packet"]
    source = json.loads(egress["request_body"]["messages"][1]["content"])
    script_repository_iteration(flow["factory"].repository_near_gateway, egress, {
        "summary": "Scripted change", "base_snapshot_sha256": source["source_packet"]["base_snapshot_sha256"],
        "patch_unified_diff": _PATCH, "allowed_paths": ["calculator.py", "tests/test_calculator.py"],
        "test_args": ["pytest", "-q", "tests/test_calculator.py"], "expected_outcome": "Checks run"})
    await grant_repository_iteration_consent(service.repository_source_service, jobs, job_id=root_id,
        owner=owner, request=RepoRepairEgressConsentRequest(expected_job_revision=preview["revision"],
            source_packet_digest=packet["artifact_sha256"],
            expected_source_manifest_digest=packet["source_manifest_sha256"],
            expected_profile_id=egress["effective_profile_id"], acknowledged_selected_source=True,
            idempotency_key="seam-contact", expected_iteration_index=review["iteration_index"],
            expected_iteration_id=review["iteration_id"], expected_preparation_digest=review["preparation_digest"],
            expected_request_body_digest=egress["request_body_digest"],
            expected_request_route_digest=egress["request_route_digest"],
            expected_egress_envelope_digest=egress["egress_envelope_digest"],
            expected_diagnostics_digest=egress["diagnostics_digest"],
            expected_redaction_version=egress["redaction_version"], acknowledged_diagnostics=True),
        general_task_service=service, principal=flow["operator"].principal)
    async with flow["factory"]() as db:
        proposal = await db.get(RepoRepairProposal, "repository-proposal:" + review["iteration_id"])
    approval = await approval_repository.get(proposal.approval_id)
    await approval_repository.resolve_exact(approval.id, "approved", expected_digest=approval_decision_digest(approval),
        owner_principal_id=owner.principal_id, operator_session_id=owner.session_id)
    return proposal, review["iteration_id"]


async def _execute(flow, proposal):
    from src.api.workflows import RepoRepairResumeRequest
    from src.workflows.repo_repair_source import execute_repository_iteration
    service, jobs, owner, root_id = flow["service"], flow["jobs"], flow["owner"], flow["root_id"]
    return await execute_repository_iteration(service.repository_source_service, jobs, job_id=root_id, owner=owner,
        request=RepoRepairResumeRequest(approval_id=proposal.approval_id, proposal_id=proposal.proposal_id,
            expected_proposal_revision=proposal.revision,
            expected_job_revision=(await jobs.get_job(root_id))["revision"], idempotency_key="seam-process"),
        principal=flow["operator"].principal)


@pytest.mark.asyncio
async def test_a_seam_lost_before_the_approval_cas_refuses_pre_effect_and_the_same_approval_runs_later(
        accounting_db, monkeypatch, repository_admission_signer):
    from src.approval.repository import approval_repository
    from src.workflows import repo_repair_source as module
    from src.workflows.repair_capacity import _QUARANTINED_LANES
    from src.workflows.repo_repair import RepoRepairError
    flow = await _original(accounting_db, monkeypatch)
    proposal, iteration_id = await _consented_and_approved(flow)

    real = module._iterative_executor_preflight
    closed = []

    def close_then_preflight(*args, **kwargs):
        # After the entry gate and the lane reservation, before the approval compare-and-set.
        _block()
        closed.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "_iterative_executor_preflight", close_then_preflight)
    with pytest.raises(RepoRepairError) as refused:
        await _execute(flow, proposal)
    monkeypatch.setattr(module, "_iterative_executor_preflight", real)
    assert closed == [True]
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    # Proven pre-effect: the approval is unconsumed, no process intent, no uncertainty, the lane
    # not quarantined, and the root still running (resumable through the same approval).
    assert (await approval_repository.get(proposal.approval_id)).status == "approved"
    async with flow["factory"]() as db:
        root = await flow["jobs"]._fetch(db, flow["root_id"])
        assert root.status == "running"
        assert module._repository_record(root, "repository:execution:" + iteration_id) is None
    assert not _QUARANTINED_LANES

    # The seam returns: the same approval runs the iteration to a proven closure.
    repository_seam.phase, repository_seam.block = "unmanaged", None
    executed = await _execute(flow, proposal)
    assert executed["cleanup_proven"] is True
    assert (await approval_repository.get(proposal.approval_id)).status == "consumed"
    async with flow["factory"]() as db:
        root = await flow["jobs"]._fetch(db, flow["root_id"])
        assert root.status != "unknown_external_effect"

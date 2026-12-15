"""M4 (#1553): the GitHub provider wrapper and the direct owner path make the same
fake-transport calls for the source-sync read path.

Cordis-independent: the wrapper (``sync`` -> ``project_source.ProjectSourceService.sync``)
does not go through the governed native connection job, so no Cordis child is required and
this test never carries ``needs_cordis``. The GitHub REST fixture records each request URL;
the wrapper call and the direct owner call, given identical arguments, must produce the same
``/repos/.../issues`` transport calls — the same calls, not a subset. The wrapper resolves the
owner's service at call time (the service-class wrinkle vs Gmail/Calendar's module-level
functions), so this test points the module's ``_service()`` at the fixture service — exactly
how the HTTP route reaches the owner through the wrapper.

The send-path same-calls proof is DEFERRED from this slice. GitHub's send
(``github.issue.create``/``github.comment.create``) is at-most-once and admitted only inside
the approval-consuming awaiting_approval -> queued transition (``resume_approved_job``'s
``queue_authority_check``): the wrapper and the direct path each need their own approved,
unspent publication job to POST, and the durable job ledger plus the exact approval make a
two-job same-calls test collide in one test's database without special fixtures. Forcing one
would risk a quiet replay (a vacuous proof), which is worse than an honest deferral — the same
structural constraint that deferred Gmail's send same-calls test. The send path is covered by
``test_github_seam_1335.py`` (the approval-consuming transition, send-once and readback,
unchanged) and ``test_github_followthrough.py``; the PR body carries the full rationale.
"""
from __future__ import annotations

import pytest

from tests.test_general_task_planner import accounting_db, forbid_external_inference  # noqa: F401

pytestmark = [pytest.mark.asyncio]


async def test_github_wrapper_sync_and_direct_sync_make_the_same_fake_transport_calls(
        accounting_db, monkeypatch):
    from src.connectors.github_provider import github_provider
    from src.integrations import project_source
    from tests.test_general_task_planner import prepare
    from tests.test_project_source import IssuesFixture, connected, github_item, scope

    _, owner = await prepare(accounting_db, monkeypatch)
    fixture = IssuesFixture([github_item(1)])
    service, connection = await connected(owner, fixture, monkeypatch)

    # The wrapper resolves this module's service at call time; point it at the fixture
    # service so both paths read through the same fake transport and the same fixed clock.
    monkeypatch.setattr(project_source, "_service", lambda: service)

    # Direct path: the owner method the source role delegates to.
    fixture.calls.clear()
    await service.sync(owner_principal_id=owner.principal_id, owner_session_id=owner.session_id,
                       scope=scope(connection))
    direct_calls = list(fixture.calls)

    # Wrapper path: the provider the work-admitting route delegates through.
    fixture.calls.clear()
    await github_provider.sync(owner_principal_id=owner.principal_id, owner_session_id=owner.session_id,
                               scope=scope(connection))
    wrapper_calls = list(fixture.calls)

    assert direct_calls, "the direct sync produced no GitHub transport calls"
    assert wrapper_calls == direct_calls
"""#1797: Cordis mail reply send fails closed when only NativeCompositionHost is active.

Runs without ``needs_cordis`` (no Node.js runtime required). All provider HTTP
is intercepted by ``prepared_flow``; zero live, paid, or local inference calls.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from config.settings import RuntimeCompositionMode, settings
from src.auth.service import authenticate_token
from src.db.models import ApprovalRequest, WorkflowRunState
from src.runtime_plugins import bridge, governed_services
from src.runtime_plugins.bound_adapters import SEND_OPERATION, SEND_ROUTE_SCOPE
from src.runtime_plugins.bridge import CordisHost, select_composition_host
from src.runtime_plugins.dispatch import NativeServiceBlocked
from src.runtime_plugins.governed_services import (
    GOVERNED_JOB_KIND,
    execute_native_connection_operation,
)
from src.runtime_plugins.native_host import native_host
from src.runtime_plugins.ownership import seed_legacy_inventory_sync
from src.workflows.job_runtime import DurableJobRepository
from tests.test_inference_accounting import accounting_db  # noqa: F401 - fixture
from tests.test_mail_reply_operator_vertical import prepared_flow
from tests.test_research_native_vertical import real_auth  # noqa: F401 - fixture

pytestmark = pytest.mark.asyncio


async def _governed_rows(jobs: DurableJobRepository) -> list[WorkflowRunState]:
    async with jobs._session() as db:
        return list(
            (
                await db.execute(
                    select(WorkflowRunState)
                    .where(WorkflowRunState.job_kind == GOVERNED_JOB_KIND)
                    .order_by(WorkflowRunState.started_at)
                )
            )
            .scalars()
            .all()
        )


async def _approval_status(jobs: DurableJobRepository, job_id: str) -> str | None:
    async with jobs._session() as db:
        reply = (
            await db.execute(
                select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id)
            )
        ).scalar_one()
        preview = json.loads(reply.checkpoint_context_json).get("preview") or {}
        if not preview:
            return None
        approval = await db.get(ApprovalRequest, preview["approval_id"])
        return approval.status if approval is not None else None


def _gmail_send_calls(google) -> list[tuple[str, str, str]]:
    return [call for call in google.calls if call[1].endswith("/messages/send")]


class _AdmittingHostWithoutRequestService:
    def __init__(self) -> None:
        self.admitting = True
        self.reviewed = object()


async def test_cordis_execute_fails_closed_when_host_lacks_request_service_before_approval(
    accounting_db, real_auth, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(settings, "runtime_composition_mode", RuntimeCompositionMode.NATIVE)
    host_without_rpc = _AdmittingHostWithoutRequestService()
    monkeypatch.setattr(bridge, "select_composition_host", lambda *, override=None: host_without_rpc)
    client, post, google, _model_calls, preview, _body, _owner, _source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, near=True
    )
    jobs = DurableJobRepository()
    job_id = preview["job_id"]
    try:
        assert not callable(getattr(host_without_rpc, "request_service", None))

        response = await client.post(
            f"/api/capabilities/mail/reply-sends/{job_id}/cordis-execute",
            json={
                "decision": "approved",
                "expected_digest": preview["preview"]["decision_digest"],
            },
        )
        assert response.status_code == 503, response.text
        detail = response.json()["detail"]
        assert detail["code"] == "cordis_host_unavailable"
        assert detail["recovery_action"] == "restore_cordis_runtime"
        assert await _approval_status(jobs, job_id) == "pending"
        assert await _governed_rows(jobs) == []
        assert _gmail_send_calls(google) == []
        assert google.sent is None

        # Native /decision + /execute flow remains usable afterward.
        approved = await post(
            f"reply-sends/{job_id}/decision",
            {
                "decision": "approved",
                "expected_digest": preview["preview"]["decision_digest"],
            },
        )
        assert approved["preview"]["approval_status"] == "approved"
        sent = await post(f"reply-sends/{job_id}/execute", {})
        assert sent["status"] == "succeeded"
        assert sent["outcome"] == "verified_in_sender_sent_mailbox"
        assert len(_gmail_send_calls(google)) == 1
    finally:
        await client.aclose()


async def test_execute_governed_refuses_host_without_request_service(
    accounting_db, real_auth, monkeypatch  # noqa: F811
):
    monkeypatch.setattr(settings, "runtime_composition_mode", RuntimeCompositionMode.NATIVE)
    client, _post, google, _model_calls, _preview, _body, _owner, _source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, until="draft", near=True
    )
    jobs = DurableJobRepository()
    host_without_rpc = _AdmittingHostWithoutRequestService()
    try:
        operator = await authenticate_token(client.cookies.get(settings.operator_auth_cookie_name))
        assert operator is not None
        assert not callable(getattr(host_without_rpc, "request_service", None))

        with pytest.raises(NativeServiceBlocked) as blocked:
            await execute_native_connection_operation(
                operator=operator,
                operation=SEND_OPERATION,
                arguments={
                    "reply_send_job_id": "mail-reply-native-host-1797",
                    "expected_reply_send_revision": 1,
                },
                idempotency_key="native-host-1797-direct-guard",
                admitted_by=SEND_ROUTE_SCOPE,
                host=host_without_rpc,
                jobs=jobs,
            )
        assert blocked.value.reason_code == "native_governed_host_unavailable"
        assert await _governed_rows(jobs) == []
        assert _gmail_send_calls(google) == []
    finally:
        await client.aclose()


async def test_cordis_execute_succeeds_in_native_mode_via_in_process_request_service(
    accounting_db, real_auth, monkeypatch  # noqa: F811
):
    """#1026: default NATIVE mode runs gmail.send_reviewed_reply in-process on native_host."""
    monkeypatch.setattr(settings, "runtime_composition_mode", RuntimeCompositionMode.NATIVE)
    stopped_cordis = CordisHost(native_services=True)
    monkeypatch.setattr(bridge, "cordis_host", stopped_cordis)
    client, _post, google, _model_calls, preview, _body, _owner, _source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, near=True
    )
    jobs = DurableJobRepository()
    job_id = preview["job_id"]
    try:
        async with jobs._session() as session:
            await session.run_sync(lambda sync: seed_legacy_inventory_sync(sync.connection()))
            await session.commit()
        await native_host.start()
        assert native_host.admitting is True
        assert callable(getattr(native_host, "request_service", None))
        assert stopped_cordis.admitting is False
        assert select_composition_host(override=bridge.cordis_host) is native_host

        response = await client.post(
            f"/api/capabilities/mail/reply-sends/{job_id}/cordis-execute",
            json={
                "decision": "approved",
                "expected_digest": preview["preview"]["decision_digest"],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["job"]["status"] == "succeeded"
        assert body["result"]["outcome"] == "verified_in_sender_sent_mailbox"
        assert body["replayed"] is False
        assert len(_gmail_send_calls(google)) == 1
        assert await _approval_status(jobs, job_id) == "consumed"
        assert len(await _governed_rows(jobs)) == 1
    finally:
        await native_host.stop()
        await client.aclose()


class _FakeAdmittingCordisHost:
    def __init__(self) -> None:
        self.admitting = True
        self.reviewed = object()

    async def request_service(self, method: str, payload: dict, *, original_scope=None) -> dict:
        raise AssertionError(f"unexpected direct call: {method} {payload} {original_scope}")


async def test_cordis_execute_forwards_active_host_to_execute_native_connection_operation(
    accounting_db, real_auth, monkeypatch  # noqa: F811
):
    client, _post, google, _model_calls, preview, _body, _owner, _source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, near=True
    )
    fake_host = _FakeAdmittingCordisHost()
    captured: dict = {}

    async def _capture_execute(**kwargs) -> dict:
        captured.update(kwargs)
        return {
            "job": {"status": "succeeded", "job_id": "cordis-svc:test-1797"},
            "adapter_result": {"outcome": "verified_in_sender_sent_mailbox"},
            "replayed": False,
        }

    monkeypatch.setattr(bridge, "select_composition_host", lambda *, override=None: fake_host)
    monkeypatch.setattr(governed_services, "execute_native_connection_operation", _capture_execute)
    job_id = preview["job_id"]
    try:
        response = await client.post(
            f"/api/capabilities/mail/reply-sends/{job_id}/cordis-execute",
            json={
                "decision": "approved",
                "expected_digest": preview["preview"]["decision_digest"],
            },
        )
        assert response.status_code == 200, response.text
        assert captured["host"] is fake_host
        assert captured["operation"] == SEND_OPERATION
        assert captured["admitted_by"] == SEND_ROUTE_SCOPE
        assert captured["idempotency_key"] == f"mail-reply-cordis:{job_id}"
        assert response.json()["job"]["status"] == "succeeded"
        assert _gmail_send_calls(google) == []
    finally:
        await client.aclose()

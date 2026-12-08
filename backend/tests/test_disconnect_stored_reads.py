"""Disconnecting a Google account removes the results its reads stored on disk."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
import threading

import httpx
import pytest
from sqlalchemy import select, update

from src.db.models import CalendarReadConsent, GoogleServiceConnection, WorkflowRunState
from src.integrations import connection_sync as sync, disconnected_reads, gmail_controls
from src.integrations.gmail_controls import GmailControlError, MailSourceRequest, run_mail_source_control
from src.integrations.google_calendar import GoogleCalendarReadonlyAdapter
from src.vault import encrypt
from src.workflows.job_runtime import durable_job_repository
from tests.test_connection_sync import OWNER, Provider, install_provider, request, source  # noqa: F401
from tests.test_inference_accounting import accounting_db  # noqa: F401
from tests.test_mail_reply_operator_vertical import prepared_flow
from tests.test_research_native_vertical import real_auth  # noqa: F401

PRIVATE = "artifacts/mail/private"


def stored(root) -> list[str]:
    folder = Path(root) / PRIVATE
    return sorted(path.name for path in folder.iterdir() if path.is_file()) if folder.exists() else []


@pytest.mark.asyncio
async def test_disconnecting_gmail_removes_ordinary_reads_made_through_the_real_routes(accounting_db, real_auth, monkeypatch):  # noqa: F811
    client, _post, _google, _calls, _preview, _body, _owner, source = await prepared_flow(
        accounting_db, real_auth, monkeypatch, approve=False, until="draft", near=True)
    root, connection_id = accounting_db[0], source["connection_id"]
    assert len(stored(root)) >= 3  # verify, label refresh and message scan
    listed = (await client.get("/api/capabilities/mail/connections")).json()["connections"]
    revision = next(row["revision"] for row in listed if row["connection_id"] == connection_id)
    response = await client.request("DELETE", "/api/capabilities/mail/connections/" + connection_id,
                                    json={"expected_revision": revision, "idempotency_key": "disconnect-once"})
    assert response.status_code == 200, response.text
    assert response.json()["connection"]["state"] == "revoked"
    assert stored(root) == []


def read_request(uuid="read", connection_id="connection") -> MailSourceRequest:
    return MailSourceRequest(operation="mail_messages_scan", owner_principal_id=OWNER.principal_id,
                             owner_session_id=OWNER.session_id, connection_id=connection_id, connection_revision=1,
                             request_uuid=uuid, request_digest="sha256:" + uuid)


async def answer(_lease):
    return {"private": "body"}


async def disconnect(client, *, service="capabilities/mail", key="disconnect-once"):
    response = await client.request("DELETE", f"/api/{service}/connections/connection",
                                    json={"expected_revision": 1, "idempotency_key": key})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["connection"]["state"] == "revoked"
    return body["stored_results"]["remaining"]


async def add_active_connection(db_factory):
    async with db_factory() as db:
        db.add(GoogleServiceConnection(connection_id="other", owner_principal_id=OWNER.principal_id,
                                       owner_session_id=OWNER.session_id, service="gmail_readonly",
                                       vault_secret_key="other-vault", state="active", revision=1,
                                       setup_idempotency_key="other-setup"))


@pytest.mark.asyncio
async def test_disconnect_removes_reads_and_sync_pages_and_keeps_another_accounts(source, client, monkeypatch):  # noqa: F811
    runtime, timestamp, db_factory, root = source
    await add_active_connection(db_factory)
    install_provider(monkeypatch, Provider(timestamp))
    synced = await runtime.synchronize(OWNER, request(timestamp))
    await run_mail_source_control(read_request(), answer)
    await run_mail_source_control(read_request("kept", "other"), answer)
    kept = Path(gmail_controls._artifact_path(read_request("kept", "other").job_id)).name
    assert len(stored(root)) == 5  # three sync pages and two reads
    assert await disconnect(client) == 0
    assert stored(root) == [kept]
    job = await durable_job_repository.get_job(synced["job_id"])
    assert {item["exists"] for item in job["artifacts"]} == {False}
    assert (await runtime.status(OWNER, "connection"))["state"] == "revoked"
    with pytest.raises(GmailControlError):  # the same request cannot deliver the old result again
        await run_mail_source_control(read_request(), answer)
    assert await run_mail_source_control(read_request("kept", "other"), answer) == {"private": "body"}


@pytest.mark.asyncio
async def test_disconnect_is_not_blocked_by_reads_whose_outcome_is_unknown(source, client, monkeypatch):  # noqa: F811
    runtime, timestamp, db_factory, root = source
    install_provider(monkeypatch, Provider(timestamp, fail_page=4))
    with pytest.raises(Exception):
        await runtime.synchronize(OWNER, request(timestamp))

    async def no_receipt(*_args, **_kwargs):
        raise RuntimeError("injected receipt failure")
    with monkeypatch.context() as patched:
        patched.setattr(durable_job_repository, "record_artifact", no_receipt)
        with pytest.raises(GmailControlError):
            await run_mail_source_control(read_request(), answer)
    async with db_factory() as db:
        assert set((await db.execute(select(WorkflowRunState.status))).scalars()) == {"unknown_external_effect"}
    assert len(stored(root)) == 3  # two pages, and a read that has a file but no receipt
    assert await disconnect(client) == 0
    assert stored(root) == []
    async with db_factory() as db:  # the outcome itself stays on record as unknown
        assert set((await db.execute(select(WorkflowRunState.status))).scalars()) == {"unknown_external_effect"}


@pytest.mark.asyncio
async def test_a_result_that_arrives_after_disconnect_is_dropped(source, client):  # noqa: F811
    *_, root = source

    async def late(_lease):
        assert await disconnect(client) == 0
        return {"private": "late"}
    with pytest.raises(GmailControlError):
        await run_mail_source_control(read_request(), late)
    assert stored(root) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["record_artifact", "transition_job"])
async def test_a_result_stored_while_disconnect_runs_is_dropped(source, client, monkeypatch, step):  # noqa: F811
    """Disconnect looks at the folder before the file exists: the read removes it when it ends."""
    *_, root = source
    original = getattr(durable_job_repository, step)
    publish = gmail_controls._publish_artifact
    waiting = []
    monkeypatch.setattr(gmail_controls, "_publish_artifact", lambda *args: waiting.append(args))

    async def disconnect_first(*args, **kwargs):
        if waiting:
            assert await disconnect(client) == 0
            publish(*waiting.pop())
            assert len(stored(root)) == 1
        return await original(*args, **kwargs)
    monkeypatch.setattr(durable_job_repository, step, disconnect_first)
    with pytest.raises(GmailControlError):
        await run_mail_source_control(read_request(), answer)
    assert waiting == [] and stored(root) == []


@pytest.mark.asyncio
async def test_a_cancelled_read_waits_for_its_file_before_dropping_it(source, client, monkeypatch):  # noqa: F811
    *_, root = source
    started, release = asyncio.Event(), threading.Event()
    loop, publish = asyncio.get_running_loop(), gmail_controls._publish_artifact

    def held(*args):
        loop.call_soon_threadsafe(started.set)
        release.wait()
        publish(*args)
    monkeypatch.setattr(gmail_controls, "_publish_artifact", held)
    settle, settled = gmail_controls._settle_unknown_after_intent, []

    async def observed(*args, **kwargs):
        settled.append(release.is_set())
        return await settle(*args, **kwargs)
    monkeypatch.setattr(gmail_controls, "_settle_unknown_after_intent", observed)
    read = asyncio.create_task(run_mail_source_control(read_request(), answer))
    try:
        await started.wait()
        assert await disconnect(client) == 0
        for _ in range(2):  # a second cancellation does not cut the wait short either
            read.cancel()
            for _ in range(20):
                await asyncio.sleep(0)  # only lets the cancellation reach the read
            assert settled == [] and not read.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await read
    assert settled == [True] and stored(root) == []


@pytest.mark.asyncio
async def test_a_sync_page_that_arrives_after_disconnect_is_dropped(source, client, monkeypatch):  # noqa: F811
    runtime, timestamp, _db, root = source
    install_provider(monkeypatch, Provider(timestamp))
    original, publish, waiting = durable_job_repository.record_artifact, gmail_controls._publish_artifact, []
    monkeypatch.setattr(gmail_controls, "_publish_artifact", lambda *args: waiting.append(args))

    async def disconnect_first(*args, **kwargs):
        assert await disconnect(client) == 0
        publish(*waiting.pop())
        assert len(stored(root)) == 1
        return await original(*args, **kwargs)
    monkeypatch.setattr(durable_job_repository, "record_artifact", disconnect_first)
    with pytest.raises(sync.GmailReadError):
        await runtime.synchronize(OWNER, request(timestamp))
    assert stored(root) == []


@pytest.mark.asyncio
async def test_startup_removes_what_earlier_disconnects_and_a_crash_left(source, monkeypatch):  # noqa: F811
    _runtime, _timestamp, db_factory, root = source
    await add_active_connection(db_factory)
    for uuid in ("settled", "crashed"):
        await run_mail_source_control(read_request(uuid), answer)
    await run_mail_source_control(read_request("kept", "other"), answer)
    kept = Path(gmail_controls._artifact_path(read_request("kept", "other").job_id)).name
    crashed = read_request("crashed").job_id
    final = Path(gmail_controls._artifact_path(crashed)).name
    folder = root / PRIVATE
    (folder / f".{final}.0123456789abcdef.tmp").write_bytes(b"interrupted publish")
    (folder / f".{kept}.0123456789abcdef.tmp").write_bytes(b"another account")
    (folder / "unrelated.enc").write_bytes(b"not a read")
    async with db_factory() as db:
        # What an older version left: a revoked account, its files, and a read the process died in.
        await db.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == crashed).values(status="running"))
    assert await disconnected_reads.remove_stored_reads() == 0
    assert len(stored(root)) == 6  # both accounts are still connected: nothing was touched
    async with db_factory() as db:
        await db.execute(update(GoogleServiceConnection).where(GoogleServiceConnection.connection_id == "connection")
                         .values(state="revoked"))
    assert await disconnected_reads.remove_stored_reads() == 0
    assert stored(root) == sorted([kept, f".{kept}.0123456789abcdef.tmp", "unrelated.enc"])


@pytest.mark.asyncio
async def test_a_failed_deletion_is_reported_and_can_be_retried(source, client, monkeypatch):  # noqa: F811
    *_, root = source
    await run_mail_source_control(read_request(), answer)

    def refuse(*_args, **_kwargs):
        raise PermissionError("injected")

    async def signed_in(_session_id):
        from src.auth import middleware
        return middleware.test_bypass_operator()
    # The fixture's operator is the test bypass, which the Permissions route would look up as a real login.
    monkeypatch.setattr("src.extensions.effective_grants.authenticate_session", signed_in)

    async def permissions():
        rows = (await client.get("/api/extensions/effective-grants")).json()["grants"]
        return next(row for row in rows if row["record_id"] == "connection")
    body = {"grant_id": "mail_connection:connection", "expected_revision": 1, "idempotency_key": "permissions-retry"}
    with monkeypatch.context() as patched:
        patched.setattr(disconnected_reads.os, "unlink", refuse)
        assert await disconnect(client) == 1
        assert len(stored(root)) == 1
        assert (await permissions())["limits"]["stored_results_remaining"] == 1
        failed = (await client.post("/api/extensions/effective-grants/revoke", json=body)).json()
        assert failed["status"] == "partial_failure" and failed["stored_results_remaining"] == 1
        assert failed["local_state"] == "revoked"
    with monkeypatch.context() as patched:
        patched.setattr(disconnected_reads.os, "listdir", refuse)
        assert await disconnect(client) is None  # unknown is never reported as clean
        assert (await permissions())["limits"]["stored_results_remaining"] == "unknown"
    retried = (await client.post("/api/extensions/effective-grants/revoke", json=body)).json()
    assert retried["status"] == "local_revocation_confirmed"
    assert stored(root) == []
    assert "stored_results_remaining" not in (await permissions())["limits"]
    assert await disconnect(client) == 0  # the same request again is the other way to retry


@pytest.mark.asyncio
async def test_disconnecting_calendar_removes_its_sync_pages(source, client, monkeypatch):  # noqa: F811
    runtime, timestamp, db_factory, root = source
    async with db_factory() as db:
        (await db.get(GoogleServiceConnection, "connection")).service = "calendar_readonly"
        db.add(CalendarReadConsent(
            consent_id="calendar-grant", owner_principal_id=OWNER.principal_id, owner_session_id=OWNER.session_id,
            connection_id="connection", connection_revision=1, calendar_id=encrypt("calendar"), goal_id="goal",
            goal_revision=1, allowed_fields_json='["summary","start","end"]', window_minutes=10080, max_events=50,
            sync_metadata_limit=50, expires_at=timestamp + timedelta(hours=1), created_at=timestamp,
            consent_digest="calendar-fixture-digest"))
    event = {"id": "present", "summary": "Meeting", "etag": "one",
             "start": {"dateTime": (timestamp + timedelta(hours=1)).isoformat()},
             "end": {"dateTime": (timestamp + timedelta(hours=2)).isoformat()}}

    def respond(req):
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "fixture-access",
                                             "scope": "https://www.googleapis.com/auth/calendar.readonly"})
        if req.url.path.endswith("/calendarList"):
            return httpx.Response(200, json={"items": [{"id": "calendar", "summary": "Selected calendar"}]})
        return httpx.Response(200, json={"items": [event]})
    monkeypatch.setattr(sync, "GoogleCalendarReadonlyAdapter", lambda connection, **kwargs: GoogleCalendarReadonlyAdapter(
        connection, transport=httpx.MockTransport(respond), resolver=lambda *_: ["8.8.8.8"], **kwargs))
    body = request(timestamp).model_dump(mode="json")
    body["input"]["source_scope"] = {"provider": "calendar", "consents": [{"id": "calendar-grant", "revision": 1}]}
    body["input"]["window"] = {"start": timestamp.isoformat(), "end": (timestamp + timedelta(days=7)).isoformat()}
    await runtime.synchronize(OWNER, sync.SyncRequest.model_validate(json.loads(json.dumps(body))))
    assert len(stored(root)) == 1
    assert await disconnect(client, service="calendar") == 0
    assert stored(root) == []


@pytest.mark.asyncio
async def test_a_failed_credential_deletion_does_not_keep_the_stored_reads(source, client, monkeypatch):  # noqa: F811
    _runtime, _timestamp, db_factory, root = source
    from src.api import mail

    async def signed_in(_session_id):
        from src.auth import middleware
        return middleware.test_bypass_operator()
    monkeypatch.setattr("src.extensions.effective_grants.authenticate_session", signed_in)

    async def refuse(*_args, **_kwargs):
        raise RuntimeError("injected")

    def refuse_file(*_args, **_kwargs):
        raise PermissionError("injected")
    await run_mail_source_control(read_request("first"), answer)
    body = {"expected_revision": 1, "idempotency_key": "disconnect-once"}
    with monkeypatch.context() as patched:
        patched.setattr(mail.vault_repository, "delete", refuse)
        patched.setattr(disconnected_reads.os, "unlink", refuse_file)
        assert (await client.request("DELETE", "/api/capabilities/mail/connections/connection", json=body)).status_code == 503
    assert len(stored(root)) == 1
    # After a page reload the request key is gone: Permissions still removes the file and
    # does not claim that the credential was cleaned up.
    retried = (await client.post("/api/extensions/effective-grants/revoke", json={
        "grant_id": "mail_connection:connection", "expected_revision": 2, "idempotency_key": "another-key"})).json()
    assert retried["status"] == "partial_failure" and retried["local_state"] == "blocked_cleanup"
    assert retried["stored_results_remaining"] == 0
    assert retried["recovery_action"] == "credential_cleanup_needs_original_request"
    assert stored(root) == []
    assert await disconnect(client) == 0


@pytest.mark.asyncio
async def test_replaying_the_setup_of_a_disconnected_account_changes_nothing(source, client):  # noqa: F811
    from src.integrations.gmail_read import GMAIL_READONLY_SCOPE
    from src.vault.repository import vault_repository
    *_, db_factory, _root = source
    setup = {"label": "Mail", "client_id": "fixture-client", "refresh_token": "fixture-refresh",
             "declared_scopes": [GMAIL_READONLY_SCOPE], "idempotency_key": "setup-once"}
    created = (await client.post("/api/capabilities/mail/connections", json=setup)).json()["connection"]
    path = "/api/capabilities/mail/connections/" + created["connection_id"]
    gone = await client.request("DELETE", path, json={"expected_revision": created["revision"], "idempotency_key": "off"})
    assert gone.status_code == 200, gone.text
    assert (await client.post("/api/capabilities/mail/connections", json=setup)).status_code == 409
    async with db_factory() as db:
        row = await db.get(GoogleServiceConnection, created["connection_id"])
        assert row.state == "revoked"
        assert await vault_repository.get(row.vault_secret_key) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["capabilities/mail", "calendar"])
async def test_disconnect_works_in_a_management_only_boot(source, client, service):  # noqa: F811
    """Without Node most routes answer 503; withdrawing access and removing its files do not."""
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.interfaces import interface_gate
    _runtime, _timestamp, db_factory, root = source
    await run_mail_source_control(read_request(), answer)
    if service == "calendar":
        async with db_factory() as db:
            (await db.get(GoogleServiceConnection, "connection")).service = "calendar_readonly"
    # The exemption is by path, so no other method may ever share these two paths.
    path = f"/api/{service}/connections/{{connection_id}}"
    assert {method for route in client._transport.app.routes if getattr(route, "path", "") == path
            for method in route.methods} == {"DELETE"}
    await interface_gate.attach(cordis_host, bundles=None, management_only="node_missing", audit=False)
    try:
        assert (await client.get(f"/api/{service}/connections")).status_code == 503
        assert await disconnect(client, service=service) == 0
    finally:
        interface_gate.detach()
    assert stored(root) == []

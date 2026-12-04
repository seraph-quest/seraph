"""#1309 slice 2: connector connections, the credential handle, PKCE connect and Disconnect.

Every provider is a fake: ``FakeProvider`` plays the OAuth server and the
connector API on the test manifest's hosts and counts every contact. The
network is denied (``deny_sockets``), time moves only on ``FakeClock``, and a
paginated read is paused on an ``asyncio.Event``, never a sleep.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
from types import MappingProxyType
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select, text, update

from src.connectors.connections import (ConnectionDirectory, adopt_result, begin_connect, cancel_connect, disconnect,
                                        finish_connect, status_key)
from src.connectors.credentials import CredentialHandle
from src.connectors.manifest import ConnectorProviderEntry, manifest_digest
from src.connectors.sdk import (ConnectorBinding, ConnectorRefused, ConnectorRequest, ConnectorResponse,
                                OAuthEndpoints, checked_url, resolve_binding)
from src.connectors.store import ConnectorOwner
from src.db.engine import get_session
from src.db.models import AuditEvent, ConnectorConnection, Secret
from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
from src.vault.repository import vault_repository
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

FIXTURE = Path(__file__).parent / "fixtures" / "connectors" / "test_connector.json"
OWNER = ConnectorOwner("principal-1309", "session-1309")
OTHER_SESSION = ConnectorOwner("principal-1309", "session-other")
ENDPOINTS = OAuthEndpoints(client_id="seraph-test-client", authorize_url="https://auth.connector.test/oauth/authorize",
                           token_url="https://auth.connector.test/oauth/token",
                           redirect_uri="http://127.0.0.1:3001/connectors/callback",
                           revoke_url="https://auth.connector.test/oauth/revoke")
API = "https://api.connector.test/v1/messages"


def _binding(mutate=None) -> ConnectorBinding:
    data = FIXTURE.read_bytes()
    if mutate is not None:
        manifest = json.loads(data)
        mutate(manifest)
        data = json.dumps(manifest).encode()
    return ConnectorBinding.from_bytes(data)


BINDING = _binding()


class FakeProvider:
    """The OAuth server and the API of the test connector; counts every contact."""

    def __init__(self) -> None:
        self.calls: list[ConnectorRequest] = []
        self.issued = 0
        self.expires_in: int | None = None
        self.token_status = 200
        self.refresh_status = 200
        self.revoke_status = 200
        self.on_token = None
        self.page_served = asyncio.Event()
        self.verifier_ok: bool | None = None
        self.challenge: str | None = None

    def count(self, path: str) -> int:
        return sum(1 for item in self.calls if urlsplit(item.url).path == path)

    def _tokens(self) -> dict:
        self.issued += 1
        body = {"access_token": f"access-{self.issued}-secretvalue", "refresh_token": f"refresh-{self.issued}-secret",
                "token_type": "Bearer", "scope": "channels:read channels:history"}
        if self.expires_in is not None:
            body["expires_in"] = self.expires_in
        return body

    async def __call__(self, request: ConnectorRequest) -> ConnectorResponse:
        self.calls.append(request)
        path = urlsplit(request.url).path
        if path == "/oauth/token":
            if self.on_token is not None:
                await self.on_token()
            if request.form["grant_type"] == "authorization_code":
                verifier = request.form["code_verifier"]
                expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                self.verifier_ok = expected == self.challenge
                if self.token_status != 200:
                    return ConnectorResponse(self.token_status, {"error": "invalid_grant"})
                return ConnectorResponse(200, {**self._tokens(), "team": "nat@acme"})
            if self.refresh_status != 200:
                return ConnectorResponse(self.refresh_status, {"error": "invalid_grant"})
            return ConnectorResponse(200, self._tokens())
        if path == "/oauth/revoke":
            return ConnectorResponse(self.revoke_status)
        if path == "/v1/messages":
            self.page_served.set()
            return ConnectorResponse(200, {"auth": request.headers.get("Authorization"),
                                           "page": parse_qs(urlsplit(request.url).query).get("page", ["1"])[0]})
        if path == "/v1/moved":
            return ConnectorResponse(302, headers={"Location": "https://evil.example/steal"})
        return ConnectorResponse(404)


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


async def _start(provider: FakeProvider, binding: ConnectorBinding = BINDING):
    start = await begin_connect(OWNER, binding, "oauth", ENDPOINTS)
    query = parse_qs(urlsplit(start.authorize_url).query)
    provider.challenge = query["code_challenge"][0]
    return start, query["state"][0]


async def _connect(provider: FakeProvider, binding: ConnectorBinding = BINDING) -> dict:
    _start_value, state = await _start(provider, binding)
    return await finish_connect(OWNER, binding, ENDPOINTS, state=state, code="code-abc", transport=provider,
                                account_label=lambda body: body.get("team"))


async def _row(connection_id: str) -> ConnectorConnection:
    async with get_session() as db:
        row = await db.get(ConnectorConnection, connection_id)
        db.expunge(row)
        return row


async def _audits() -> list[tuple[str, dict]]:
    async with get_session() as db:
        rows = (await db.execute(select(AuditEvent).where(AuditEvent.tool_name == "connector_sdk")
                                 .order_by(AuditEvent.created_at))).scalars().all()
        return [(row.event_type, json.loads(row.details_json)) for row in rows]


async def _vault_keys() -> list[str]:
    async with get_session() as db:
        return sorted((await db.execute(select(Secret.key))).scalars().all())


def _handle(provider, connection, *, revision=None, binding=BINDING) -> CredentialHandle:
    return CredentialHandle(owner=OWNER, binding=binding, connection_id=connection["connection_id"],
                            expected_revision=connection["revision"] if revision is None else revision,
                            transport=provider, endpoints=ENDPOINTS)


def _close_seam(monkeypatch, reason="capability_owner_disabled", phase="attached"):
    monkeypatch.setattr(connectors_seam, "phase", phase)
    monkeypatch.setattr(connectors_seam, "activation", None)
    monkeypatch.setattr(connectors_seam, "block", SeamBlock(connectors_seam.domain, connectors_seam.capability,
                                                            "disabled", reason))


# ------------------------------------------------------------------ the table

async def test_init_db_adds_the_table_to_an_existing_workspace(db):
    from src.db.engine import init_db
    async with get_session() as session:
        await session.execute(text("DROP TABLE connector_connections"))
    await init_db()
    async with get_session() as session:
        columns = {row[1] for row in (await session.execute(text("PRAGMA table_info(connector_connections)")))}
    assert {"vault_secret_key", "state", "revision", "login_state_digest", "manifest_digest"} <= columns
    assert not {"access_token", "refresh_token", "code_verifier", "password", "token"} & columns


# ------------------------------------------------------------------ connect

async def test_begin_connect_returns_a_pkce_authorize_url_and_keeps_only_a_digest_of_state(db, provider):
    start, state = await _start(provider)
    parts = urlsplit(start.authorize_url)
    query = parse_qs(parts.query)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "auth.connector.test", "/oauth/authorize")
    assert query["response_type"] == ["code"] and query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["channels:history channels:read chat:write"]
    assert query["redirect_uri"] == [ENDPOINTS.redirect_uri] and query["client_id"] == ["seraph-test-client"]
    row = await _row(start.connection_id)
    assert (row.state, row.revision, row.owner_session_id) == ("preparing", 1, OWNER.session_id)
    assert row.login_state_digest == hashlib.sha256(state.encode()).hexdigest()
    assert state not in json.dumps(row.model_dump(mode="json"))
    assert await _vault_keys() == [f"connector/test_connector/{start.connection_id}/pkce_verifier"]
    assert provider.calls == []  # contacts nothing
    assert [event for event, _ in await _audits()] == ["connector_connect_started"]


async def test_finish_connect_stores_tokens_only_in_the_vault_and_projects_no_vault_key(db, provider):
    connection = await _connect(provider)
    assert provider.count("/oauth/token") == 1 and provider.verifier_ok is True
    assert connection == {
        "connection_id": connection["connection_id"], "connector_id": "test_connector", "auth_method": "oauth",
        "account_label": "nat@acme", "granted_scopes": ["channels:history", "channels:read"], "state": "ready",
        "revision": 2, "manifest_digest": BINDING.digest, "login_pending": False, "provider_revoke": None}
    prefix = f"connector/test_connector/{connection['connection_id']}"
    assert await _vault_keys() == [f"{prefix}/access_token", f"{prefix}/refresh_token"]
    assert await vault_repository.get(f"{prefix}/access_token", owner_principal_id=OWNER.principal_id) == \
        "access-1-secretvalue"
    row = await _row(connection["connection_id"])
    stored = json.dumps(row.model_dump(mode="json"))
    assert "secretvalue" not in stored and "refresh-1" not in stored and row.vault_secret_key == prefix
    listed = await ConnectionDirectory().list(OWNER)
    printed = json.dumps(listed)
    assert listed == [connection] and prefix not in printed and "secret" not in printed
    assert row.credential_fingerprint not in printed
    assert await ConnectionDirectory().list(ConnectorOwner("someone-else", "s")) == []
    audits = await _audits()
    assert [event for event, _ in audits] == ["connector_connect_started", "connector_connection_connected"]
    assert prefix not in json.dumps(audits) and "secret" not in json.dumps(audits)


async def test_the_login_is_consumed_once_and_only_by_its_own_session(db, provider):
    _start_value, state = await _start(provider)
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OTHER_SESSION, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert caught.value.code == "connector_login_unknown" and provider.calls == []
    await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert caught.value.code == "connector_login_unknown" and provider.count("/oauth/token") == 1


async def test_the_login_has_no_timer(db, provider, fake_clock):
    _start_value, state = await _start(provider)
    fake_clock.advance(10 * 365 * 86400)
    connection = await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert connection["state"] == "ready"


async def test_cancel_ends_the_login_and_deletes_the_verifier(db, provider):
    start, state = await _start(provider)
    cancelled = await cancel_connect(OWNER, start.connection_id)
    assert (cancelled["state"], cancelled["revision"], cancelled["login_pending"]) == ("revoked", 2, False)
    assert await _vault_keys() == []
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert caught.value.code == "connector_login_unknown" and provider.calls == []
    assert [event for event, _ in await _audits()][-1] == "connector_connect_cancelled"


async def test_a_closed_seam_refuses_the_exchange_and_consumes_nothing(db, provider, monkeypatch):
    from src.scheduler import job_status
    start, state = await _start(provider)
    _close_seam(monkeypatch)
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert caught.value.code == UNAVAILABLE_CODE and provider.calls == []
    row = await _row(start.connection_id)
    assert (row.state, row.revision, row.login_state_digest) == (
        "preparing", 1, hashlib.sha256(state.encode()).hexdigest())
    assert await _vault_keys() == [f"connector/test_connector/{start.connection_id}/pkce_verifier"]
    recorded = await job_status.status_row(status_key("test_connector"))
    assert (recorded["state"], recorded["reason"], recorded["source"]) == (
        "blocked", UNAVAILABLE_CODE, "capability_seam")
    # Opened again, the same login finishes and the record clears.
    monkeypatch.setattr(connectors_seam, "block", None)
    monkeypatch.setattr(connectors_seam, "phase", "attached")
    monkeypatch.setattr(connectors_seam, "evaluate", lambda: None)
    connection = await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert connection["state"] == "ready" and provider.count("/oauth/token") == 1
    assert (await job_status.status_row(status_key("test_connector")))["state"] == "ok"


async def test_the_boot_window_refuses_without_recording(db, provider, monkeypatch):
    from src.scheduler import job_status
    _start_value, state = await _start(provider)
    _close_seam(monkeypatch, reason="capability_not_activated", phase="attaching")
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert caught.value.code == UNAVAILABLE_CODE and provider.calls == []
    assert await job_status.status_row(status_key("test_connector")) is None


async def test_a_refused_exchange_ends_the_login_with_nothing_stored(db, provider):
    start, state = await _start(provider)
    provider.token_status = 400
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert caught.value.code == "connector_connect_failed" and provider.count("/oauth/token") == 1
    row = await _row(start.connection_id)
    assert (row.state, row.revision) == ("revoked", 2) and await _vault_keys() == []
    assert [event for event, _ in await _audits()][-1] == "connector_connect_failed"


async def test_a_login_cancelled_during_the_exchange_keeps_no_key(db, provider):
    start, state = await _start(provider)

    async def cancel_now():
        await cancel_connect(OWNER, start.connection_id)
    provider.on_token = cancel_now
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert caught.value.code == "connector_connection_changed"
    assert (await _row(start.connection_id)).state == "revoked" and await _vault_keys() == []


@pytest.mark.parametrize(("change", "code"), [
    ({"token_url": "https://api.connector.test/oauth/token"}, "connector_endpoint_invalid"),
    ({"authorize_url": "http://auth.connector.test/oauth/authorize"}, "connector_endpoint_invalid"),
    ({"authorize_url": "https://auth.connector.test:8443/oauth/authorize"}, "connector_endpoint_invalid"),
    ({"revoke_url": "https://elsewhere.example/revoke"}, "connector_endpoint_invalid"),
    ({"redirect_uri": "javascript:alert(1)"}, "connector_endpoint_invalid"),
    ({"redirect_uri": "http://cockpit.example/connectors/callback"}, "connector_endpoint_invalid"),
    ({"redirect_uri": "https://user:pw@cockpit.example/connectors/callback"}, "connector_endpoint_invalid"),
])
async def test_endpoints_must_use_the_manifest_hosts(db, provider, change, code):
    endpoints = OAuthEndpoints(**{**ENDPOINTS.__dict__, **change})
    with pytest.raises(ConnectorRefused) as caught:
        await begin_connect(OWNER, BINDING, "oauth", endpoints)
    assert caught.value.code == code and await _vault_keys() == []


async def test_a_revoke_url_needs_revoke_support_in_the_manifest(db):
    binding = _binding(lambda manifest: manifest["auth_methods"][0]["revoke"].update(supported=False))
    with pytest.raises(ConnectorRefused) as caught:
        await begin_connect(OWNER, binding, "oauth", ENDPOINTS)
    assert caught.value.code == "connector_endpoint_invalid"


# ------------------------------------------------------------------ the credential handle

async def test_the_handle_signs_only_requests_to_manifest_hosts(db, provider):
    connection = await _connect(provider)
    handle = _handle(provider, connection)
    response = await handle.send(ConnectorRequest("GET", API))
    assert response.body["auth"] == "Bearer access-1-secretvalue"
    before = len(provider.calls)
    for url in ("https://evil.example/v1/messages", "http://api.connector.test/v1", "https://api.connector.test:444/",
                "https://user@api.connector.test/", "https://API.connector.test/v1", "ftp://api.connector.test/"):
        with pytest.raises(ConnectorRefused) as caught:
            await handle.send(ConnectorRequest("GET", url))
        assert caught.value.code == "connector_egress_refused"
    with pytest.raises(ConnectorRefused) as caught:
        await handle.send(ConnectorRequest("GET", API, headers={"authorization": "Bearer mine"}))
    assert caught.value.code == "connector_request_invalid"
    assert len(provider.calls) == before
    # The handle never names its vault key.
    assert "connector/" not in repr(handle) and not hasattr(handle, "vault_key")


async def test_a_stale_revision_or_another_owner_refuses_before_contact(db, provider):
    connection = await _connect(provider)
    before = len(provider.calls)
    with pytest.raises(ConnectorRefused) as caught:
        await _handle(provider, connection, revision=1).send(ConnectorRequest("GET", API))
    assert caught.value.code == "connector_connection_changed"
    stranger = CredentialHandle(owner=ConnectorOwner("other", "s"), binding=BINDING,
                                connection_id=connection["connection_id"], expected_revision=2, transport=provider,
                                endpoints=ENDPOINTS)
    with pytest.raises(ConnectorRefused) as caught:
        await stranger.send(ConnectorRequest("GET", API))
    assert caught.value.code == "connector_connection_not_found" and len(provider.calls) == before


async def test_a_changed_manifest_refuses_the_call(db, provider):
    connection = await _connect(provider)
    changed = _binding(lambda manifest: manifest.update(display_name="Changed"))
    with pytest.raises(ConnectorRefused) as caught:
        await _handle(provider, connection, binding=changed).send(ConnectorRequest("GET", API))
    assert caught.value.code == "connector_manifest_changed"


async def test_refresh_happens_only_when_the_providers_expiry_says_so(db, provider, fake_clock):
    provider.expires_in = 60
    connection = await _connect(provider)
    handle = _handle(provider, connection)
    await handle.send(ConnectorRequest("GET", API))
    fake_clock.advance(59)
    response = await handle.send(ConnectorRequest("GET", API))
    assert provider.count("/oauth/token") == 1 and response.body["auth"] == "Bearer access-1-secretvalue"
    fake_clock.advance(1)
    response = await handle.send(ConnectorRequest("GET", API))
    assert provider.count("/oauth/token") == 2 and response.body["auth"] == "Bearer access-2-secretvalue"
    refresh = [item for item in provider.calls if item.form and item.form["grant_type"] == "refresh_token"]
    assert refresh[0].form["refresh_token"] == "refresh-1-secret"
    row = await _row(connection["connection_id"])
    assert (row.state, row.revision) == ("ready", 2)  # a refresh changes no grant-bearing revision


async def test_a_refused_refresh_sets_needs_reconnect_and_makes_no_api_call(db, provider, fake_clock):
    provider.expires_in = 60
    connection = await _connect(provider)
    provider.refresh_status = 400
    fake_clock.advance(60)
    with pytest.raises(ConnectorRefused) as caught:
        await _handle(provider, connection).send(ConnectorRequest("GET", API))
    assert caught.value.code == "connector_needs_reconnect" and provider.count("/v1/messages") == 0
    row = await _row(connection["connection_id"])
    assert (row.state, row.revision) == ("needs_reconnect", 3)
    assert [event for event, _ in await _audits()][-1] == "connector_connection_needs_reconnect"
    with pytest.raises(ConnectorRefused) as caught:
        await _handle(provider, connection, revision=3).send(ConnectorRequest("GET", API))
    assert caught.value.code == "connector_needs_reconnect"


async def test_an_unclear_refresh_answer_changes_nothing(db, provider, fake_clock):
    provider.expires_in = 60
    connection = await _connect(provider)
    provider.refresh_status = 503
    fake_clock.advance(60)
    with pytest.raises(ConnectorRefused) as caught:
        await _handle(provider, connection).send(ConnectorRequest("GET", API))
    assert caught.value.code == "connector_refresh_failed" and provider.count("/v1/messages") == 0
    assert (await _row(connection["connection_id"])).state == "ready"


# ------------------------------------------------------------------ Disconnect

async def test_disconnect_audits_deletes_keys_revokes_once_and_stops_the_next_call(db, provider):
    connection = await _connect(provider)
    handle = _handle(provider, connection)
    await handle.send(ConnectorRequest("GET", API))
    receipt = await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=provider,
                               endpoints=ENDPOINTS)
    assert (receipt.state, receipt.revision, receipt.provider_revoke) == ("revoked", 3, "revoked")
    assert receipt.message == "Disconnected. Seraph deleted its key."
    assert await _vault_keys() == []
    revokes = [item for item in provider.calls if urlsplit(item.url).path == "/oauth/revoke"]
    assert len(revokes) == 1 and revokes[0].form["token"] == "refresh-1-secret"
    audits = await _audits()
    assert [event for event, _ in audits][-2:] == ["connector_connection_revoked",
                                                   "connector_connection_revoke_completed"]
    revoked = dict(audits)["connector_connection_revoked"]
    assert revoked == {"connector_id": "test_connector", "connection_id": connection["connection_id"],
                       "old_revision": 2, "new_revision": 3, "actor": "operator", "grants_revoked": 0,
                       "sends_cancelled": 0}
    assert dict(audits)["connector_connection_revoke_completed"]["evidence_purged"] == 0
    assert "secret" not in json.dumps(audits) and "connector/" not in json.dumps(audits)
    calls = len(provider.calls)
    for revision in (2, 3):
        with pytest.raises(ConnectorRefused) as caught:
            await _handle(provider, connection, revision=revision).send(ConnectorRequest("GET", API))
        assert caught.value.code == "connector_credential_revoked"
    assert len(provider.calls) == calls
    # Disconnect again is idempotent and contacts nothing.
    again = await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=provider,
                             endpoints=ENDPOINTS)
    assert (again.state, again.revision, again.provider_revoke) == ("revoked", 3, "revoked")
    assert len(provider.calls) == calls


async def test_a_paginated_read_stops_at_the_next_page_after_disconnect(db, provider):
    connection = await _connect(provider)
    handle = _handle(provider, connection)
    next_page = asyncio.Event()
    pages: list[str] = []

    async def read_all():
        for page in ("1", "2", "3"):
            response = await handle.send(ConnectorRequest("GET", f"{API}?page={page}"))
            pages.append(response.body["page"])
            if page == "1":
                await next_page.wait()

    provider.page_served.clear()
    reader = asyncio.create_task(read_all())
    await provider.page_served.wait()
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=provider,
                     endpoints=ENDPOINTS)
    next_page.set()
    with pytest.raises(ConnectorRefused) as caught:
        await reader
    assert caught.value.code == "connector_credential_revoked"
    assert pages == ["1"] and provider.count("/v1/messages") == 1


async def test_a_failed_provider_revoke_is_reported_in_plain_words(db, provider):
    connection = await _connect(provider)
    provider.revoke_status = 500
    receipt = await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=provider,
                               endpoints=ENDPOINTS)
    assert (receipt.state, receipt.provider_revoke) == ("revoked", "failed")
    assert receipt.message == ("Seraph deleted its key. Test Connector may still list the app. "
                               "Remove it in Test Connector.")
    assert await _vault_keys() == [] and provider.count("/oauth/revoke") == 1
    assert (await ConnectionDirectory().get(OWNER, connection["connection_id"]))["provider_revoke"] == "failed"


async def test_a_connector_without_revoke_support_is_never_asked(db, provider):
    binding = _binding(lambda manifest: manifest["auth_methods"][0]["revoke"].update(supported=False))
    endpoints = OAuthEndpoints(**{**ENDPOINTS.__dict__, "revoke_url": None})
    start = await begin_connect(OWNER, binding, "oauth", endpoints)
    provider.challenge = parse_qs(urlsplit(start.authorize_url).query)["code_challenge"][0]
    state = parse_qs(urlsplit(start.authorize_url).query)["state"][0]
    connection = await finish_connect(OWNER, binding, endpoints, state=state, code="c", transport=provider)
    receipt = await disconnect(OWNER, binding, connection["connection_id"], expected_revision=2, transport=provider,
                               endpoints=endpoints)
    assert receipt.provider_revoke == "not_supported" and provider.count("/oauth/revoke") == 0


async def test_disconnect_needs_the_current_revision_and_the_owner(db, provider):
    connection = await _connect(provider)
    with pytest.raises(ConnectorRefused) as caught:
        await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=1, transport=provider)
    assert caught.value.code == "connector_connection_changed"
    with pytest.raises(ConnectorRefused) as caught:
        await disconnect(ConnectorOwner("other", "s"), BINDING, connection["connection_id"], expected_revision=2,
                         transport=provider)
    assert caught.value.code == "connector_connection_not_found"
    assert (await _row(connection["connection_id"])).state == "ready"


async def _interrupt_after_step_one(connection) -> None:
    async with get_session() as session:
        await session.execute(update(ConnectorConnection).where(
            ConnectorConnection.connection_id == connection["connection_id"]).values(state="revoking", revision=3))


async def test_an_interrupted_disconnect_resumes_and_still_revokes_at_the_provider(db, provider):
    connection = await _connect(provider)
    await _interrupt_after_step_one(connection)
    with pytest.raises(ConnectorRefused):
        await _handle(provider, connection).send(ConnectorRequest("GET", API))
    receipt = await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=0, transport=provider,
                               endpoints=ENDPOINTS)
    assert (receipt.state, receipt.revision, receipt.provider_revoke) == ("revoked", 3, "revoked")
    assert await _vault_keys() == [] and provider.count("/oauth/revoke") == 1


async def test_a_resumed_disconnect_without_its_key_says_the_provider_may_still_list_the_app(db, provider):
    connection = await _connect(provider)
    await _interrupt_after_step_one(connection)
    prefix = f"connector/test_connector/{connection['connection_id']}"
    for name in ("access_token", "refresh_token"):
        await vault_repository.delete(f"{prefix}/{name}", owner_principal_id=OWNER.principal_id)
    receipt = await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=0, transport=provider,
                               endpoints=ENDPOINTS)
    assert (receipt.state, receipt.provider_revoke) == ("revoked", "not_attempted")
    assert receipt.message == ("Seraph deleted its key. Test Connector may still list the app. "
                               "Remove it in Test Connector.")
    assert provider.count("/oauth/revoke") == 0


async def test_disconnect_on_a_revoked_connection_deletes_a_left_over_key(db, provider):
    connection = await _connect(provider)
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=provider,
                     endpoints=ENDPOINTS)
    # A key a raced refresh wrote after the vault delete (the crash window).
    prefix = f"connector/test_connector/{connection['connection_id']}"
    await vault_repository.store(f"{prefix}/access_token", "orphan-secret", owner_principal_id=OWNER.principal_id)
    calls = len(provider.calls)
    receipt = await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=provider,
                               endpoints=ENDPOINTS)
    assert (receipt.state, receipt.provider_revoke) == ("revoked", "revoked")
    assert await _vault_keys() == [] and len(provider.calls) == calls


async def test_disconnect_cancels_a_pending_login(db, provider):
    start, state = await _start(provider)
    receipt = await disconnect(OWNER, BINDING, start.connection_id, expected_revision=1, transport=provider,
                               endpoints=ENDPOINTS)
    assert receipt.state == "revoked" and await _vault_keys() == [] and provider.calls == []
    with pytest.raises(ConnectorRefused):
        await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)


# ------------------------------------------------------------------ adoption

async def test_a_result_is_adopted_only_at_the_admitted_revision(db, provider):
    connection = await _connect(provider)
    response = await _handle(provider, connection).send(ConnectorRequest("GET", API))
    persisted: list[str] = []

    async def persist(session):
        assert session.in_transaction()
        persisted.append(response.body["page"])
        return "kept"

    adopted = await adopt_result(OWNER, BINDING, connection["connection_id"], 2, persist)
    assert (adopted.adopted, adopted.value) == (True, "kept") and persisted == ["1"]
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=provider,
                     endpoints=ENDPOINTS)
    staged = {"page": "body text"}

    async def purge():
        staged.clear()
    dropped = await adopt_result(OWNER, BINDING, connection["connection_id"], 2, persist, purge=purge)
    assert (dropped.adopted, dropped.reason) == (False, "connector_credential_revoked")
    assert persisted == ["1"] and staged == {}


# ------------------------------------------------------------------ the composed binding

@pytest.fixture
def package(tmp_path, monkeypatch):
    from src.runtime_plugins.composition import CONNECTORS_PLUGIN, EXTRA_PLUGIN_FILES
    root = tmp_path.resolve() / "package"
    (root / "connectors").mkdir(parents=True)
    shutil.copyfile(FIXTURE, root / "connectors/test_connector.json")
    monkeypatch.setattr("src.connectors.manifest.CONNECTOR_PROVIDERS", MappingProxyType(
        {"test_connector": ConnectorProviderEntry("connectors/test_connector.json", False)}))
    monkeypatch.setitem(EXTRA_PLUGIN_FILES, CONNECTORS_PLUGIN, ("connectors/test_connector.json",))
    monkeypatch.setattr("src.runtime_plugins.composition.PACKAGE_ROOT", root)
    return root


def _boot(monkeypatch, rows, pins):
    from src.runtime_plugins.profiles import compose_profile
    composed = compose_profile("local", deployment_environment="development", local_no_login=False,
                               operator_patch=rows, connector_pins=pins)
    monkeypatch.setattr("src.runtime_plugins.profiles._booted", composed)


def test_a_binding_comes_only_from_the_booted_composition(package, monkeypatch):
    from src.runtime_plugins.profiles import connector_row_id
    digest = manifest_digest((package / "connectors/test_connector.json").read_bytes())
    with pytest.raises(ConnectorRefused) as caught:
        resolve_binding("test_connector")
    assert caught.value.code == "connector_provider_not_composed"  # nothing booted
    _boot(monkeypatch, [], {"test_connector": digest})
    with pytest.raises(ConnectorRefused) as caught:
        resolve_binding("test_connector")
    assert caught.value.code == "connector_provider_off"  # a new connector defaults off
    assert resolve_binding("test_connector", require_enabled=False).digest == digest  # Disconnect still works
    _boot(monkeypatch, [{"id": connector_row_id("test_connector"), "value": True}], {"test_connector": digest})
    binding = resolve_binding("test_connector")
    assert (binding.connector_id, binding.digest) == ("test_connector", digest)
    (package / "connectors/test_connector.json").write_text(FIXTURE.read_text().replace("Test Connector", "Edited"))
    with pytest.raises(ConnectorRefused) as caught:
        resolve_binding("test_connector")
    assert caught.value.code == "connector_manifest_changed"
    with pytest.raises(ConnectorRefused) as caught:
        resolve_binding("slack")
    assert caught.value.code == "connector_provider_not_composed"


def test_checked_url_refuses_every_non_exact_host_form():
    hosts = ("api.connector.test",)
    assert checked_url("https://api.connector.test/v1?x=1", hosts)
    for url in ("https://api.connector.test.evil.example/", "https://api.connector.test:443/",
                "https://api.connector.test/#frag", "https://api.connector.test /", "https:///v1", None,
                "https://api.connector.test\\@evil.example/"):
        with pytest.raises(ConnectorRefused):
            checked_url(url, hosts)


# ------------------------------------------------------------------ review fixes (#1403)

async def test_the_row_check_and_the_credential_read_hold_the_writer_lock_together(db, provider):
    """B1: Disconnect's first commit cannot land between the row check and the vault read."""
    from sqlalchemy.exc import OperationalError
    from src.db.engine import bound_lock_wait
    connection = await _connect(provider)
    handle = _handle(provider, connection)
    real_read_in = vault_repository.read_in
    probed: list[str] = []

    async def read_in(session, key, *, owner_principal_id, **kwargs):
        if key.endswith("/access_token") and not probed:
            # The row was just checked: a concurrent Disconnect cannot take the writer lock now.
            try:
                async with get_session() as writer:
                    await bound_lock_wait(writer, 0)
                    await writer.execute(text("BEGIN IMMEDIATE"))
                    await writer.execute(update(ConnectorConnection).where(
                        ConnectorConnection.connection_id == connection["connection_id"]).values(state="revoking"))
                probed.append("committed")
            except OperationalError as exc:
                probed.append("locked" if "locked" in str(exc) else "other")
        return await real_read_in(session, key, owner_principal_id=owner_principal_id, **kwargs)

    vault_repository.read_in = read_in
    try:
        response = await handle.send(ConnectorRequest("GET", API))
    finally:
        vault_repository.read_in = real_read_in
    assert probed == ["locked"] and response.body["auth"] == "Bearer access-1-secretvalue"
    assert (await _row(connection["connection_id"])).state == "ready"


def _rotating(provider: FakeProvider, latest: dict, *, gate: asyncio.Event | None = None,
              entered: asyncio.Event | None = None, between=None):
    """A provider that rotates refresh tokens: an old refresh token gets 400 invalid_grant."""
    async def transport(request: ConnectorRequest) -> ConnectorResponse:
        if request.form and request.form.get("grant_type") == "refresh_token":
            if entered is not None and not entered.is_set():
                entered.set()
                await gate.wait()
            if between is not None:
                await between()
            if request.form["refresh_token"] != latest["refresh"]:
                provider.calls.append(request)
                return ConnectorResponse(400, {"error": "invalid_grant"})
            response = await provider(request)
            latest["refresh"] = response.body["refresh_token"]
            return response
        return await provider(request)
    return transport


def _make(connection, transport) -> CredentialHandle:
    return CredentialHandle(owner=OWNER, binding=BINDING, connection_id=connection["connection_id"],
                            expected_revision=2, transport=transport, endpoints=ENDPOINTS)


async def test_concurrent_refreshes_of_one_connection_are_serialised(db, provider, fake_clock):
    """B2: a call waiting on another's refresh re-admits from the vault and does not refresh again."""
    from src.connectors import credentials
    provider.expires_in = 60
    connection = await _connect(provider)
    latest = {"refresh": "refresh-1-secret"}
    gate, entered = asyncio.Event(), asyncio.Event()
    transport = _rotating(provider, latest, gate=gate, entered=entered)
    fake_clock.advance(60)
    first = asyncio.create_task(_make(connection, transport).send(ConnectorRequest("GET", API)))
    await entered.wait()
    second = asyncio.create_task(_make(connection, transport).send(ConnectorRequest("GET", API)))
    gate.set()
    responses = await asyncio.gather(first, second)
    assert [item.body["auth"] for item in responses] == ["Bearer access-2-secretvalue"] * 2
    assert provider.count("/oauth/token") == 2  # the code exchange and exactly one refresh
    row = await _row(connection["connection_id"])
    assert (row.state, row.revision) == ("ready", 2)
    assert "connector_connection_needs_reconnect" not in [event for event, _ in await _audits()]
    assert credentials._REFRESH_LOCKS == {}  # no entry outlives its users


async def test_a_refusal_landing_between_another_refreshs_vault_store_and_row_update_is_not_a_dead_key(
        db, provider, fake_clock):
    """B2 window: the winner (another process) rotated and stored the new tokens but has not updated the row."""
    provider.expires_in = 60
    connection = await _connect(provider)
    prefix = f"connector/test_connector/{connection['connection_id']}"
    latest = {"refresh": "refresh-1-secret"}

    async def winner_rotates_and_stores_only():
        if latest["refresh"] != "refresh-1-secret":
            return
        # The other process's refresh reaches the provider first and stores its tokens in the vault...
        response = await provider(ConnectorRequest("POST", ENDPOINTS.token_url, form={
            "grant_type": "refresh_token", "refresh_token": "refresh-1-secret", "client_id": "seraph-test-client"}))
        latest["refresh"] = response.body["refresh_token"]
        for name in ("access_token", "refresh_token"):
            await vault_repository.store(f"{prefix}/{name}", response.body[name],
                                         owner_principal_id=OWNER.principal_id)
        # ...and is paused before its row update: this call's 400 lands in that gap.

    fake_clock.advance(60)
    transport = _rotating(provider, latest, between=winner_rotates_and_stores_only)
    with pytest.raises(ConnectorRefused) as caught:
        await _make(connection, transport).send(ConnectorRequest("GET", API))
    # The row still shows the old expiry, so this call cannot use the token yet; it is refused, not marked dead.
    assert caught.value.code == "connector_connection_changed" and provider.count("/v1/messages") == 0
    row = await _row(connection["connection_id"])
    assert (row.state, row.revision) == ("ready", 2)
    assert "connector_connection_needs_reconnect" not in [event for event, _ in await _audits()]
    assert await _vault_keys() == [f"{prefix}/access_token", f"{prefix}/refresh_token"]
    # The winner finishes its row update; the next call uses the new token.
    async with get_session() as session:
        await session.execute(update(ConnectorConnection).where(
            ConnectorConnection.connection_id == connection["connection_id"]).values(
                access_expires_at=fake_clock.now(timezone.utc) + timedelta(seconds=60), credential_fingerprint="new"))
    response = await _make(connection, transport).send(ConnectorRequest("GET", API))
    assert response.body["auth"] == "Bearer access-2-secretvalue"


async def test_every_admitted_credential_read_is_in_the_vault_log(db, provider):
    """S6: one vault access event per read, written in the admitting transaction, with no secret."""
    connection = await _connect(provider)

    async def vault_reads() -> list[dict]:
        async with get_session() as session:
            rows = (await session.execute(select(AuditEvent).where(AuditEvent.tool_name == "vault:secrets",
                                                                   AuditEvent.event_type == "integration_succeeded")
                                          )).scalars().all()
            return [json.loads(row.details_json) for row in rows if "in_transaction" in (row.details_json or "")]

    before = await vault_reads()
    assert len(before) == 1  # finish_connect's verifier read
    await _handle(provider, connection).send(ConnectorRequest("GET", API))
    after = await vault_reads()
    assert len(after) == 2 and after[-1] == {"integration_type": "vault", "name": "secrets", "operation": "get",
                                             "in_transaction": True, "found": True}
    assert "secret" not in json.dumps(after).replace('"secrets"', "") and "connector/" not in json.dumps(after)


async def test_a_signed_request_never_prints_its_token(db, provider):
    """S3."""
    connection = await _connect(provider)
    response = await _handle(provider, connection).send(ConnectorRequest("GET", API))
    signed = provider.calls[-1]
    assert signed.headers["Authorization"] == "Bearer access-1-secretvalue"
    assert "secretvalue" not in repr(signed) and "secretvalue" not in repr(response)


async def test_a_redirect_is_returned_as_is_and_never_followed(db, provider):
    """S4: the handle signs only the URL it checked; a 3xx goes back to the provider code unfollowed."""
    connection = await _connect(provider)
    before = len(provider.calls)
    response = await _handle(provider, connection).send(ConnectorRequest("GET", "https://api.connector.test/v1/moved"))
    assert response.status == 302 and response.headers["Location"] == "https://evil.example/steal"
    assert len(provider.calls) == before + 1
    assert all(urlsplit(item.url).hostname in BINDING.manifest.egress for item in provider.calls)


async def test_the_finish_must_name_the_callback_the_login_started_with(db, provider):
    """S5: a different redirect_uri refuses before anything is consumed or contacted."""
    start, state = await _start(provider)
    other = OAuthEndpoints(**{**ENDPOINTS.__dict__, "redirect_uri": "https://cockpit.example/connectors/callback"})
    with pytest.raises(ConnectorRefused) as caught:
        await finish_connect(OWNER, BINDING, other, state=state, code="c", transport=provider)
    assert caught.value.code == "connector_redirect_mismatch" and provider.calls == []
    row = await _row(start.connection_id)
    assert row.state == "preparing" and row.login_state_digest is not None
    assert row.redirect_uri_digest == hashlib.sha256(ENDPOINTS.redirect_uri.encode()).hexdigest()
    connection = await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="c", transport=provider)
    assert connection["state"] == "ready"


async def test_an_https_callback_on_another_host_is_accepted(db):
    endpoints = OAuthEndpoints(**{**ENDPOINTS.__dict__, "redirect_uri": "https://cockpit.example/connectors/callback"})
    start = await begin_connect(OWNER, BINDING, "oauth", endpoints)
    assert parse_qs(urlsplit(start.authorize_url).query)["redirect_uri"] == [endpoints.redirect_uri]

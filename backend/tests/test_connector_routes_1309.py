"""#1309 slice 5: the ``/api/connectors/*`` routes, on fakes.

The provider, its OAuth server and its API are the slice 4 fakes
(``FakeAPI``, ``FakeSender``), reached only through a test
``CONNECTOR_RUNTIMES`` entry. The routes run through the real app, the
interface gate and the attached connectors seam, as the test-bypass operator.
Races are staged on ``asyncio.Event`` gates, never a sleep. The network is
denied.
"""
from __future__ import annotations

import asyncio
import json
import shutil
from types import MappingProxyType
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select, text

from src.connectors.manifest import ConnectorProviderEntry
from src.connectors.runtime import ConnectorRuntimeEntry
from src.connectors.sdk import OAuthEndpoints
from src.db.engine import get_session
from src.db.models import ApprovalRequest, AuditEvent, WorkflowRunState
from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
from tests.support.network import deny_sockets  # noqa: F401 - fixture
from tests.test_connector_sends_1309 import BINDING, FIXTURE, OBSERVE, POST, DRAFT, FakeAPI, FakeSender, _close_seam

pytestmark = pytest.mark.usefixtures("deny_sockets")

ORIGIN = {"Origin": "http://localhost:3001"}
READ = "test.messages.read"
REDIRECTS: list[str] = []


def _endpoints(redirect_uri: str) -> OAuthEndpoints:
    REDIRECTS.append(redirect_uri)
    return OAuthEndpoints(client_id="seraph-test-client", authorize_url="https://auth.connector.test/oauth/authorize",
                          token_url="https://auth.connector.test/oauth/token", redirect_uri=redirect_uri,
                          revoke_url="https://auth.connector.test/oauth/revoke")


@pytest.fixture
def api() -> FakeAPI:
    return FakeAPI()


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def composed(tmp_path, monkeypatch, api, sender):
    """The test connector reviewed, composed, turned on, and given a fake runtime."""
    from src.runtime_plugins.composition import CONNECTORS_PLUGIN, EXTRA_PLUGIN_FILES
    from src.runtime_plugins.profiles import compose_profile, connector_row_id
    root = tmp_path.resolve() / "package"
    (root / "connectors").mkdir(parents=True)
    shutil.copyfile(FIXTURE, root / "connectors/test_connector.json")
    monkeypatch.setattr("src.connectors.manifest.CONNECTOR_PROVIDERS", MappingProxyType(
        {"test_connector": ConnectorProviderEntry("connectors/test_connector.json", False)}))
    monkeypatch.setitem(EXTRA_PLUGIN_FILES, CONNECTORS_PLUGIN, ("connectors/test_connector.json",))
    monkeypatch.setattr("src.runtime_plugins.composition.PACKAGE_ROOT", root)
    monkeypatch.setattr("src.connectors.runtime.CONNECTOR_RUNTIMES", MappingProxyType({"test_connector": (
        ConnectorRuntimeEntry(provider=lambda: sender, endpoints=_endpoints, transport=lambda: api,
                              account_label=lambda _body: "nat@acme"))}))
    REDIRECTS.clear()

    def boot(enabled: bool = True) -> None:
        profile = compose_profile("local", deployment_environment="development", local_no_login=False,
                                  operator_patch=[{"id": connector_row_id("test_connector"), "value": enabled}],
                                  connector_pins={"test_connector": BINDING.digest})
        monkeypatch.setattr("src.runtime_plugins.profiles._booted", profile)

    boot()
    return boot


async def _connector(client) -> dict:
    response = await client.get("/api/connectors")
    assert response.status_code == 200, response.text
    (item,) = response.json()["connectors"]
    return item


async def _connect(client, replaces: str | None = None) -> dict:
    body = {"auth_method": "oauth", **({"replaces_connection_id": replaces} if replaces else {})}
    start = await client.post("/api/connectors/test_connector/connect", json=body, headers=ORIGIN)
    assert start.status_code == 200, start.text
    state = parse_qs(urlsplit(start.json()["authorize_url"]).query)["state"][0]
    done = await client.post("/api/connectors/callback", json={"state": state, "code": "code-abc"}, headers=ORIGIN)
    assert done.status_code == 200, done.text
    return done.json()["connection"]


async def _grant(client, connection, capability=OBSERVE, selectors=None) -> dict:
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/grants", json={
        "capability_id": capability, "expected_connection_revision": connection["revision"],
        "selectors": selectors or {"channel": ["C1", "C2"]}}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    return response.json()["grant"]


async def _draft(client, connection, grant, *, key="draft-1", text="Ship it on Friday.") -> dict:
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/drafts", json={
        "capability_id": DRAFT, "grant_id": grant["grant_id"],
        "expected_connection_revision": connection["revision"], "expected_grant_revision": grant["revision"],
        "content": {"channel": "C1", "text": text}, "request_key": key}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    return response.json()


async def _approve_shown(client, draft) -> None:
    shown = (await client.get(f"/api/connectors/sends/{draft['job_id']}")).json()
    assert shown["review"]["payload"] == {"channel": "C1", "text": "Ship it on Friday."}
    response = await client.post(f"/api/approvals/{draft['approval_id']}/approve",
                                 json={"payload_digest": shown["review"]["payload_digest"]}, headers=ORIGIN)
    assert response.status_code == 200, response.text


# ------------------------------------------------------------------ list and connect

async def test_the_list_shows_the_manifest_in_plain_fields_and_no_secret(client, composed, api):
    item = await _connector(client)
    assert (item["connector_id"], item["display_name"], item["enabled"], item["runtime"], item["available"]) == (
        "test_connector", "Test Connector", True, True, True)
    assert {"scope": "chat:write", "why": "Post the exact message you approve."} in item["scopes"]
    assert item["connections"] == [] and item["profile_row"] == "seraph.connectors.v1#provider_test_connector"
    post = next(cap for cap in item["capabilities"] if cap["id"] == POST)
    assert post["target_fields"] == ["channel"]
    await _connect(client)
    body = (await client.get("/api/connectors")).text
    for secret in ("access-1-secretvalue", "refresh-1-secret", "vault_secret_key", "credential_fingerprint",
                   "login_state_digest", "connector/test_connector/"):
        assert secret not in body
    (connection,) = (await _connector(client))["connections"]
    assert (connection["state"], connection["account_label"], connection["grants"]) == ("ready", "nat@acme", [])
    assert REDIRECTS and set(REDIRECTS) == {"http://localhost:3001/connectors/callback"}
    assert api.issued == 1


async def test_a_provider_that_sent_the_operator_back_without_a_code_ends_the_login(client, composed, api):
    start = (await client.post("/api/connectors/test_connector/connect", json={"auth_method": "oauth"},
                               headers=ORIGIN)).json()
    state = parse_qs(urlsplit(start["authorize_url"]).query)["state"][0]
    done = await client.post("/api/connectors/callback", json={"state": state, "error": "access_denied"},
                             headers=ORIGIN)
    assert done.status_code == 200 and done.json()["finished"] is False
    assert done.json()["connection"]["state"] == "revoked" and api.calls == []
    again = await client.post("/api/connectors/callback", json={"state": state, "code": "code-abc"}, headers=ORIGIN)
    assert again.status_code == 404 and again.json()["detail"]["code"] == "connector_login_unknown"


async def test_a_closed_seam_refuses_the_callback_and_consumes_nothing(client, composed, api, monkeypatch):
    start = (await client.post("/api/connectors/test_connector/connect", json={"auth_method": "oauth"},
                               headers=ORIGIN)).json()
    state = parse_qs(urlsplit(start["authorize_url"]).query)["state"][0]
    _close_seam(monkeypatch)
    refused = await client.post("/api/connectors/callback", json={"state": state, "code": "code-abc"}, headers=ORIGIN)
    assert refused.status_code == 503 and refused.json()["detail"]["code"] == UNAVAILABLE_CODE
    assert api.calls == []
    (connection,) = (await _connector(client))["connections"]
    assert connection["state"] == "preparing" and connection["login_pending"] is True


async def test_a_connector_that_is_off_or_has_no_runtime_cannot_connect(client, composed, monkeypatch):
    composed(False)
    item = await _connector(client)
    assert item["enabled"] is False
    off = await client.post("/api/connectors/test_connector/connect", json={"auth_method": "oauth"}, headers=ORIGIN)
    assert off.status_code == 409 and off.json()["detail"]["code"] == "connector_provider_off"
    composed(True)
    monkeypatch.setattr("src.connectors.runtime.CONNECTOR_RUNTIMES", MappingProxyType({}))
    missing = await client.post("/api/connectors/test_connector/connect", json={"auth_method": "oauth"},
                                headers=ORIGIN)
    assert missing.status_code == 409 and missing.json()["detail"]["code"] == "connector_runtime_missing"
    unknown = await client.post("/api/connectors/slack/connect", json={"auth_method": "oauth"}, headers=ORIGIN)
    assert unknown.status_code == 404


async def test_disconnect_is_one_call_and_the_card_reads_its_plain_message(client, composed, api):
    connection = await _connect(client)
    grant = await _grant(client, connection)
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/disconnect",
                                 json={"expected_revision": connection["revision"]}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    assert response.json()["message"] == "Disconnected. Seraph deleted its key."
    assert response.json()["provider_revoke"] == "revoked"
    (listed,) = (await _connector(client))["connections"]
    assert listed["state"] == "revoked" and listed["grants"][0]["state"] == "revoked"
    assert listed["grants"][0]["grant_id"] == grant["grant_id"]
    async with get_session() as db:
        events = (await db.execute(select(AuditEvent.event_type).where(
            AuditEvent.tool_name == "connector_sdk"))).scalars().all()
    assert "connector_connection_revoked" in events and "connector_connection_revoke_completed" in events


async def test_disconnect_and_grant_revoke_are_consent_withdrawals():
    from src.runtime_plugins.interfaces import is_consent_withdrawal
    assert is_consent_withdrawal("/api/connectors/connections/abc/disconnect")
    assert is_consent_withdrawal("/api/connectors/grants/abc/revoke")
    assert not is_consent_withdrawal("/api/connectors/connections/abc/grants")
    assert not is_consent_withdrawal("/api/connectors/connections/abc/disconnect/extra")


# ------------------------------------------------------------------ reads

async def test_a_read_through_the_route_and_its_refusal_leaves_no_job(client, composed, api, sender, monkeypatch):
    connection = await _connect(client)
    grant = await _grant(client, connection, capability=OBSERVE)
    body = {"capability_id": OBSERVE, "grant_id": grant["grant_id"],
            "expected_connection_revision": connection["revision"], "expected_grant_revision": grant["revision"],
            "selectors": {"channel": ["C9"]}, "request_key": "read-1"}
    outside = await client.post(f"/api/connectors/connections/{connection['connection_id']}/reads", json=body,
                                headers=ORIGIN)
    assert outside.status_code == 409 and outside.json()["detail"]["code"] == "connector_selectors_outside_grant"
    async with get_session() as db:
        assert (await db.execute(select(func.count()).select_from(WorkflowRunState))).scalar_one() == 0
    body["selectors"] = {"channel": ["C1"]}
    done = await client.post(f"/api/connectors/connections/{connection['connection_id']}/reads", json=body,
                             headers=ORIGIN)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "succeeded" and api.count("GET") == 1
    (listed,) = (await _connector(client))["connections"]
    assert [read["status"] for read in listed["reads"]] == ["succeeded"]


async def test_the_operator_stops_a_running_read_before_its_next_call(client, composed, api, sender):
    connection = await _connect(client)
    grant = await _grant(client, connection, capability=OBSERVE)
    sender.read_gate = asyncio.Event()
    body = {"capability_id": OBSERVE, "grant_id": grant["grant_id"],
            "expected_connection_revision": connection["revision"], "expected_grant_revision": grant["revision"],
            "selectors": {"channel": ["C1"]}, "request_key": "read-stop"}
    running = asyncio.create_task(client.post(f"/api/connectors/connections/{connection['connection_id']}/reads",
                                              json=body, headers=ORIGIN))
    await sender.read_entered.wait()
    (listed,) = (await _connector(client))["connections"]
    (read,) = listed["reads"]
    assert read["status"] == "running"
    stopped = await client.post(f"/api/connectors/reads/{read['job_id']}/cancel", headers=ORIGIN)
    assert stopped.status_code == 200 and stopped.json()["read"]["status"] == "cancelled"
    sender.read_gate.set()
    response = await running
    assert response.status_code == 409 and response.json()["detail"]["code"] == "connector_read_cancelled"
    assert api.count("GET") == 0  # the provider's next call made no contact
    again = await client.post(f"/api/connectors/reads/{read['job_id']}/cancel", headers=ORIGIN)
    assert again.status_code == 200 and again.json()["read"]["status"] == "cancelled"
    async with get_session() as db:
        events = (await db.execute(select(AuditEvent.event_type).where(
            AuditEvent.event_type == "connector_read_cancelled"))).scalars().all()
    assert events == ["connector_read_cancelled"]


# ------------------------------------------------------------------ drafts, approval and sends

async def test_approval_binds_to_the_payload_the_surface_showed(client, composed, api, sender):
    connection = await _connect(client)
    grant = await _grant(client, connection)
    draft = await _draft(client, connection, grant)
    shown = (await client.get(f"/api/connectors/sends/{draft['job_id']}")).json()
    assert shown["send"]["approval_status"] == "pending" and shown["review"]["payload_digest"] == draft["payload_digest"]
    blind = await client.post(f"/api/approvals/{draft['approval_id']}/approve", headers=ORIGIN)
    assert blind.status_code == 409 and blind.json()["detail"]["code"] == "connector_send_payload_digest_required"
    wrong = await client.post(f"/api/approvals/{draft['approval_id']}/approve", json={"payload_digest": "0" * 64},
                              headers=ORIGIN)
    assert wrong.status_code == 409 and wrong.json()["detail"]["code"] == "connector_send_payload_digest_mismatch"
    early = await client.post(f"/api/connectors/sends/{draft['job_id']}/send", headers=ORIGIN)
    assert early.status_code == 409 and early.json()["detail"]["code"] == "connector_send_not_approved"
    assert api.count("POST") == 0
    await _approve_shown(client, draft)
    after = (await client.get(f"/api/connectors/sends/{draft['job_id']}")).json()
    assert after["review"] is None  # the payload is shown only while it waits for a decision
    sent = await client.post(f"/api/connectors/sends/{draft['job_id']}/send", headers=ORIGIN)
    assert sent.status_code == 200, sent.text
    assert (sent.json()["outcome"]["status"], sent.json()["outcome"]["effect"]) == ("succeeded", "succeeded")
    replay = await client.post(f"/api/connectors/sends/{draft['job_id']}/send", headers=ORIGIN)
    assert replay.json()["outcome"]["replayed"] is True and api.count("POST") == 1


async def test_a_discarded_draft_is_plainly_not_sent(client, composed, api, sender):
    connection = await _connect(client)
    grant = await _grant(client, connection)
    draft = await _draft(client, connection, grant)
    response = await client.post(f"/api/connectors/sends/{draft['job_id']}/discard", headers=ORIGIN)
    assert response.status_code == 200
    send = response.json()["send"]
    assert (send["status"], send["approval_status"], send["reason"]) == ("cancelled", "denied",
                                                                       "connector_draft_discarded")
    assert api.count("POST") == 0


async def _unknown_send(client, api, sender) -> dict:
    connection = await _connect(client)
    grant = await _grant(client, connection)
    draft = await _draft(client, connection, grant)
    await _approve_shown(client, draft)
    api.post_fault = "before"  # the request left, the provider never applied it, and nobody said so
    sent = await client.post(f"/api/connectors/sends/{draft['job_id']}/send", headers=ORIGIN)
    assert sent.status_code == 200, sent.text
    assert sent.json()["outcome"]["readback"] == "not_observed"
    assert sent.json()["send"]["status"] == "unknown_external_effect"
    return sent.json()["send"]


async def test_an_unknown_send_can_be_checked_again_and_is_never_resent(client, composed, api, sender):
    send = await _unknown_send(client, api, sender)
    reads = api.count("GET")
    again = await client.post(f"/api/connectors/sends/{send['job_id']}/check-again", json={"request_key": "check-2"},
                              headers=ORIGIN)
    assert again.status_code == 200, again.text
    assert again.json()["outcome"]["readback"] == "not_observed" and api.count("GET") == reads + 1
    replay = await client.post(f"/api/connectors/sends/{send['job_id']}/check-again",
                               json={"request_key": "check-2"}, headers=ORIGIN)
    assert replay.json()["outcome"]["readback"] == "replayed" and api.count("GET") == reads + 1
    assert api.count("POST") == 1 and sender.sends == 1


@pytest.mark.parametrize(("verdict", "status", "effect"), [("sent", "succeeded", "succeeded"),
                                                           ("not_sent", "failed", "not_sent")])
async def test_the_operator_settles_an_unknown_send_without_sending(client, composed, api, sender, verdict, status,
                                                                    effect):
    send = await _unknown_send(client, api, sender)
    stale = await client.post(f"/api/connectors/sends/{send['job_id']}/verdict",
                              json={"verdict": verdict, "expected_revision": send["revision"] + 5}, headers=ORIGIN)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "connector_send_changed"
    response = await client.post(f"/api/connectors/sends/{send['job_id']}/verdict",
                                 json={"verdict": verdict, "expected_revision": send["revision"]}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    settled = response.json()["send"]
    assert (settled["status"], settled["effect"], settled["resolved_by"]) == (status, effect, "operator_verdict")
    twice = await client.post(f"/api/connectors/sends/{send['job_id']}/verdict",
                              json={"verdict": verdict, "expected_revision": settled["revision"]}, headers=ORIGIN)
    assert twice.status_code == 409 and twice.json()["detail"]["code"] == "connector_send_not_unknown"
    resend = await client.post(f"/api/connectors/sends/{send['job_id']}/send", headers=ORIGIN)
    assert resend.json()["outcome"]["replayed"] is True
    assert api.count("POST") == 1 and sender.sends == 1
    async with get_session() as db:
        details = (await db.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == "connector_send_verdict_recorded"))).scalars().all()
    assert len(details) == 1 and json.loads(details[0])["verdict"] == verdict
    assert "Ship it" not in details[0]


async def test_another_owners_send_is_not_found(client, composed, api, sender):
    missing = await client.get("/api/connectors/sends/connector-send:" + "0" * 32)
    assert missing.status_code == 404
    gone = await client.post("/api/connectors/reads/connector-read:" + "0" * 32 + "/cancel", headers=ORIGIN)
    assert gone.status_code == 404
    async with get_session() as db:
        assert (await db.execute(text("SELECT count(*) FROM approval_requests"))).scalar_one() == 0
        assert (await db.execute(select(func.count()).select_from(ApprovalRequest))).scalar_one() == 0


# ------------------------------------------------------------------ review of #1411

async def _keys(connection_id: str) -> int:
    async with get_session() as db:
        return (await db.execute(text("SELECT count(*) FROM secrets WHERE key LIKE :prefix"),
                                 {"prefix": f"connector/test_connector/{connection_id}/%"})).scalar_one()


async def test_reconnect_fully_disconnects_only_the_connection_it_names(client, composed, api, sender):
    """B1: the old row's keys, grants, drafts and evidence text never outlive a Reconnect; nothing else is cut."""
    old = await _connect(client)
    other = await _connect(client)  # a second workspace with the same account label
    grant = await _grant(client, old)
    draft = await _draft(client, old, grant)
    assert await _keys(old["connection_id"]) >= 2  # its tokens and its evidence key
    new = await _connect(client, replaces=old["connection_id"])
    listed = {value["connection_id"]: value for value in (await _connector(client))["connections"]}
    retired = listed[old["connection_id"]]
    assert retired["state"] == "revoked" and [g["state"] for g in retired["grants"]] == ["revoked"]
    assert listed[new["connection_id"]]["state"] == "ready" and listed[other["connection_id"]]["state"] == "ready"
    assert await _keys(old["connection_id"]) == 0 and await _keys(other["connection_id"]) >= 1
    send = (await client.get(f"/api/connectors/sends/{draft['job_id']}")).json()["send"]
    assert (send["status"], send["approval_status"]) == ("cancelled", "denied")
    async with get_session() as db:
        actors = (await db.execute(select(AuditEvent.actor).where(
            AuditEvent.event_type == "connector_connection_revoked"))).scalars().all()
    assert actors == ["operator_reconnect"]


async def test_a_plain_connect_never_cuts_a_connection_with_the_same_account_label(client, composed, api):
    """B1: workspace B signed in with the same email never disconnects workspace A."""
    first = await _connect(client)
    second = await _connect(client)
    assert first["account_label"] == second["account_label"] == "nat@acme"
    states = {value["connection_id"]: value["state"] for value in (await _connector(client))["connections"]}
    assert states == {first["connection_id"]: "ready", second["connection_id"]: "ready"}


async def test_reconnect_refuses_a_connection_that_is_not_the_owners_own_of_this_connector(client, composed, api):
    from src.connectors.connections import begin_connect, finish_connect
    from src.connectors.store import ConnectorOwner
    from src.db.models import ConnectorConnection
    stranger = ConnectorOwner("operator:someone-else", "their-session")
    callback = _endpoints("http://localhost:3001/connectors/callback")
    start = await begin_connect(stranger, BINDING, "oauth", callback)
    state = parse_qs(urlsplit(start.authorize_url).query)["state"][0]
    theirs = await finish_connect(stranger, BINDING, callback, state=state, code="code-x", transport=api)
    async with get_session() as db:
        db.add(ConnectorConnection(connection_id="other-connector-row", owner_principal_id="operator:test-bypass",
                                   owner_session_id="test-auth-bypass", connector_id="other_connector",
                                   manifest_digest="0" * 64, auth_method="oauth",
                                   vault_secret_key="connector/other_connector/other-connector-row", state="ready"))
    for foreign in (theirs["connection_id"], "other-connector-row", "no-such-connection"):
        response = await client.post("/api/connectors/test_connector/connect", headers=ORIGIN,
                                     json={"auth_method": "oauth", "replaces_connection_id": foreign})
        assert response.status_code == 404 and response.json()["detail"]["code"] == "connector_connection_not_found"
    async with get_session() as db:
        pending = (await db.execute(select(func.count()).select_from(ConnectorConnection).where(
            ConnectorConnection.state == "preparing"))).scalar_one()
    assert pending == 0  # a refused Reconnect wrote nothing


async def test_change_replaces_grants_all_or_nothing(client, composed, api):
    """S3: a refused replacement leaves the old grants exactly as they were and adds none."""
    connection = await _connect(client)
    old = await _grant(client, connection, capability=OBSERVE, selectors={"channel": ["C1"]})
    calls = len(api.calls)
    url = f"/api/connectors/connections/{connection['connection_id']}/grants/replace"
    new_grants = [{"capability_id": OBSERVE, "selectors": {"channel": ["C2"]}},
                  {"capability_id": READ, "selectors": {"channel": ["C2"], "how_far_back": 7}}]
    stale = await client.post(url, json={"expected_connection_revision": connection["revision"], "grants": new_grants,
                                         "replace": [{"grant_id": old["grant_id"], "expected_revision": 9}]},
                              headers=ORIGIN)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "connector_grant_changed"
    bad = await client.post(url, json={"expected_connection_revision": connection["revision"],
                                       "grants": [*new_grants, {"capability_id": OBSERVE, "selectors": {}}],
                                       "replace": [{"grant_id": old["grant_id"], "expected_revision": 1}]},
                            headers=ORIGIN)
    assert bad.status_code == 409 and bad.json()["detail"]["code"] == "connector_selectors_invalid"
    (listed,) = (await _connector(client))["connections"]
    assert [(g["grant_id"], g["state"]) for g in listed["grants"]] == [(old["grant_id"], "active")]
    done = await client.post(url, json={"expected_connection_revision": connection["revision"], "grants": new_grants,
                                        "replace": [{"grant_id": old["grant_id"], "expected_revision": 1}]},
                             headers=ORIGIN)
    assert done.status_code == 200 and len(done.json()["grants"]) == 2
    (listed,) = (await _connector(client))["connections"]
    assert sorted(g["state"] for g in listed["grants"]) == ["active", "active", "revoked"]
    stop = await client.post(url, json={"expected_connection_revision": connection["revision"], "grants": [],
                                        "replace": [{"grant_id": g["grant_id"], "expected_revision": g["revision"]}
                                                    for g in done.json()["grants"]]}, headers=ORIGIN)
    assert stop.status_code == 200 and stop.json()["grants"] == []
    (listed,) = (await _connector(client))["connections"]
    assert {g["state"] for g in listed["grants"]} == {"revoked"} and len(api.calls) == calls  # contacts nothing


@pytest.mark.parametrize("text_value", ["Ship it\u202e on Friday", "Ship\u2066it\u2069", "Ship\u200b it",
                                        "Ship\x07 it", "Ship\u2028it", "Ship\u200cit"])
async def test_a_draft_with_hidden_characters_is_refused(client, composed, api, text_value):
    """S4: the operator sees exactly what is sent; bidi overrides, zero-width and control characters are refused."""
    connection = await _connect(client)
    grant = await _grant(client, connection)
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/drafts", json={
        "capability_id": DRAFT, "grant_id": grant["grant_id"], "expected_connection_revision": connection["revision"],
        "expected_grant_revision": grant["revision"], "content": {"channel": "C1", "text": text_value},
        "request_key": "hidden"}, headers=ORIGIN)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "connector_draft_invalid"
    for key, ordinary in (("lines", "Line one\nLine two\twith a tab"),
                          ("family", "Team \U0001F468\u200d\U0001F469\u200d\U0001F467 \u2764\ufe0f \u263a\ufe0e")):
        assert (await _draft(client, connection, grant, key=key, text=ordinary))["status"] == "accepted"


async def test_another_session_of_the_owner_can_settle_an_unknown_send_but_not_send(client, composed, api, sender):
    """N3: a send whose outcome is unknown is never stranded by a new sign-in; sending stays session-bound."""
    from src.connectors.sender import draft_payload, list_sends, record_send_verdict, send_draft, send_status
    from src.connectors.sdk import ConnectorRefused
    from src.connectors.store import ConnectorOwner
    send = await _unknown_send(client, api, sender)
    other = ConnectorOwner("operator:test-bypass", "a-later-sign-in")
    stranger = ConnectorOwner("operator:someone-else", "a-later-sign-in")
    assert [item["job_id"] for item in await list_sends(other, send["connection_id"])] == [send["job_id"]]
    assert await list_sends(stranger, send["connection_id"]) == []
    with pytest.raises(ConnectorRefused):
        await send_status(stranger, send["job_id"])
    with pytest.raises(ConnectorRefused) as caught:
        await draft_payload(other, send["job_id"])
    assert caught.value.code == "connector_send_not_found"
    with pytest.raises(ConnectorRefused):
        await send_draft(other, "test_connector", send["job_id"], provider=sender, transport=api,
                         endpoints=_endpoints("http://localhost:3001/connectors/callback"))
    outcome = await record_send_verdict(other, send["job_id"], "not_sent", expected_revision=send["revision"])
    assert (outcome.status, outcome.effect) == ("failed", "not_sent") and api.count("POST") == 1


async def test_disconnect_works_when_the_connector_is_no_longer_composed(client, composed, api, monkeypatch):
    """N4: the local cut needs no binding; only the provider-side revoke is skipped, and the card says so."""
    connection = await _connect(client)
    await _grant(client, connection)
    monkeypatch.setattr("src.connectors.manifest.CONNECTOR_PROVIDERS", MappingProxyType({}))
    items = (await client.get("/api/connectors")).json()["connectors"]
    assert [(item["connector_id"], item["available"]) for item in items] == [("test_connector", False)]
    calls = len(api.calls)
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/disconnect",
                                 json={"expected_revision": connection["revision"]}, headers=ORIGIN)
    assert response.status_code == 200, response.text
    assert response.json()["provider_revoke"] == "not_attempted"
    assert response.json()["message"] == ("Seraph deleted its key. test_connector may still list the app. "
                                          "Remove it in test_connector.")
    assert len(api.calls) == calls and await _keys(connection["connection_id"]) == 0
    (item,) = (await client.get("/api/connectors")).json()["connectors"]
    (listed,) = item["connections"]
    assert listed["state"] == "revoked" and {g["state"] for g in listed["grants"]} == {"revoked"}


async def test_stop_reading_works_when_the_manifest_changed(client, composed, api):
    """S1: withdrawing consent is never gated: a revoke works after an upgrade changed the manifest digest."""
    from src.runtime_plugins import composition
    connection = await _connect(client)
    grant = await _grant(client, connection)
    manifest = composition.PACKAGE_ROOT / "connectors/test_connector.json"
    manifest.write_bytes(manifest.read_bytes().replace(b'"version": 1', b'"version": 2'))
    blocked = await client.post(f"/api/connectors/connections/{connection['connection_id']}/grants", headers=ORIGIN,
                                json={"capability_id": OBSERVE, "expected_connection_revision": connection["revision"],
                                      "selectors": {"channel": ["C1"]}})
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "connector_manifest_changed"
    revoked = await client.post(f"/api/connectors/grants/{grant['grant_id']}/revoke",
                                json={"expected_revision": grant["revision"]}, headers=ORIGIN)
    assert revoked.status_code == 200 and revoked.json()["grant"]["state"] == "revoked"


async def test_replace_must_name_every_active_grant(client, composed, api):
    """A grant made meanwhile (another tab) cannot survive a Change that never saw it."""
    connection = await _connect(client)
    seen = await _grant(client, connection, selectors={"channel": ["C1"]})
    unseen = await _grant(client, connection, selectors={"channel": ["C2"]})
    url = f"/api/connectors/connections/{connection['connection_id']}/grants/replace"
    response = await client.post(url, headers=ORIGIN, json={
        "expected_connection_revision": connection["revision"],
        "grants": [{"capability_id": OBSERVE, "selectors": {"channel": ["C3"]}}],
        "replace": [{"grant_id": seen["grant_id"], "expected_revision": 1}]})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "connector_grant_changed"
    (listed,) = (await _connector(client))["connections"]
    assert sorted((g["grant_id"], g["state"]) for g in listed["grants"]) == sorted(
        [(seen["grant_id"], "active"), (unseen["grant_id"], "active")])


async def test_a_readback_that_finishes_after_the_verdict_is_kept_and_changes_nothing(client, composed, api, sender):
    """S2: the verdict lands while "check again" is reading; the observation is kept as a receipt."""
    send = await _unknown_send(client, api, sender)
    api.posted.append({"channel": "C1", "text": "Ship it on Friday."})  # the readback will now see the message
    sender.read_gate, sender.read_entered = asyncio.Event(), asyncio.Event()
    checking = asyncio.create_task(client.post(f"/api/connectors/sends/{send['job_id']}/check-again",
                                               json={"request_key": "late-check"}, headers=ORIGIN))
    await sender.read_entered.wait()
    settled = await client.post(f"/api/connectors/sends/{send['job_id']}/verdict",
                                json={"verdict": "not_sent", "expected_revision": send["revision"]}, headers=ORIGIN)
    assert settled.status_code == 200 and settled.json()["send"]["status"] == "failed"
    sender.read_gate.set()
    late = await checking
    assert late.status_code == 200, late.text
    final = late.json()["send"]
    assert (final["status"], final["effect"], final["resolved_by"]) == ("failed", "not_sent", "operator_verdict")
    assert final["late_readback"] == "observed"
    async with get_session() as db:
        run = (await db.execute(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == send["job_id"]))).scalar_one()
        effects = json.loads(run.effect_receipts_json)
    late_records = [item for item in effects if item.get("receipt_kind") == "readback"
                    and item["details"].get("after_settlement")]
    assert len(late_records) == 1 and late_records[0]["status"] == "succeeded"
    assert api.count("POST") == 1 and sender.sends == 1


INVISIBLE_CODE_POINTS = (0xFE00, 0xFE0D, 0xE0100, 0xE01EF, 0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800)


@pytest.mark.parametrize("text_value", [
    # A variation-selector-smuggled payload: data hidden in a run of selectors after the text.
    "Ship it on Friday." + "".join(chr(0xE0100 + n) for n in (5, 17, 3, 42)),
    "Ship it on Friday." + chr(0xFE0F) * 4,
    "Ship it" + chr(0xFE0E) + chr(0xFE0F),
    *("Ship" + chr(point) + " it" for point in INVISIBLE_CODE_POINTS),
])
async def test_invisible_characters_in_allowed_categories_are_refused(client, composed, api, text_value):
    """Review of #1411: what the operator reads is what is sent, with no invisible carrier characters."""
    connection = await _connect(client)
    grant = await _grant(client, connection)
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/drafts", json={
        "capability_id": DRAFT, "grant_id": grant["grant_id"], "expected_connection_revision": connection["revision"],
        "expected_grant_revision": grant["revision"], "content": {"channel": "C1", "text": text_value},
        "request_key": "invisible"}, headers=ORIGIN)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "connector_draft_invalid"
    family = chr(0x1F468) + chr(0x200D) + chr(0x1F469) + chr(0x200D) + chr(0x1F467)
    for key, ordinary in (("family", "Team " + family), ("heart", "Thanks " + chr(0x2764) + chr(0xFE0F)),
                          ("lines", "Line one" + chr(10) + "Line two")):
        assert (await _draft(client, connection, grant, key=key, text=ordinary))["status"] == "accepted"


ZWJ, VS15, VS16 = chr(0x200D), chr(0xFE0E), chr(0xFE0F)


@pytest.mark.parametrize("text_value", [
    "Ship it on Friday." + ZWJ * 4,                              # a joiner run after text
    "Ship it on Friday." + ZWJ + VS16 + ZWJ + VS15 + ZWJ + VS16,  # joiners and selectors interleaved
    "Ship" + ZWJ + "it",                                           # a joiner between letters
    *("Ship" + chr(point) + "it" for point in (0x180B, 0x180C, 0x180D, 0x180F, 0x17B4, 0x17B5)),
    "Ship it   " + chr(10) + "on Friday.",                         # trailing spaces before a line break
    "Ship it on Friday." + chr(9),                                 # a trailing tab
    "Ship" + chr(0xA0) + "it",                                     # a no-break space
    "Ship" + chr(0x2003) + "it",                                   # an em space
    chr(0x1F1EB) + " half a flag",
    "x" + chr(0x301) * 3,                                          # more than two marks in a row
    "Ship" + chr(0xE0041) + "it",                                  # a tag character
])
async def test_the_payload_allowlist_refuses_every_reviewer_probe(client, composed, api, text_value):
    """Review of #1411: an allowlist, so nothing invisible rides along with what the operator approves."""
    connection = await _connect(client)
    grant = await _grant(client, connection)
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/drafts", json={
        "capability_id": DRAFT, "grant_id": grant["grant_id"], "expected_connection_revision": connection["revision"],
        "expected_grant_revision": grant["revision"], "content": {"channel": "C1", "text": text_value},
        "request_key": "probe"}, headers=ORIGIN)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "connector_draft_invalid"


NOT_NORMALIZED, CARRIAGE_RETURN, LOOK_ALIKE = (
    "connector_draft_not_normalized", "connector_draft_carriage_return", "connector_draft_look_alike")


def _points(*points):
    return "".join(map(chr, points))


@pytest.mark.parametrize(("code", "text_value"), [
    (CARRIAGE_RETURN, "Ship it" + chr(13) + "on Friday."),
    (CARRIAGE_RETURN, "Line one" + chr(13) + chr(10) + "Line two"),           # CR LF looks like LF
    (NOT_NORMALIZED, "cafe" + chr(0x301)),                                    # looks like the composed accent
    (NOT_NORMALIZED, chr(0x212B) + "ngstrom"),                                # a singleton that NFC replaces
    (LOOK_ALIKE, "Please p" + chr(0x430) + "y today"),                        # a Cyrillic a in a Latin word
    (LOOK_ALIKE, "Please p" + chr(0x4D1) + "y today"),                        # the same with a breve
    (LOOK_ALIKE, "Please " + _points(0x440, 0x430, 0x443) + " today"),        # "pay" entirely in Cyrillic
    (LOOK_ALIKE, chr(0x435) + "-mail me"),                                    # a lone Cyrillic e
    (LOOK_ALIKE, "G" + chr(0x3BF) + "od"),                                    # a Greek omicron in a Latin word
    (LOOK_ALIKE, _points(0x39F, 0x39A) + " then"),                            # "OK" entirely in Greek
    (LOOK_ALIKE, "5" + chr(0x3BC) + "m then " + _points(0x39F, 0x39A)),       # a unit does not put Greek in use
    (LOOK_ALIKE, "5 " + chr(0x3BC) + " then " + _points(0x39F, 0x39A)),       # nor does a lone symbol
    (LOOK_ALIKE, "G" + chr(0x585) + "od"),                                    # an Armenian oh in a Latin word
    (LOOK_ALIKE, "Привет, p" + chr(0x430) + "y"),                             # still mixed when the script is in use
    (LOOK_ALIKE, "Go " + _points(0x570, 0x578, 0x585)),                       # whole words: Armenian
    (LOOK_ALIKE, "Go " + _points(0xA4E0, 0xA4F3, 0xA4EA)),                    # Lisu
    (LOOK_ALIKE, "Go now " + chr(0xA4F8)),                                    # a Lisu tone drawn like a full stop
    (LOOK_ALIKE, "Go " + _points(0x13D9, 0x13A0)),                            # Cherokee capitals
    (LOOK_ALIKE, "Go " + _points(0xABA9, 0xAB70)),                            # Cherokee small letters
    (LOOK_ALIKE, "Go " + _points(0x2C9E, 0x2C94)),                            # Coptic
    (LOOK_ALIKE, "Go " + _points(0x15C5, 0x146D)),                            # Canadian syllabics
    (LOOK_ALIKE, "Go " + _points(0x2D54, 0x2D5D)),                            # Tifinagh
    (LOOK_ALIKE, "Chapter " + chr(0x2163)),                                   # Roman numeral characters
    (LOOK_ALIKE, "M" + chr(0x2170) + "x"),
    (LOOK_ALIKE, "P" + chr(0x251) + "y today"),                               # a Latin alpha
    (LOOK_ALIKE, "Bu" + chr(0x261)),                                          # a Latin script g
    (LOOK_ALIKE, chr(0xFB01) + "x"),                                          # an fi ligature
    (LOOK_ALIKE, "Ship " + chr(0x1D5C2) + "t"),                               # a mathematical sans-serif i
])
async def test_text_that_looks_like_other_text_is_refused_with_its_reason(client, composed, api, code, text_value):
    """#1423: two payloads that read the same must not differ in what is sent."""
    connection = await _connect(client)
    grant = await _grant(client, connection)
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/drafts", json={
        "capability_id": DRAFT, "grant_id": grant["grant_id"], "expected_connection_revision": connection["revision"],
        "expected_grant_revision": grant["revision"], "content": {"channel": "C1", "text": text_value},
        "request_key": "look-alike"}, headers=ORIGIN)
    assert response.status_code == 409 and response.json()["detail"]["code"] == code


async def test_the_payload_allowlist_keeps_ordinary_text_and_emoji(client, composed, api):
    connection = await _connect(client)
    grant = await _grant(client, connection)
    family = chr(0x1F468) + ZWJ + chr(0x1F469) + ZWJ + chr(0x1F467)
    accepted = {
        "family": "Team " + family,
        "heart": "Thanks " + chr(0x2764) + VS16,
        "heart-on-fire": chr(0x2764) + VS16 + ZWJ + chr(0x1F525),
        "thumbs-up": "Done " + chr(0x1F44D) + chr(0x1F3FD),
        "flag": "Paris " + chr(0x1F1EB) + chr(0x1F1F7),
        "lines": "Line one" + chr(10) + "Line two",
        "composed": "caf" + chr(0xE9) + " cr" + chr(0xE8) + "me br" + chr(0xFB) + "l" + chr(0xE9) + "e",
        "mark-with-no-composed-form": "x" + chr(0x301),
        "russian": "Привет, оплата в пятницу. А у нас всё хорошо.",
        "russian-and-english": "Обсудили API и demo, а с README всё ок.",
        "greek": "Καλημέρα, το σχέδιο είναι έτοιμο.",
        "units": "10kΩ, 5μm, Δx and 3π",
        "armenian": "Բարև, հանդիպումը ուրբաթ է։",
        "cherokee": "ᏣᎳᎩ ᎦᏬᏂᎯᏍᏗ",
        "information-sign": chr(0x2139) + " Note",
        "ordinals": "1º, 2ª, x² and ½",
        "japanese": "TシャツとLINEで送信",
        "punctuation": "Price: $5, 10% off! (Really?) " + chr(0x20AC) + "3 & co. -- \"quoted\" 'single' [x] {y} #team @nat",
    }
    for key, text_value in accepted.items():
        assert (await _draft(client, connection, grant, key=key, text=text_value))["status"] == "accepted", key


KEYCAP = chr(0x20E3)
DEFAULT_IGNORABLE_SAMPLES = (0x00AD, 0x061C, 0x200B, 0x200E, 0x202A, 0x2060, 0x2064, 0xFEFF, 0xFFF0, 0x1BCA0,
                             0x1D173, 0xE0001, 0xE0FFF)


@pytest.mark.parametrize("text_value", [
    "Ship it" + VS16, "Ship it" + VS15, "Order 12" + VS16 + " now", "7" + VS16,   # selectors after letters or digits
    "x" + VS16 + KEYCAP,                                                        # a keycap needs 0-9, # or *
    *("Ship" + chr(point) + "it" for point in (*DEFAULT_IGNORABLE_SAMPLES, 0x16FE4, 0x2D7F, 0x1D159)),
    ZWJ.join([chr(0x1F600)] * 8),                                               # a ZWJ sequence of eight parts
])
async def test_selectors_need_a_pictograph_and_ignorable_characters_are_refused(client, composed, api, text_value):
    """Review of #1411: no hidden bits in selectors after letters, nor in Default_Ignorable characters."""
    connection = await _connect(client)
    grant = await _grant(client, connection)
    response = await client.post(f"/api/connectors/connections/{connection['connection_id']}/drafts", json={
        "capability_id": DRAFT, "grant_id": grant["grant_id"], "expected_connection_revision": connection["revision"],
        "expected_grant_revision": grant["revision"], "content": {"channel": "C1", "text": text_value},
        "request_key": "selectors"}, headers=ORIGIN)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "connector_draft_invalid"


async def test_keycaps_and_seven_part_sequences_are_accepted(client, composed, api):
    connection = await _connect(client)
    grant = await _grant(client, connection)
    accepted = {"keycap-one": "Step 1" + VS16 + KEYCAP, "keycap-hash": "#" + VS16 + KEYCAP,
                "seven": ZWJ.join([chr(0x1F600)] * 7)}
    for key, text_value in accepted.items():
        assert (await _draft(client, connection, grant, key=key, text=text_value))["status"] == "accepted", key

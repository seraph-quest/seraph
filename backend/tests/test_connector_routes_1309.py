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


async def _connect(client) -> dict:
    start = await client.post("/api/connectors/test_connector/connect", json={"auth_method": "oauth"}, headers=ORIGIN)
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

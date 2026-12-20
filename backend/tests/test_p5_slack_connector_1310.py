"""#1310: Read-only Slack connector tests on a fake Slack API with sockets denied."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import MappingProxyType
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select

from src.connectors.evidence import EvidenceItem, validate_items
from src.connectors.manifest import ConnectorProviderEntry
from src.connectors.runtime import ConnectorRuntimeEntry
from src.connectors.sdk import ConnectorRefused, ConnectorRequest, ConnectorResponse, OAuthEndpoints
from src.connectors.slack_provider import (
    SLACK_MANIFEST_PATH,
    SlackConnectorProvider,
    _parse_slack_json,
    load_slack_manifest,
    slack_account_label,
    slack_oauth_endpoints,
)
from src.db.engine import get_session
from src.db.models import ConnectorEvidence
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

ORIGIN = {"Origin": "http://localhost:3001"}


class FakeSlackTransport:
    """In-memory fake Slack Web API implementing only OAuth, auth.test, conversations.*."""

    def __init__(self) -> None:
        self.calls: list[ConnectorRequest] = []
        self.team_id = "T_ACME"
        self.channels = [
            {"id": "C1", "name": "general", "is_im": False, "is_private": False},
            {"id": "C2", "name": "secret", "is_im": False, "is_private": True},
            {"id": "D1", "name": "", "is_im": True, "is_private": True},
        ]
        self.messages_by_channel: dict[str, list[dict[str, str]]] = {
            "C1": [
                {"ts": "1734567890.000100", "text": "Ship P5 today"},
                {"ts": "1734567891.000200", "text": "Check provenance"},
            ],
            "C2": [
                {"ts": "1734567892.000300", "text": "Must never be read"},
            ],
            "D1": [
                {"ts": "1734567893.000400", "text": "Private DM note"},
            ],
        }
        self.revoked = False

    async def __call__(self, request: ConnectorRequest) -> ConnectorResponse:
        self.calls.append(request)
        parts = urlsplit(request.url)
        query = parse_qs(parts.query)
        if parts.path == "/api/oauth.v2.access":
            return ConnectorResponse(
                status=200,
                body={
                    "ok": True,
                    "access_token": "xoxp-fake-slack-token",
                    "expires_in": 3600,
                    "team": {"id": self.team_id, "name": "Acme Workspace"},
                },
            )
        if parts.path == "/api/auth.revoke":
            self.revoked = True
            return ConnectorResponse(status=200, body={"ok": True, "revoked": True})
        if parts.path == "/api/auth.test":
            return ConnectorResponse(status=200, body={"ok": True, "team_id": self.team_id})
        if parts.path == "/api/conversations.list":
            return ConnectorResponse(
                status=200,
                body={"ok": True, "channels": self.channels, "response_metadata": {"next_cursor": ""}},
            )
        if parts.path == "/api/conversations.history":
            ch = query.get("channel", [""])[0]
            return ConnectorResponse(
                status=200,
                body={
                    "ok": True,
                    "messages": self.messages_by_channel.get(ch, []),
                    "response_metadata": {"next_cursor": ""},
                },
            )
        return ConnectorResponse(status=404, body={"ok": False, "error": "not_found"})


@pytest.fixture
def slack_api() -> FakeSlackTransport:
    return FakeSlackTransport()


@pytest.fixture
def composed_slack(tmp_path, monkeypatch, slack_api):
    from src.connectors.sdk import ConnectorBinding
    from src.runtime_plugins.composition import CONNECTORS_PLUGIN, EXTRA_PLUGIN_FILES
    from src.runtime_plugins.profiles import compose_profile, connector_row_id

    raw_bytes = SLACK_MANIFEST_PATH.read_bytes()
    binding = ConnectorBinding.from_bytes(raw_bytes, connector_id="slack")
    root = tmp_path.resolve() / "package"
    (root / "connectors").mkdir(parents=True)
    shutil.copyfile(SLACK_MANIFEST_PATH, root / "connectors/slack.json")

    monkeypatch.setattr(
        "src.connectors.manifest.CONNECTOR_PROVIDERS",
        MappingProxyType({"slack": ConnectorProviderEntry("connectors/slack.json", False)}),
    )
    monkeypatch.setitem(EXTRA_PLUGIN_FILES, CONNECTORS_PLUGIN, ("connectors/slack.json",))
    monkeypatch.setattr("src.runtime_plugins.composition.PACKAGE_ROOT", root)
    monkeypatch.setattr(
        "src.connectors.runtime.CONNECTOR_RUNTIMES",
        MappingProxyType(
            {
                "slack": ConnectorRuntimeEntry(
                    provider=lambda: SlackConnectorProvider(binding.manifest),
                    endpoints=lambda redirect_uri: OAuthEndpoints(
                        client_id="slack-test-client",
                        authorize_url="https://slack.com/oauth/v2/authorize",
                        token_url="https://slack.com/api/oauth.v2.access",
                        redirect_uri=redirect_uri,
                        revoke_url="https://slack.com/api/auth.revoke",
                    ),
                    transport=lambda: slack_api,
                    account_label=slack_account_label,
                )
            }
        ),
    )

    def boot(enabled: bool = True) -> None:
        profile = compose_profile(
            "local",
            deployment_environment="development",
            local_no_login=False,
            operator_patch=[{"id": connector_row_id("slack"), "value": enabled}],
            connector_pins={"slack": binding.digest},
        )
        monkeypatch.setattr("src.runtime_plugins.profiles._booted", profile)

    boot(enabled=True)
    return boot


def test_slack_manifest_valid_and_provenance_enforced():
    manifest = load_slack_manifest()
    assert manifest.connector_id == "slack"
    assert manifest.egress == ("slack.com",)
    cap = manifest.capability("slack.messages.read")
    assert cap is not None
    # Out-of-scope channel provenance rejected fail-closed
    bad_item = EvidenceItem(
        provenance={"workspace": "T_ACME", "channel": "C2", "ts": "1.0"},
        data_class="channel_message",
        text="leaked",
    )
    with pytest.raises(ConnectorRefused) as exc:
        validate_items(cap, [bad_item], {"channel": ["C1"], "how_far_back": 7})
    assert exc.value.code == "connector_read_result_invalid"


@pytest.mark.asyncio
async def test_slack_default_disabled_refuses_connect(client, composed_slack):
    composed_slack(enabled=False)
    resp = await client.post("/api/connectors/slack/connect", json={"auth_method": "slack_oauth"}, headers=ORIGIN)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "connector_provider_off"


@pytest.mark.asyncio
async def test_slack_selected_channels_provenance_idempotent_and_shredded(
    client,
    composed_slack,
    slack_api,
    fake_clock,
):
    now_ts = fake_clock.now().timestamp()
    slack_api.messages_by_channel = {
        "C1": [
            {"ts": f"{now_ts - 120:.6f}", "text": "Ship P5 today"},
            {"ts": f"{now_ts - 60:.6f}", "text": "Check provenance"},
        ],
        "C2": [
            {"ts": f"{now_ts - 50:.6f}", "text": "Must never be read"},
        ],
        "D1": [
            {"ts": f"{now_ts - 40:.6f}", "text": "Private DM note"},
        ],
    }

    # Connect via OAuth PKCE flow
    start = await client.post(
        "/api/connectors/slack/connect",
        json={"auth_method": "slack_oauth"},
        headers=ORIGIN,
    )
    assert start.status_code == 200, start.text
    state = parse_qs(urlsplit(start.json()["authorize_url"]).query)["state"][0]
    done = await client.post(
        "/api/connectors/callback",
        json={"state": state, "code": "fake-code-123"},
        headers=ORIGIN,
    )
    assert done.status_code == 200, done.text
    conn = done.json()["connection"]
    assert conn["account_label"] == "Acme Workspace"

    # Grant ONLY C1 and D1 (NOT C2)
    grant_resp = await client.post(
        f"/api/connectors/connections/{conn['connection_id']}/grants",
        json={
            "capability_id": "slack.messages.read",
            "expected_connection_revision": conn["revision"],
            "selectors": {"channel": ["C1", "D1"], "how_far_back": 7},
        },
        headers=ORIGIN,
    )
    assert grant_resp.status_code == 200, grant_resp.text
    grant = grant_resp.json()["grant"]

    # Attempt to read ungranted channel C2 -> refused before any Slack history call
    ungranted = await client.post(
        f"/api/connectors/connections/{conn['connection_id']}/reads",
        json={
            "capability_id": "slack.messages.read",
            "grant_id": grant["grant_id"],
            "expected_connection_revision": conn["revision"],
            "expected_grant_revision": grant["revision"],
            "selectors": {"channel": ["C2"], "how_far_back": 7},
            "request_key": "read-ungranted-c2",
        },
        headers=ORIGIN,
    )
    assert ungranted.status_code == 409
    assert not any("channel=C2" in c.url for c in slack_api.calls)

    # First authorized read of C1 and D1 -> stores 3 evidence rows
    read1 = await client.post(
        f"/api/connectors/connections/{conn['connection_id']}/reads",
        json={
            "capability_id": "slack.messages.read",
            "grant_id": grant["grant_id"],
            "expected_connection_revision": conn["revision"],
            "expected_grant_revision": grant["revision"],
            "selectors": {"channel": ["C1", "D1"], "how_far_back": 7},
            "request_key": "read-authorized-1",
        },
        headers=ORIGIN,
    )
    assert read1.status_code == 200, read1.text
    body1 = read1.json()
    assert len(body1["evidence_ids"]) == 3
    assert body1["deduped"] == 0

    # Verify stored provenance and data classes
    async with get_session() as db:
        rows = list((await db.execute(select(ConnectorEvidence))).scalars().all())
    assert len(rows) == 3
    classes = {r.data_class for r in rows}
    assert classes == {"channel_message", "direct_message"}
    provs = [json.loads(r.provenance_json) for r in rows]
    assert all(p["workspace"] == "T_ACME" and p["channel"] in {"C1", "D1"} and p["ts"] for p in provs)
    assert all("Ship P5" not in (r.body_cipher or "") for r in rows)

    # Second read with a NEW request_key is idempotent (0 new rows, 3 deduped)
    read2 = await client.post(
        f"/api/connectors/connections/{conn['connection_id']}/reads",
        json={
            "capability_id": "slack.messages.read",
            "grant_id": grant["grant_id"],
            "expected_connection_revision": conn["revision"],
            "expected_grant_revision": grant["revision"],
            "selectors": {"channel": ["C1", "D1"], "how_far_back": 7},
            "request_key": "read-authorized-2",
        },
        headers=ORIGIN,
    )
    assert read2.status_code == 200, read2.text
    body2 = read2.json()
    assert len(body2["evidence_ids"]) == 0
    assert body2["deduped"] == 3

    async with get_session() as db:
        count = (await db.execute(select(func.count()).select_from(ConnectorEvidence))).scalar_one()
    assert count == 3

    # Disconnect revokes token and crypto-shreds evidence ciphertext
    fake_clock.advance(10)
    disc = await client.post(
        f"/api/connectors/connections/{conn['connection_id']}/disconnect",
        json={"expected_revision": conn["revision"]},
        headers=ORIGIN,
    )
    assert disc.status_code == 200, disc.text
    assert slack_api.revoked is True

    async with get_session() as db:
        shredded = list((await db.execute(select(ConnectorEvidence))).scalars().all())
    assert all(r.body_cipher is None for r in shredded)


def test_slack_oauth_endpoints_and_error_parsing(monkeypatch):
    monkeypatch.setattr("config.settings.settings.slack_oauth_client_id", "")
    with pytest.raises(ConnectorRefused) as exc:
        slack_oauth_endpoints("http://127.0.0.1:8004/api/connectors/callback")
    assert exc.value.code == "connector_endpoint_invalid"

    monkeypatch.setattr("config.settings.settings.slack_oauth_client_id", "slack-prod-client")
    ep = slack_oauth_endpoints("http://127.0.0.1:8004/api/connectors/callback")
    assert ep.client_id == "slack-prod-client"
    assert ep.authorize_url == "https://slack.com/oauth/v2/authorize"

    for bad_resp in (
        ConnectorResponse(status=500, body={"ok": True}),
        ConnectorResponse(status=200, body={"ok": False, "error": "invalid_auth"}),
        ConnectorResponse(status=200, body="not-a-dict"),
    ):
        with pytest.raises(ConnectorRefused) as exc:
            _parse_slack_json(bad_resp)
        assert exc.value.code == "connector_provider_error"


def test_slack_provider_import_order_has_no_circular_import():
    backend_dir = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-c", "import src.connectors.slack_provider; import src.connectors.runtime"],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.asyncio
async def test_slack_channels_list_and_oldest_ts_cutoff(slack_api, fake_clock):
    from typing import Any, cast

    from src.connectors.runner import ReadContext, ReadRequest

    manifest = load_slack_manifest()
    provider = SlackConnectorProvider(manifest)
    slack_api.messages_by_channel["C1"] = [
        {"ts": "1000.000100", "text": "Too old"},
        {"ts": "nan", "text": "NaN timestamp must be skipped"},
        {"ts": "invalid", "text": "Non-numeric timestamp must be skipped"},
        {"ts": f"{fake_clock.now().timestamp() - 60:.6f}", "text": "Fresh message"},
    ]

    class _FakeCred:
        async def send(self, req: ConnectorRequest) -> ConnectorResponse:
            return await slack_api(req)

    # channels.list returns all channels in workspace
    list_ctx = ReadContext(
        connector_id="slack",
        capability_id="slack.channels.list",
        grant=cast(Any, None),
        selectors={},
        credential=cast(Any, _FakeCred()),
    )
    list_req = ReadRequest(
        connection_id="conn-1",
        capability_id="slack.channels.list",
        grant_id="grant-1",
        expected_connection_revision=1,
        expected_grant_revision=1,
        selectors={},
        request_key="list-1",
    )
    listed = await provider.read(list_ctx, list_req)
    assert len(listed.items) == 3

    # messages.read filters out messages older than how_far_back window
    read_ctx = ReadContext(
        connector_id="slack",
        capability_id="slack.messages.read",
        grant=cast(Any, None),
        selectors={"channel": ["C1"], "how_far_back": 7},
        credential=cast(Any, _FakeCred()),
    )
    read_req = ReadRequest(
        connection_id="conn-1",
        capability_id="slack.messages.read",
        grant_id="grant-1",
        expected_connection_revision=1,
        expected_grant_revision=1,
        selectors={"channel": ["C1"], "how_far_back": 7},
        request_key="read-1",
    )
    read_res = await provider.read(read_ctx, read_req)
    assert [item.text for item in read_res.items] == ["Fresh message"]

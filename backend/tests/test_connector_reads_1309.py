"""#1309 slice 3: read grants, the read runner admitted through ``admit_job``, and evidence.

Every provider is a fake. ``FakeAPI`` plays the OAuth server and the connector
API on the test manifest's hosts and counts every contact; ``FakeReader`` is
the provider's ``read``, paginating through the credential handle and pausing
on ``asyncio.Event`` gates, never a sleep. The network is denied and time
moves only on ``FakeClock``.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
from types import MappingProxyType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select, text, update

from src.connectors.connections import begin_connect, disconnect, finish_connect, status_key
from src.connectors.evidence import EvidenceItem, list_evidence, read_text
from src.connectors.grants import create_grant, list_grants, revoke_grant
from src.connectors.manifest import ConnectorProviderEntry, manifest_digest
from src.connectors.runner import ReadRequest, ReadResult, job_id_for, run_read
from src.connectors.sdk import ConnectorBinding, ConnectorRefused, ConnectorRequest, ConnectorResponse, OAuthEndpoints
from src.connectors.store import ConnectorOwner
from src.db.engine import get_session
from src.db.models import (AuditEvent, ConnectorConnection, ConnectorEvidence, ConnectorGrant, Secret,
                           WorkflowRunState)
from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
from src.vault.repository import vault_repository
from src.workflows.job_runtime import durable_job_repository
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

FIXTURE = Path(__file__).parent / "fixtures" / "connectors" / "test_connector.json"
OWNER = ConnectorOwner("principal-1309", "session-1309")
ENDPOINTS = OAuthEndpoints(client_id="seraph-test-client", authorize_url="https://auth.connector.test/oauth/authorize",
                           token_url="https://auth.connector.test/oauth/token",
                           redirect_uri="http://127.0.0.1:3001/connectors/callback",
                           revoke_url="https://auth.connector.test/oauth/revoke")
API = "https://api.connector.test/v1/messages"
READ = "test.messages.read"
LIST = "test.channels.list"
BINDING = ConnectorBinding.from_bytes(FIXTURE.read_bytes())


class FakeAPI:
    """The test connector's OAuth server and API; counts every contact."""

    def __init__(self) -> None:
        self.calls: list[ConnectorRequest] = []
        self.scope = "channels:read channels:history"
        self.issued = 0

    def count(self, path: str) -> int:
        return sum(1 for item in self.calls if urlsplit(item.url).path == path)

    async def __call__(self, request: ConnectorRequest) -> ConnectorResponse:
        self.calls.append(request)
        path = urlsplit(request.url).path
        if path == "/oauth/token":
            self.issued += 1
            return ConnectorResponse(200, {"access_token": f"access-{self.issued}-secretvalue",
                                           "refresh_token": f"refresh-{self.issued}-secret", "token_type": "Bearer",
                                           "scope": self.scope})
        if path == "/oauth/revoke":
            return ConnectorResponse(200)
        if path == "/v1/messages":
            query = parse_qs(urlsplit(request.url).query)
            page, channel = query["page"][0], query["channel"][0]
            return ConnectorResponse(200, {"messages": [
                {"ts": f"{page}.{index}", "text": f"message {page}.{index} in {channel}"} for index in (1, 2)]})
        if path == "/v1/channels":
            return ConnectorResponse(200, {"channels": ["C1", "C2"]})
        return ConnectorResponse(404)


class FakeReader:
    """The test connector's provider ``read``: one call per page through the credential handle."""

    connector_id = "test_connector"

    def __init__(self, *, pages: int = 2) -> None:
        self.pages = pages
        self.manifest_value = BINDING.manifest
        # page number -> gate awaited after that page was read (before the next call).
        self.after_page: dict[int, asyncio.Event] = {}
        # page number -> set once that page's every provider response has been returned to the reader.
        self.page_read: dict[int, asyncio.Event] = {}
        self.on_page = None
        self.raise_on_page: int | None = None
        self.items_override = None
        self.contexts = []

    def manifest(self):
        return self.manifest_value

    def reached(self, page: int) -> asyncio.Event:
        return self.page_read.setdefault(page, asyncio.Event())

    async def read(self, ctx, request):
        self.contexts.append(ctx)
        if ctx.capability_id == LIST:
            response = await ctx.credential.send(ConnectorRequest("GET", "https://api.connector.test/v1/channels"))
            return ReadResult(tuple(EvidenceItem({}, "channel_list", name) for name in response.body["channels"]))
        items = []
        for page in range(1, self.pages + 1):
            if self.raise_on_page == page:
                raise RuntimeError("provider exploded")
            for channel in ctx.selectors["channel"]:
                response = await ctx.credential.send(ConnectorRequest("GET", f"{API}?page={page}&channel={channel}"))
                items.extend(EvidenceItem({"workspace": "W1", "channel": channel, "ts": message["ts"]},
                                          "channel_message", message["text"])
                             for message in response.body["messages"])
            self.reached(page).set()
            if self.on_page is not None:
                await self.on_page(page)
            gate = self.after_page.get(page)
            if gate is not None:
                await gate.wait()
        if self.items_override is not None:
            return ReadResult(self.items_override)
        return ReadResult(tuple(items))


@pytest.fixture
def api() -> FakeAPI:
    return FakeAPI()


@pytest.fixture
def reader() -> FakeReader:
    return FakeReader()


@pytest.fixture
def package(tmp_path, monkeypatch):
    """The test connector composed and turned on, as the booted profile pins it."""
    from src.runtime_plugins.composition import CONNECTORS_PLUGIN, EXTRA_PLUGIN_FILES
    from src.runtime_plugins.profiles import compose_profile, connector_row_id
    root = tmp_path.resolve() / "package"
    (root / "connectors").mkdir(parents=True)
    shutil.copyfile(FIXTURE, root / "connectors/test_connector.json")
    monkeypatch.setattr("src.connectors.manifest.CONNECTOR_PROVIDERS", MappingProxyType(
        {"test_connector": ConnectorProviderEntry("connectors/test_connector.json", False)}))
    monkeypatch.setitem(EXTRA_PLUGIN_FILES, CONNECTORS_PLUGIN, ("connectors/test_connector.json",))
    monkeypatch.setattr("src.runtime_plugins.composition.PACKAGE_ROOT", root)

    def boot(enabled: bool = True) -> None:
        composed = compose_profile("local", deployment_environment="development", local_no_login=False,
                                   operator_patch=[{"id": connector_row_id("test_connector"), "value": enabled}],
                                   connector_pins={"test_connector": BINDING.digest})
        monkeypatch.setattr("src.runtime_plugins.profiles._booted", composed)

    boot()
    return SimpleNamespace(root=root, boot=boot)


def _close_seam(monkeypatch, reason="capability_owner_disabled"):
    monkeypatch.setattr(connectors_seam, "phase", "attached")
    monkeypatch.setattr(connectors_seam, "activation", None)
    monkeypatch.setattr(connectors_seam, "block", SeamBlock(connectors_seam.domain, connectors_seam.capability,
                                                            "disabled", reason))


async def _connect(api: FakeAPI) -> dict:
    start = await begin_connect(OWNER, BINDING, "oauth", ENDPOINTS)
    state = parse_qs(urlsplit(start.authorize_url).query)["state"][0]
    return await finish_connect(OWNER, BINDING, ENDPOINTS, state=state, code="code-abc", transport=api)


async def _grant(connection: dict, *, channels=("C1", "C2"), days=7, capability=READ) -> dict:
    selectors = {"channel": list(channels), "how_far_back": days} if capability == READ else {}
    return await create_grant(OWNER, BINDING, connection["connection_id"],
                              expected_connection_revision=connection["revision"], capability_id=capability,
                              selectors=selectors)


def _request(connection: dict, grant: dict, *, key="read-1", channels=("C1",), days=7, capability=READ,
             connection_revision=None, grant_revision=None) -> ReadRequest:
    selectors = {"channel": list(channels), "how_far_back": days} if capability == READ else {}
    return ReadRequest(connection_id=connection["connection_id"], capability_id=capability,
                       grant_id=grant["grant_id"],
                       expected_connection_revision=connection_revision or connection["revision"],
                       expected_grant_revision=grant_revision or grant["revision"], selectors=selectors,
                       request_key=key)


async def _read(api, reader, request) -> object:
    return await run_read(OWNER, "test_connector", request, provider=reader, transport=api, endpoints=ENDPOINTS)


async def _counts() -> dict[str, int]:
    """Row counts a refusal must leave unchanged: jobs, leases, intents (effects), evidence and the rest."""
    async with get_session() as db:
        result = {}
        for name in ("workflow_run_states", "sessions", "connector_evidence", "connector_grants",
                     "connector_connections", "secrets", "audit_events"):
            result[name] = (await db.execute(text(f"SELECT count(*) FROM {name}"))).scalar_one()
        result["leases"] = (await db.execute(select(func.count()).select_from(WorkflowRunState).where(
            WorkflowRunState.lease_owner.is_not(None)))).scalar_one()
        effects = (await db.execute(select(WorkflowRunState.effect_receipts_json))).scalars().all()
        result["intents"] = sum(len(json.loads(item or "[]")) for item in effects)
        return result


async def _evidence_rows() -> list[ConnectorEvidence]:
    async with get_session() as db:
        rows = (await db.execute(select(ConnectorEvidence).order_by(ConnectorEvidence.created_at))).scalars().all()
        for row in rows:
            db.expunge(row)
        return rows


async def _vault_access_events() -> int:
    async with get_session() as db:
        rows = (await db.execute(select(AuditEvent).where(AuditEvent.tool_name == "vault:secrets",
                                                          AuditEvent.event_type == "integration_succeeded"))
                ).scalars().all()
        # Credential reads only (operation get); the evidence data key's creation is a separate store event.
        return sum(1 for row in rows if "in_transaction" in (row.details_json or "")
                   and json.loads(row.details_json).get("operation") == "get")


async def _job(job_id: str) -> dict:
    return await durable_job_repository.get_job(job_id)


# ------------------------------------------------------------------ the tables

async def test_init_db_adds_the_grant_and_evidence_tables_to_an_existing_workspace(db):
    from src.db.engine import init_db
    async with get_session() as session:
        await session.execute(text("DROP TABLE connector_grants"))
        await session.execute(text("DROP TABLE connector_evidence"))
    await init_db()
    async with get_session() as session:
        grants = {row[1] for row in (await session.execute(text("PRAGMA table_info(connector_grants)")))}
        evidence = {row[1] for row in (await session.execute(text("PRAGMA table_info(connector_evidence)")))}
    assert {"connection_id", "connection_revision", "capability_id", "selectors_json", "model_egress_allowed",
            "state", "revision"} <= grants
    assert not {"expires_at", "expiry", "ttl"} & grants  # a grant has no expiry
    assert {"provenance_json", "dedupe_digest", "content_digest", "body_cipher", "purged_at", "job_id"} <= evidence
    assert "text" not in evidence


# ------------------------------------------------------------------ grants

async def test_a_grant_names_a_read_capability_and_every_selector_it_declares(db, api):
    connection = await _connect(api)
    grant = await _grant(connection)
    assert grant["selectors"] == {"channel": ["C1", "C2"], "how_far_back": 7}
    assert (grant["state"], grant["revision"], grant["connection_revision"]) == ("active", 1, 2)
    assert grant["data_classes"] == ["channel_message"] and grant["model_egress_allowed"] is False
    cases = [("test.message.post", {}, "connector_capability_not_readable"),
             (READ, {"channel": ["C1"]}, "connector_selectors_invalid"),  # a grant can never mean "all"
             (READ, {"channel": ["C1"], "how_far_back": 7, "label": ["x"]}, "connector_selectors_invalid"),
             (READ, {"channel": [], "how_far_back": 7}, "connector_selectors_invalid"),
             (READ, {"channel": ["C1", "C1"], "how_far_back": 7}, "connector_selectors_invalid"),
             (READ, {"channel": ["C1"], "how_far_back": 0}, "connector_selectors_invalid"),
             (READ, {"channel": ["C\n1"], "how_far_back": 7}, "connector_selectors_invalid")]
    for capability, selectors, code in cases:
        with pytest.raises(ConnectorRefused) as caught:
            await create_grant(OWNER, BINDING, connection["connection_id"], expected_connection_revision=2,
                               capability_id=capability, selectors=selectors)
        assert caught.value.code == code, (capability, selectors)
    with pytest.raises(ConnectorRefused) as caught:
        await create_grant(OWNER, BINDING, connection["connection_id"], expected_connection_revision=1,
                           capability_id=READ, selectors={"channel": ["C1"], "how_far_back": 7})
    assert caught.value.code == "connector_connection_changed"
    assert len(await list_grants(OWNER, connection["connection_id"])) == 1
    assert api.count("/v1/messages") == 0  # granting contacts nothing


async def test_a_grant_needs_the_scope_the_provider_actually_granted(db, api):
    api.scope = "channels:read"
    connection = await _connect(api)
    with pytest.raises(ConnectorRefused) as caught:
        await _grant(connection)
    assert caught.value.code == "connector_scope_not_granted"
    assert (await _grant(connection, capability=LIST))["state"] == "active"


async def test_revoking_a_grant_is_audited_and_idempotent(db, api):
    connection = await _connect(api)
    grant = await _grant(connection)
    with pytest.raises(ConnectorRefused) as caught:
        await revoke_grant(OWNER, grant["grant_id"], expected_revision=2)
    assert caught.value.code == "connector_grant_changed"
    with pytest.raises(ConnectorRefused):
        await revoke_grant(ConnectorOwner("other", "s"), grant["grant_id"], expected_revision=1)
    revoked = await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    assert (revoked["state"], revoked["revision"]) == ("revoked", 2)
    assert (await revoke_grant(OWNER, grant["grant_id"], expected_revision=2))["revision"] == 2
    async with get_session() as session:
        events = (await session.execute(select(AuditEvent.event_type).where(
            AuditEvent.tool_name == "connector_sdk"))).scalars().all()
    assert events.count("connector_grant_created") == 1 and events.count("connector_grant_revoked") == 1


# ------------------------------------------------------------------ the read runner

async def test_an_admitted_read_stores_evidence_with_provenance_and_encrypted_text(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    outcome = await _read(api, reader, _request(connection, grant, channels=("C1", "C2")))
    assert outcome.status == "succeeded" and len(outcome.evidence_ids) == 8 and outcome.deduped == 0
    assert api.count("/v1/messages") == 4  # 2 pages x 2 channels
    rows = await _evidence_rows()
    assert {row.evidence_id for row in rows} == set(outcome.evidence_ids)
    first = next(row for row in rows if json.loads(row.provenance_json) == {"workspace": "W1", "channel": "C1",
                                                                            "ts": "1.1"})
    assert (first.connector_id, first.capability_id, first.grant_id, first.job_id, first.data_class) == (
        "test_connector", READ, grant["grant_id"], outcome.job_id, "channel_message")
    assert "message 1.1" not in first.body_cipher
    assert await read_text(OWNER.principal_id, first.evidence_id) == "message 1.1 in C1"
    assert await read_text("someone-else", first.evidence_id) is None
    job = await _job(outcome.job_id)
    assert (job["status"], job["job_kind"]) == ("succeeded", "connector_read_v1")
    ctx = reader.contexts[0]
    assert ctx.grant.grant_id == grant["grant_id"] and ctx.selectors == {"channel": ["C1", "C2"], "how_far_back": 7}
    assert "secretvalue" not in repr(ctx) and "connector/" not in repr(ctx)
    assert "message 1." not in json.dumps(job, default=str)  # no evidence text in the job ledger


async def test_one_vault_access_event_per_read_job_not_per_page(db, api, package):
    """S2 review decision: the handle records its access-token read once per admitted read job."""
    connection = await _connect(api)
    grant = await _grant(connection)
    before = await _vault_access_events()
    await _read(api, FakeReader(pages=3), _request(connection, grant, channels=("C1", "C2")))
    assert api.count("/v1/messages") == 6
    assert await _vault_access_events() == before + 1
    await _read(api, FakeReader(pages=1), _request(connection, grant, key="read-2"))
    assert await _vault_access_events() == before + 2


async def test_rereading_the_same_items_adds_no_evidence_rows(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    first = await _read(api, reader, _request(connection, grant))
    count = len(await _evidence_rows())
    again = await _read(api, reader, _request(connection, grant, key="read-2"))
    assert again.status == "succeeded" and again.evidence_ids == () and again.deduped == len(first.evidence_ids)
    assert len(await _evidence_rows()) == count
    wider = await _read(api, reader, _request(connection, grant, key="read-3", channels=("C1", "C2")))
    assert len(wider.evidence_ids) == 4 and wider.deduped == 4
    assert len(await _evidence_rows()) == count + 4


async def test_an_exact_replay_answers_from_the_ledger_without_contact(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    first = await _read(api, reader, _request(connection, grant))
    calls, before = len(api.calls), await _counts()
    replay = await _read(api, reader, _request(connection, grant))
    assert (replay.job_id, replay.status, replay.replayed) == (first.job_id, "succeeded", True)
    assert len(api.calls) == calls and await _counts() == before
    with pytest.raises(ConnectorRefused) as caught:  # the same key bound to other input
        await _read(api, reader, _request(connection, grant, channels=("C2",)))
    assert caught.value.code == "connector_read_key_conflict" and len(api.calls) == calls


async def test_a_capability_without_evidence_returns_its_items_and_stores_none(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection, capability=LIST)
    outcome = await _read(api, reader, _request(connection, grant, capability=LIST))
    assert [item.text for item in outcome.items] == ["C1", "C2"] and outcome.evidence_ids == ()
    assert await _evidence_rows() == []


async def test_a_grant_has_no_expiry(db, api, reader, package, fake_clock):
    connection = await _connect(api)
    grant = await _grant(connection)
    fake_clock.advance(10 * 365 * 86400)
    assert (await _read(api, reader, _request(connection, grant))).status == "succeeded"


async def test_a_slow_read_that_makes_progress_keeps_its_job_lease(db, api, package, fake_clock):
    """The runner renews the job runtime's lease before every call; it adds no deadline of its own."""
    from src.connectors.runner import JOB_LEASE_SECONDS
    connection = await _connect(api)
    grant = await _grant(connection)
    reader = FakeReader(pages=4)

    async def slow(_page):
        fake_clock.advance(JOB_LEASE_SECONDS - 10)
    reader.on_page = slow
    outcome = await _read(api, reader, _request(connection, grant))
    assert outcome.status == "succeeded" and api.count("/v1/messages") == 4


# ------------------------------------------------------------------ refusals consume nothing

async def _refusal_setup(case, api, package, monkeypatch):
    connection = await _connect(api)
    grant = await _grant(connection)
    reader = FakeReader()
    request = _request(connection, grant)
    if case == "seam_closed":
        _close_seam(monkeypatch)
    elif case == "provider_off":
        package.boot(enabled=False)
    elif case == "manifest_file_changed":
        path = package.root / "connectors/test_connector.json"
        path.write_bytes(path.read_bytes().replace(b'"Test Connector"', b'"Test Connector 2"'))
    elif case == "provider_manifest_changed":
        reader.manifest_value = ConnectorBinding.from_bytes(
            FIXTURE.read_bytes().replace(b'"Test Connector"', b'"Other"')).manifest
    elif case == "connection_revoked":
        await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                         endpoints=ENDPOINTS)
    elif case == "grant_revoked":
        await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    elif case == "selector_outside_grant":
        request = _request(connection, grant, channels=("C3",))
    elif case == "how_far_back_outside_grant":
        request = _request(connection, grant, days=30)
    elif case == "stale_connection_revision":
        request = _request(connection, grant, connection_revision=1)
    elif case == "stale_grant_revision":
        request = _request(connection, grant, grant_revision=2)
    elif case == "grant_of_another_capability":
        other = await _grant(connection, capability=LIST)
        request = _request(connection, other)
    elif case == "connection_needs_reconnect":
        async with get_session() as session:
            await session.execute(update(ConnectorConnection).values(state="needs_reconnect", revision=3))
    return reader, request


REFUSALS = {
    "seam_closed": UNAVAILABLE_CODE,
    "provider_off": "connector_provider_off",
    "manifest_file_changed": "connector_manifest_changed",
    "provider_manifest_changed": "connector_manifest_changed",
    "connection_revoked": "connector_credential_revoked",
    "connection_needs_reconnect": "connector_needs_reconnect",
    "grant_revoked": "connector_grant_revoked",
    "selector_outside_grant": "connector_selectors_outside_grant",
    "how_far_back_outside_grant": "connector_selectors_outside_grant",
    "stale_connection_revision": "connector_connection_changed",
    "stale_grant_revision": "connector_grant_changed",
    "grant_of_another_capability": "connector_grant_capability_mismatch",
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
async def test_every_refusal_leaves_row_counts_unchanged_and_makes_zero_contacts(case, db, api, package, monkeypatch):
    from src.scheduler import job_status
    reader, request = await _refusal_setup(case, api, package, monkeypatch)
    before, calls = await _counts(), len(api.calls)
    with pytest.raises(ConnectorRefused) as caught:
        await _read(api, reader, request)
    assert caught.value.code == REFUSALS[case]
    after = await _counts()
    recorded = await job_status.status_row(status_key("test_connector"))
    if case == "seam_closed":
        # The refusal is recorded (one status row and its Activity entry); nothing else moved.
        assert (recorded["state"], recorded["reason"], recorded["source"]) == (
            "blocked", UNAVAILABLE_CODE, "capability_seam")
        assert after["audit_events"] - before["audit_events"] <= 1
        before.pop("audit_events"), after.pop("audit_events")
    else:
        assert recorded is None
    assert after == before
    assert len(api.calls) == calls and reader.contexts == []
    assert await _job(job_id_for(OWNER, request)) is None


async def test_the_seam_is_the_last_admission_step(db, api, package, monkeypatch):
    """Authority refusals are decided before the seam: a revoked grant under a closed seam names the grant."""
    from src.scheduler import job_status
    connection = await _connect(api)
    grant = await _grant(connection)
    await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    _close_seam(monkeypatch)
    with pytest.raises(ConnectorRefused) as caught:
        await _read(api, FakeReader(), _request(connection, grant))
    assert caught.value.code == "connector_grant_revoked"
    assert await job_status.status_row(status_key("test_connector")) is None


async def test_the_seam_is_decided_inside_the_admitting_writer_transaction(db, api, package, monkeypatch):
    """The seam is asked from inside admit_job's check, whose transaction holds the writer lock until the insert."""
    from sqlalchemy.exc import OperationalError
    from src.db.engine import bound_lock_wait
    connection = await _connect(api)
    grant = await _grant(connection)
    inside = {"check": False}
    asked: list[bool] = []
    probed: list[str] = []
    real = connectors_seam.evaluate

    def evaluate():
        asked.append(inside["check"])
        return real()

    async def try_disconnect_commit() -> str:
        try:
            async with get_session() as writer:
                await bound_lock_wait(writer, 0)
                await writer.execute(text("BEGIN IMMEDIATE"))
                await writer.execute(update(ConnectorConnection).values(state="revoking", revision=3))
            return "committed"
        except OperationalError as exc:
            return "locked" if "locked" in str(exc) else "other"

    monkeypatch.setattr(connectors_seam, "evaluate", evaluate)
    from src.workflows import job_runtime
    real_admit = job_runtime.DurableJobRepository.admit_job

    async def admit(self, spec, *, admission_authority_check=None, **kwargs):
        async def check(db, run):
            inside["check"] = True
            try:
                await admission_authority_check(db, run)
            finally:
                inside["check"] = False
            # Still inside the admitting transaction: a concurrent Disconnect cannot commit.
            probed.append(await try_disconnect_commit())
        return await real_admit(self, spec, admission_authority_check=check, **kwargs)

    monkeypatch.setattr(job_runtime.DurableJobRepository, "admit_job", admit)
    outcome = await _read(api, FakeReader(), _request(connection, grant))
    assert asked == [True] and probed == ["locked"] and outcome.status == "succeeded"
    async with get_session() as session:
        assert (await session.execute(select(ConnectorConnection.state))).scalar_one() == "ready"


async def test_past_its_admitting_commit_a_read_runs_to_its_end_when_the_seam_closes(db, api, package,
                                                                                    monkeypatch):
    connection = await _connect(api)
    grant = await _grant(connection)
    reader = FakeReader()

    async def close(page):
        if page == 1:
            _close_seam(monkeypatch)
    reader.on_page = close
    outcome = await _read(api, reader, _request(connection, grant))
    assert outcome.status == "succeeded" and api.count("/v1/messages") == 2 and len(outcome.evidence_ids) == 4


# ------------------------------------------------------------------ revocation races

async def _gated_read(api, reader, request, page=1):
    """Start a read and return once page ``page`` was fully read; the reader then waits on ``gate``."""
    gate = asyncio.Event()
    reader.after_page[page] = gate
    reached = reader.reached(page)
    task = asyncio.create_task(_read(api, reader, request))
    await reached.wait()
    return task, gate


async def test_a_grant_revoked_between_pages_stops_the_next_page(db, api, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    task, gate = await _gated_read(api, FakeReader(pages=3), _request(connection, grant))
    await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_grant_revoked"
    assert api.count("/v1/messages") == 1 and await _evidence_rows() == []
    job = await _job(job_id_for(OWNER, _request(connection, grant)))
    assert (job["status"], job["failure_reason"]) == ("failed", "connector_grant_revoked")


async def test_disconnect_between_pages_stops_the_next_page_and_stores_nothing(db, api, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    task, gate = await _gated_read(api, FakeReader(pages=3), _request(connection, grant))
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                     endpoints=ENDPOINTS)
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_credential_revoked"
    assert api.count("/v1/messages") == 1 and await _evidence_rows() == []


@pytest.mark.parametrize("change", ["disconnect", "grant_revoke"])
async def test_a_change_after_the_last_page_drops_the_result_at_adoption(change, db, api, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    reader = FakeReader(pages=2)
    task, gate = await _gated_read(api, reader, _request(connection, grant), page=2)
    if change == "disconnect":
        await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                         endpoints=ENDPOINTS)
        code = "connector_credential_revoked"
    else:
        await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
        code = "connector_grant_revoked"
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == code
    assert api.count("/v1/messages") == 2 and await _evidence_rows() == []
    job = await _job(job_id_for(OWNER, _request(connection, grant)))
    assert (job["status"], job["failure_reason"]) == ("failed", code)
    assert not any(item.get("receipt_kind") == "readback" for item in job["effects"])


# ------------------------------------------------------------------ failures

async def test_a_provider_fault_fails_the_job_and_adopts_nothing(db, api, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    reader = FakeReader(pages=3)
    reader.raise_on_page = 2
    with pytest.raises(ConnectorRefused) as caught:
        await _read(api, reader, _request(connection, grant))
    assert caught.value.code == "connector_read_failed" and await _evidence_rows() == []
    job = await _job(job_id_for(OWNER, _request(connection, grant)))
    assert (job["status"], job["failure_reason"], job["lease"]["owner"] if job.get("lease") else None) == (
        "failed", "connector_read_failed", None)


@pytest.mark.parametrize("items", [
    (EvidenceItem({"workspace": "W1", "channel": "C1"}, "channel_message", "x"),),
    (EvidenceItem({"workspace": "W1", "channel": "C1", "ts": "1", "extra": "y"}, "channel_message", "x"),),
    (EvidenceItem({"workspace": "W1", "channel": "C1", "ts": "1"}, "channel_list", "x"),),
    (EvidenceItem({"workspace": "W1", "channel": "C1", "ts": ""}, "channel_message", "x"),),
    ("not an item",),
])
async def test_items_that_do_not_match_the_manifest_are_refused(items, db, api, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    reader = FakeReader(pages=1)
    reader.items_override = items
    with pytest.raises(ConnectorRefused) as caught:
        await _read(api, reader, _request(connection, grant))
    assert caught.value.code == "connector_read_result_invalid" and await _evidence_rows() == []


# ------------------------------------------------------------------ Disconnect purges evidence text

async def test_disconnect_purges_evidence_text_and_keeps_provenance(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    other = await _connect(api)
    other_grant = await _grant(other)
    await _read(api, reader, _request(connection, grant))
    kept = await _read(api, FakeReader(), _request(other, other_grant, key="other"))
    before = {row.evidence_id: row for row in await _evidence_rows()}
    receipt = await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                               endpoints=ENDPOINTS)
    assert receipt.state == "revoked"
    after = {row.evidence_id: row for row in await _evidence_rows()}
    assert set(after) == set(before)  # rows stay
    for evidence_id, row in after.items():
        if row.connection_id == connection["connection_id"]:
            assert row.body_cipher is None and row.purged_at is not None
            assert (row.provenance_json, row.dedupe_digest, row.content_digest) == (
                before[evidence_id].provenance_json, before[evidence_id].dedupe_digest,
                before[evidence_id].content_digest)
            assert await read_text(OWNER.principal_id, evidence_id) is None
        else:
            assert row.body_cipher is not None and row.evidence_id in kept.evidence_ids
    listed = await list_evidence(OWNER.principal_id, connection["connection_id"])
    assert listed and all(item["purged"] and not item["text_held"] for item in listed)
    assert "message 1." not in json.dumps(listed)
    grants = await list_grants(OWNER, connection["connection_id"])
    assert [item["state"] for item in grants] == ["revoked"]
    assert [item["state"] for item in await list_grants(OWNER, other["connection_id"])] == ["active"]
    async with get_session() as session:
        details = {row.event_type: json.loads(row.details_json) for row in (await session.execute(
            select(AuditEvent).where(AuditEvent.tool_name == "connector_sdk"))).scalars().all()
            if json.loads(row.details_json).get("connection_id") == connection["connection_id"]}
    assert details["connector_connection_revoked"]["grants_revoked"] == 1
    assert details["connector_connection_revoke_completed"]["evidence_purged"] == 4


async def test_an_interrupted_disconnect_purges_the_text_when_resumed(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    await _read(api, reader, _request(connection, grant))
    async with get_session() as session:  # step 1 committed, then the process stopped
        await session.execute(update(ConnectorConnection).values(state="revoking", revision=3))
    assert all(row.body_cipher is not None for row in await _evidence_rows())
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=0, transport=api,
                     endpoints=ENDPOINTS)
    assert all(row.body_cipher is None for row in await _evidence_rows())


async def test_evidence_of_a_revoked_connection_cannot_be_read_again_with_its_grant(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    await _read(api, reader, _request(connection, grant))
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                     endpoints=ENDPOINTS)
    calls = len(api.calls)
    with pytest.raises(ConnectorRefused):
        await _read(api, reader, _request(connection, grant, key="after"))
    assert len(api.calls) == calls
    async with get_session() as session:
        assert (await session.execute(select(func.count()).select_from(Secret))).scalar_one() == 0
        assert (await session.execute(select(ConnectorGrant.state))).scalars().all() == ["revoked"]


# ------------------------------------------------------------------ review of #1405: fence, not wall clock (B1)

@pytest.mark.parametrize("slow_page", [1, 2, 3])
async def test_a_page_slower_than_the_lease_never_drops_the_result(slow_page, db, api, package, fake_clock):
    """Validity is the owner + fencing token: an expired lease alone is re-taken, never a refusal."""
    from src.connectors.runner import JOB_LEASE_SECONDS
    connection = await _connect(api)
    grant = await _grant(connection)
    reader = FakeReader(pages=3)

    async def slow(page):
        if page == slow_page:
            fake_clock.advance(JOB_LEASE_SECONDS * 10)
    reader.on_page = slow
    request = _request(connection, grant)
    outcome = await _read(api, reader, request)
    assert outcome.status == "succeeded" and len(outcome.evidence_ids) == 6
    assert (await _job(outcome.job_id))["status"] == "succeeded"
    replay = await _read(api, FakeReader(pages=3), request)
    assert (replay.status, replay.replayed) == ("succeeded", True)


async def _take_over_by_recovery(fake_clock) -> None:
    from src.connectors.runner import JOB_LEASE_SECONDS
    fake_clock.advance(JOB_LEASE_SECONDS + 1)
    recovered = await durable_job_repository.recover_stale_jobs()
    assert len(recovered) == 1


@pytest.mark.parametrize("after_page", [1, 2])
async def test_a_takeover_by_boot_recovery_stops_the_reader(after_page, db, api, package, fake_clock):
    connection = await _connect(api)
    grant = await _grant(connection)
    request = _request(connection, grant)
    reader = FakeReader(pages=2)
    task, gate = await _gated_read(api, reader, request, page=after_page)
    calls = api.count("/v1/messages")
    assert calls == after_page
    await _take_over_by_recovery(fake_clock)
    settled = await _job(job_id_for(OWNER, request))
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_read_lease_lost"
    assert api.count("/v1/messages") == calls and await _evidence_rows() == []
    job = await _job(job_id_for(OWNER, request))
    assert job["status"] == settled["status"] != "running"  # the taker settled it; this owner wrote nothing
    assert job["revision"] == settled["revision"]


async def test_a_takeover_by_another_owner_stops_the_reader(db, api, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    request = _request(connection, grant)
    task, gate = await _gated_read(api, FakeReader(pages=3), request)
    job_id = job_id_for(OWNER, request)
    async with get_session() as session:  # what another claim leaves: a new owner and a new fence
        await session.execute(update(WorkflowRunState).where(WorkflowRunState.run_identity == job_id).values(
            lease_owner="someone-else", fencing_token=WorkflowRunState.fencing_token + 1))
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_read_lease_lost"
    assert api.count("/v1/messages") == 1 and await _evidence_rows() == []
    job = await _job(job_id)
    assert job["status"] == "running" and job["lease"]["owner"] == "someone-else"  # untouched by the loser


async def test_fenced_lease_renewal_is_only_for_its_job_kinds(db):
    from src.workflows.job_runtime import (DurableJobIdentity, DurableJobLeaseError, DurableJobSpec)
    spec = DurableJobSpec(identity=DurableJobIdentity(job_id="other-kind-1", owner_kind="user",
                                                      owner_principal_id="p", job_kind="some_other_kind",
                                                      capability_version="1", idempotency_scope="s",
                                                      idempotency_key="k"), session_id="session-x",
                          declared_authority={"owner_kind": "user", "principal": "p", "session_id": "session-x"})
    admitted = await durable_job_repository.admit_job(spec)
    queued = await durable_job_repository.queue_job("other-kind-1", expected_revision=admitted["revision"])
    claimed = await durable_job_repository.claim_job("other-kind-1", owner="o", lease_seconds=60,
                                                     expected_revision=queued["revision"])
    with pytest.raises(DurableJobLeaseError):
        await durable_job_repository.renew_fenced_lease("other-kind-1", owner="o",
                                                        fencing_token=claimed["lease"]["fencing_token"],
                                                        lease_seconds=60)


# ------------------------------------------------------------------ review of #1405: items inside the grant (B2)

@pytest.mark.parametrize("channel", ["C9-not-granted", "C2"])
async def test_an_item_outside_the_admitted_selectors_refuses_the_whole_result(channel, db, api, package):
    """C9 is outside the grant; C2 is in the grant but outside this read's narrower request."""
    connection = await _connect(api)
    grant = await _grant(connection, channels=("C1", "C2"))
    reader = FakeReader(pages=1)
    reader.items_override = (
        EvidenceItem({"workspace": "W1", "channel": "C1", "ts": "1.1"}, "channel_message", "fine"),
        EvidenceItem({"workspace": "W1", "channel": channel, "ts": "1.2"}, "channel_message", "not granted"))
    request = _request(connection, grant, channels=("C1",))
    with pytest.raises(ConnectorRefused) as caught:
        await _read(api, reader, request)
    assert caught.value.code == "connector_read_result_invalid" and await _evidence_rows() == []
    assert (await _job(job_id_for(OWNER, request)))["status"] == "failed"


# ------------------------------------------------------------------ review of #1405: keyed digests, crypto-shred (S2, S3)

async def test_content_digests_are_keyed_per_connection_and_shredded_with_the_data_key(db, api, package):
    import hashlib
    from cryptography.fernet import Fernet, InvalidToken
    from src.vault import decrypt
    first, second = await _connect(api), await _connect(api)
    for index, connection in enumerate((first, second)):
        grant = await _grant(connection)
        await _read(api, FakeReader(pages=1), _request(connection, grant, key=f"k{index}"))
    rows = await _evidence_rows()
    by_connection = {}
    for row in rows:
        by_connection.setdefault(row.connection_id, {})[json.loads(row.provenance_json)["ts"]] = row
    a, b = by_connection[first["connection_id"]]["1.1"], by_connection[second["connection_id"]]["1.1"]
    assert a.content_digest != hashlib.sha256(b"message 1.1 in C1").hexdigest()
    assert a.content_digest != b.content_digest  # same text, different connection keys
    cipher = a.body_cipher
    prefix = f"connector/test_connector/{first['connection_id']}"
    async with get_session() as session:
        keys = set((await session.execute(select(Secret.key))).scalars().all())
    assert f"{prefix}/evidence_key" in keys
    with pytest.raises(Exception):
        decrypt(cipher)  # not the vault master cipher
    await disconnect(OWNER, BINDING, first["connection_id"], expected_revision=2, transport=api, endpoints=ENDPOINTS)
    async with get_session() as session:
        keys = set((await session.execute(select(Secret.key))).scalars().all())
    assert not any(key.startswith(prefix) for key in keys)  # the data key is gone: old ciphertext is unreadable
    assert f"connector/test_connector/{second['connection_id']}/evidence_key" in keys
    with pytest.raises(InvalidToken):
        Fernet(Fernet.generate_key()).decrypt(cipher.encode())
    assert await read_text(OWNER.principal_id, b.evidence_id) == "message 1.1 in C1"


async def test_an_interrupted_disconnect_after_the_key_delete_leaves_the_text_unreadable(db, api, reader, package):
    connection = await _connect(api)
    grant = await _grant(connection)
    await _read(api, reader, _request(connection, grant))
    prefix = f"connector/test_connector/{connection['connection_id']}"
    # Steps 1 and 2 ran, then the process stopped before the purge.
    async with get_session() as session:
        await session.execute(update(ConnectorConnection).values(state="revoking", revision=3))
    await vault_repository.delete(f"{prefix}/evidence_key", owner_principal_id=OWNER.principal_id)
    rows = await _evidence_rows()
    assert all(row.body_cipher is not None for row in rows)
    assert [await read_text(OWNER.principal_id, row.evidence_id) for row in rows] == [None] * len(rows)


# ------------------------------------------------------------------ review of #1405: always terminal (S4)

async def test_an_unexpected_fault_at_adoption_still_ends_the_job(db, api, reader, package, monkeypatch):
    connection = await _connect(api)
    grant = await _grant(connection)

    async def explode(*_args, **_kwargs):
        raise RuntimeError("disk full")
    monkeypatch.setattr("src.connectors.runner.store_in", explode)
    request = _request(connection, grant)
    with pytest.raises(ConnectorRefused) as caught:
        await _read(api, reader, request)
    assert caught.value.code == "connector_read_failed" and await _evidence_rows() == []
    job = await _job(job_id_for(OWNER, request))
    assert (job["status"], job["failure_reason"]) == ("failed", "connector_read_failed")

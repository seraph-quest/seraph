"""#1309 slice 4: local drafts, exact approval, the send-once intent, the send and its readback.

Every provider is a fake. ``FakeAPI`` plays the OAuth server and the connector
API on the test manifest's hosts and counts every contact; ``FakeSender`` is
the provider's ``draft``, ``send`` and readback ``read``. Races are staged on
``asyncio.Event`` gates that fire at one exact step (the provider is about to
ask for its one contact, or the request is in flight), never a sleep. The
network is denied and time moves only on ``FakeClock``.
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

from src.approval.repository import approval_repository
from src.connectors.connections import begin_connect, disconnect, finish_connect, status_key
from src.connectors.grants import create_grant, revoke_grant
from src.connectors.manifest import ConnectorProviderEntry
from src.connectors.runner import ReadRequest, ReadResult, job_id_for as read_job_id_for, run_read
from src.connectors.sdk import ConnectorBinding, ConnectorRefused, ConnectorRequest, ConnectorResponse, OAuthEndpoints
from src.connectors.sender import (APPROVAL_TOOL, Draft, DraftRequest, SendReceipt, approval_id_for, create_draft,
                                   discard_draft, draft_payload, effect_id_for, job_id_for, payload_digest, readback_send,
                                   send_draft)
from src.connectors.store import ConnectorOwner
from src.db.engine import get_session
from src.db.models import ApprovalRequest, ConnectorConnection, WorkflowRunState
from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
from src.workflows.job_runtime import DurableJobError, durable_job_repository
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

FIXTURE = Path(__file__).parent / "fixtures" / "connectors" / "test_connector.json"
OWNER = ConnectorOwner("principal-1309", "session-1309")
ENDPOINTS = OAuthEndpoints(client_id="seraph-test-client", authorize_url="https://auth.connector.test/oauth/authorize",
                           token_url="https://auth.connector.test/oauth/token",
                           redirect_uri="http://127.0.0.1:3001/connectors/callback",
                           revoke_url="https://auth.connector.test/oauth/revoke")
MESSAGES = "https://api.connector.test/v1/messages"
DRAFT = "test.message.draft"
POST = "test.message.post"
OBSERVE = "test.message.observe"
BINDING = ConnectorBinding.from_bytes(FIXTURE.read_bytes())


class FakeAPI:
    """The test connector's OAuth server and API. A POST is the send; GET /v1/messages observes posts."""

    def __init__(self) -> None:
        self.calls: list[ConnectorRequest] = []
        self.issued = 0
        self.posted: list[dict] = []
        # Set once a POST has reached the API (the request has left Seraph); the API then waits on post_gate.
        self.post_entered = asyncio.Event()
        self.post_gate: asyncio.Event | None = None
        # "before": the connection drops before the provider applies the post; "after": once it applied it.
        self.post_fault: str | None = None
        self.post_status = 200
        # The provider's own token lifetime (``expires_in``), and its answer to a refresh.
        self.expires_in: int | None = None
        self.refresh_status = 200

    def count(self, method: str, path: str = "/v1/messages") -> int:
        return sum(1 for item in self.calls if item.method == method and urlsplit(item.url).path == path)

    async def __call__(self, request: ConnectorRequest) -> ConnectorResponse:
        self.calls.append(request)
        path = urlsplit(request.url).path
        if path == "/oauth/token":
            if (request.form or {}).get("grant_type") == "refresh_token" and self.refresh_status != 200:
                return ConnectorResponse(self.refresh_status, {"error": "invalid_grant"})
            self.issued += 1
            body = {"access_token": f"access-{self.issued}-secretvalue",
                    "refresh_token": f"refresh-{self.issued}-secret", "token_type": "Bearer",
                    "scope": "channels:read channels:history chat:write"}
            if self.expires_in is not None:
                body["expires_in"] = self.expires_in
            return ConnectorResponse(200, body)
        if path == "/oauth/revoke":
            return ConnectorResponse(200)
        if path == "/v1/messages" and request.method == "POST":
            self.post_entered.set()
            if self.post_gate is not None:
                await self.post_gate.wait()
            if self.post_fault == "before":
                raise ConnectionResetError("reset before the provider applied the post")
            if self.post_status != 200:
                return ConnectorResponse(self.post_status, {"error": "channel_not_found"})
            self.posted.append(dict(request.json_body))
            if self.post_fault == "after":
                raise ConnectionResetError("reset after the provider applied the post")
            return ConnectorResponse(200, {"ts": f"{len(self.posted)}.0"})
        if path == "/v1/messages" and request.method == "GET":
            channel = parse_qs(urlsplit(request.url).query)["channel"][0]
            return ConnectorResponse(200, {"messages": [item for item in self.posted if item["channel"] == channel]})
        return ConnectorResponse(404)


class FakeSender:
    """The test connector's provider: ``draft`` (pure), ``send`` (one contact) and the readback ``read``."""

    connector_id = "test_connector"

    def __init__(self) -> None:
        self.manifest_value = BINDING.manifest
        # Set when ``send`` is about to ask the handle for its one contact; it then waits on ``before_contact``.
        self.about_to_contact = asyncio.Event()
        self.before_contact: asyncio.Event | None = None
        self.answer = "receipt"  # or "in_doubt", "garbage", "twice"
        self.sends = 0
        self.reads: list = []
        self.read_gate: asyncio.Event | None = None
        self.read_entered = asyncio.Event()

    def manifest(self):
        return self.manifest_value

    async def draft(self, ctx, request):
        assert ctx.send_capability_id == POST and ctx.payload_fields == ("channel", "thread_ts", "text")
        content = request.content
        payload = {"channel": content["channel"], "text": content["text"]}
        payload.update(content.get("extra", {}))
        return Draft(payload, {"channel": [content.get("readback_channel", content["channel"])]})

    async def send(self, ctx, intent):
        self.sends += 1
        self.about_to_contact.set()
        if self.before_contact is not None:
            await self.before_contact.wait()
        response = await ctx.credential.send(ConnectorRequest("POST", MESSAGES, json_body=dict(intent.payload)))
        if self.answer == "twice":
            await ctx.credential.send(ConnectorRequest("POST", MESSAGES, json_body=dict(intent.payload)))
        if self.answer == "in_doubt":
            return SendReceipt("in_doubt")
        if self.answer == "garbage":
            return {"ok": True}
        if response.status == 200:
            return SendReceipt("sent", provider_ref=response.body["ts"])
        return SendReceipt("rejected")

    async def read(self, ctx, request):
        self.reads.append(ctx)
        self.read_entered.set()
        if self.read_gate is not None:
            await self.read_gate.wait()
        channel = ctx.selectors["channel"][0]
        response = await ctx.credential.send(ConnectorRequest("GET", f"{MESSAGES}?channel={channel}"))
        if ctx.effect is None:
            return ReadResult(())
        observed = any(item == dict(ctx.effect.payload) for item in response.body["messages"])
        return ReadResult((), effect_observed=observed)


@pytest.fixture
def api() -> FakeAPI:
    return FakeAPI()


@pytest.fixture
def sender() -> FakeSender:
    return FakeSender()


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


async def _setup(api: FakeAPI, *, channels=("C1", "C2")) -> tuple[dict, dict]:
    connection = await _connect(api)
    grant = await create_grant(OWNER, BINDING, connection["connection_id"],
                               expected_connection_revision=connection["revision"], capability_id=OBSERVE,
                               selectors={"channel": list(channels)})
    return connection, grant


def _draft_request(connection, grant, *, key="draft-1", channel="C1", text="Ship it on Friday.", extra=None,
                   connection_revision=None, grant_revision=None, readback_channel=None) -> DraftRequest:
    content = {"channel": channel, "text": text}
    if readback_channel is not None:
        content["readback_channel"] = readback_channel
    if extra:
        content["extra"] = extra
    return DraftRequest(connection_id=connection["connection_id"], capability_id=DRAFT, grant_id=grant["grant_id"],
                        expected_connection_revision=connection_revision or connection["revision"],
                        expected_grant_revision=grant_revision or grant["revision"], content=content,
                        request_key=key)


async def _draft(sender, request):
    return await create_draft(OWNER, "test_connector", request, provider=sender)


async def _send(api, sender, job_id):
    return await send_draft(OWNER, "test_connector", job_id, provider=sender, transport=api, endpoints=ENDPOINTS)


async def _approve(draft) -> None:
    # The operator approves the exact payload they were shown: its digest comes back with the decision.
    view = await draft_payload(OWNER, draft.job_id)
    row = await approval_repository.resolve(draft.approval_id, "approved", expected_payload_digest=view.payload_digest)
    assert row.status == "approved"


async def _approved_draft(api, sender, **kwargs):
    connection, grant = await _setup(api)
    draft = await _draft(sender, _draft_request(connection, grant, **kwargs))
    await _approve(draft)
    return connection, grant, draft


async def _run(job_id: str) -> WorkflowRunState:
    async with get_session() as db:
        run = (await db.execute(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))).scalar_one()
        db.expunge(run)
        return run


async def _approval(approval_id: str) -> ApprovalRequest:
    async with get_session() as db:
        row = await db.get(ApprovalRequest, approval_id)
        db.expunge(row)
        return row


async def _counts() -> dict:
    """Row counts a refusal must leave unchanged: jobs, approvals and their states, leases, intents, keys, audit."""
    async with get_session() as db:
        result = {}
        for name in ("workflow_run_states", "approval_requests", "secrets", "connector_evidence", "audit_events",
                     "sessions"):
            result[name] = (await db.execute(text(f"SELECT count(*) FROM {name}"))).scalar_one()
        result["approval_states"] = sorted((await db.execute(select(ApprovalRequest.status))).scalars().all())
        result["job_states"] = sorted((await db.execute(select(WorkflowRunState.status))).scalars().all())
        result["leases"] = (await db.execute(select(func.count()).select_from(WorkflowRunState).where(
            WorkflowRunState.lease_owner.is_not(None)))).scalar_one()
        result["attempts"] = (await db.execute(select(func.sum(WorkflowRunState.attempt_count)))).scalar_one()
        effects = (await db.execute(select(WorkflowRunState.effect_receipts_json))).scalars().all()
        result["intents"] = sum(len(json.loads(item or "[]")) for item in effects)
        return result


def _effect(run) -> dict:
    effects = json.loads(run.effect_receipts_json)
    return next(item for item in effects if item["effect_id"] == effect_id_for(run.run_identity))


async def _take_over_by_recovery(fake_clock) -> None:
    from src.connectors.sender import JOB_LEASE_SECONDS
    fake_clock.advance(JOB_LEASE_SECONDS + 1)
    assert len(await durable_job_repository.recover_stale_jobs()) == 1


# ------------------------------------------------------------------ the draft

async def test_a_draft_stays_local_with_a_pending_exact_approval(db, api, sender, package):
    connection, grant = await _setup(api)
    calls = len(api.calls)
    draft = await _draft(sender, _draft_request(connection, grant))
    assert draft.status == "accepted" and not draft.replayed and len(api.calls) == calls  # nothing contacted
    assert draft.payload_digest == payload_digest("test_connector", POST, {"channel": "C1",
                                                                           "text": "Ship it on Friday."})
    run = await _run(draft.job_id)
    assert (run.job_kind, run.status, run.lease_owner, run.attempt_count) == ("connector_send_v1", "accepted",
                                                                              None, 0)
    assert json.loads(run.effect_receipts_json) == []  # no intent until the send is admitted
    assert "Ship it" not in run.checkpoint_context_json and "Ship it" not in run.arguments_json
    approval = await _approval(draft.approval_id)
    assert (approval.tool_name, approval.status, approval.expires_at) == (APPROVAL_TOOL, "pending", None)
    assert approval.owner_principal_id == OWNER.principal_id and approval.operator_session_id == OWNER.session_id
    assert "Ship it" not in (approval.details_json or "") and draft.payload_digest in approval.details_json
    replay = await _draft(sender, _draft_request(connection, grant))
    assert (replay.job_id, replay.approval_id, replay.replayed) == (draft.job_id, draft.approval_id, True)
    with pytest.raises(ConnectorRefused) as caught:  # the same key bound to another payload
        await _draft(sender, _draft_request(connection, grant, text="Ship it on Monday."))
    assert caught.value.code == "connector_draft_key_conflict"


async def test_a_draft_has_no_expiry(db, api, sender, package, fake_clock):
    connection, grant, draft = await _approved_draft(api, sender)
    fake_clock.advance(10 * 365 * 86400)
    outcome = await _send(api, sender, draft.job_id)
    assert (outcome.status, outcome.effect) == ("succeeded", "succeeded") and len(api.posted) == 1


DRAFT_REFUSALS = {
    "seam_closed": UNAVAILABLE_CODE,
    "provider_off": "connector_provider_off",
    "connection_revoked": "connector_credential_revoked",
    "grant_revoked": "connector_grant_revoked",
    "readback_outside_grant": "connector_selectors_outside_grant",
    "stale_connection_revision": "connector_connection_changed",
    "payload_field_not_declared": "connector_draft_invalid",
    # Review of #1406 (S2): the post would go to C9 while its readback watches the granted C1.
    "payload_target_outside_grant": "connector_payload_outside_grant",
    # Slice 5: a send that does not say where it goes (its target field is empty) is refused too.
    "payload_without_target": "connector_payload_outside_grant",
}


@pytest.mark.parametrize("case", sorted(DRAFT_REFUSALS))
async def test_every_draft_refusal_leaves_no_job_approval_or_key(case, db, api, sender, package, monkeypatch):
    from src.scheduler import job_status
    connection, grant = await _setup(api)
    request = _draft_request(connection, grant)
    if case == "seam_closed":
        _close_seam(monkeypatch)
    elif case == "provider_off":
        package.boot(enabled=False)
    elif case == "connection_revoked":
        await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                         endpoints=ENDPOINTS)
    elif case == "grant_revoked":
        await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    elif case == "readback_outside_grant":
        request = _draft_request(connection, grant, channel="C9")
    elif case == "stale_connection_revision":
        request = _draft_request(connection, grant, connection_revision=1)
    elif case == "payload_field_not_declared":
        request = _draft_request(connection, grant, extra={"attachments": "x"})
    elif case == "payload_target_outside_grant":
        request = _draft_request(connection, grant, channel="C9", readback_channel="C1")
    elif case == "payload_without_target":
        request = _draft_request(connection, grant, extra={"channel": None})
    before, calls = await _counts(), len(api.calls)
    with pytest.raises(ConnectorRefused) as caught:
        await _draft(sender, request)
    assert caught.value.code == DRAFT_REFUSALS[case]
    after = await _counts()
    if case == "seam_closed":
        recorded = await job_status.status_row(status_key("test_connector"))
        assert (recorded["state"], recorded["reason"]) == ("blocked", UNAVAILABLE_CODE)
        assert after["audit_events"] - before["audit_events"] <= 1
        before.pop("audit_events"), after.pop("audit_events")
    assert after == before and len(api.calls) == calls
    assert await durable_job_repository.get_job(job_id_for(OWNER, request.connection_id, request.request_key)) is None


# ------------------------------------------------------------------ approval and the admitting transaction

async def test_an_approved_draft_is_sent_once_and_spends_its_approval(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    outcome = await _send(api, sender, draft.job_id)
    assert (outcome.status, outcome.effect, outcome.replayed) == ("succeeded", "succeeded", False)
    assert api.posted == [{"channel": "C1", "text": "Ship it on Friday."}] and api.count("POST") == 1
    run = await _run(draft.job_id)
    effect = _effect(run)
    assert (effect["status"], effect["provider_ref"], effect["target_digest"]) == ("succeeded", "1.0",
                                                                                   draft.payload_digest)
    assert run.lease_owner is None and run.attempt_count == 1
    assert (await _approval(draft.approval_id)).status == "consumed"
    replay = await _send(api, sender, draft.job_id)
    assert (replay.status, replay.replayed) == ("succeeded", True) and api.count("POST") == 1
    assert sender.sends == 1
    # The bearer token went only on the one signed request, never into the ledger.
    assert "secretvalue" not in json.dumps(await durable_job_repository.get_job(draft.job_id), default=str)


async def test_sending_before_approval_spends_nothing(db, api, sender, package):
    connection, grant = await _setup(api)
    draft = await _draft(sender, _draft_request(connection, grant))
    before, calls = await _counts(), len(api.calls)
    with pytest.raises(ConnectorRefused) as caught:
        await _send(api, sender, draft.job_id)
    assert caught.value.code == "connector_send_not_approved"
    assert await _counts() == before and len(api.calls) == calls and sender.sends == 0


SEND_REFUSALS = {
    "seam_closed": UNAVAILABLE_CODE,
    "provider_off": "connector_provider_off",
    "manifest_file_changed": "connector_manifest_changed",
    "grant_revoked": "connector_grant_revoked",
    "connection_needs_reconnect": "connector_needs_reconnect",
    "approval_denied": "connector_send_approval_unavailable",
    "approval_scope_changed": "connector_send_approval_changed",
    "payload_changed": "connector_draft_changed",
}


@pytest.mark.parametrize("case", sorted(SEND_REFUSALS))
async def test_a_refused_send_admission_leaves_the_approval_unspent(case, db, api, sender, package, monkeypatch):
    """No intent, lease, attempt or contact; the job stays accepted and the approval stays as it was."""
    connection, grant, draft = await _approved_draft(api, sender)
    if case == "seam_closed":
        _close_seam(monkeypatch)
    elif case == "provider_off":
        package.boot(enabled=False)
    elif case == "manifest_file_changed":
        path = package.root / "connectors/test_connector.json"
        path.write_bytes(path.read_bytes().replace(b'"Test Connector"', b'"Test Connector 2"'))
    elif case == "grant_revoked":
        await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    elif case == "connection_needs_reconnect":
        async with get_session() as session:
            await session.execute(update(ConnectorConnection).values(state="needs_reconnect", revision=3))
    elif case == "approval_denied":
        async with get_session() as session:
            await session.execute(update(ApprovalRequest).values(status="denied"))
    elif case == "approval_scope_changed":
        async with get_session() as session:
            await session.execute(update(ApprovalRequest).values(fingerprint="0" * 64))
    elif case == "payload_changed":
        # The stored draft now seals another payload under the same job: the approval's digest does not bind it.
        await _reseal(draft.job_id, connection, {"channel": "C1", "text": "Ship it on Monday."})
    before, calls = await _counts(), len(api.calls)
    run_before = await _run(draft.job_id)
    with pytest.raises(ConnectorRefused) as caught:
        await _send(api, sender, draft.job_id)
    assert caught.value.code == SEND_REFUSALS[case]
    after = await _counts()
    if case == "seam_closed":
        assert after["audit_events"] - before["audit_events"] <= 1
        before.pop("audit_events"), after.pop("audit_events")
    elif case == "payload_changed":
        # Opening the sealed draft reads the data key, recorded in the vault access log in that transaction,
        # which the refusal rolls back.
        pass
    assert after == before and len(api.calls) == calls and sender.sends == 0
    run = await _run(draft.job_id)
    assert (run.status, run.revision, run.attempt_count, run.fencing_token, run.lease_owner) == (
        "accepted", run_before.revision, 0, run_before.fencing_token, None)
    assert json.loads(run.effect_receipts_json) == []
    expected = "denied" if case == "approval_denied" else "approved"
    assert (await _approval(draft.approval_id)).status == expected


async def _reseal(job_id: str, connection: dict, payload: dict) -> None:
    from src.connectors.evidence import _data_key_in
    from src.connectors.sender import _canonical, _seal
    async with get_session() as db:
        run = (await db.execute(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))).scalar_one()
        row = await db.get(ConnectorConnection, connection["connection_id"])
        key = await _data_key_in(db, row, OWNER.principal_id, create=False)
        context = json.loads(run.checkpoint_context_json)
        inputs = context["connector_send"]["binding"]
        context["connector_send"]["payload_cipher"] = _seal(key, job_id, inputs["payload_digest"], payload)
        run.checkpoint_context_json = _canonical(context)


async def test_a_changed_payload_is_a_new_draft_whose_approval_is_its_own(db, api, sender, package):
    connection, grant, first = await _approved_draft(api, sender)
    second = await _draft(sender, _draft_request(connection, grant, key="draft-2", text="Ship it on Friday!"))
    assert second.payload_digest != first.payload_digest and second.approval_id != first.approval_id
    with pytest.raises(ConnectorRefused) as caught:
        await _send(api, sender, second.job_id)
    assert caught.value.code == "connector_send_not_approved"
    assert (await _approval(first.approval_id)).status == "approved" and api.count("POST") == 0
    # The first approval cannot be pointed at the second draft: its fingerprint binds the first scope.
    async with get_session() as session:
        await session.execute(update(ApprovalRequest).where(ApprovalRequest.id == second.approval_id).values(
            status="approved", fingerprint=(await _approval(first.approval_id)).fingerprint))
    with pytest.raises(ConnectorRefused) as caught:
        await _send(api, sender, second.job_id)
    assert caught.value.code == "connector_send_approval_changed" and api.count("POST") == 0


@pytest.mark.parametrize("change", ["grant_revoked", "not_approved"])
async def test_authority_refusals_are_decided_before_the_seam(change, db, api, sender, package, monkeypatch):
    """Under a closed seam an authority refusal still names itself, and records no seam block."""
    from src.scheduler import job_status
    connection, grant = await _setup(api)
    draft = await _draft(sender, _draft_request(connection, grant))
    if change == "grant_revoked":
        await _approve(draft)
        await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    _close_seam(monkeypatch)
    with pytest.raises(ConnectorRefused) as caught:
        await _send(api, sender, draft.job_id)
    assert caught.value.code == {"grant_revoked": "connector_grant_revoked",
                                 "not_approved": "connector_send_not_approved"}[change]
    assert await job_status.status_row(status_key("test_connector")) is None


async def test_the_seam_is_the_last_send_admission_step(db, api, sender, package, monkeypatch):
    """A revoked grant under a closed seam names the grant; the seam is asked inside the queue writer."""
    from sqlalchemy.exc import OperationalError
    from src.db.engine import bound_lock_wait
    connection, grant, draft = await _approved_draft(api, sender)
    asked: list[str] = []
    real = connectors_seam.evaluate

    async def probe_approval() -> str:
        try:
            async with get_session() as writer:
                await bound_lock_wait(writer, 0)
                await writer.execute(text("BEGIN IMMEDIATE"))
            return "free"
        except OperationalError as exc:
            return "locked" if "locked" in str(exc) else "other"

    def evaluate():
        asked.append("asked")
        return real()

    monkeypatch.setattr(connectors_seam, "evaluate", evaluate)
    from src.workflows import job_runtime
    real_transition = job_runtime.DurableJobRepository.transition_job
    probed: list[str] = []

    async def transition(self, job_id, to_status, *, queue_authority_check=None, **kwargs):
        async def check(db, run):
            await queue_authority_check(db, run)
            # The seam was the check's last step, and the writer lock is still held for the transition.
            assert asked == ["asked"]
            approval = await db.get(ApprovalRequest, draft.approval_id, populate_existing=True)
            probed.append(approval.status)
            probed.append(await probe_approval())
        return await real_transition(self, job_id, to_status, queue_authority_check=check, **kwargs)

    monkeypatch.setattr(job_runtime.DurableJobRepository, "transition_job", transition)
    outcome = await _send(api, sender, draft.job_id)
    assert outcome.status == "succeeded" and probed == ["consumed", "locked"]


async def test_two_concurrent_sends_make_one_claim_and_one_contact(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    gate = asyncio.Event()
    sender.before_contact = gate
    first = asyncio.create_task(_send(api, sender, draft.job_id))
    await sender.about_to_contact.wait()
    second = await _send(api, sender, draft.job_id)  # while the first holds the claim
    assert (second.status, second.replayed, second.effect) == ("running", True, "claimed")
    gate.set()
    assert (await first).status == "succeeded"
    assert api.count("POST") == 1 and sender.sends == 1
    assert (await _run(draft.job_id)).attempt_count == 1


async def test_concurrent_sends_started_together_contact_once(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    outcomes = await asyncio.gather(*(_send(api, sender, draft.job_id) for _ in range(4)))
    assert sum(not item.replayed for item in outcomes) == 1
    assert api.count("POST") == 1 and sender.sends == 1
    assert (await _run(draft.job_id)).status == "succeeded"


async def test_a_send_left_queued_by_a_crash_is_picked_up_once(db, api, sender, package, monkeypatch):
    """Admitted and the approval spent, then the process stops before its claim: no contact happened."""
    connection, grant, draft = await _approved_draft(api, sender)
    real_claim = durable_job_repository.claim_job
    calls = {"n": 0}

    async def crash_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DurableJobError("process stopped")
        return await real_claim(*args, **kwargs)

    monkeypatch.setattr(durable_job_repository, "claim_job", crash_once)
    stalled = await _send(api, sender, draft.job_id)
    assert (stalled.status, stalled.effect) == ("queued", "claimed") and api.count("POST") == 0
    resumed = await _send(api, sender, draft.job_id)
    assert resumed.status == "succeeded" and api.count("POST") == 1


async def test_a_send_handle_makes_one_contact(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    sender.answer = "twice"
    outcome = await _send(api, sender, draft.job_id)
    # The second ask was refused (connector_send_once) before any contact; the provider's fault leaves it unknown.
    assert api.count("POST") == 1 and outcome.status == "succeeded" and outcome.readback == "observed"


async def test_generic_queueing_and_retry_of_a_connector_send_are_refused(db, api, sender, package):
    from src.workflows.job_runtime import DurableJobTransitionError
    connection, grant, draft = await _approved_draft(api, sender)
    run = await _run(draft.job_id)
    with pytest.raises(DurableJobTransitionError):
        await durable_job_repository.queue_job(draft.job_id, expected_revision=run.revision)
    assert (await _run(draft.job_id)).status == "accepted"
    assert (await _approval(draft.approval_id)).status == "approved"
    api.post_status = 404
    outcome = await _send(api, sender, draft.job_id)
    assert (outcome.status, outcome.effect) == ("failed", "rejected")
    with pytest.raises(DurableJobTransitionError):
        await durable_job_repository.retry_job(draft.job_id, owner_kind="user", owner_principal_id=OWNER.principal_id,
                                               reconciliation_receipt={
                                                   "effect_id": effect_id_for(draft.job_id), "status": "read_back",
                                                   "effect_type": "connector_send", "outcome": "not_applied"})
    assert api.count("POST") == 1


# ------------------------------------------------------------------ unknown effect and readback

async def test_a_fault_after_the_request_left_is_unknown_and_read_back_once(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    api.post_fault = "after"
    outcome = await _send(api, sender, draft.job_id)
    assert (outcome.status, outcome.readback) == ("succeeded", "observed")
    assert api.count("POST") == 1 and api.count("GET") == 1 and len(sender.reads) == 1
    run = await _run(draft.job_id)
    effects = json.loads(run.effect_receipts_json)
    assert _effect(run)["status"] == "succeeded" and _effect(run)["reconciliation_status"] == "resolved"
    readback = next(item for item in effects if item["receipt_kind"] == "readback")
    assert readback["status"] == "succeeded" and readback["details"]["verified"] is True
    assert sender.reads[0].effect.payload_digest == draft.payload_digest
    again = await _send(api, sender, draft.job_id)
    assert again.replayed and api.count("POST") == 1
    replayed = await readback_send(OWNER, "test_connector", draft.job_id, provider=sender, transport=api,
                                   endpoints=ENDPOINTS)
    assert replayed.replayed and api.count("GET") == 1


async def test_an_unobserved_unknown_send_stays_unknown_and_is_never_resent(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    api.post_fault = "before"  # the provider never applied it, but Seraph cannot know
    outcome = await _send(api, sender, draft.job_id)
    assert (outcome.status, outcome.effect, outcome.readback) == ("unknown_external_effect", "unknown",
                                                                  "not_observed")
    assert api.count("POST") == 1 and len(sender.reads) == 1
    again = await _send(api, sender, draft.job_id)
    assert again.replayed and api.count("POST") == 1
    replay = await readback_send(OWNER, "test_connector", draft.job_id, provider=sender, transport=api,
                                 endpoints=ENDPOINTS)
    assert replay.status == "unknown_external_effect" and len(sender.reads) == 1  # read back once
    run = await _run(draft.job_id)
    assert run.status == "unknown_external_effect" and run.lease_owner is None
    readback = next(item for item in json.loads(run.effect_receipts_json) if item["receipt_kind"] == "readback")
    assert readback["status"] == "not_observed" and readback["details"]["verified"] is False


@pytest.mark.parametrize("answer", ["in_doubt", "garbage"])
async def test_an_unclear_answer_after_the_contact_is_read_back_not_resent(answer, db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    sender.answer = answer
    outcome = await _send(api, sender, draft.job_id)
    assert (outcome.status, outcome.readback) == ("succeeded", "observed")
    assert api.count("POST") == 1 and len(sender.reads) == 1


async def test_a_rejected_send_fails_with_its_effect_settled(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    api.post_status = 404
    outcome = await _send(api, sender, draft.job_id)
    assert (outcome.status, outcome.effect, outcome.readback) == ("failed", "rejected", None)
    assert api.count("POST") == 1 and sender.reads == []


# ------------------------------------------------------------------ revocation, grant change and takeover mid-flight

async def _gated_send(api, sender, draft):
    """Start a send that holds its claim and stops right before asking for its one contact."""
    gate = asyncio.Event()
    sender.before_contact = gate
    task = asyncio.create_task(_send(api, sender, draft.job_id))
    await sender.about_to_contact.wait()
    return task, gate


async def test_disconnect_after_admission_stops_the_contact(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    task, gate = await _gated_send(api, sender, draft)
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                     endpoints=ENDPOINTS)
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_credential_revoked"
    assert api.count("POST") == 0 and api.posted == []
    run = await _run(draft.job_id)
    assert (run.status, run.failure_reason, _effect(run)["status"], run.lease_owner) == (
        "failed", "connector_credential_revoked", "not_sent", None)


async def test_a_refresh_the_provider_refuses_at_dispatch_ends_the_send_not_sent(db, api, sender, package,
                                                                                   fake_clock):
    """The token goes due between the send's admission and its one contact; the provider refuses the refresh.

    The credential handle refreshes once, before contact, because the provider's own ``expires_in`` says so;
    the refusal marks the connection ``needs_reconnect`` and the send ends ``failed`` with the intent
    ``not_sent``. Nothing is posted, and the send is never tried again.
    """
    api.expires_in = 3600
    connection, grant, draft = await _approved_draft(api, sender)
    task, gate = await _gated_send(api, sender, draft)
    # Admitted and claimed: the approval is spent, the intent written, the token not yet due.
    assert (await _approval(draft.approval_id)).status == "consumed"
    fake_clock.advance(3600)
    api.refresh_status = 401
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_needs_reconnect"
    refreshes = [item for item in api.calls
                 if urlsplit(item.url).path == "/oauth/token" and (item.form or {}).get("grant_type") == "refresh_token"]
    assert len(refreshes) == 1 and api.count("POST") == 0 and api.posted == []
    run = await _run(draft.job_id)
    assert (run.status, run.failure_reason, _effect(run)["status"], run.lease_owner) == (
        "failed", "connector_needs_reconnect", "not_sent", None)
    assert _effect(run)["details"]["never_contacted"] is True
    async with get_session() as session:
        row = await session.get(ConnectorConnection, connection["connection_id"])
        assert (row.state, row.revision) == ("needs_reconnect", connection["revision"] + 1)
    # Settled: the same send is never tried again, and the provider is not asked again.
    calls = len(api.calls)
    replay = await _send(api, sender, draft.job_id)
    assert (replay.status, replay.effect, replay.replayed) == ("failed", "not_sent", True)
    assert len(api.calls) == calls and sender.sends == 1


async def test_a_grant_revoked_after_admission_stops_the_contact(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    task, gate = await _gated_send(api, sender, draft)
    await revoke_grant(OWNER, grant["grant_id"], expected_revision=1)
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_grant_revoked" and api.count("POST") == 0
    assert _effect(await _run(draft.job_id))["status"] == "not_sent"


async def test_a_takeover_before_the_contact_stops_it_and_settles_failed(db, api, sender, package, fake_clock):
    connection, grant, draft = await _approved_draft(api, sender)
    task, gate = await _gated_send(api, sender, draft)
    await _take_over_by_recovery(fake_clock)
    settled = await _run(draft.job_id)
    assert (settled.status, settled.failure_reason, _effect(settled)["status"]) == (
        "failed", "stale_lease_connector_send_not_contacted", "not_sent")
    gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_send_lease_lost" and api.count("POST") == 0
    run = await _run(draft.job_id)
    assert (run.status, run.revision) == ("failed", settled.revision)  # the loser wrote nothing
    assert (await _send(api, sender, draft.job_id)).replayed and api.count("POST") == 0


async def test_a_takeover_after_the_request_left_goes_to_readback(db, api, sender, package, fake_clock):
    connection, grant, draft = await _approved_draft(api, sender)
    api.post_gate = asyncio.Event()
    task = asyncio.create_task(_send(api, sender, draft.job_id))
    await api.post_entered.wait()  # dispatched and in flight
    await _take_over_by_recovery(fake_clock)
    settled = await _run(draft.job_id)
    assert (settled.status, _effect(settled)["status"]) == ("unknown_external_effect", "dispatched")
    api.post_gate.set()
    outcome = await task
    assert (outcome.status, outcome.readback) == ("succeeded", "observed")
    assert api.count("POST") == 1 and len(sender.reads) == 1


async def test_a_send_slower_than_its_lease_still_sends_once(db, api, sender, package, fake_clock):
    """Validity is the owner and fencing token: an expired lease alone never drops or repeats a send."""
    from src.connectors.sender import JOB_LEASE_SECONDS
    connection, grant, draft = await _approved_draft(api, sender)
    task, gate = await _gated_send(api, sender, draft)
    fake_clock.advance(JOB_LEASE_SECONDS * 10)
    gate.set()
    assert (await task).status == "succeeded" and api.count("POST") == 1


async def test_disconnect_cancels_drafts_and_denies_their_approvals(db, api, sender, package):
    connection, grant, approved = await _approved_draft(api, sender)
    pending = await _draft(sender, _draft_request(connection, grant, key="draft-2", text="Another one."))
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                     endpoints=ENDPOINTS)
    for draft in (approved, pending):
        run = await _run(draft.job_id)
        assert (run.status, run.failure_reason) == ("cancelled", "connector_connection_revoked")
        assert (await _approval(draft.approval_id)).status == "denied"
    outcome = await _send(api, sender, approved.job_id)
    assert (outcome.status, outcome.replayed) == ("cancelled", True) and api.count("POST") == 0
    async with get_session() as session:
        details = json.loads((await session.execute(text(
            "SELECT details_json FROM audit_events WHERE event_type='connector_connection_revoked'"))).scalar_one())
    assert details["sends_cancelled"] == 2


async def test_disconnect_cancels_a_send_left_queued(db, api, sender, package, monkeypatch):
    connection, grant, draft = await _approved_draft(api, sender)

    async def stop(*_args, **_kwargs):
        raise DurableJobError("process stopped")
    real_claim = durable_job_repository.claim_job
    monkeypatch.setattr(durable_job_repository, "claim_job", stop)
    assert (await _send(api, sender, draft.job_id)).status == "queued"
    monkeypatch.setattr(durable_job_repository, "claim_job", real_claim)
    await disconnect(OWNER, BINDING, connection["connection_id"], expected_revision=2, transport=api,
                     endpoints=ENDPOINTS)
    run = await _run(draft.job_id)
    assert (run.status, _effect(run)["status"]) == ("cancelled", "not_sent")
    assert (await _send(api, sender, draft.job_id)).replayed and api.count("POST") == 0


async def test_discarding_a_draft_denies_its_approval(db, api, sender, package):
    connection, grant, draft = await _approved_draft(api, sender)
    outcome = await discard_draft(OWNER, draft.job_id)
    assert outcome.status == "cancelled" and (await _approval(draft.approval_id)).status == "denied"
    assert (await _send(api, sender, draft.job_id)).replayed and api.count("POST") == 0
    with pytest.raises(ConnectorRefused):
        await discard_draft(ConnectorOwner("other", "s"), draft.job_id)


# ------------------------------------------------------------------ boot recovery settles connector reads failed

async def test_a_taken_over_connector_read_settles_failed_and_replays_failed(db, api, sender, package, fake_clock):
    """Leftover of the #1405 review: a replay of a taken-over read's key no longer answers blocked forever."""
    connection, grant = await _setup(api)
    sender.read_gate = asyncio.Event()
    request = ReadRequest(connection_id=connection["connection_id"], capability_id=OBSERVE,
                          grant_id=grant["grant_id"], expected_connection_revision=2, expected_grant_revision=1,
                          selectors={"channel": ["C1"]}, request_key="observe-1")
    task = asyncio.create_task(run_read(OWNER, "test_connector", request, provider=sender, transport=api,
                                        endpoints=ENDPOINTS))
    await sender.read_entered.wait()
    from src.connectors.runner import JOB_LEASE_SECONDS
    fake_clock.advance(JOB_LEASE_SECONDS + 1)
    recovered = await durable_job_repository.recover_stale_jobs()
    assert [item["status"] for item in recovered] == ["failed"]
    sender.read_gate.set()
    with pytest.raises(ConnectorRefused) as caught:
        await task
    assert caught.value.code == "connector_read_lease_lost"
    job = await durable_job_repository.get_job(read_job_id_for(OWNER, request))
    assert job["status"] == "failed"
    replay = await run_read(OWNER, "test_connector", request, provider=sender, transport=api, endpoints=ENDPOINTS)
    assert (replay.status, replay.replayed) == ("failed", True)


async def test_targeted_recovery_of_an_undispatched_send_settles_failed(db, api, sender, package, fake_clock):
    from src.connectors.sender import JOB_LEASE_SECONDS
    connection, grant, draft = await _approved_draft(api, sender)
    task, gate = await _gated_send(api, sender, draft)
    fake_clock.advance(JOB_LEASE_SECONDS + 1)
    recovered = await durable_job_repository.recover_stale_job(draft.job_id)
    assert recovered["status"] == "failed"
    run = await _run(draft.job_id)
    assert (run.status, _effect(run)["status"]) == ("failed", "not_sent")
    gate.set()
    with pytest.raises(ConnectorRefused):
        await task
    assert api.count("POST") == 0


# ------------------------------------------------------------------ review of #1406

async def test_a_connector_send_is_never_approved_blind(db, api, sender, package):
    """S1: approving needs the digest of the exact payload the operator was shown; a refusal leaves it pending."""
    from src.approval.repository import approval_decision_digest
    connection, grant = await _setup(api)
    draft = await _draft(sender, _draft_request(connection, grant))
    view = await draft_payload(OWNER, draft.job_id)
    assert view.payload == {"channel": "C1", "text": "Ship it on Friday."}
    assert (view.payload_digest, view.approval_id) == (draft.payload_digest, draft.approval_id)
    with pytest.raises(ConnectorRefused):
        await draft_payload(ConnectorOwner("other", "s"), draft.job_id)
    for given, code in ((None, "connector_send_payload_digest_required"),
                        ("0" * 64, "connector_send_payload_digest_mismatch")):
        with pytest.raises(ValueError) as caught:
            await approval_repository.resolve(draft.approval_id, "approved", expected_payload_digest=given)
        assert str(caught.value) == code
        row = await _approval(draft.approval_id)
        async with get_session() as session:
            with pytest.raises(ValueError) as caught:
                await approval_repository.resolve_exact_in_session(
                    session, draft.approval_id, "approved", expected_digest=approval_decision_digest(row),
                    expected_payload_digest=given)
        assert str(caught.value) == code
        assert (await _approval(draft.approval_id)).status == "pending"
    with pytest.raises(ConnectorRefused) as refused:
        await _send(api, sender, draft.job_id)
    assert refused.value.code == "connector_send_not_approved" and api.count("POST") == 0
    async with get_session() as session:
        row = await session.get(ApprovalRequest, draft.approval_id)
        resolved = await approval_repository.resolve_exact_in_session(
            session, draft.approval_id, "approved", expected_digest=approval_decision_digest(row),
            expected_payload_digest=view.payload_digest)
        assert resolved.status == "approved"
    assert (await _send(api, sender, draft.job_id)).status == "succeeded"


async def test_the_generic_approve_route_refuses_a_blind_connector_send(client):
    """S1 at the route: without the payload digest, or with another one, the approval stays pending."""
    request = await approval_repository.get_or_create_pending(
        session_id="test-auth-bypass", tool_name=APPROVAL_TOOL, risk_level="high", summary="Send?",
        fingerprint="f" * 64, details={"payload_digest": "d" * 64})
    resp = await client.post(f"/api/approvals/{request.id}/approve")
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "connector_send_payload_digest_required"
    resp = await client.post(f"/api/approvals/{request.id}/approve", json={"payload_digest": "e" * 64})
    assert resp.status_code == 409 and resp.json()["detail"]["code"] == "connector_send_payload_digest_mismatch"
    assert (await _approval(request.id)).status == "pending"
    resp = await client.post(f"/api/approvals/{request.id}/approve", json={"payload_digest": "d" * 64})
    assert resp.status_code == 200 and resp.json()["status"] == "approved"


@pytest.mark.parametrize("change", ["cancelled", "failed", "blocked", "reconcile"])
async def test_an_uncertain_send_cannot_be_hidden_by_a_generic_transition(change, db, api, sender, package):
    """S4: outside the sender, no cancel, fail, block or reconciliation takes a send out of unknown."""
    from src.workflows.job_runtime import DurableJobTransitionError
    connection, grant, draft = await _approved_draft(api, sender)
    api.post_fault = "before"
    assert (await _send(api, sender, draft.job_id)).status == "unknown_external_effect"
    run = await _run(draft.job_id)
    effect = _effect(run)
    # Otherwise a well-formed receipt for exactly this effect: only the connector guard refuses it.
    with pytest.raises(DurableJobTransitionError, match="resolved only by its readback"):
        if change == "reconcile":
            await durable_job_repository.reconcile_external_effect(
                draft.job_id, owner_kind="user", owner_principal_id=OWNER.principal_id,
                reconciliation_receipt={"effect_id": effect["effect_id"], "status": "read_back",
                                        "effect_type": "connector_send", "outcome": "not_applied",
                                        "target_path": effect["target_path"],
                                        "target_digest": effect["target_digest"]},
                target_status="cancelled")
        else:
            await durable_job_repository.transition_job(draft.job_id, change, expected_revision=run.revision,
                                                        reason="operator")
    after = await _run(draft.job_id)
    assert (after.status, after.revision, _effect(after)["status"]) == ("unknown_external_effect", run.revision,
                                                                         "unknown")

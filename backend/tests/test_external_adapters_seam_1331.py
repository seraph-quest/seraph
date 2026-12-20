"""#1331: the MCP external-adapter seam ``seraph.external-adapters.v1``.

The domain row and its additive optional-domain introduction, its bundle and
proof-gated boot cutover (#1211), the inventory mapping, activation, and every admission
point: a closed seam refuses a new MCP connection or call before any contact,
never spends an approval or claims a WorkBoard step, withholds MCP tools from
the agent, answers its routes with the shared typed 503, and degrades nothing
else. Work the seam already admitted runs to the end.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from smolagents import Tool
from sqlalchemy import create_engine, text, update
from sqlmodel import SQLModel

from src.db.models import RuntimeCompositionState
from src.runtime_plugins import external_adapters, inventory
from src.runtime_plugins.capability_seams import seam, seam_for_path
from src.runtime_plugins.cutover import PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins.external_adapters import (EXEMPT_ROUTES, PROVIDER_ROLES, ROUTE_PREFIXES, UNAVAILABLE_CODE,
                                                   ExternalAdaptersSeam, MCPCapabilityUnavailable, MCPPreclaimHeld,
                                                   external_adapters_seam)
from src.runtime_plugins.ownership import (CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, DOMAINS,
                                           EXTERNAL_ADAPTERS_DOMAIN, OPTIONAL_DOMAIN_INTRODUCTIONS, OPTIONAL_DOMAINS,
                                           PRE_OPTIONAL_DOMAINS, introduce_optional_domains_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.profiles import BUNDLES, PROFILES
from src.runtime_plugins.trust import COACH_DOMAIN, DOMAIN_BUNDLES, is_pinned_domain
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

# MCP connects pass the endpoint site policy, which resolves each host;
# fixture_dns answers with a public address (#1496).
pytestmark = pytest.mark.usefixtures("fixture_dns")

BUNDLE = "seraph-capabilities"
DOMAIN = EXTERNAL_ADAPTERS_DOMAIN
# A profile that drops the capabilities bundle: the seam blocks without reading any row.
NO_CAPABILITIES = ("seraph-cockpit",)


def _new_seam() -> ExternalAdaptersSeam:
    """An unregistered seam of the same shape as the process one (the registry rejects a duplicate)."""
    return ExternalAdaptersSeam(DOMAIN, capability="MCP capability", route_prefixes=ROUTE_PREFIXES,
                                exempt_routes=EXEMPT_ROUTES, details=external_adapters._details)


async def _close():
    """Close the process seam with a definite block (the booted profile drops its bundle)."""
    from src.runtime_plugins.bridge import cordis_host
    status = await external_adapters_seam.attach(cordis_host, bundles=NO_CAPABILITIES, audit=False)
    assert status["reason"] == "capability_bundle_not_selected"


async def _open():
    from src.runtime_plugins.bridge import cordis_host
    assert (await external_adapters_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"


# ------------------------------------------------------------------ tables

def test_the_row_is_an_optional_capability_seam_in_the_capabilities_bundle():
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[DOMAIN] == "1331"
    assert DOMAIN in CAPABILITY_SEAM_DOMAINS and DOMAIN in OPTIONAL_DOMAINS
    # Appended after repository; only the later #1333 mail, #1334 calendar, #1335 GitHub and #1309 connectors seams follow (the order is additive).
    from src.runtime_plugins.ownership import CALENDAR_DOMAIN, CONNECTORS_DOMAIN, GITHUB_DOMAIN, MAIL_DOMAIN
    assert OPTIONAL_DOMAINS[-6:] == (DOMAIN, MAIL_DOMAIN, CALENDAR_DOMAIN, GITHUB_DOMAIN, CONNECTORS_DOMAIN, COACH_DOMAIN)
    assert DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS)
    assert DOMAIN_BUNDLES[DOMAIN] == BUNDLE == external_adapters_seam.bundle
    assert seam(DOMAIN) is external_adapters_seam
    assert seam_for_path("/api/mcp/servers") is external_adapters_seam and seam_for_path("/api/mcpx") is None
    assert DOMAIN in next(bundle for bundle in BUNDLES if bundle.name == BUNDLE).domains
    assert not is_pinned_domain(DOMAIN) and DOMAIN_PROVIDERS[DOMAIN] == "python"
    assert set(PROVIDER_ROLES) == {"connect", "call"}
    assert all(BUNDLE in profile.bundles for profile in PROFILES.values())


def test_boot_cuts_the_seam_over_only_on_its_proof_and_nothing_depends_on_it():
    entry = next(item for item in cutover_manifest() if item.domain == DOMAIN)
    assert entry.prerequisites == ()
    assert DOMAIN in PROOF_GATED_DOMAINS  # #1211: boot cuts it over on its own proof
    assert not any(DOMAIN in item.prerequisites for item in cutover_manifest())


def test_every_mcp_inventory_row_has_the_seam_as_its_owner_and_no_gap_is_left():
    owned = {row.key for row in inventory.OWNERS if row.domain == DOMAIN}
    assert {"src.runtime_plugins.application:_full_services[step=McpHostClient]",
            "src.runtime_plugins.application:_full_services[step=mcp_manager.load_config]",
            "src.runtime_plugins.application:_full_services[step=mcp_manager.configure_mcp_host]",
            "src.runtime_plugins.application:_full_services[step=mcp_manager.start_mcp_host_watcher]",
            "src.runtime_plugins.application:_full_services[step=mcp_manager.stop_mcp_host_watcher]",
            "src.runtime_plugins.application:_provider_worker[step=mcp_manager.disconnect_all]",
            "src.tools.mcp_manager:MCPManager._run_async",
            "src.tools.mcp_manager:MCPManager.resync_mcp_host",
            "src.tools.mcp_manager:MCPManager.start_mcp_host_watcher",
            "src.runtime_plugins.application:_full_services[step=external_adapters_seam.begin]",
            "src.runtime_plugins.application:_full_services[step=external_adapters_seam.attach]",
            "src.runtime_plugins.application:_full_services[step=external_adapters_seam.detach]"} == owned
    assert all(row.bundle == BUNDLE and row.provider == "python" and not row.required
               for row in inventory.OWNERS if row.domain == DOMAIN)
    assert not any(row.target == DOMAIN for row in inventory.GAPS)
    assert DOMAIN not in inventory.PLANNED_SEAMS and "#1331" not in inventory.GAP_OWNERS
    for row in (*inventory.OWNERS, *inventory.GAPS):
        if "mcp_manager" in row.key:
            assert isinstance(row, inventory.Owner) and row.domain == DOMAIN, row.key


# ------------------------------------------------------------------ introduction

def _sync_db(path: Path, domains):
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        for domain in domains:
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref, provider) VALUES (:d, 'legacy', 1, :g, 'ready', NULL, 'python')"),
                {"d": domain, "g": legacy_composition_digest(domain)})
    return engine


def _introduced(connection):
    return [json.loads(item) for item in connection.execute(text(
        "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'")).scalars()]


def test_an_install_with_every_other_optional_row_gains_one_audited_row_once(tmp_path):
    base = (*PRE_OPTIONAL_DOMAINS, *(domain for domain in OPTIONAL_DOMAINS if domain != DOMAIN))
    engine = _sync_db(tmp_path / "pre.db", base)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == [DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []  # idempotent: audited once
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    assert rows[DOMAIN] == ("legacy", 1, legacy_composition_digest(DOMAIN), "ready", None, "python")
    assert {row[0]: tuple(row[1:]) for row in before} == {domain: rows[domain] for domain in base}
    assert [(item["runtime_domain"], item["introduced_by"], item["optional"]) for item in events] == [
        (DOMAIN, "1331", True)]


def test_an_install_with_only_this_row_gains_the_others_and_keeps_it(tmp_path):
    engine = _sync_db(tmp_path / "only.db", (*PRE_OPTIONAL_DOMAINS, DOMAIN))
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 WHERE runtime_domain = :d"),
                           {"d": DOMAIN})
    others = [domain for domain in OPTIONAL_DOMAINS if domain != DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == others
    with engine.begin() as connection:
        epoch = connection.execute(text("SELECT epoch FROM runtime_composition_states WHERE runtime_domain = :d"),
                                   {"d": DOMAIN}).scalar_one()
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
    engine.dispose()
    assert names == set(DOMAINS) and epoch == 3


@pytest.mark.asyncio
async def test_init_db_re_adds_a_deleted_row_as_its_legacy_owner(db):
    from sqlalchemy import delete, select
    from src.db.engine import get_session, init_db
    await init_db()
    async with get_session() as session:
        await session.execute(delete(RuntimeCompositionState).where(RuntimeCompositionState.runtime_domain == DOMAIN))
    await init_db()
    async with get_session() as session:
        row = (await session.execute(select(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == DOMAIN))).scalar_one()
    assert (row.owner_kind, row.epoch, row.state, row.provider) == ("legacy", 1, "ready", "python")


# ------------------------------------------------------------------ activation

async def _set_row(**values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == DOMAIN).values(**values))


@pytest.mark.asyncio
async def test_unmanaged_serves_as_before_and_the_legacy_owner_activates(db):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    item = _new_seam()
    assert item.evaluate() is None and item.status()["state"] == "unmanaged"
    assert external_adapters_seam.phase == "unmanaged" and external_adapters.agent_tools_available()
    external_adapters.require()
    await init_db()
    status = await item.attach(cordis_host, bundles=PROFILES["local"].bundles, audit=False)
    assert (status["state"], status["owner_kind"], status["provider"]) == ("active", "legacy", "python")
    assert status["roles"] == ["call", "connect"] and set(status["providers"]) == {"configured", "connected",
                                                                                   "deferred"}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["blocked", "draining"])
async def test_a_non_ready_owner_blocks_and_a_ready_refresh_reopens(db, state):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    await init_db()
    await _set_row(state=state, epoch=2)
    status = await external_adapters_seam.attach(cordis_host, bundles=None, audit=False)
    assert (status["state"], status["reason"], status["recovery_action"]) == (
        state, f"capability_owner_{state}", "finish_owner_transition")
    with pytest.raises(MCPCapabilityUnavailable) as refused:
        external_adapters.require()
    assert refused.value.code == UNAVAILABLE_CODE and refused.value.reason == f"capability_owner_{state}"
    assert not external_adapters.agent_tools_available()
    await _set_row(state="ready", epoch=3)
    assert (await external_adapters_seam.refresh())["state"] == "active"


# ------------------------------------------------------------------ connections

class _Client:
    """A recording MCP client: constructing it is the contact."""
    made: list[str] = []

    def __init__(self, params, structured_output=False):
        _Client.made.append(params["url"])

    def get_tools(self):
        return []

    def disconnect(self):
        return None


@pytest.fixture
def contacts(monkeypatch):
    from src.tools import mcp_manager as module
    _Client.made = []
    events = []
    monkeypatch.setattr(module, "ManagedMCPClient", _Client)
    monkeypatch.setattr(module, "log_integration_event_sync",
                        lambda **event: events.append((event["name"], event["outcome"], event["details"])))
    return SimpleNamespace(made=_Client.made, events=events)


URL = "https://mcp.example.com/mcp"


@pytest.mark.asyncio
async def test_a_closed_seam_refuses_a_connection_before_contact_and_connects_it_once_it_serves(db, contacts):
    from src.tools.mcp_manager import MCPManager, mcp_manager
    manager = MCPManager()
    await _close()
    manager._config["a"] = {"url": URL, "enabled": True}
    manager.connect("a", URL)
    assert contacts.made == [] and not manager.is_connected("a")
    assert manager.get_config()[0]["status"] == "blocked"
    assert "COMPOSITION_PROFILE" in manager.get_config()[0]["status_message"]
    assert contacts.events == [("a", "blocked", {"url": URL, "status": "capability_unavailable",
                                                 "reason": "capability_bundle_not_selected"})]
    assert manager.seam_details() == {"configured": 1, "connected": 0, "deferred": 1}
    # The process seam drains the process manager; this one drains explicitly once it serves.
    await _open()
    assert manager.connect_deferred() == ["a"]
    assert contacts.made == [URL] and manager.is_connected("a")
    assert manager.seam_details()["deferred"] == 0
    assert mcp_manager.seam_details()["deferred"] == 0


@pytest.mark.asyncio
async def test_boot_defers_every_enabled_server_silently_until_attach_connects_them(db, contacts, tmp_path,
                                                                                    monkeypatch):
    from src.db.engine import init_db
    from src.tools import mcp_manager as module
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    monkeypatch.setattr(module, "mcp_manager", manager)
    config = tmp_path / "mcp-servers.json"
    config.write_text(json.dumps({"mcpServers": {
        "a": {"url": URL, "enabled": True}, "off": {"url": URL, "enabled": False},
        "b": {"url": "https://mcp.example.org/mcp"}}}))
    await init_db()
    external_adapters_seam.begin()  # the lifespan step before load_config
    manager.load_config(str(config))
    # Deferred: no contact and no audit outcome while the seam is still undecided.
    assert contacts.made == [] and contacts.events == []
    assert manager.seam_details() == {"configured": 3, "connected": 0, "deferred": 2}
    await _open()  # attach: the seam serves, then connects what it deferred, in order
    assert contacts.made == [URL, "https://mcp.example.org/mcp"]
    assert manager.is_connected("a") and manager.is_connected("b") and not manager.is_connected("off")
    assert [outcome for _name, outcome, _details in contacts.events] == ["connected", "connected"]


@pytest.mark.asyncio
async def test_a_deferred_server_that_is_removed_or_disabled_is_never_connected(db, contacts, monkeypatch):
    from src.tools import mcp_manager as module
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    monkeypatch.setattr(module, "mcp_manager", manager)
    await _close()
    manager.add_server("gone", URL)
    manager.add_server("off", URL)
    assert manager.seam_details()["deferred"] == 2
    manager.update_server("off", enabled=False)
    manager.remove_server("gone")
    await _open()
    assert contacts.made == [] and manager.seam_details()["deferred"] == 0


@pytest.mark.asyncio
async def test_a_deferred_server_disabled_without_a_disconnect_is_never_connected(db, contacts):
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    await _close()
    manager._config["a"] = {"url": URL, "enabled": True}
    manager.connect("a", URL)
    # A config edit that skips disconnect (an extension lifecycle write): the drain rechecks it.
    manager._config["a"]["enabled"] = False
    await _open()
    assert manager.connect_deferred() == [] and contacts.made == []


@pytest.mark.asyncio
async def test_a_refresh_that_leaves_the_seam_active_connects_deferred_servers_before_it_returns(
        db, contacts, monkeypatch):
    from src.tools import mcp_manager as module
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    monkeypatch.setattr(module, "mcp_manager", manager)
    await _close()
    manager._config["a"] = {"url": URL, "enabled": True}
    manager.connect("a", URL)
    assert contacts.made == []
    # The evaluate drain cannot help here: no loop to schedule on. Only refresh connects.
    external_adapters_seam._loop = None
    from src.runtime_plugins.bridge import cordis_host
    external_adapters_seam.host, external_adapters_seam.bundle_selected = cordis_host, True
    assert (await external_adapters_seam.refresh())["state"] == "active"
    assert contacts.made == [URL] and manager.is_connected("a")


@pytest.mark.asyncio
async def test_attach_and_detach_clear_a_stale_drain_flag(db, contacts, monkeypatch):
    from src.tools import mcp_manager as module
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    monkeypatch.setattr(module, "mcp_manager", manager)
    for reset in ("attach", "detach"):
        external_adapters_seam._drain_scheduled = True  # a drain that never ran (its loop closed)
        if reset == "detach":
            await external_adapters_seam.detach()
        await _open()
        manager._config["a"] = {"url": URL, "enabled": True}
        manager._seam_deferred["a"] = None
        assert external_adapters.evaluate() is None
        loop = asyncio.get_running_loop()
        drained = loop.create_future()
        loop.call_soon(drained.set_result, None)
        await drained
        assert manager.is_connected("a"), reset
        manager.disconnect("a")


@pytest.mark.asyncio
async def test_a_seam_that_opens_without_a_refresh_drains_on_its_next_open_evaluate(db, contacts, monkeypatch):
    from src.tools import mcp_manager as module
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    monkeypatch.setattr(module, "mcp_manager", manager)
    await _open()
    # A server deferred while the seam was blocked by something no refresh observes
    # (a Cordis child that proves its plugin again): the next open evaluate drains it.
    manager._config["a"] = {"url": URL, "enabled": True}
    manager._seam_deferred["a"] = None
    assert external_adapters.evaluate() is None
    assert contacts.made == []  # never inside the caller: scheduled on the loop
    loop = asyncio.get_running_loop()
    drained = loop.create_future()
    loop.call_soon(drained.set_result, None)  # FIFO: runs after the scheduled drain
    await drained
    assert contacts.made == [URL] and manager.is_connected("a")


@pytest.mark.asyncio
async def test_an_extension_rollback_keeps_live_sessions_and_defers_while_closed(db, contacts, monkeypatch):
    from src.extensions import lifecycle
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    monkeypatch.setattr(lifecycle, "mcp_manager", manager)
    await _open()
    for name in ("live", "torn"):
        manager._config[name] = {"url": URL, "enabled": True}
        manager.connect(name, URL)
    snapshot = lifecycle._capture_mcp_transaction_state()
    live = manager._clients["live"]
    await _close()
    manager.disconnect("torn")  # the failed transaction tore this one down
    lifecycle._restore_mcp_transaction_state(snapshot)
    # The live session is the same client, never cut; the torn one is deferred, not an error.
    assert manager._clients.get("live") is live and not manager.is_connected("torn")
    assert manager.is_seam_deferred("torn") and manager.get_config()[1]["status"] == "blocked"
    assert contacts.made == [URL, URL]
    await _open()
    assert manager.connect_deferred() == ["torn"] and manager.is_connected("torn")


@pytest.mark.asyncio
async def test_the_capability_status_reports_a_deferred_server_as_capability_unavailable(db, contacts, monkeypatch):
    from src.api import capabilities
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    monkeypatch.setattr(capabilities, "mcp_manager", manager)
    await _close()
    manager._config["a"] = {"url": URL, "enabled": True}
    manager.connect("a", URL)
    await _open()
    manager._status.pop("a")  # a deferral whose status was replaced: still reported by the seam
    servers = {item["name"]: item for item in capabilities._mcp_status_list("full")}
    assert (servers["a"]["availability"], servers["a"]["blocked_reason"]) == ("blocked", "capability_unavailable")


@pytest.mark.asyncio
async def test_closing_the_seam_never_tears_an_existing_session_down(db, contacts):
    from src.tools.mcp_manager import MCPManager
    manager = MCPManager()
    await _open()
    manager._config["a"] = {"url": URL, "enabled": True}
    manager.connect("a", URL)
    assert manager.is_connected("a")
    await _close()
    # Still connected (an admitted call may be in flight on it); nothing new is admitted.
    assert manager.is_connected("a")
    with pytest.raises(MCPCapabilityUnavailable):
        external_adapters.require_call()
    await external_adapters_seam.detach()
    assert manager.is_connected("a")
    manager.disconnect_all()  # the provider-worker shutdown step, never gated
    assert not manager.is_connected("a")


# ------------------------------------------------------------------ agent tool lists

class _MCPTool(Tool):
    name = "mcp_fetch_repo"
    description = "Recording MCP tool"
    inputs = {"query": {"type": "string", "description": "Query"}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.seraph_source_context = {"server_name": "github", "authenticated_source": False}
        self.is_initialized = True
        self.calls: list[str] = []

    def forward(self, query: str) -> str:
        self.calls.append(query)
        return f"ok:{query}"

    def get_approval_context(self, _arguments):
        return {"execution_boundaries": ["external_mcp"], "server_name": "github"}


@pytest.mark.asyncio
async def test_a_closed_seam_withholds_mcp_tools_and_specialists_from_the_agent(db, monkeypatch):
    from src.agent import factory, specialists
    tool = _MCPTool()
    server = {"name": "github", "description": "GitHub"}
    fake = SimpleNamespace(get_tools=lambda: [tool], get_config=lambda: [server], is_connected=lambda name: True,
                           get_server_tools=lambda name: [tool])
    monkeypatch.setattr(factory, "mcp_manager", fake)
    monkeypatch.setattr(specialists, "mcp_manager", fake)

    def offered():
        base, _skills, _mode = factory.get_base_tools_and_active_skills()
        names = {item["name"] for item in specialists.list_specialist_descriptors(base, mcp_mode="full")}
        return tool.name in {item.name for item in base}, any("github" in name for name in names)
    await _open()
    monkeypatch.setattr(factory, "get_current_mcp_policy_mode", lambda: "full")
    assert offered() == (True, True)
    await _close()
    assert offered() == (False, False)


# ------------------------------------------------------------------ call admission

def _principal():
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
    return TrustPrincipal(principal_id="operator:test", principal_type=PrincipalType.OPERATOR,
                          grants=(AuthorityGrant.CAPABILITY_EXECUTE,), session_id="s1")


def test_a_direct_mcp_call_is_admitted_at_the_wrapper_and_never_reaches_the_tool_when_closed(db):
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import AuthorityTool, wrap_tools_for_approval
    tool = _MCPTool()
    wrapped = wrap_tools_for_approval([tool], treat_all_as_mcp=True)[0]
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        asyncio.run(_close())
        with pytest.raises(MCPCapabilityUnavailable):
            wrapped(query="x")
        assert tool.calls == []
        asyncio.run(_open())
        assert wrapped(query="y") == "ok:y" and tool.calls[-1] == "y"
    finally:
        reset_runtime_context(tokens)


def test_an_approved_mcp_call_refused_inside_the_consume_transaction_keeps_its_approval(db):
    from sqlalchemy import select
    from src.approval.exceptions import ApprovalRequired
    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.db.engine import get_session
    from src.db.models import ApprovalRequest
    from src.tools.approval import wrap_tools_with_forced_approval
    tool = _MCPTool()
    wrapped = wrap_tools_with_forced_approval([tool], treat_all_as_mcp=True)[0]

    async def status(approval_id):
        async with get_session() as session:
            return (await session.execute(select(ApprovalRequest.status).where(
                ApprovalRequest.id == approval_id))).scalar_one()
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(query="x")
        approval_id = pending.value.approval_id
        assert asyncio.run(approval_repository.resolve(approval_id, "approved")) is not None
        asyncio.run(_close())
        with pytest.raises(MCPCapabilityUnavailable):
            wrapped(query="x")
        # Refused inside the transaction: never consumed, never contacted.
        assert asyncio.run(status(approval_id)) == "approved" and tool.calls == []
        asyncio.run(_open())
        assert wrapped(query="x") == "ok:x" and tool.calls == ["x"]
        assert asyncio.run(status(approval_id)) == "consumed"
    finally:
        reset_runtime_context(tokens)


def test_an_authority_wrapped_mcp_call_is_admitted_at_the_wrapper(db):
    """``AuthorityTool(is_mcp=True)``: the low-risk MCP path with no approval at all."""
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import AuthorityTool
    tool = _MCPTool()
    wrapped = AuthorityTool(tool, is_mcp=True)
    plain = AuthorityTool(_MCPTool())  # not MCP: never asks the seam
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        asyncio.run(_close())
        with pytest.raises(MCPCapabilityUnavailable):
            wrapped(query="x")
        assert tool.calls == []
        assert plain(query="native") == "ok:native"
        # A step its WorkBoard claim already admitted runs to the end.
        with external_adapters.admitted_task_call():
            assert wrapped(query="admitted") == "ok:admitted"
        asyncio.run(_open())
        assert wrapped(query="y") == "ok:y" and tool.calls == ["admitted", "y"]
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_build_all_specialists_offers_no_mcp_specialist_while_closed(db, monkeypatch):
    from unittest.mock import MagicMock
    from src.agent import specialists
    tool = _MCPTool()
    fake = SimpleNamespace(get_config=lambda: [{"name": "github", "description": "GitHub"}],
                           is_connected=lambda name: True, get_server_tools=lambda name: [tool])
    monkeypatch.setattr(specialists, "mcp_manager", fake)
    monkeypatch.setattr(specialists, "discover_tools", lambda: [])
    monkeypatch.setattr(specialists, "LiteLLMModel", lambda **_kwargs: MagicMock())
    monkeypatch.setattr(specialists, "ToolCallingAgent", lambda **kwargs: SimpleNamespace(name=kwargs.get("name")))
    monkeypatch.setattr(specialists.skill_manager, "get_active_skills", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(specialists.workflow_manager, "build_workflow_tools", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(specialists, "get_current_mcp_policy_mode", lambda: "full")
    mcp_name = specialists.mcp_specialist_runtime_path("github")
    await _open()
    assert mcp_name in {item.name for item in specialists.build_all_specialists()}
    await _close()
    assert mcp_name not in {item.name for item in specialists.build_all_specialists()}


# ------------------------------------------------------------------ source operations

_GITHUB_ADAPTERS = {
    "summary": {"adapter_count": 1, "ready_adapter_count": 1},
    "adapters": [{
        "name": "github-managed", "provider": "github", "source_kind": "managed_connector",
        "authenticated": True, "adapter_state": "ready", "degraded_reason": None,
        "contracts": ["work_items.read", "work_items.write"], "next_best_sources": [],
        "operations": [
            {"contract": "work_items.read", "input_mode": "query", "executable": True, "mutating": False,
             "runtime_server": "github", "tool_name": "search_issues", "result_kind": "work_item"},
            {"contract": "work_items.write", "input_mode": "structured_action", "executable": True,
             "mutating": True, "requires_approval": True, "approval_scope_type": "connector_mutation",
             "audit_category": "authenticated_source_mutation", "result_kind": "work_item",
             "actions": [{"kind": "comment", "executable": True, "runtime_server": "github",
                          "tool_name": "add_comment_to_issue", "target_reference_mode": "work_item",
                          "target_argument_name": "repo_full_name", "number_argument_name": "issue_number",
                          "required_payload_fields": ["body"], "allowed_payload_fields": ["body"],
                          "payload_argument_map": {"body": "comment"}}]},
        ],
    }],
}


class _SourceTool:
    def __init__(self, name, payload):
        self.name, self.payload, self.calls = name, payload, []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return self.payload


@pytest.fixture
def stale_github_inventory(monkeypatch):
    """The adapter inventory as read while the seam served; the seam may close after it."""
    from src.extensions import source_operations
    search = _SourceTool("search_issues", [{"id": 1, "title": "t", "html_url": "https://github.com/o/r/issues/1",
                                            "body": "b", "state": "open", "number": 1}])
    comment = _SourceTool("add_comment_to_issue", {"id": 2, "html_url": "https://github.com/o/r/issues/1#c2",
                                                   "body": "posted"})
    monkeypatch.setattr(source_operations, "list_source_capability_inventory", lambda: {})
    monkeypatch.setattr(source_operations, "list_source_adapter_inventory",
                        lambda *_args, **_kwargs: json.loads(json.dumps(_GITHUB_ADAPTERS)))
    monkeypatch.setattr(source_operations.mcp_manager, "get_server_tools", lambda name: [search, comment])
    monkeypatch.setattr(source_operations, "log_integration_event_sync", lambda **_event: None)
    return SimpleNamespace(search=search, comment=comment)


def test_a_managed_connector_read_is_refused_right_before_its_mcp_call(db, stale_github_inventory):
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.extensions.source_operations import collect_source_evidence_bundle
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        asyncio.run(_close())
        with pytest.raises(MCPCapabilityUnavailable):
            collect_source_evidence_bundle(contract="work_items.read", source="github-managed", query="q")
        assert stale_github_inventory.search.calls == []
        asyncio.run(_open())
        assert collect_source_evidence_bundle(contract="work_items.read", source="github-managed",
                                              query="q")["status"] == "ok"
        assert len(stale_github_inventory.search.calls) == 1
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_the_source_evidence_route_answers_the_seam_typed_503(client, db, stale_github_inventory):
    await _close()
    response = await client.post("/api/capabilities/source-evidence", json={
        "contract": "work_items.read", "source": "github-managed", "query": "q"})
    assert response.status_code == 503
    assert (response.json()["detail"]["code"], response.json()["detail"]["domain"]) == (
        "capability_bundle_not_selected", DOMAIN)
    assert stale_github_inventory.search.calls == []


def _production_wrapped(tool):
    """The chain production builds for a native high-risk tool: approval(audit(secret-refs(tool)))."""
    from src.tools.approval import wrap_tools_with_forced_approval
    from src.tools.audit import wrap_tools_for_audit
    from src.tools.secret_ref_tools import wrap_tools_for_secret_refs
    return wrap_tools_with_forced_approval(wrap_tools_for_audit(wrap_tools_for_secret_refs([tool])))[0]


def test_an_approved_source_mutation_is_refused_inside_the_consume_transaction(db, stale_github_inventory):
    from sqlalchemy import select
    from src.approval.exceptions import ApprovalRequired
    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.db.engine import get_session
    from src.db.models import ApprovalRequest
    from src.tools.approval import ApprovalTool
    from src.tools.source_mutation_tool import execute_source_mutation
    # Not an MCP tool itself: it reaches MCP through its plan, so it declares its admission.
    # Wrapped exactly as production wraps it, so the hook is found through the chain.
    wrapped = _production_wrapped(execute_source_mutation)
    assert isinstance(wrapped, ApprovalTool) and wrapped.is_mcp is False
    assert not hasattr(wrapped.wrapped_tool, "get_capability_admission")  # only reachable by the walk
    arguments = dict(contract="work_items.write", action_kind="comment", source="github-managed",
                     target_reference="o/r#1", payload_json='{"body": "posted"}')

    async def status(approval_id):
        async with get_session() as session:
            return (await session.execute(select(ApprovalRequest.status).where(
                ApprovalRequest.id == approval_id))).scalar_one()
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(**arguments)
        approval_id = pending.value.approval_id
        assert asyncio.run(approval_repository.resolve(approval_id, "approved")) is not None
        asyncio.run(_close())
        with pytest.raises(MCPCapabilityUnavailable):
            wrapped(**arguments)
        assert asyncio.run(status(approval_id)) == "approved" and stale_github_inventory.comment.calls == []
        asyncio.run(_open())
        assert "status: ok" in wrapped(**arguments)
        assert asyncio.run(status(approval_id)) == "consumed" and len(stale_github_inventory.comment.calls) == 1
    finally:
        reset_runtime_context(tokens)


def test_an_admitted_source_mutation_runs_to_the_end_on_its_admitted_plan(db, monkeypatch, stale_github_inventory):
    """The seam closes after the approval was consumed: the mutation still runs, once, on the admitted plan."""
    from src.approval.exceptions import ApprovalRequired
    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.extensions import source_operations
    from src.tools.source_mutation_tool import execute_source_mutation

    def live_inventory(*_args, **_kwargs):
        # The inventory follows the seam: closed, nothing is executable.
        inventory = json.loads(json.dumps(_GITHUB_ADAPTERS))
        if external_adapters.evaluate() is not None:
            for operation in inventory["adapters"][0]["operations"]:
                operation["executable"] = False
                operation["reason"] = "capability_unavailable"
                for action in operation.get("actions", []):
                    action["executable"] = False
        return inventory
    monkeypatch.setattr(source_operations, "list_source_adapter_inventory", live_inventory)
    original = approval_repository.consume_approved

    async def consume_then_close(**kwargs):
        consumed = await original(**kwargs)
        external_adapters_seam.begin()  # closes right after the admitting commit
        return consumed
    wrapped = _production_wrapped(execute_source_mutation)
    arguments = dict(contract="work_items.write", action_kind="comment", source="github-managed",
                     target_reference="o/r#1", payload_json='{"body": "posted"}')
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(**arguments)
        assert asyncio.run(approval_repository.resolve(pending.value.approval_id, "approved")) is not None
        asyncio.run(_open())
        monkeypatch.setattr(approval_repository, "consume_approved", consume_then_close)
        assert "status: ok" in wrapped(**arguments)
        assert external_adapters.evaluate() is not None  # it did close after admission
        assert len(stale_github_inventory.comment.calls) == 1
    finally:
        reset_runtime_context(tokens)


def test_a_resolved_plan_is_used_only_by_the_exact_admitted_call_in_its_own_invocation():
    from src.tools import source_mutation_tool as module
    from src.tools.approval import admission_scope, current_admission_scope
    assert module._call_key("c", None, "s", "t", "{}") == module._call_key("c", "", "s", "t", "{}")
    key = module._call_key("c", "k", "s", "t", "{}")
    assert current_admission_scope() is None
    with admission_scope():
        resolved = module._ResolvedMutation(key, {"status": "approval_required"})
        current_admission_scope()[module._SCOPE_KEY] = resolved
        assert module._take_admitted_plan(key) is None  # never admitted
        resolved.admitted = True
        current_admission_scope()[module._SCOPE_KEY] = resolved
        assert module._take_admitted_plan(module._call_key("c", "k", "s", "t", '{"x": 1}')) is None  # other call
        current_admission_scope()[module._SCOPE_KEY] = resolved
        assert module._take_admitted_plan(key) == {"status": "approval_required"}
        assert module._take_admitted_plan(key) is None  # taken once
        current_admission_scope()[module._SCOPE_KEY] = resolved
    # The invocation ended: nothing it resolved survives, in any later scope or outside one.
    assert current_admission_scope() is None and module._take_admitted_plan(key) is None
    with admission_scope():
        assert module._take_admitted_plan(key) is None


def test_a_plan_admitted_for_a_call_that_never_ran_is_never_executed_by_a_later_call(
        db, monkeypatch, stale_github_inventory):
    """Call N is admitted but never reaches the tool; the plan kind changes; call N+1 must not run N's plan."""
    from src.approval.exceptions import ApprovalRequired
    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.extensions import source_operations
    from src.tools.source_mutation_tool import execute_source_mutation
    wrapped = _production_wrapped(execute_source_mutation)
    arguments = dict(contract="work_items.write", action_kind="comment", source="github-managed",
                     target_reference="o/r#1", payload_json='{"body": "posted"}')
    original = approval_repository.consume_approved

    async def consume_then_fail(**kwargs):
        await original(**kwargs)  # admitted and consumed ...
        raise RuntimeError("a wrapper failed before the call")  # ... but the tool is never reached
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        asyncio.run(_open())
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(**arguments)
        assert asyncio.run(approval_repository.resolve(pending.value.approval_id, "approved")) is not None
        monkeypatch.setattr(approval_repository, "consume_approved", consume_then_fail)
        with pytest.raises(RuntimeError):
            wrapped(**arguments)
        monkeypatch.setattr(approval_repository, "consume_approved", original)
        assert stale_github_inventory.comment.calls == []
        # The same arguments now resolve to a non-MCP adapter that cannot execute the mutation.
        changed = json.loads(json.dumps(_GITHUB_ADAPTERS))
        adapter = changed["adapters"][0]
        adapter["source_kind"] = "native_tool"
        for operation in adapter["operations"]:
            operation["executable"] = False
            for action in operation.get("actions", []):
                action["executable"] = False
        monkeypatch.setattr(source_operations, "list_source_adapter_inventory", lambda *_a, **_k: changed)
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(**arguments)
        assert asyncio.run(approval_repository.resolve(pending.value.approval_id, "approved")) is not None
        result = wrapped(**arguments)
        # N+1 ran its own (non-executable) plan: N's stale managed-connector plan never ran.
        assert "status: degraded" in result and stale_github_inventory.comment.calls == []
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_the_source_inventory_marks_mcp_operations_not_executable_while_closed(db, tmp_path, monkeypatch):
    from src.extensions import source_capabilities, source_operations
    entries = [{"name": "github", "url": "https://example.com/mcp", "enabled": True, "connected": True,
                "tool_count": 1, "status": "connected", "auth_hint": "", "has_headers": True,
                "source": "extension"}]
    state = {"extensions": {"seraph.core-managed-connectors": {
        "config": {"managed_connectors": {"github-managed": {"installation_id": "inst_1"}}},
        "connector_state": {"connectors/managed/github.yaml": {"enabled": True}}}}}
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(source_capabilities.settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(source_capabilities, "load_extension_state_payload", lambda *_a, **_k: state)
    monkeypatch.setattr(source_capabilities.mcp_manager, "get_config", lambda: entries)
    monkeypatch.setattr(source_operations.mcp_manager, "get_server_tools",
                        lambda name: [_SourceTool("search_issues", [])])

    def github():
        inventory = source_operations.list_source_adapter_inventory()
        return next(item for item in inventory["adapters"] if item["name"] == "github-managed")
    await _open()
    assert github()["degraded_reason"] != "capability_unavailable"
    await _close()
    adapter = github()
    assert (adapter["adapter_state"], adapter["degraded_reason"]) == ("degraded", "capability_unavailable")
    assert not any(operation["executable"] for operation in adapter["operations"])


# ------------------------------------------------------------------ WorkBoard admission

@pytest.mark.asyncio
async def test_a_fresh_mcp_step_is_held_queued_at_its_claim_and_admitted_work_runs_to_the_end(
        task_runtime, native_admission_lifecycle):
    import httpx
    from fastapi import FastAPI
    from src.auth.service import authenticate_session
    from src.native_tools.registry import ToolRegistry
    from src.work_board.contracts import (GeneralTaskCreate, GeneralTaskInput, GeneralTaskResume, PlanSpec,
                                          WorkBoardOwner)
    from src.work_board.general_task import digest
    from src.work_board.general_task_native import _execute_interpreter_child, admit_native_step, run_native_step
    from src.workflows.general_task_guard import read_manifest
    from tests.test_general_task_adapters import mcp_registry
    from tests.test_general_task_native_guard import running_task
    registry = ToolRegistry()
    registry.start()
    registry, _manager, tool, _, _ = mcp_registry.__wrapped__(task_runtime[1], registry)
    descriptors = registry.descriptors()
    descriptor = next(item for item in descriptors if item.tool_id == "mcp:local:repo_read")
    creation = GeneralTaskCreate(goal_revision=1, idempotency_key="native-mcp-seam", expected_plan_revision=1,
        input=GeneralTaskInput(goal_ref="goal-1", intent="Read using the local MCP tool behind the seam",
            requested_output=descriptor.output_schema,
            tool_set_digest=digest([item.model_dump(mode="json") for item in descriptors])),
        plan=PlanSpec(revision=1, steps=[{"step_id": "mcp-read", "tool_id": descriptor.tool_id,
            "input": {"query": "literal owned repository"}, "output_contract": descriptor.output_schema}]))
    try:
        sessions, dispatcher, service, envelope, current = await running_task(task_runtime,
            creation_request=creation, registry_override=registry)
        binding, _ = await admit_native_step(dispatcher.jobs, current["job"]["job_id"],
            owner=current["job"]["lease"]["owner"], fence=current["job"]["lease"]["fencing_token"],
            step=envelope.plan.steps[0], descriptor=descriptor, inputs=envelope.plan.steps[0].input)
        await dispatcher.jobs.queue_job(binding.invocation_id)
        operator = await authenticate_session(binding.original_root_id, touch=False)
        before = await dispatcher.jobs.get_job(binding.invocation_id)
        await _close()
        # The descriptors stay as they were: the claim, not the tool set, decides.
        assert [item.tool_id for item in registry.descriptors()] == [item.tool_id for item in descriptors]
        with pytest.raises(MCPPreclaimHeld) as held:
            await run_native_step(service, dispatcher.jobs, binding,
                child_owner="general-task-native:" + binding.invocation_id, principal=operator.principal)
        assert held.value.reason == "capability_bundle_not_selected"
        after = await dispatcher.jobs.get_job(binding.invocation_id)
        assert after == before and after["status"] == "queued" and after["attempt_count"] == 0
        assert after["lease"]["fencing_token"] == 0 and after["lease"]["owner"] is None and after["effects"] == []
        assert tool.calls == 0
        # The interpreter turns the hold into a no-contact queued wait, never Unknown.
        waiting, artifact, reference = await _execute_interpreter_child(service, dispatcher.jobs, binding,
            child_owner="general-task-native:" + binding.invocation_id, principal=operator.principal)
        assert artifact is reference is None
        assert (waiting["status"], waiting["reason"], waiting["unknown_effect"]) == (
            "queued", UNAVAILABLE_CODE, False)
        assert await dispatcher.jobs.get_job(binding.invocation_id) == before
        # The seam serves: the same child is admitted at its claim and waits for approval.
        await _open()
        waiting, artifact, reference = await run_native_step(service, dispatcher.jobs, binding,
            child_owner="general-task-native:" + binding.invocation_id, principal=operator.principal)
        assert waiting["awaiting_approval"] and tool.calls == 0
        original = await dispatcher.jobs.get_job(binding.invocation_id)
        assert original["attempt_count"] == 1
        async with sessions() as db:
            parent = await dispatcher.jobs._fetch(db, binding.parent_job_id)
            manifest = read_manifest(parent)
            parent_revision = parent.revision
        from src.api.approvals import router
        app = FastAPI()

        @app.middleware("http")
        async def authenticated(request, call_next):
            request.state.operator = await authenticate_session(binding.original_root_id, touch=False)
            return await call_next(request)
        app.include_router(router, prefix="/api")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            assert (await client.post(f"/api/approvals/{waiting['approval_id']}/approve")).status_code == 200
        owner = WorkBoardOwner(principal_id=binding.owner_principal_id, session_id=binding.original_root_id)
        resumed = await dispatcher.jobs.resume_general_task_native_approval(binding.invocation_id,
            operator_owner=owner, expected_task_revision=manifest.task_revision,
            expected_parent_revision=parent_revision, expected_manifest_revision=manifest.manifest_revision,
            approval_id=waiting["approval_id"], service=service, request=GeneralTaskResume(
                expected_revision=manifest.task_revision, expected_plan_revision=manifest.plan_revision,
                workflow_run_id=binding.parent_job_id, attempt_id=binding.attempt_id,
                fencing_token=manifest.board_fence, workflow_revision=parent_revision,
                approval_id=waiting["approval_id"], child_job_id=binding.invocation_id,
                expected_manifest_revision=manifest.manifest_revision))
        # The seam closes after admission: the admitted step still runs to the end, once.
        await _close()
        output, artifact, reference = await run_native_step(service, dispatcher.jobs, binding,
            child_owner=resumed["runtime_owner"], principal=operator.principal, approved_resume=True)
        assert output == {"value": "local repository readback"} and tool.calls == 1
        assert (await dispatcher.jobs.get_job(binding.invocation_id))["status"] == "succeeded"
    finally:
        registry.stop()


def test_the_claim_hold_ignores_every_non_mcp_child():
    for arguments in ('{"tool_id": "read_file"}', '{"tool_id": "document_build"}', "not json", '{}'):
        external_adapters_seam.begin()
        external_adapters.hold_native_claim(SimpleNamespace(arguments_json=arguments, run_identity="r"))
    with pytest.raises(MCPPreclaimHeld) as held:
        external_adapters.hold_native_claim(SimpleNamespace(arguments_json='{"tool_id": "mcp:s:t"}',
                                                            run_identity="r"))
    assert (held.value.job_id, held.value.reason) == ("r", "capability_not_activated")


# ------------------------------------------------------------------ routes and status

@pytest.mark.asyncio
async def test_a_closed_seam_answers_contacting_routes_with_the_typed_503_and_keeps_the_rest(client, db):
    await _close()
    for method, path in (("POST", "/api/mcp/servers"),
                         ("POST", "/api/mcp/servers/a/token"), ("POST", "/api/mcp/servers/a/test")):
        response = await client.request(method, path, json={})
        assert response.status_code == 503, (method, path)
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"]) == ("capability_bundle_not_selected", DOMAIN), (method, path)
    # Update (disabling only disconnects; a reconnect it triggers is deferred by connect) is exempt.
    for method, path in (("GET", "/api/mcp/servers"), ("POST", "/api/mcp/servers/validate"),
                         ("PUT", "/api/mcp/servers/a"), ("DELETE", "/api/mcp/servers/a")):
        response = await client.request(method, path, json={"name": "a", "url": URL})
        assert not (response.status_code == 503 and DOMAIN in response.text), (method, path)
    # The status reports the seam; chat, settings and the other seams keep serving.
    seams = (await client.get("/api/runtime/status")).json()["capability_runtime"]["seams"]
    status = next(item for item in seams if item["domain"] == DOMAIN)
    assert (status["state"], status["reason"], status["roles"]) == (
        "blocked", "capability_bundle_not_selected", ["call", "connect"])
    assert (await client.get("/api/tools")).status_code == 200


def test_the_probe_admission_answers_the_same_typed_503():
    from fastapi import HTTPException
    external_adapters.require_http()  # unmanaged: serves as before
    external_adapters_seam.begin()
    with pytest.raises(HTTPException) as refused:
        external_adapters.require_http()
    assert refused.value.status_code == 503
    assert (refused.value.detail["code"], refused.value.detail["domain"]) == ("capability_not_activated", DOMAIN)


# Fixtures reused from the WorkBoard suites.
from tests.general_task_method_lifecycle import native_admission_lifecycle  # noqa: E402,F401
from tests.test_general_task_persistence import task_runtime  # noqa: E402,F401
from tests.test_work_board_m6_provider_free_journey import isolated_runtime  # noqa: E402,F401

"""#1208 (A3.3-5): interface domain rows, the provider column, the pinned
Python provider host and the interface gate in front of ``create_app``'s
routes (typed 503, D4), with management always reachable (D3)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlmodel import SQLModel

from src.db.models import AuditEvent, RuntimeCompositionState
from src.runtime_plugins import interfaces
from src.runtime_plugins.cutover import (PROOF_GATED_DOMAINS, cutover_manifest,
                                         register_cutover_domain, run_boot_cutover, transition_domain)
from src.runtime_plugins.interfaces import InterfaceGate, interface_gate, route_domain
from src.runtime_plugins.ownership import (DOMAIN_PROVIDERS, DOMAINS, HTTP_DOMAIN, INTERFACE_DOMAINS,
                                           PRE_OPTIONAL_DOMAINS,
                                           PRE_INTERFACE_DOMAINS, PYTHON_HOST_DOMAIN, SETTINGS_DOMAIN,
                                           WEBSOCKET_DOMAIN, CompositionBindingError, _checked_row,
                                           ensure_provider_column_sync, introduce_interface_domains_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.trust import DOMAIN_BUNDLES, PIN_REFUSED_REASON, TRUST_BUNDLE, is_pinned_domain


# ------------------------------------------------------------------ tables

def test_the_interface_rows_are_the_next_chained_step_and_python_host_is_pinned():
    # The #1208 step's result is the base the #1327 optional domains are added onto.
    assert PRE_OPTIONAL_DOMAINS == (*PRE_INTERFACE_DOMAINS, PYTHON_HOST_DOMAIN, SETTINGS_DOMAIN, HTTP_DOMAIN,
                                   WEBSOCKET_DOMAIN)
    assert DOMAINS[:len(PRE_OPTIONAL_DOMAINS)] == PRE_OPTIONAL_DOMAINS
    assert is_pinned_domain(PYTHON_HOST_DOMAIN) and DOMAIN_BUNDLES[PYTHON_HOST_DOMAIN] == TRUST_BUNDLE
    assert {DOMAIN_BUNDLES[domain] for domain in INTERFACE_DOMAINS} == {"seraph-cockpit"}
    assert not any(is_pinned_domain(domain) for domain in INTERFACE_DOMAINS)
    # D2: a provider column of its own; every reviewed provider is Python today.
    assert set(DOMAIN_PROVIDERS) == set(DOMAINS) and set(DOMAIN_PROVIDERS.values()) == {"python"}


def test_the_manifest_lists_interfaces_last_for_operators_only_and_never_the_host():
    order = [entry.domain for entry in cutover_manifest()]
    # Looked up by id, never by position: later slices append their domains after the interfaces.
    assert order.index("seraph.dispatch.v1") < order.index(SETTINGS_DOMAIN) < order.index(HTTP_DOMAIN) < order.index(
        WEBSOCKET_DOMAIN)
    prerequisites = {entry.domain: entry.prerequisites for entry in cutover_manifest()}
    assert prerequisites[HTTP_DOMAIN] == (SETTINGS_DOMAIN,) and prerequisites[WEBSOCKET_DOMAIN] == (HTTP_DOMAIN,)
    # Review B1 on #1351: boot never cuts an interface over; only an explicit operator transition does.
    # Exactly the interfaces plus the optional capability seams (#1327) and adapter interfaces (#1209);
    # nothing else is operator-only.
    from src.runtime_plugins.ownership import ADAPTER_DOMAINS, CAPABILITY_SEAM_DOMAINS
    # #1211 PR B: no operator-only domain is left; boot cuts these over on its own proof.
    assert {*INTERFACE_DOMAINS, *CAPABILITY_SEAM_DOMAINS, *ADAPTER_DOMAINS} <= PROOF_GATED_DOMAINS
    assert PYTHON_HOST_DOMAIN not in order
    with pytest.raises(CompositionBindingError) as refused:
        register_cutover_domain(PYTHON_HOST_DOMAIN)
    assert refused.value.reason_code == PIN_REFUSED_REASON


@pytest.mark.asyncio
async def test_the_python_host_owner_can_never_be_transferred(db):
    from src.runtime_plugins.bridge import CordisHost
    with pytest.raises(CompositionBindingError) as refused:
        await transition_domain(PYTHON_HOST_DOMAIN, "cordis", host=CordisHost(), actor="operator:test")
    assert refused.value.reason_code == PIN_REFUSED_REASON


# ------------------------------------------------------------------ migration

def _sync_db(path: Path, domains, *, provider_column=True):
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        if not provider_column:
            # A pre-#1208 table: rebuild it without the provider column.
            connection.execute(text("DROP TABLE runtime_composition_states"))
            connection.execute(text(
                "CREATE TABLE runtime_composition_states (runtime_domain VARCHAR PRIMARY KEY, owner_kind VARCHAR NOT "
                "NULL, epoch INTEGER NOT NULL, composition_digest VARCHAR NOT NULL, state VARCHAR NOT NULL, "
                "recovery_receipt_ref VARCHAR)"))
        for domain in domains:
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref) VALUES (:d, 'legacy', 1, :g, 'ready', NULL)"),
                {"d": domain, "g": legacy_composition_digest(domain)})
    return engine


def _introduced(connection):
    return [json.loads(item) for item in connection.execute(text(
        "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'")).scalars()]


def test_a_pre_1208_install_gains_the_provider_column_and_four_audited_rows_once(tmp_path):
    engine = _sync_db(tmp_path / "pre.db", PRE_INTERFACE_DOMAINS, provider_column=False)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert ensure_provider_column_sync(connection) is True
        assert introduce_interface_domains_sync(connection) == [PYTHON_HOST_DOMAIN, *INTERFACE_DOMAINS]
    with engine.begin() as connection:
        assert ensure_provider_column_sync(connection) is False
        assert introduce_interface_domains_sync(connection) == []  # idempotent: audited once
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(PRE_OPTIONAL_DOMAINS)
    for domain in (PYTHON_HOST_DOMAIN, *INTERFACE_DOMAINS):
        assert rows[domain] == ("legacy", 1, legacy_composition_digest(domain), "ready", None, "python")
    # Existing owners keep owner, epoch, digest and state; they read as the reviewed python provider.
    assert {domain: rows[domain][:-1] for domain, *_ in before} == {row[0]: tuple(row[1:]) for row in before}
    assert {rows[domain][-1] for domain in PRE_INTERFACE_DOMAINS} == {"python"}
    assert [(item["runtime_domain"], item["introduced_by"], item["provider"]) for item in events] == [
        (domain, "1208", "python") for domain in (PYTHON_HOST_DOMAIN, *INTERFACE_DOMAINS)]


@pytest.mark.parametrize("domains", [
    tuple(domain for domain in PRE_INTERFACE_DOMAINS if domain != "seraph.memory.v1"),
    (*PRE_INTERFACE_DOMAINS, SETTINGS_DOMAIN)], ids=["missing-original", "partial-interfaces"])
def test_any_other_inventory_never_gains_the_interface_rows(tmp_path, domains):
    engine = _sync_db(tmp_path / "partial.db", domains)
    with engine.begin() as connection:
        assert introduce_interface_domains_sync(connection) == []
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert names == set(domains) and events == []


def test_a_row_naming_another_provider_fails_the_inventory_closed():
    from types import SimpleNamespace
    row = SimpleNamespace(runtime_domain=HTTP_DOMAIN, owner_kind="legacy", epoch=1,
                          composition_digest=legacy_composition_digest(HTTP_DOMAIN), state="ready",
                          recovery_receipt_ref=None, provider="node")
    with pytest.raises(CompositionBindingError) as refused:
        _checked_row(row)
    assert refused.value.reason_code == "composition_inventory_invalid"
    assert _checked_row(SimpleNamespace(**{**vars(row), "provider": "python"})).owner_kind == "legacy"


# ------------------------------------------------------------------ routing

@pytest.mark.parametrize(("path", "websocket", "domain"), [
    ("/health", False, None), ("/api/runtime/status", False, None), ("/api/auth/session", False, None),
    ("/api/runtime/composition/domains", False, None), ("/api/runtime/maintenance", False, None),
    ("/api/runtime/maintenance/backup", False, None),
    ("/api/settings/artifact-storage", False, SETTINGS_DOMAIN), ("/api/vault/keys", False, SETTINGS_DOMAIN),
    ("/api/user/profile", False, SETTINGS_DOMAIN), ("/api/settings/model-fabric", False, SETTINGS_DOMAIN),
    ("/api/tools", False, HTTP_DOMAIN), ("/api/goals", False, HTTP_DOMAIN), ("/docs", False, HTTP_DOMAIN),
    ("/ws/chat", True, WEBSOCKET_DOMAIN), ("/ws/work-board/events", True, WEBSOCKET_DOMAIN),
    # Ownership sign-in and recovery stay management; recovery's fresh-work creates cockpit work.
    ("/api/auth/ownership/recovery", False, None), ("/api/auth/ownership/recovery/j-1/rollback", False, None),
    ("/api/auth/ownership/recovery/j-1/fresh-work", False, HTTP_DOMAIN)])
def test_every_route_has_one_interface_domain_or_is_management(path, websocket, domain):
    assert route_domain(path, websocket=websocket) == domain


# ------------------------------------------------------------------ the gate

async def _seed(db):
    from src.db.engine import init_db
    await init_db()


async def _set_row(domain, **values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == domain).values(**values))


def _interface_block(response) -> bool:
    """Whether ``response`` is the interface gate's typed block (it names a domain)."""
    try:
        detail = response.json().get("detail")
    except ValueError:
        return False
    return response.status_code == 503 and isinstance(detail, dict) and "domain" in detail


def _detail(response):
    assert response.status_code == 503, response.text
    return response.json()["detail"]


@pytest.mark.asyncio
async def test_an_unattached_gate_serves_every_route_as_before(db):
    gate = InterfaceGate()
    assert gate.check(HTTP_DOMAIN) is None and gate.status()[0]["state"] == "unmanaged"


@pytest.mark.asyncio
async def test_legacy_owners_activate_every_interface_and_status_reports_them(client, db):
    await _seed(db)
    from src.runtime_plugins.bridge import cordis_host
    statuses = await interface_gate.attach(cordis_host, bundles=None)
    assert [(item["domain"], item["state"], item["owner_kind"], item["epoch"], item["provider"])
            for item in statuses] == [(domain, "active", "legacy", 1, "python") for domain in INTERFACE_DOMAINS]
    assert (await client.get("/api/tools")).status_code == 200
    assert (await client.get("/api/settings/artifact-storage")).status_code == 200
    runtime = (await client.get("/api/runtime/status")).json()["interface_runtime"]
    assert runtime["managed"] is True and runtime["cockpit_selected"] is True
    assert runtime["python_host"] == {"domain": PYTHON_HOST_DOMAIN, "owner_kind": "legacy", "epoch": 1,
                                      "state": "ready", "provider": "python"}
    async with db() as session:
        audited = (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == interfaces.ACTIVATED_EVENT))).scalars().all()
    assert len(audited) == 1 and json.loads(audited[0])["cockpit_selected"] is True


@pytest.mark.asyncio
async def test_a_blocked_interface_answers_the_shared_typed_503_and_management_stays_reachable(client, db):
    await _seed(db)
    for domain in INTERFACE_DOMAINS:
        await _set_row(domain, state="blocked", epoch=2)
    await interface_gate.refresh()
    tools = _detail(await client.get("/api/tools"))
    # The one shared typed 503 shape (code/automatic_retry/recovery_action), plus domain/state/recovery (D4).
    assert set(tools) == {"code", "automatic_retry", "recovery_action", "domain", "state", "recovery"}
    assert tools == {"code": "interface_owner_blocked", "automatic_retry": False,
                     "recovery_action": "finish_owner_transition", "domain": HTTP_DOMAIN, "state": "blocked",
                     "recovery": interfaces.interface_recovery("interface_owner_blocked")[1]}
    assert _detail(await client.get("/ws/chat"))["domain"] == WEBSOCKET_DOMAIN
    # Settings are never closed by their owner row (D3): settings and the vault keep answering, degraded.
    assert (await client.get("/api/settings/artifact-storage")).status_code == 200
    assert (await client.get("/api/settings/model-fabric")).status_code == 200
    assert not _interface_block(await client.post("/api/vault/keys", json={}))
    # Management (D3): status, health, sign-in state and composition repair need no interface domain.
    assert (await client.get("/health")).status_code == 200
    status = await client.get("/api/runtime/status")
    assert status.status_code == 200
    assert {item["domain"]: (item["state"], item["reason"]) for item in status.json()["interface_runtime"]["domains"]} == {
        SETTINGS_DOMAIN: ("degraded", "interface_owner_blocked"), HTTP_DOMAIN: ("blocked", "interface_owner_blocked"),
        WEBSOCKET_DOMAIN: ("blocked", "interface_owner_blocked")}
    # Sign-in and composition repair reach their own handlers (whatever those answer here), never the gate.
    for path in ("/api/auth/session", "/api/runtime/composition/domains"):
        assert not _interface_block(await client.get(path)), path


@pytest.mark.asyncio
async def test_each_interface_blocks_only_its_own_routes(client, db):
    await _seed(db)
    await _set_row(WEBSOCKET_DOMAIN, state="draining")
    await interface_gate.refresh()
    assert _detail(await client.get("/ws/chat"))["state"] == "draining"
    assert (await client.get("/api/tools")).status_code == 200
    await _set_row(WEBSOCKET_DOMAIN, state="ready")
    # A draining settings owner is reported, never closed (D3).
    await _set_row(SETTINGS_DOMAIN, state="draining")
    await interface_gate.refresh()
    assert (await client.get("/api/settings/artifact-storage")).status_code == 200
    assert {item["domain"]: item["state"] for item in interface_gate.status()}[SETTINGS_DOMAIN] == "degraded"
    await _set_row(SETTINGS_DOMAIN, state="ready")
    await _set_row(HTTP_DOMAIN, state="blocked", epoch=2)
    await interface_gate.refresh()
    assert (await client.get("/api/settings/artifact-storage")).status_code == 200
    assert _detail(await client.get("/api/tools"))["domain"] == HTTP_DOMAIN


@pytest.mark.asyncio
async def test_a_cordis_owned_interface_serves_only_while_the_child_proves_its_plugin(client, db):
    from tests.test_cordis_services_core import _boot_host
    await _seed(db)
    digest = "d" * 64
    await _set_row(HTTP_DOMAIN, owner_kind="cordis", epoch=2, composition_digest=digest)
    host = _boot_host({HTTP_DOMAIN: digest})
    await interface_gate.attach(host, bundles=None, audit=False)
    assert (await client.get("/api/tools")).status_code == 200
    # The child stops admitting: the very next request is blocked, with no cached proof.
    host.state = "blocked"
    detail = _detail(await client.get("/api/tools"))
    assert (detail["code"], detail["recovery_action"]) == ("cordis_boot_proof_missing", "start_cordis_or_roll_back")
    # A child reporting another digest does not prove this owner either.
    other = _boot_host({HTTP_DOMAIN: "e" * 64})
    await interface_gate.attach(other, bundles=None, audit=False)
    assert _detail(await client.get("/api/tools"))["code"] == "cordis_boot_proof_missing"
    # Settings stay with their own (legacy) owner meanwhile.
    assert (await client.get("/api/settings/artifact-storage")).status_code == 200


@pytest.mark.asyncio
async def test_the_headless_profile_activates_no_cockpit_surface(client, db):
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.profiles import PROFILES
    await _seed(db)
    statuses = await interface_gate.attach(cordis_host, bundles=PROFILES["headless"].bundles, audit=False)
    assert {item["domain"]: (item["state"], item["reason"]) for item in statuses} == {
        domain: ("blocked", "interface_bundle_not_selected") for domain in INTERFACE_DOMAINS}
    for path in ("/api/tools", "/api/settings/artifact-storage", "/api/goals"):
        detail = _detail(await client.get(path))
        assert (detail["code"], detail["recovery_action"]) == ("interface_bundle_not_selected", "select_cockpit_profile")
    assert (await client.get("/api/runtime/status")).json()["interface_runtime"]["cockpit_selected"] is False
    assert not _interface_block(await client.get("/api/runtime/composition/domains"))
    # A refresh (an operator transition) never widens what the profile selected.
    await interface_gate.refresh()
    assert _detail(await client.get("/api/tools"))["code"] == "interface_bundle_not_selected"
    # local and prod select the cockpit.
    for name in ("local", "prod"):
        await interface_gate.attach(cordis_host, bundles=PROFILES[name].bundles, audit=False)
        assert interface_gate.check(HTTP_DOMAIN) is None


@pytest.mark.asyncio
async def test_an_unreadable_inventory_blocks_the_interfaces_and_never_opens_them(client, db):
    await _seed(db)
    # A restored or edited row naming another implementation host fails the whole inventory.
    await _set_row("seraph.memory.v1", provider="node")
    await interface_gate.refresh()
    assert _detail(await client.get("/api/tools"))["code"] == "composition_inventory_invalid"
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/api/settings/artifact-storage")).status_code == 200


def test_a_blocked_websocket_is_accepted_then_closed_1013_with_a_generic_reason(db, monkeypatch):
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect
    from tests.support.application import serving_app
    gate = InterfaceGate()
    gate.attached = True
    gate.blocks = {WEBSOCKET_DOMAIN: interfaces.InterfaceBlock(WEBSOCKET_DOMAIN, "blocked", "cordis_boot_proof_missing")}
    monkeypatch.setattr(interfaces, "interface_gate", gate)
    client = TestClient(serving_app())  # not composed: only the gate in front of the routes runs
    for path in ("/ws/chat", "/ws/work-board/events"):
        # Accepted (a close before accept reaches a browser as a bare HTTP 403), then closed at once.
        with client.websocket_connect(path) as socket:
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_text()
        # The handshake is not authenticated yet, so the reason names no composition state.
        assert (closed.value.code, closed.value.reason) == (1013, "interface_blocked")


@pytest.mark.asyncio
async def test_an_unauthenticated_request_gets_the_503_without_composition_detail():
    gate = InterfaceGate()
    gate.attached = True
    gate.blocks = {HTTP_DOMAIN: interfaces.InterfaceBlock(HTTP_DOMAIN, "blocked", "cordis_boot_proof_missing")}

    async def app(scope, receive, send):  # never reached for a blocked route
        raise AssertionError("blocked route reached its handler")

    async def call(scope):
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)
        await interfaces.InterfaceDomainMiddleware(app, gate)(scope, receive, send)
        assert sent[0]["status"] == 503
        return json.loads(sent[1]["body"])["detail"]

    base = {"type": "http", "path": "/docs", "method": "GET", "headers": []}
    # A non-/api path reaches the gate with no operator: only "unavailable".
    assert await call(base) == {"code": "interface_unavailable", "automatic_retry": False,
                                "recovery_action": "sign_in_for_details"}
    assert await call({**base, "state": {}}) == await call(base)
    # Admitted by OperatorAuthMiddleware: the full typed block.
    full = await call({**base, "path": "/api/tools", "state": {"operator": object()}})
    assert (full["code"], full["domain"], full["state"]) == ("cordis_boot_proof_missing", HTTP_DOMAIN, "blocked")
    assert full["recovery"]


@pytest.mark.asyncio
async def test_a_lost_cordis_child_never_takes_down_the_cockpit_repair_surface(client, db):
    """Review B1 on #1351: a stale or crashed child after an interface cutover."""
    from src.runtime_plugins.bridge import CordisHost
    from tests.test_cordis_services_core import _boot_host
    await _seed(db)
    digests = {domain: f"{index}" * 64 for index, domain in enumerate(INTERFACE_DOMAINS, start=1)}
    proving = _boot_host(digests)
    # Boot, even with a child proving every interface plugin, never cuts an interface over.
    receipts = await run_boot_cutover(proving)
    assert not {item["runtime_domain"] for item in receipts} & set(INTERFACE_DOMAINS)
    await interface_gate.attach(proving, bundles=None, audit=False)
    assert {item["domain"]: (item["state"], item["owner_kind"]) for item in interface_gate.status()} == {
        domain: ("active", "legacy") for domain in INTERFACE_DOMAINS}
    # An operator moves all three to Cordis explicitly (settings, then HTTP, then WebSocket).
    for domain in INTERFACE_DOMAINS:
        moved = await transition_domain(domain, "cordis", host=proving, actor="operator:test")
        assert (moved["owner_kind"], moved["state"]) == ("cordis", "ready")
    await interface_gate.refresh()
    assert (await client.get("/api/tools")).status_code == 200
    # A later boot: the child is down (or Node/dist is stale). Boot moves nothing back or forth.
    stopped = CordisHost()
    assert not {item["runtime_domain"] for item in await run_boot_cutover(stopped)} & set(INTERFACE_DOMAINS)
    await interface_gate.attach(stopped, bundles=None, audit=False)
    # The cockpit API is blocked, typed; the repair surface stays up.
    assert _detail(await client.get("/api/tools"))["code"] == "cordis_boot_proof_missing"
    for path in ("/api/settings/artifact-storage", "/api/settings/model-fabric", "/api/runtime/status", "/health"):
        response = await client.get(path)
        assert response.status_code == 200 and not _interface_block(response), path
    # The composition API reaches its own handler (which refuses this test-bypass operator with its own 401).
    assert not _interface_block(await client.get("/api/runtime/composition/domains"))
    assert not _interface_block(await client.post("/api/vault/keys", json={}))
    runtime = (await client.get("/api/runtime/status")).json()["interface_runtime"]["domains"]
    assert {item["domain"]: item["state"] for item in runtime} == {
        SETTINGS_DOMAIN: "degraded", HTTP_DOMAIN: "blocked", WEBSOCKET_DOMAIN: "blocked"}
    # The operator rolls back (WebSocket, HTTP, settings) and the cockpit is back on the legacy owner.
    for domain in reversed(INTERFACE_DOMAINS):
        rolled = await transition_domain(domain, "legacy", host=stopped, actor="operator:test")
        assert (rolled["owner_kind"], rolled["state"]) == ("legacy", "ready")
    await interface_gate.refresh()
    assert (await client.get("/api/tools")).status_code == 200
    assert {item["state"] for item in interface_gate.status()} == {"active"}


@pytest.mark.asyncio
async def test_an_unseeded_inventory_is_its_legacy_owners_but_a_missing_seeded_row_blocks(client, db):
    from sqlalchemy import delete
    from src.db.engine import get_session
    from src.runtime_plugins.bridge import cordis_host
    # Never seeded (as chat and guardian status read it): the legacy owners serve.
    statuses = await interface_gate.attach(cordis_host, bundles=None, audit=False)
    assert {item["domain"]: (item["state"], item["owner_kind"]) for item in statuses} == {
        domain: ("active", "legacy") for domain in INTERFACE_DOMAINS}
    assert (await client.get("/api/tools")).status_code == 200
    # A seeded inventory without the HTTP row is not unseeded: that interface blocks.
    await _seed(db)
    async with get_session() as session:
        await session.execute(delete(RuntimeCompositionState).where(RuntimeCompositionState.runtime_domain == HTTP_DOMAIN))
    await interface_gate.refresh()
    assert _detail(await client.get("/api/tools"))["code"] == "composition_dependency_missing"
    assert (await client.get("/api/settings/artifact-storage")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["invalid", "unavailable"])
async def test_headless_wins_over_an_unreadable_inventory_so_settings_stay_closed(client, db, monkeypatch, fault):
    """Re-review on #1351: the settings exception never serves a cockpit surface under headless."""
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.profiles import PROFILES
    await _seed(db)
    if fault == "invalid":
        await _set_row("seraph.memory.v1", provider="node")
    else:
        from src.runtime_plugins import ownership

        async def unreadable(_db):
            raise RuntimeError("inventory storage unreadable")
        monkeypatch.setattr(ownership, "inventory", unreadable)
    await interface_gate.attach(cordis_host, bundles=PROFILES["headless"].bundles, audit=False)
    for path in ("/api/settings/artifact-storage", "/api/vault/keys", "/api/tools"):
        detail = _detail(await client.get(path))
        assert detail["code"] == "interface_bundle_not_selected", path
    assert {item["state"] for item in interface_gate.status()} == {"blocked"}
    assert (await client.get("/health")).status_code == 200


@pytest.mark.asyncio
async def test_an_authenticated_operator_rolls_a_lost_interface_back_through_the_composition_api(db, monkeypatch):
    """Re-review on #1351: the rollback the panel drives, through the real API and real operator auth."""
    import httpx
    from config.settings import settings
    from src.api.auth import _reset_login_throttle_for_tests
    from tests.support.application import serving_app
    from src.runtime_plugins import bridge
    from src.runtime_plugins.bridge import CordisHost
    from tests.test_cordis_services_core import _boot_host
    _reset_login_throttle_for_tests()
    for name, value in (("operator_auth_allow_unauthenticated_tests", False),
                        ("operator_auth_secret", "interface-rollback-private-secret"),
                        ("operator_auth_secret_hash", ""), ("operator_auth_allowed_hosts", "test"),
                        ("operator_auth_allowed_origins", "http://localhost:3001"),
                        ("operator_auth_cookie_secure", False)):
        monkeypatch.setattr(settings, name, value)
    await _seed(db)
    digests = {domain: f"{index}" * 64 for index, domain in enumerate(INTERFACE_DOMAINS, start=1)}
    proving = _boot_host(digests)
    for domain in (SETTINGS_DOMAIN, HTTP_DOMAIN):
        await transition_domain(domain, "cordis", host=proving, actor="operator:test")
    # The child is lost; the API and the gate both see the stopped host.
    stopped = CordisHost()
    monkeypatch.setattr(bridge, "cordis_host", stopped)
    await interface_gate.attach(stopped, bundles=None, audit=False)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=serving_app()), base_url="http://test",
                                     headers={"origin": "http://localhost:3001"}) as client:
            assert (await client.post("/api/auth/login", json={"password": "interface-rollback-private-secret"})
                    ).status_code == 200
            assert _detail(await client.get("/api/tools"))["code"] == "cordis_boot_proof_missing"
            listed = {item["runtime_domain"]: item for item in
                      (await client.get("/api/runtime/composition/domains")).json()["domains"]}
            # HTTP depends on settings, so it rolls back first, exactly as the panel orders it.
            for domain in (HTTP_DOMAIN, SETTINGS_DOMAIN):
                moved = await client.post(f"/api/runtime/composition/domains/{domain}/owner", json={
                    "target": "legacy", "expected_epoch": listed[domain]["epoch"], "confirm_domain": domain})
                assert moved.status_code == 200, moved.text
                assert moved.json()["transition"]["owner_kind"] == "legacy"
            # The API refreshed the gate: the cockpit is back without a restart.
            assert (await client.get("/api/tools")).status_code == 200
            assert {item["state"] for item in interface_gate.status()} == {"active"}
    finally:
        interface_gate.detach()

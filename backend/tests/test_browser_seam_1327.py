"""#1327 (ADR-036 §5): the browser capability seam ``seraph.browser.v1``.

The domain row and its exact-prefix introduction, its bundle and proof-gated (#1211)
cutover, the seam's activation of the browser provider, and the route and tool
gates (the admitting commits are in ``test_browser_seam_admission_1327``). Losing the
seam blocks only browser capability; chat, settings and management keep
answering. Nothing here starts a browser or contacts a network.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlmodel import SQLModel

from src.db.models import AuditEvent, RuntimeCompositionState
from src.runtime_plugins import capability_seams
from src.runtime_plugins.browser_seam import ROUTE_PREFIXES, UNAVAILABLE_CODE, browser_seam
from src.runtime_plugins.capability_seams import (ACTIVATED_EVENT, BLOCKED_EVENT, DEACTIVATED_EVENT,
                                                  CapabilitySeam, CapabilityUnavailable, SeamBlock, register_seam,
                                                  seam_for_path)
from src.runtime_plugins.cutover import (PROOF_GATED_DOMAINS, cutover_manifest,
                                         run_boot_cutover)
from src.runtime_plugins.ownership import (BROWSER_DOMAIN, CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, DOMAINS,
                                           OPTIONAL_DOMAIN_INTRODUCTIONS, OPTIONAL_DOMAINS, PRE_OPTIONAL_DOMAINS,
                                           _introduce_additive_sync, introduce_optional_domains_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.trust import COACH_DOMAIN
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain


# ------------------------------------------------------------------ tables

def test_the_browser_seam_is_an_optional_capability_domain_cut_over_on_proof():
    assert BROWSER_DOMAIN in CAPABILITY_SEAM_DOMAINS and set(CAPABILITY_SEAM_DOMAINS) <= set(OPTIONAL_DOMAINS)
    assert DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS) and OPTIONAL_DOMAIN_INTRODUCTIONS[BROWSER_DOMAIN] == "1327"
    assert DOMAIN_BUNDLES[BROWSER_DOMAIN] == "seraph-capabilities" and DOMAIN_PROVIDERS[BROWSER_DOMAIN] == "python"
    assert not is_pinned_domain(BROWSER_DOMAIN)
    entry = next(item for item in cutover_manifest() if item.domain == BROWSER_DOMAIN)
    assert entry.prerequisites == ()
    assert BROWSER_DOMAIN in PROOF_GATED_DOMAINS  # #1211: boot cuts it over on its own proof
    from src.runtime_plugins.composition import KNOWN_PLUGINS
    assert BROWSER_DOMAIN in KNOWN_PLUGINS
    reviewed = json.loads((Path(__file__).resolve().parents[2] / "runtime/cordis/profile.json").read_text())
    spec = next(item for item in reviewed["plugins"] if item["id"] == BROWSER_DOMAIN)
    # Optional: a lost browser plugin never fences the rest of the reviewed composition.
    assert spec == {"id": BROWSER_DOMAIN, "required": False, "dependencies": [], "config": {}}


def test_the_seam_owns_the_browser_routes_and_registers_by_domain():
    assert seam_for_path("/api/browser/sessions") is browser_seam
    assert seam_for_path("/api/capabilities/browser-interactions/jobs") is browser_seam
    assert seam_for_path("/api/operator/browser-computer-use-control/actions") is browser_seam
    for path in ("/api/chat", "/api/settings/artifact-storage", "/api/runtime/status", "/api/capabilities",
                 "/health", "/api/operator/control-plane"):
        assert seam_for_path(path) is None, path
    assert seam_for_path("/api/operator/browser-computer-use-control") is browser_seam
    assert seam_for_path("/api/operator/browser-computer-use-controller") is None
    assert seam_for_path("/api/browserx") is None
    with pytest.raises(ValueError):
        register_seam(CapabilitySeam(BROWSER_DOMAIN, capability="duplicate"))
    with pytest.raises(KeyError):
        CapabilitySeam("seraph.unknown.v1", capability="unknown")


# ------------------------------------------------------------------ migration

def _sync_db(path: Path, domains):
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        for domain in domains:
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref, provider) VALUES (:d, 'legacy', 1, :g, 'ready', NULL, 'python')"),
                {"d": domain, "g": legacy_composition_digest(domain) if domain in DOMAINS else "0" * 64})
    return engine


def _introduced(connection):
    return [json.loads(item) for item in connection.execute(text(
        "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'")).scalars()]


def test_a_post_1208_install_gains_one_audited_browser_row_once(tmp_path):
    engine = _sync_db(tmp_path / "post1208.db", PRE_OPTIONAL_DOMAINS)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.http.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        # Every optional domain (#1327 browser, #1209 observer and channels, #1330 documents) is added in one run.
        assert introduce_optional_domains_sync(connection) == list(OPTIONAL_DOMAINS)
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []  # idempotent: audited once
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        after = [row for row in connection.execute(text(
            "SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all() if row[0] not in OPTIONAL_DOMAINS]
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    assert rows[BROWSER_DOMAIN] == ("legacy", 1, legacy_composition_digest(BROWSER_DOMAIN), "ready", None, "python")
    assert after == before  # no existing owner, epoch or digest changes
    assert [(item["runtime_domain"], item["introduced_by"], item["optional"]) for item in events] == [
        (domain, OPTIONAL_DOMAIN_INTRODUCTIONS[domain], True) for domain in OPTIONAL_DOMAINS]
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[BROWSER_DOMAIN] == "1327"


# A synthetic additive configuration over real domains, so the order-independence
# property is also exercised over a different base and set of three optional domains.
# The "real" configuration holds the #1330 documents row in its base: documents
# tests its own introduction directly, so it never doubles this run.
_SYNTHETIC_ADDITIVE = {"seraph.http.v1": "9001", "seraph.websocket.v1": "9002", BROWSER_DOMAIN: "1327"}
_SYNTHETIC_BASE = tuple(domain for domain in PRE_OPTIONAL_DOMAINS if domain not in _SYNTHETIC_ADDITIVE)


@pytest.mark.parametrize("config", ["real", "synthetic"])
def test_every_subset_of_optional_rows_converges_in_one_run_and_a_second_adds_nothing(tmp_path, config):
    from itertools import combinations
    if config == "real":
        # #1330, #1329, #1328, #1331, #1333, #1334, #1335, #1309 and #1471 test their introductions directly (each domain doubles the
        # subsets here), so the real run stays at the 8 subsets of browser, observer and channels.
        from src.runtime_plugins.ownership import (CALENDAR_DOMAIN, CONNECTORS_DOMAIN, DOCUMENTS_DOMAIN, EXTERNAL_ADAPTERS_DOMAIN, GITHUB_DOMAIN,
                                                   MAIL_DOMAIN,
                                                   REPOSITORY_DOMAIN, SANDBOX_DOMAIN)
        direct = (DOCUMENTS_DOMAIN, SANDBOX_DOMAIN, REPOSITORY_DOMAIN, EXTERNAL_ADAPTERS_DOMAIN, MAIL_DOMAIN,
                  CALENDAR_DOMAIN, GITHUB_DOMAIN, CONNECTORS_DOMAIN, COACH_DOMAIN)
        base = (*PRE_OPTIONAL_DOMAINS, *direct)
        additive = {domain: issue for domain, issue in OPTIONAL_DOMAIN_INTRODUCTIONS.items() if domain not in direct}
        assert len(additive) == 3
    else:
        base, additive = _SYNTHETIC_BASE, _SYNTHETIC_ADDITIVE
    subsets = [combo for size in range(len(additive) + 1) for combo in combinations(additive, size)]
    assert len(subsets) == 2 ** len(additive)
    for index, present in enumerate(subsets):
        engine = _sync_db(tmp_path / f"{config}-{index}.db", (*base, *present))
        with engine.begin() as connection:
            added = _introduce_additive_sync(connection, base=base, introductions=additive)
        with engine.begin() as connection:
            again = _introduce_additive_sync(connection, base=base, introductions=additive)
            names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
            events = _introduced(connection)
        engine.dispose()
        missing = [domain for domain in additive if domain not in present]
        assert added == missing and again == [], present
        assert names == {*base, *additive}, present
        assert [(item["runtime_domain"], item["introduced_by"]) for item in events] == [
            (domain, additive[domain]) for domain in missing], present


@pytest.mark.parametrize("domains", [
    tuple(domain for domain in PRE_OPTIONAL_DOMAINS if domain != "seraph.http.v1"),
    # Same size as the base, different set: an optional row in place of a base row.
    (*(domain for domain in PRE_OPTIONAL_DOMAINS if domain != "seraph.memory.v1"), BROWSER_DOMAIN),
    (*(domain for domain in PRE_OPTIONAL_DOMAINS if domain != "seraph.memory.v1"), "seraph.unknown.v1"),
    (*PRE_OPTIONAL_DOMAINS, "seraph.unknown.v1"), ()],
    ids=["missing-base", "same-size-optional-swap", "same-size-unknown-swap", "unknown-extra", "empty"])
def test_any_other_inventory_never_gains_an_optional_row(tmp_path, domains):
    engine = _sync_db(tmp_path / "other.db", domains)
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert names == set(domains) and events == []


def test_an_undecodable_row_in_the_complete_base_refuses_typed_and_adds_nothing(tmp_path):
    from src.runtime_plugins.ownership import CompositionBindingError
    engine = _sync_db(tmp_path / "bad.db", PRE_OPTIONAL_DOMAINS)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET provider = 'node' "
                                "WHERE runtime_domain = 'seraph.http.v1'"))
    with pytest.raises(CompositionBindingError) as refused:
        with engine.begin() as connection:
            introduce_optional_domains_sync(connection)
    assert refused.value.reason_code == "composition_inventory_invalid"
    with engine.connect() as connection:
        assert BROWSER_DOMAIN not in {row[0] for row in connection.execute(
            text("SELECT runtime_domain FROM runtime_composition_states"))}
    engine.dispose()


# ------------------------------------------------------------------ helpers

async def _seed(db):
    from src.db.engine import init_db
    await init_db()


async def _set_row(domain, **values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == domain).values(**values))


async def _events(db, event_type):
    async with db() as session:
        return [json.loads(item) for item in (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == event_type))).scalars().all()]


def _detail(response):
    assert response.status_code == 503, response.text
    return response.json()["detail"]


@pytest.fixture
def sessions():
    """The provider's lifecycle owner, observed (never a live browser)."""
    from src.browser import sessions as module
    return module.profiled_interaction_sessions


# ------------------------------------------------------------------ activation

@pytest.mark.asyncio
async def test_boot_cuts_the_browser_seam_over_only_on_its_proof(db):
    """#1211: proof-gated. Without this boot's proof the seam stays legacy; with it, it is cut over once."""
    from src.runtime_plugins.bridge import CordisHost
    from tests.test_cordis_services_core import _boot_host
    await _seed(db)
    receipts = {item["runtime_domain"]: item for item in await run_boot_cutover(CordisHost())}
    assert receipts[BROWSER_DOMAIN] == {"runtime_domain": BROWSER_DOMAIN, "action": "deferred",
                                        "reason": "cordis_boot_proof_missing"}
    async with db() as session:
        row = await session.get(RuntimeCompositionState, BROWSER_DOMAIN)
    assert (row.owner_kind, row.epoch, row.state) == ("legacy", 1, "ready")
    receipts = {item["runtime_domain"]: item for item in await run_boot_cutover(_boot_host({BROWSER_DOMAIN: "d" * 64}))}
    assert (receipts[BROWSER_DOMAIN]["action"], receipts[BROWSER_DOMAIN]["state"]) == ("cut_over", "ready")
    async with db() as session:
        row = await session.get(RuntimeCompositionState, BROWSER_DOMAIN)
    assert (row.owner_kind, row.epoch, row.state) == ("cordis", 2, "ready")


def test_an_unattached_seam_serves_as_before():
    seam = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability")
    assert seam.evaluate() is None and seam.status()["state"] == "unmanaged"
    seam.require()


@pytest.mark.asyncio
async def test_a_legacy_owner_activates_the_provider_and_both_receipts_bind_its_epoch_and_digest(db, sessions):
    from src.runtime_plugins.bridge import cordis_host
    await _seed(db)
    assert sessions.started is False
    status = await browser_seam.attach(cordis_host, bundles=None)
    assert (status["state"], status["owner_kind"], status["epoch"], status["provider"]) == (
        "active", "legacy", 1, "python")
    assert sessions.started is True and browser_seam.evaluate() is None
    await browser_seam.detach()
    # Detached is closed (runtime_stopped), never the open "never attached" state.
    assert sessions.started is False and browser_seam.attached is False
    assert (browser_seam.status()["phase"], browser_seam.evaluate().reason) == ("detached", "runtime_stopped")
    activated = await _events(db, ACTIVATED_EVENT)
    deactivated = await _events(db, DEACTIVATED_EVENT)
    receipt = {"domain": BROWSER_DOMAIN, "owner_kind": "legacy", "epoch": 1, "provider": "python",
               "composition_digest": legacy_composition_digest(BROWSER_DOMAIN), "boot_nonce_digest": None}
    assert activated == [{**receipt, "state": "active"}]
    assert deactivated == [{"domain": BROWSER_DOMAIN, "clean": True, "activation": receipt}]
    assert await _events(db, BLOCKED_EVENT) == []


@pytest.mark.asyncio
async def test_a_failing_provider_blocks_only_browser_capability(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed(db)
    failing = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability",
                             activate=AsyncMock(side_effect=RuntimeError("no browser")))
    status = await failing.attach(cordis_host, bundles=None, audit=False)
    assert (status["state"], status["reason"], status["recovery_action"]) == (
        "blocked", "capability_provider_failed", "restart")
    assert failing.provider_active is False
    with pytest.raises(CapabilityUnavailable) as refused:
        failing.require()
    assert refused.value.code == "capability_provider_failed"
    await failing.detach()


@pytest.mark.asyncio
async def test_a_profile_without_the_capabilities_bundle_never_activates_the_provider(db, sessions):
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.profiles import PROFILES
    await _seed(db)
    status = await browser_seam.attach(cordis_host, bundles=("seraph-trust", "seraph-cockpit"), audit=False)
    assert (status["state"], status["reason"]) == ("blocked", "capability_bundle_not_selected")
    assert sessions.started is False
    for name in ("local", "prod", "headless"):
        assert "seraph-capabilities" in PROFILES[name].bundles
        assert (await browser_seam.attach(cordis_host, bundles=PROFILES[name].bundles, audit=False))[
            "state"] == "active"
    await browser_seam.detach()


@pytest.mark.asyncio
async def test_an_operator_transition_starts_and_stops_the_provider_at_once(db, sessions):
    from src.runtime_plugins.bridge import cordis_host
    await _seed(db)
    await browser_seam.attach(cordis_host, bundles=None)
    await _set_row(BROWSER_DOMAIN, state="blocked", epoch=2)
    await capability_seams.refresh_seam(BROWSER_DOMAIN)
    assert sessions.started is False
    assert browser_seam.evaluate().reason == "capability_owner_blocked"
    await _set_row(BROWSER_DOMAIN, state="ready")
    await capability_seams.refresh_seam(BROWSER_DOMAIN)
    assert sessions.started is True and browser_seam.status()["epoch"] == 2
    await browser_seam.detach()
    assert [item["epoch"] for item in await _events(db, ACTIVATED_EVENT)] == [1, 2]
    assert [item["activation"]["epoch"] for item in await _events(db, DEACTIVATED_EVENT)] == [1, 2]
    # A block is its own event type, never an "activated" receipt.
    assert await _events(db, BLOCKED_EVENT) == [{"domain": BROWSER_DOMAIN, "state": "blocked",
                                                 "reason": "capability_owner_blocked"}]


@pytest.mark.asyncio
async def test_a_failing_stop_fails_closed_and_never_reopens_after_a_committed_transition(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed(db)
    seen = []
    seam = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability", activate=AsyncMock())

    async def deactivate():
        # The seam is already closed while the provider stops (no open page can land on it).
        seen.append(seam.evaluate())
        raise RuntimeError("stop wrote nothing")

    seam._deactivate = deactivate
    await seam.attach(cordis_host, bundles=None, audit=False)
    assert seam.evaluate() is None
    await _set_row(BROWSER_DOMAIN, state="blocked", epoch=2)
    status = await seam.refresh()  # never raises: the transition is committed
    assert seen[0] is not None and seen[0].reason == "capability_owner_blocked"
    assert (status["state"], status["reason"]) == ("blocked", "capability_provider_failed")
    assert seam.provider_active is False and seam.activation is None
    await seam.detach()
    assert seam.evaluate().reason == "runtime_stopped"


@pytest.mark.asyncio
async def test_an_invalid_owner_row_blocks_and_stops_a_running_provider(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed(db)
    deactivate = AsyncMock()
    seam = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability", activate=AsyncMock(),
                          deactivate=deactivate)
    await seam.attach(cordis_host, bundles=None, audit=False)
    await _set_row(BROWSER_DOMAIN, provider="node")  # fails the inventory closed
    status = await seam.refresh()
    assert (status["state"], status["reason"]) == ("blocked", "composition_inventory_invalid")
    deactivate.assert_awaited_once()
    assert seam.activation is None


@pytest.mark.asyncio
async def test_the_seam_is_closed_while_it_decides_and_while_its_provider_starts(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed(db)
    seen = []
    seam = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability")

    async def activate():
        seen.append(seam.evaluate())

    seam._activate = activate
    await seam.attach(cordis_host, bundles=None, audit=False)
    assert seen[0].reason == "capability_not_activated" and seam.evaluate() is None


@pytest.mark.asyncio
async def test_stopping_the_provider_refuses_new_pages_before_its_snapshot():
    from src.browser.sessions import ProfiledInteractionSessions
    sessions = ProfiledInteractionSessions(jobs=object())
    sessions.started, sessions.active = True, {"job-1": {}}
    observed = []

    async def close(job_id, *, reason):
        observed.append((job_id, reason, sessions.started))

    sessions._close = close
    await sessions.stop()
    assert observed == [("job-1", "runtime_stopped", False)]


@pytest.mark.asyncio
async def test_a_cordis_owner_serves_only_while_the_same_child_proves_its_plugin(db, sessions):
    from tests.test_cordis_services_core import _boot_host
    await _seed(db)
    digest = "d" * 64
    await _set_row(BROWSER_DOMAIN, owner_kind="cordis", epoch=2, composition_digest=digest)
    unproved = await browser_seam.attach(_boot_host({BROWSER_DOMAIN: "e" * 64}), bundles=None, audit=False)
    assert unproved["reason"] == "cordis_boot_proof_missing" and sessions.started is False
    host = _boot_host({BROWSER_DOMAIN: digest})
    host.boot_nonce = "a" * 64
    status = await browser_seam.attach(host, bundles=None, audit=False)
    assert (status["state"], status["owner_kind"]) == ("active", "cordis") and sessions.started is True
    assert browser_seam.activation.boot_nonce == "a" * 64
    # The child restarted: this activation no longer binds, checked on the very next use.
    host.boot_nonce = "b" * 64
    assert browser_seam.evaluate().reason == "cordis_boot_nonce_changed"
    host.boot_nonce = "a" * 64
    assert browser_seam.evaluate() is None
    # The child stops admitting: blocked at once, no cached proof.
    host.state = "blocked"
    assert browser_seam.evaluate().reason == "cordis_boot_proof_missing"
    await browser_seam.detach()
    assert sessions.started is False


# ------------------------------------------------------------------ consumers

@pytest.mark.asyncio
async def test_a_blocked_seam_answers_the_typed_503_and_core_routes_keep_serving(client, db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed(db)
    await _set_row(BROWSER_DOMAIN, state="blocked", epoch=2)
    await browser_seam.attach(cordis_host, bundles=None, audit=False)
    for path in ("/api/browser/providers", "/api/browser/sessions",
                 "/api/capabilities/browser-interactions/profiles"):
        detail = _detail(await client.get(path))
        assert detail == {"code": "capability_owner_blocked", "automatic_retry": False,
                          "recovery_action": "finish_owner_transition", "domain": BROWSER_DOMAIN,
                          "state": "blocked", "recovery": browser_seam.evaluate().recovery}, path
    # Only browser capability is lost: chat surfaces, settings and management keep answering.
    for path in ("/health", "/api/tools", "/api/settings/artifact-storage", "/api/runtime/composition/domains"):
        assert (await client.get(path)).status_code != 503, path
    status = (await client.get("/api/runtime/status")).json()
    seams = {item["domain"]: item for item in status["capability_runtime"]["seams"]}
    assert (seams[BROWSER_DOMAIN]["state"], seams[BROWSER_DOMAIN]["reason"]) == ("blocked", "capability_owner_blocked")
    assert {item["state"] for item in status["interface_runtime"]["domains"]} == {"active"}
    # The operator control surface is a browser route too.
    assert _detail(await client.get("/api/operator/browser-computer-use-control",
                                    params={"owner_session_id": "s"}))["domain"] == BROWSER_DOMAIN
    # Data management and recovery keep serving while the seam is down (whatever their handlers answer).
    for method, path in (("GET", "/api/browser/downloads/a1"), ("DELETE", "/api/browser/downloads/a1"),
                         ("GET", "/api/capabilities/browser-interactions/jobs/cleanup-candidates"),
                         ("POST", "/api/capabilities/browser-interactions/jobs/j1/cleanup"),
                         ("POST", "/api/capabilities/browser-interactions/jobs/j1/close")):
        response = await client.request(method, path, json={})
        assert not (response.status_code == 503 and "domain" in response.text), (method, path)
    # Exemption is per method and exact path: starting a download is still gated, and so is any
    # other method, a deeper path or a trailing-slash variant of an exempt route.
    assert _detail(await client.post("/api/browser/downloads", json={}))["domain"] == BROWSER_DOMAIN
    for method, path in (("HEAD", "/api/browser/downloads/x"), ("POST", "/api/browser/downloads/x"),
                         ("PUT", "/api/browser/downloads/x"), ("GET", "/api/browser/downloads/x/y"),
                         ("DELETE", "/api/browser/downloads/x/y"), ("GET", "/api/browser/downloads/x/"),
                         ("GET", "/api/capabilities/browser-interactions/jobs/cleanup-candidates/"),
                         ("GET", "/api/capabilities/browser-interactions/jobs/j1/cleanup"),
                         ("POST", "/api/capabilities/browser-interactions/jobs/j1/close/"),
                         ("POST", "/api/capabilities/browser-interactions/jobs/j1/x/close")):
        response = await client.request(method, path)
        assert response.status_code == 503, (method, path)
        if method != "HEAD":
            assert response.json()["detail"]["domain"] == BROWSER_DOMAIN, (method, path)
    await browser_seam.detach()
    assert _detail(await client.get("/api/browser/providers"))["code"] == "runtime_stopped"


def test_an_unmanaged_seam_serves_every_browser_route_as_before_and_a_lifespan_closes_it_first():
    seam = CapabilitySeam(BROWSER_DOMAIN, capability="Browser capability", route_prefixes=ROUTE_PREFIXES)
    assert seam.phase == "unmanaged" and seam.evaluate() is None
    seam.begin()  # the lifespan's first browser step: closed until attach decides
    assert (seam.phase, seam.evaluate().reason) == ("attaching", "capability_not_activated")


@pytest.mark.asyncio
async def test_an_unauthenticated_request_learns_only_that_the_capability_is_unavailable():
    from src.runtime_plugins.capability_seams import SeamBlock, blocked_body
    block = SeamBlock(BROWSER_DOMAIN, "Browser capability", "blocked", "capability_owner_blocked")
    assert blocked_body(block, authenticated=False) == {"detail": {
        "code": "capability_unavailable", "automatic_retry": False, "recovery_action": "sign_in_for_details"}}


def test_the_browse_tool_refuses_before_any_browser_starts_and_audits_the_block(async_db):
    import asyncio
    from src.audit.repository import audit_repository
    from src.runtime_plugins.capability_seams import SeamBlock
    from src.security.site_policy import SiteAccessDecision
    from src.tools.browser_tool import browse_webpage
    browser_seam.phase = "attached"
    browser_seam.block = SeamBlock(BROWSER_DOMAIN, "Browser capability", "blocked", "capability_owner_blocked")
    with (patch("src.tools.browser_tool.evaluate_site_access",
                return_value=SiteAccessDecision(allowed=True, hostname="example.com")),
          patch("src.tools.browser_tool._run_browse_sync") as run):
        result = browse_webpage("https://example.com/docs")
    assert result == "Error: browser capability is unavailable (capability_owner_blocked)."
    run.assert_not_called()

    async def blocked_events():
        events = await audit_repository.list_events(limit=5)
        return [item for item in events if item["event_type"] == "integration_blocked"]

    events = asyncio.run(blocked_events())
    assert events and events[0]["details"]["error"] == "capability_owner_blocked"


@pytest.mark.asyncio
async def test_a_launch_of_admitted_work_never_asks_the_seam(monkeypatch):
    """Admission, not interruption: the seam decides at each admitting commit, so
    the Chromium launch of admitted work runs even while the seam is blocked
    (the admissions are covered in ``test_browser_seam_admission_1327``)."""
    from types import SimpleNamespace
    from src.browser.task_runner import BrowserTaskRunner, _BrowserLaunchResources
    asked = []
    monkeypatch.setattr(browser_seam, "evaluate", lambda: asked.append(1))

    class _Browser:
        async def new_context(self, **options):
            return SimpleNamespace()
    resources = _BrowserLaunchResources()
    await BrowserTaskRunner(browser_launcher=_Browser)._launch_session(resources)
    assert resources.launch_attempted is True and asked == []


def test_forgejo_and_moltbook_admission_refuse_before_any_provider_read():
    from src.browser.forgejo_issue_title import ForgejoError
    from src.browser.forgejo_profile import ForgejoTitleBrowser
    from src.browser.moltbook_private_read import MoltbookPrivateBrowserReader
    from src.integrations.moltbook import MoltbookError
    forgejo, moltbook = ForgejoTitleBrowser(local_transport=object()), MoltbookPrivateBrowserReader(
        local_transport=object())
    forgejo.require_available(), moltbook.require_available()  # an unmanaged seam admits as before
    browser_seam.phase = "attached"
    browser_seam.block = SeamBlock(BROWSER_DOMAIN, "Browser capability", "blocked", "capability_owner_blocked")
    with pytest.raises(ForgejoError) as forgejo_refused:
        forgejo.require_available()
    with pytest.raises(MoltbookError) as moltbook_refused:
        moltbook.require_available()
    assert (forgejo_refused.value.reason, forgejo_refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert (moltbook_refused.value.code, moltbook_refused.value.status_code) == (UNAVAILABLE_CODE, 503)

"""#1327 (ADR-036 §5): the browser capability seam ``seraph.browser.v1``.

The domain row and its exact-prefix introduction, its bundle and operator-only
cutover, the seam's activation of the browser provider, and every consumer
gate (routes, the browse tool, the Chromium launch chokepoint). Losing the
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
from src.runtime_plugins.capability_seams import (ACTIVATED_EVENT, DEACTIVATED_EVENT, CapabilitySeam,
                                                  CapabilityUnavailable, register_seam, seam_for_path)
from src.runtime_plugins.cutover import (OPERATOR_ONLY_DOMAINS, PROOF_GATED_DOMAINS, cutover_manifest,
                                         run_boot_cutover)
from src.runtime_plugins.ownership import (BROWSER_DOMAIN, CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, DOMAINS,
                                           PRE_BROWSER_DOMAINS, introduce_browser_domain_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain


# ------------------------------------------------------------------ tables

def test_the_browser_seam_is_an_optional_capability_domain_moved_only_by_an_operator():
    assert BROWSER_DOMAIN in CAPABILITY_SEAM_DOMAINS and DOMAINS == (*PRE_BROWSER_DOMAINS, *CAPABILITY_SEAM_DOMAINS)
    assert DOMAIN_BUNDLES[BROWSER_DOMAIN] == "seraph-capabilities" and DOMAIN_PROVIDERS[BROWSER_DOMAIN] == "python"
    assert not is_pinned_domain(BROWSER_DOMAIN)
    entry = next(item for item in cutover_manifest() if item.domain == BROWSER_DOMAIN)
    assert entry.prerequisites == ()
    assert BROWSER_DOMAIN in OPERATOR_ONLY_DOMAINS and BROWSER_DOMAIN not in PROOF_GATED_DOMAINS
    from src.runtime_plugins.composition import KNOWN_PLUGINS
    assert BROWSER_DOMAIN in KNOWN_PLUGINS
    reviewed = json.loads((Path(__file__).resolve().parents[2] / "runtime/cordis/profile.json").read_text())
    spec = next(item for item in reviewed["plugins"] if item["id"] == BROWSER_DOMAIN)
    # Optional: a lost browser plugin never fences the rest of the reviewed composition.
    assert spec == {"id": BROWSER_DOMAIN, "required": False, "dependencies": [], "config": {}}


def test_the_seam_owns_the_browser_routes_and_registers_by_domain():
    assert seam_for_path("/api/browser/sessions") is browser_seam
    assert seam_for_path("/api/capabilities/browser-interactions/jobs") is browser_seam
    for path in ("/api/chat", "/api/settings/artifact-storage", "/api/runtime/status", "/api/capabilities",
                 "/health"):
        assert seam_for_path(path) is None, path
    assert all(prefix.endswith("/") for prefix in ROUTE_PREFIXES)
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


def test_an_exact_post_1208_install_gains_one_audited_browser_row_once(tmp_path):
    engine = _sync_db(tmp_path / "post1208.db", PRE_BROWSER_DOMAINS)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.http.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_browser_domain_sync(connection) == [BROWSER_DOMAIN]
    with engine.begin() as connection:
        assert introduce_browser_domain_sync(connection) == []  # idempotent: audited once
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        after = connection.execute(text("SELECT * FROM runtime_composition_states WHERE runtime_domain != "
                                        ":d ORDER BY runtime_domain"), {"d": BROWSER_DOMAIN}).all()
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    assert rows[BROWSER_DOMAIN] == ("legacy", 1, legacy_composition_digest(BROWSER_DOMAIN), "ready", None, "python")
    assert after == before  # no existing owner, epoch or digest changes
    assert [(item["runtime_domain"], item["introduced_by"], item["prior_domains"]) for item in events] == [
        (BROWSER_DOMAIN, "1327", len(PRE_BROWSER_DOMAINS))]


@pytest.mark.parametrize("domains", [
    tuple(domain for domain in PRE_BROWSER_DOMAINS if domain != "seraph.http.v1"),
    (*PRE_BROWSER_DOMAINS, "seraph.unknown.v1"), ()], ids=["missing-original", "unknown-extra", "empty"])
def test_any_other_inventory_never_gains_the_browser_row(tmp_path, domains):
    engine = _sync_db(tmp_path / "other.db", domains)
    with engine.begin() as connection:
        assert introduce_browser_domain_sync(connection) == []
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert names == set(domains) and events == []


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
async def test_boot_never_cuts_the_browser_seam_over(db):
    from tests.test_cordis_services_core import _boot_host
    await _seed(db)
    receipts = await run_boot_cutover(_boot_host({BROWSER_DOMAIN: "d" * 64}))
    assert BROWSER_DOMAIN not in {item["runtime_domain"] for item in receipts}
    async with db() as session:
        row = await session.get(RuntimeCompositionState, BROWSER_DOMAIN)
    assert (row.owner_kind, row.epoch, row.state) == ("legacy", 1, "ready")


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
    assert sessions.started is False and browser_seam.status()["state"] == "unmanaged"
    activated = await _events(db, ACTIVATED_EVENT)
    deactivated = await _events(db, DEACTIVATED_EVENT)
    receipt = {"domain": BROWSER_DOMAIN, "owner_kind": "legacy", "epoch": 1, "provider": "python",
               "composition_digest": legacy_composition_digest(BROWSER_DOMAIN), "boot_nonce_bound": False}
    assert activated == [{**receipt, "state": "active"}]
    assert deactivated == [{"domain": BROWSER_DOMAIN, "activation": receipt}]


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
    assert [item["epoch"] for item in await _events(db, ACTIVATED_EVENT) if "epoch" in item] == [1, 2]
    assert [item["activation"]["epoch"] for item in await _events(db, DEACTIVATED_EVENT)] == [1, 2]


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
    await browser_seam.detach()
    # Detached (no lifespan), the routes reach their handlers again (whatever those answer here).
    assert (await client.get("/api/browser/providers")).status_code != 503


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
    browser_seam.attached = True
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
async def test_every_chromium_launch_is_refused_pre_child_while_the_seam_is_blocked():
    from src.browser.task_runner import BrowserTaskError, BrowserTaskRunner, _BrowserLaunchResources
    from src.runtime_plugins.capability_seams import SeamBlock
    launched = []
    runner = BrowserTaskRunner(browser_launcher=lambda: launched.append(True))
    resources = _BrowserLaunchResources()
    browser_seam.attached = True
    browser_seam.block = SeamBlock(BROWSER_DOMAIN, "Browser capability", "blocked", "cordis_boot_proof_missing")
    with pytest.raises(BrowserTaskError) as refused:
        await runner._launch_session(resources)
    # A proven pre-child failure: no launch was attempted, so no unknown external effect.
    assert refused.value.code == UNAVAILABLE_CODE
    assert resources.launch_attempted is False and resources.context_not_started and launched == []

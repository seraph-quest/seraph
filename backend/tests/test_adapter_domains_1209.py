"""#1209 (A3.3-6): the optional observer and channel interface domains.

Their rows are optional domains added by the shared additive rule (#1327); both are ``required: false``,
proof-gated (#1211) and degrade only their own adapters. Each adapter runs only while
its domain is active and its own durable consent is current, which survives a
restart. External transports stay denied: the Telegram state is a database row,
no provider is contacted and no daemon is started.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlmodel import SQLModel

from src.db.models import AuditEvent, RuntimeCompositionState, TelegramTransportState
from src.runtime_plugins import adapters
from src.runtime_plugins.adapters import ADAPTER_IDS, AdapterGate, adapter_gate, route_adapter_domain
from src.runtime_plugins.cutover import PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins.ownership import (ADAPTER_DOMAINS, BROWSER_DOMAIN, CAPABILITY_SEAM_DOMAINS, CHANNELS_DOMAIN,
                                           DOMAIN_PROVIDERS, DOMAINS, OBSERVER_DOMAIN, OPTIONAL_DOMAIN_INTRODUCTIONS,
                                           OPTIONAL_DOMAINS, PRE_OPTIONAL_DOMAINS, introduce_optional_domains_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.trust import COACH_DOMAIN, DOMAIN_BUNDLES, is_pinned_domain


# ------------------------------------------------------------------ tables and migration

def test_the_adapter_rows_are_optional_domains_and_proof_gated():
    assert ADAPTER_DOMAINS == (OBSERVER_DOMAIN, CHANNELS_DOMAIN)
    # Added by the shared additive optional-domain rule, after the #1327 browser seam, under #1209
    # (the #1330 documents, #1329 sandbox, #1328 repository, #1331 MCP, #1333 mail, #1334 calendar, #1335 GitHub and #1309 connectors seams follow them).
    from src.runtime_plugins.ownership import (CALENDAR_DOMAIN, CONNECTORS_DOMAIN, DOCUMENTS_DOMAIN, EXTERNAL_ADAPTERS_DOMAIN, GITHUB_DOMAIN,
                                               MAIL_DOMAIN,
                                               REPOSITORY_DOMAIN, SANDBOX_DOMAIN)
    assert DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS)
    assert OPTIONAL_DOMAINS == (BROWSER_DOMAIN, *ADAPTER_DOMAINS, DOCUMENTS_DOMAIN, SANDBOX_DOMAIN,
                                REPOSITORY_DOMAIN, EXTERNAL_ADAPTERS_DOMAIN, MAIL_DOMAIN, CALENDAR_DOMAIN, GITHUB_DOMAIN, CONNECTORS_DOMAIN, COACH_DOMAIN)
    assert {domain: OPTIONAL_DOMAIN_INTRODUCTIONS[domain] for domain in ADAPTER_DOMAINS} == {
        OBSERVER_DOMAIN: "1209", CHANNELS_DOMAIN: "1209"}
    # Adapters, not capability seams: the capability seam gate never manages them.
    assert not set(ADAPTER_DOMAINS) & set(CAPABILITY_SEAM_DOMAINS)
    assert DOMAIN_BUNDLES[OBSERVER_DOMAIN] == "seraph-edge" and DOMAIN_BUNDLES[CHANNELS_DOMAIN] == "seraph-channels"
    assert adapters.DOMAIN_BUNDLES == {domain: DOMAIN_BUNDLES[domain] for domain in ADAPTER_DOMAINS}
    assert not any(is_pinned_domain(domain) for domain in ADAPTER_DOMAINS)
    assert {DOMAIN_PROVIDERS[domain] for domain in ADAPTER_DOMAINS} == {"python"}
    # #1211: boot moves an optional adapter domain only on its own proof; a lost tree ends the worker too.
    manifest = {entry.domain: entry.prerequisites for entry in cutover_manifest()}
    assert all(manifest[domain] == () for domain in ADAPTER_DOMAINS)
    assert set(ADAPTER_DOMAINS) <= PROOF_GATED_DOMAINS  # #1211: boot cuts them over on its own proof


def test_the_reviewed_cordis_profile_lists_both_plugins_as_optional():
    profile = json.loads((Path(__file__).resolve().parents[1] / "src/runtime_plugins/profile.json").read_text())
    specs = {spec["id"]: spec for spec in profile["plugins"]}
    for domain in ADAPTER_DOMAINS:
        assert specs[domain] == {"id": domain, "required": False, "dependencies": [], "config": {}}
    # Native capture, GPU/VLM, the sandbox and MCP are not plugins any core provider depends on.
    assert not any(domain in spec["dependencies"] for spec in profile["plugins"] for domain in ADAPTER_DOMAINS)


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


def test_a_post_1327_install_gains_two_audited_legacy_rows_once(tmp_path):
    # The inventory as #1327 left it: the complete post-#1208 base plus the browser seam row
    # (and the #1330 documents, #1329 sandbox, #1328 repository, #1331 MCP, #1333 mail, #1334 calendar, #1335 GitHub and #1309 connectors seam rows,
    # which land in any order and test their own introductions).
    from src.runtime_plugins.ownership import (CALENDAR_DOMAIN, CONNECTORS_DOMAIN, DOCUMENTS_DOMAIN, EXTERNAL_ADAPTERS_DOMAIN, GITHUB_DOMAIN,
                                               MAIL_DOMAIN,
                                               REPOSITORY_DOMAIN, SANDBOX_DOMAIN)
    engine = _sync_db(tmp_path / "post1327.db", (*PRE_OPTIONAL_DOMAINS, BROWSER_DOMAIN, DOCUMENTS_DOMAIN,
                                                 SANDBOX_DOMAIN, REPOSITORY_DOMAIN,
                                                 EXTERNAL_ADAPTERS_DOMAIN, MAIL_DOMAIN, CALENDAR_DOMAIN, GITHUB_DOMAIN, CONNECTORS_DOMAIN, COACH_DOMAIN))
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.http.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == list(ADAPTER_DOMAINS)
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []  # idempotent: audited once
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        after = connection.execute(text(
            "SELECT * FROM runtime_composition_states WHERE runtime_domain NOT IN (:o, :c) ORDER BY runtime_domain"),
            {"o": OBSERVER_DOMAIN, "c": CHANNELS_DOMAIN}).all()
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    for domain in ADAPTER_DOMAINS:
        assert rows[domain] == ("legacy", 1, legacy_composition_digest(domain), "ready", None, "python")
    assert after == before  # no existing owner, epoch or digest changed
    assert [(item["runtime_domain"], item["introduced_by"], item["optional"]) for item in events] == [
        (domain, "1209", True) for domain in ADAPTER_DOMAINS]


def test_a_partial_optional_inventory_converges_without_touching_the_present_row(tmp_path):
    # Order-independent: an install holding only the observer row gains the browser, channel
    # and #1330 documents rows.
    engine = _sync_db(tmp_path / "partial.db", (*PRE_OPTIONAL_DOMAINS, OBSERVER_DOMAIN))
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 WHERE runtime_domain = :o"),
                           {"o": OBSERVER_DOMAIN})
        from src.runtime_plugins.ownership import (CALENDAR_DOMAIN, CONNECTORS_DOMAIN, DOCUMENTS_DOMAIN, EXTERNAL_ADAPTERS_DOMAIN, GITHUB_DOMAIN,
                                               MAIL_DOMAIN,
                                                   REPOSITORY_DOMAIN, SANDBOX_DOMAIN)
        assert introduce_optional_domains_sync(connection) == [BROWSER_DOMAIN, CHANNELS_DOMAIN, DOCUMENTS_DOMAIN,
                                                                  SANDBOX_DOMAIN, REPOSITORY_DOMAIN,
                                                                  EXTERNAL_ADAPTERS_DOMAIN, MAIL_DOMAIN, CALENDAR_DOMAIN, GITHUB_DOMAIN, CONNECTORS_DOMAIN, COACH_DOMAIN]
        epoch = connection.execute(text("SELECT epoch FROM runtime_composition_states WHERE runtime_domain = :o"),
                                   {"o": OBSERVER_DOMAIN}).scalar_one()
        events = _introduced(connection)
    engine.dispose()
    assert epoch == 3
    assert [(item["runtime_domain"], item["introduced_by"]) for item in events] == [
        (BROWSER_DOMAIN, "1327"), (CHANNELS_DOMAIN, "1209"), (DOCUMENTS_DOMAIN, "1330"),
        (SANDBOX_DOMAIN, "1329"), (REPOSITORY_DOMAIN, "1328"),
        (EXTERNAL_ADAPTERS_DOMAIN, "1331"), (MAIL_DOMAIN, "1333"),
        (CALENDAR_DOMAIN, "1334"), (GITHUB_DOMAIN, "1335"), (CONNECTORS_DOMAIN, "1309"), (COACH_DOMAIN, "1471")]


@pytest.mark.parametrize("domains", [
    tuple(domain for domain in PRE_OPTIONAL_DOMAINS if domain != "seraph.http.v1"),
    (*(domain for domain in PRE_OPTIONAL_DOMAINS if domain != "seraph.http.v1"), OBSERVER_DOMAIN),
    # Same size as the base, different set: an adapter row in place of a base row.
    (*(domain for domain in PRE_OPTIONAL_DOMAINS if domain != "seraph.memory.v1"), OBSERVER_DOMAIN)],
    ids=["missing-interface", "missing-interface-with-adapter", "same-size-adapter-swap"])
def test_any_other_inventory_never_gains_the_adapter_rows(tmp_path, domains):
    engine = _sync_db(tmp_path / "other.db", domains)
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert names == set(domains) and events == []


@pytest.mark.asyncio
async def test_init_db_re_adds_a_deleted_adapter_row_as_its_legacy_owner(db):
    from src.db.engine import get_session
    await _seed()
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == OBSERVER_DOMAIN).values(epoch=5))
        await session.execute(RuntimeCompositionState.__table__.delete().where(
            RuntimeCompositionState.runtime_domain == CHANNELS_DOMAIN))
    await _seed()
    async with get_session() as session:
        rows = {row.runtime_domain: row for row in (await session.execute(select(RuntimeCompositionState))).scalars()}
        events = [json.loads(item) for item in (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == "runtime_composition_domain_introduced"))).scalars()]
    assert set(rows) == set(DOMAINS)
    channels = rows[CHANNELS_DOMAIN]
    assert (channels.owner_kind, channels.epoch, channels.composition_digest, channels.state, channels.provider) == (
        "legacy", 1, legacy_composition_digest(CHANNELS_DOMAIN), "ready", "python")
    assert rows[OBSERVER_DOMAIN].epoch == 5  # the surviving adapter row is untouched
    assert [(item["runtime_domain"], item["introduced_by"]) for item in events] == [(CHANNELS_DOMAIN, "1209")]


# ------------------------------------------------------------------ routing

@pytest.mark.parametrize(("path", "domain"), [
    ("/api/observer/context", OBSERVER_DOMAIN), ("/api/observer/captures", OBSERVER_DOMAIN),
    ("/api/observer/state", OBSERVER_DOMAIN), ("/api/observer/screenshot-folder/scan", OBSERVER_DOMAIN),
    ("/api/context/selected-text/pairings", OBSERVER_DOMAIN),
    ("/api/telegram/updates", CHANNELS_DOMAIN), ("/api/telegram/outbox/o-1/deliver", CHANNELS_DOMAIN),
    ("/api/telegram/consent", CHANNELS_DOMAIN), ("/api/telegram/pair", CHANNELS_DOMAIN),
    # Withdrawing consent and reading status never depend on the plugin the consent governs.
    ("/api/telegram/status", None), ("/api/telegram/revoke", None),
    ("/api/telegram/consent/telegram_transit/revoke", None),
    # Core surfaces are never adapter routes.
    ("/api/goals", None), ("/api/settings/artifact-storage", None), ("/api/nodes", None), ("/ws/chat", None),
    ("/api/runtime/status", None), ("/health", None)])
def test_each_adapter_route_has_its_optional_domain(path, domain):
    assert route_adapter_domain(path) == domain


# ------------------------------------------------------------------ the gate

async def _seed():
    from src.db.engine import init_db
    await init_db()


async def _set_row(domain, **values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == domain).values(**values))


def _detail(response):
    assert response.status_code == 503, response.text
    return response.json()["detail"]


def _adapter_block(response) -> bool:
    try:
        detail = response.json().get("detail")
    except ValueError:
        return False
    return (response.status_code == 503 and isinstance(detail, dict)
            and detail.get("domain") in ADAPTER_DOMAINS)


def _states(status):
    return {item.get("adapter") or item["domain"]: (item["state"], item["reason"])
            for item in (*status["domains"], *status["adapters"])}


async def _core_journeys_pass(client):
    """Chat sessions, goals, tools and settings answer, whatever the optional adapters do."""
    for path in ("/api/goals", "/api/tools", "/api/sessions", "/api/settings/artifact-storage", "/health"):
        response = await client.get(path)
        assert response.status_code == 200, (path, response.text)


@pytest.mark.asyncio
async def test_an_unattached_gate_admits_everything_as_before(db):
    gate = AdapterGate()
    assert all(gate.check(domain) is None for domain in ADAPTER_DOMAINS)
    assert all([await gate.admit(adapter_id) is None for adapter_id in ADAPTER_IDS])
    status = await gate.status()
    assert status["managed"] is False and {item["state"] for item in status["adapters"]} == {"unmanaged"}


@pytest.mark.asyncio
async def test_legacy_owners_activate_only_the_consented_adapters_and_audit_it(client, db):
    await _seed()
    from src.runtime_plugins.bridge import cordis_host
    status = await adapter_gate.attach(cordis_host, bundles=None)
    # No daemon pairing and no Telegram pairing exist: those adapters stay inactive (a choice, not a fault).
    assert _states(status) == {
        OBSERVER_DOMAIN: ("active", None), CHANNELS_DOMAIN: ("active", None),
        "daemon_ingest": ("inactive", "adapter_consent_missing"), "screenshot_folder": ("active", None),
        "telegram": ("inactive", "adapter_consent_missing")}
    assert status["degraded"] is False
    assert all(item["required"] is False and item["owner_kind"] == "legacy" for item in status["domains"])
    runtime = (await client.get("/api/runtime/status")).json()["adapter_runtime"]
    assert _states(runtime) == _states(status)
    assert (await client.get("/api/observer/state")).status_code == 200
    async with db() as session:
        audited = (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == adapters.ACTIVATED_EVENT))).scalars().all()
    assert len(audited) == 1
    assert {item["adapter"]: item["state"] for item in json.loads(audited[0])["adapters"]} == {
        "daemon_ingest": "inactive", "screenshot_folder": "active", "telegram": "inactive"}


@pytest.mark.asyncio
async def test_a_lost_cordis_child_degrades_only_the_observer_with_its_fix(client, db, monkeypatch):
    from tests.test_cordis_services_core import _boot_host
    await _seed()
    digest = "d" * 64
    await _set_row(OBSERVER_DOMAIN, owner_kind="cordis", epoch=2, composition_digest=digest)
    host = _boot_host({OBSERVER_DOMAIN: digest})
    await adapter_gate.attach(host, bundles=None, audit=False)
    assert (await client.get("/api/observer/state")).status_code == 200
    # The child stops admitting: the very next request and job see it, with no cached proof.
    host.state = "blocked"
    detail = _detail(await client.get("/api/observer/state"))
    assert set(detail) == {"code", "automatic_retry", "recovery_action", "domain", "state", "recovery"}
    assert (detail["code"], detail["recovery_action"], detail["domain"]) == (
        "cordis_boot_proof_missing", "start_cordis_or_roll_back", OBSERVER_DOMAIN)
    assert f"/api/runtime/composition/domains/{OBSERVER_DOMAIN}/owner" in detail["recovery"]
    status = (await client.get("/api/runtime/status")).json()["adapter_runtime"]
    states = _states(status)
    assert status["degraded"] is True
    assert states[OBSERVER_DOMAIN] == ("degraded", "cordis_boot_proof_missing")
    assert states["daemon_ingest"] == states["screenshot_folder"] == ("degraded", "cordis_boot_proof_missing")
    assert next(item for item in status["adapters"] if item["adapter"] == "screenshot_folder")["recovery"]
    # The channel domain and every core journey are untouched; the interfaces stay active.
    assert states[CHANNELS_DOMAIN] == ("active", None)
    assert not _adapter_block(await client.get("/api/telegram/outbox"))
    await _core_journeys_pass(client)
    assert {item["state"] for item in
            (await client.get("/api/runtime/status")).json()["interface_runtime"]["domains"]} == {"active"}
    # The native daemon (no operator session) gets the bare 503 with no composition detail.
    from src.runtime_plugins.adapters import AdapterDomainMiddleware
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)
    await AdapterDomainMiddleware(None)({"type": "http", "path": "/api/observer/context", "state": {}},
                                        receive, send)
    assert sent[0]["status"] == 503
    # The same stripped code as the #1208 gate: an unauthenticated caller can't tell which gate answered.
    assert json.loads(sent[1]["body"]) == {"detail": {"code": "interface_unavailable", "automatic_retry": False,
                                                      "recovery_action": "sign_in_for_details"}}
    # The screenshot-folder jobs are refused; each block is recorded once in the #1025 job status with
    # its fix, and only the transition into blocked writes an Activity entry (no per-tick log).
    events = []

    async def record(**kwargs):
        events.append(kwargs)
    from src.audit import runtime as audit_runtime
    from src.scheduler import job_status
    from src.scheduler.jobs import screenshot_folder_analysis, screenshot_folder_ingest
    monkeypatch.setattr(audit_runtime, "log_scheduler_job_event", record)
    monkeypatch.setattr(screenshot_folder_ingest, "log_scheduler_job_event", record)
    monkeypatch.setattr(screenshot_folder_analysis, "log_scheduler_job_event", record)
    for _ in range(3):
        await screenshot_folder_ingest.run_screenshot_folder_ingest()
        await screenshot_folder_analysis.run_screenshot_folder_analysis()
    assert [(item["job_name"], item["outcome"], item["details"]["reason"]) for item in events] == [
        ("screenshot_folder_ingest", "blocked", "cordis_boot_proof_missing"),
        ("screenshot_folder_analysis", "blocked", "cordis_boot_proof_missing")]
    for job_id in ("screenshot_folder_ingest", "screenshot_folder_analysis"):
        row = await job_status.status_row(job_id)
        assert (row["state"], row["reason"], row["source"]) == ("blocked", "cordis_boot_proof_missing", "adapter")
        assert "/api/runtime/composition/domains" in row["recovery"]
    # Rolling the domain back to legacy (here: the row) brings the adapters back on refresh, and the
    # first admitted tick clears only its own block, without stamping a success.
    await _set_row(OBSERVER_DOMAIN, owner_kind="legacy", epoch=3,
                   composition_digest=legacy_composition_digest(OBSERVER_DOMAIN))
    await adapter_gate.refresh()
    assert (await client.get("/api/observer/state")).status_code == 200
    assert await adapter_gate.refuse_job("screenshot_folder_ingest", "screenshot_folder") is None
    row = await job_status.status_row("screenshot_folder_ingest")
    assert (row["state"], row["reason"], row["last_success_at"]) == ("ok", "", None)


@pytest.mark.asyncio
async def test_a_blocked_channel_owner_keeps_revocation_reachable(client, db):
    await _seed()
    await _set_row(CHANNELS_DOMAIN, state="blocked", epoch=2)
    await adapter_gate.refresh()
    detail = _detail(await client.post("/api/telegram/outbox", json={"content": "x", "idempotency_key": "k"}))
    assert (detail["code"], detail["domain"]) == ("adapter_owner_blocked", CHANNELS_DOMAIN)
    # Status and withdrawing consent reach their own handlers (whatever they answer), never the gate.
    for path in ("/api/telegram/revoke", "/api/telegram/consent/telegram_transit/revoke"):
        assert not _adapter_block(await client.post(path)), path
    assert not _adapter_block(await client.get("/api/telegram/status"))
    assert (await client.get("/api/observer/state")).status_code == 200
    await _core_journeys_pass(client)


async def _screenshot_adapter(client):
    status = (await client.get("/api/runtime/status")).json()["adapter_runtime"]
    entry = next(item for item in status["adapters"] if item["adapter"] == "screenshot_folder")
    assert bool(entry["recovery"]) is (entry["state"] != "active")
    return status["degraded"], entry["state"], entry["reason"]


@pytest.mark.asyncio
async def test_a_failing_screenshot_scan_is_degraded_with_its_fix_until_a_scan_works(client, db, monkeypatch, tmp_path):
    from src.runtime_plugins.bridge import cordis_host
    from src.scheduler.jobs import screenshot_folder_ingest as ingest
    await _seed()
    await adapter_gate.attach(cordis_host, bundles=None, audit=False)
    folder = tmp_path / "shots"
    monkeypatch.setattr(ingest, "resolve_screenshot_folder", lambda: folder)
    # A folder nobody set up is a missing choice, not a fault.
    await ingest.run_screenshot_folder_ingest()
    assert await _screenshot_adapter(client) == (False, "inactive", "screenshot_folder_missing")
    folder.mkdir()
    real_scandir = ingest.os.scandir

    def denied(path):
        if path == folder:
            raise PermissionError("unreadable")
        return real_scandir(path)

    # The real unreadable folder: listing it fails (a recursive glob would read it as empty).
    with monkeypatch.context() as patched:
        patched.setattr(ingest.os, "scandir", denied)
        for _ in range(2):  # admitting the next tick does not hide the failure
            await ingest.run_screenshot_folder_ingest()
            assert await _screenshot_adapter(client) == (True, "degraded", "screenshot_folder_scan_failed")
    await _core_journeys_pass(client)
    await ingest.run_screenshot_folder_ingest()
    assert await _screenshot_adapter(client) == (False, "active", None)
    # A scan that can open none of its images did not work either.
    from src.observer import screenshot_folder_source

    async def unreadable(path, root, *, capture=None):
        raise PermissionError("unreadable image")
    (folder / "locked.png").write_bytes(b"image")
    monkeypatch.setattr(screenshot_folder_source, "build_image_observation", unreadable)
    await ingest.run_screenshot_folder_ingest()
    assert await _screenshot_adapter(client) == (True, "degraded", "screenshot_folder_images_rejected")


@pytest.mark.asyncio
async def test_a_failing_vision_model_is_degraded_until_a_screenshot_is_analysed(client, db, monkeypatch):
    from src.audit import runtime as audit_runtime
    from src.runtime_plugins.bridge import cordis_host
    from src.scheduler.jobs import screenshot_folder_analysis as analysis
    await _seed()
    await adapter_gate.attach(cordis_host, bundles=None, audit=False)
    outcome = {}

    async def analyze(*, limit, concurrency):
        values = {"scanned": 0, "analyzed": 0, "failed": 0, "skipped": 0, **outcome}
        outcome.clear()  # the next batch finds an empty backlog
        if values.pop("error", False):
            raise RuntimeError("database is locked")
        return analysis.ScreenshotFolderAnalysisResult(**values)

    async def slots():
        return 1

    monkeypatch.setattr(analysis, "analyze_pending_screenshot_folder_observations", analyze)
    monkeypatch.setattr(analysis, "screenshot_semantic_analysis_background_slots", slots)
    monkeypatch.setattr(analysis, "screenshot_semantic_analysis_enabled", lambda: True)

    async def run(**values):
        outcome.update(values)
        await analysis.run_screenshot_folder_analysis()
        return await _screenshot_adapter(client)

    failed = (True, "degraded", "screenshot_analysis_failed")
    # An image deleted before its analysis says nothing about the model.
    assert await run(scanned=1, failed=1, source_missing=1) == (False, "active", None)
    assert await run(scanned=2, failed=2) == failed
    assert await run() == failed  # an empty backlog proves nothing
    assert await run(scanned=2, analyzed=1, failed=1) == (False, "active", None)
    # An internal error is disproved by any completed run.
    assert await run(error=True) == (True, "degraded", "screenshot_analysis_error")
    assert await run() == (False, "active", None)
    # A later domain block is its own transition: it still writes its one Activity entry.
    assert await run(scanned=1, failed=1) == failed
    events = []

    async def record(**kwargs):
        events.append((kwargs["job_name"], kwargs["outcome"]))
    monkeypatch.setattr(audit_runtime, "log_scheduler_job_event", record)
    await _set_row(OBSERVER_DOMAIN, state="blocked", epoch=2)
    await adapter_gate.refresh()
    for _ in range(2):
        await analysis.run_screenshot_folder_analysis()
    assert events == [("screenshot_folder_analysis", "blocked")]


@pytest.mark.asyncio
async def test_the_analysis_counts_model_errors_apart_from_deleted_images(db, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from src.observer import screenshot_folder_source as source
    present = tmp_path / "a.png"
    present.write_bytes(b"x")
    rows = [SimpleNamespace(id="a", path=present), SimpleNamespace(id="b", path=tmp_path / "gone.png")]

    async def select(*, limit):
        return rows

    async def analyze(path, artifacts):
        raise source.ScreenshotSemanticAnalysisError("model unavailable")

    async def persist(observation_id, details):
        return None

    monkeypatch.setattr(source, "screenshot_semantic_analysis_enabled", lambda: True)
    monkeypatch.setattr(source, "_select_analysis_candidates_with_retry", select)
    monkeypatch.setattr(source, "_analysis_candidate_ready", lambda details: True)
    monkeypatch.setattr(source, "_observation_details", lambda row: [row.path])
    monkeypatch.setattr(source, "_capture_artifacts_from_details", lambda details: {"image_path": str(details[0])})
    monkeypatch.setattr(source, "_replace_analysis_details", lambda details, **kwargs: details)
    monkeypatch.setattr(source, "_persist_analysis_details_with_retry", persist)
    monkeypatch.setattr(source, "analyze_screenshot_image", analyze)
    result = await source.analyze_pending_screenshot_folder_observations(limit=5)
    assert (result.analyzed, result.failed, result.source_missing) == (0, 2, 1)


@pytest.mark.asyncio
async def test_a_profile_without_the_edge_bundle_leaves_the_observer_inactive_not_degraded(client, db):
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.profiles import PROFILES
    await _seed()
    bundles = tuple(bundle for bundle in PROFILES["local"].bundles if bundle != "seraph-edge")
    await adapter_gate.attach(cordis_host, bundles=bundles, audit=False)
    detail = _detail(await client.get("/api/observer/state"))
    assert (detail["code"], detail["recovery_action"]) == ("adapter_bundle_not_selected", "select_profile_with_bundle")
    status = await adapter_gate.status()
    assert _states(status)[OBSERVER_DOMAIN] == ("inactive", "adapter_bundle_not_selected")
    assert status["degraded"] is False and _states(status)[CHANNELS_DOMAIN] == ("active", None)
    # The headless profile selects channels but drops the edge bundle.
    await adapter_gate.attach(cordis_host, bundles=PROFILES["headless"].bundles, audit=False)
    assert {domain: adapter_gate.check(domain) is None for domain in ADAPTER_DOMAINS} == {
        OBSERVER_DOMAIN: False, CHANNELS_DOMAIN: True}
    # A refresh never widens what the profile selected.
    await adapter_gate.refresh()
    assert adapter_gate.check(OBSERVER_DOMAIN).reason == "adapter_bundle_not_selected"


@pytest.mark.asyncio
async def test_an_unreadable_consent_store_degrades_only_that_adapter(client, db, monkeypatch):
    await _seed()
    from src.runtime_plugins.bridge import cordis_host
    await adapter_gate.attach(cordis_host, bundles=None, audit=False)

    async def broken():
        raise RuntimeError("store unavailable")
    monkeypatch.setitem(adapters.CONSENT_READERS, "telegram", broken)
    status = await adapter_gate.status()
    assert _states(status)["telegram"] == ("degraded", "adapter_consent_unreadable")
    assert _states(status)["screenshot_folder"] == ("active", None) and status["degraded"] is True
    assert await adapter_gate.admit("telegram") is not None
    assert (await client.get("/api/runtime/status")).status_code == 200
    await _core_journeys_pass(client)


# ------------------------------------------------------------------ consent survives a restart

async def _restart(bundles=None):
    """What a restart does to the gate: detach, re-run init_db, attach from durable state."""
    from src.runtime_plugins.bridge import cordis_host
    adapter_gate.detach()
    await _seed()
    await adapter_gate.attach(cordis_host, bundles=bundles, audit=False)


@pytest.mark.asyncio
async def test_revoked_telegram_consent_keeps_the_channel_inactive_across_restart(client, db):
    from src.db.engine import get_session
    from src.extensions.telegram_transport import TELEGRAM_TRANSIT_CONSENT_SCOPE, default_telegram_transport
    await _seed()
    now = datetime.now(timezone.utc)
    async with get_session() as session:
        # An operator-granted pairing and transit consent as the transport stores them (no token, no provider).
        session.add(TelegramTransportState(
            id="telegram", owner_principal_id="principal-1", operator_session_id="session-1", operator_id=1,
            chat_id=2, pairing_id="pairing-1", pairing_state="active", pairing_expires_at=now + timedelta(days=1),
            transit_consent_reference="telegram-consent:telegram_transit:abc",
            transit_consent_expires_at=now + timedelta(days=1)))
    await _restart()
    assert await adapter_gate.admit("telegram") is None
    assert _states(await adapter_gate.status())["telegram"] == ("active", None)
    # The operator withdraws the transit consent through the transport's own revocation.
    await default_telegram_transport.revoke_consent(owner_principal_id="principal-1",
                                                    operator_session_id="session-1",
                                                    boundary=TELEGRAM_TRANSIT_CONSENT_SCOPE)
    for _ in range(2):  # and it stays withdrawn through restarts: nothing re-grants it
        await _restart()
        assert _states(await adapter_gate.status())["telegram"] == ("inactive", "adapter_consent_missing")
        reason, recovery, fault = await adapter_gate.admit("telegram")
        assert reason == "adapter_consent_missing" and "telegram_transit" in recovery and fault is False
    # Revoking the pairing itself reads as revoked after a restart too.
    await default_telegram_transport.revoke(owner_principal_id="principal-1", operator_session_id="session-1")
    await _restart()
    assert _states(await adapter_gate.status())["telegram"] == ("inactive", "adapter_consent_revoked")
    async with get_session() as session:
        row = (await session.execute(select(TelegramTransportState))).scalar_one()
    assert row.transit_consent_reference is None and row.pairing_state == "revoked"


@pytest.mark.asyncio
async def test_a_turned_off_screenshot_folder_stays_inactive_across_restart(client, db, monkeypatch):
    from src.runtime_plugins.profiles import SCREENSHOT_FOLDER_INGEST_ROW
    from tests.support.composition import set_row_default
    await _seed()
    # SCREENSHOT_FOLDER_INGEST_ENABLED is retired (#1339): the row is off for this test.
    set_row_default(monkeypatch, SCREENSHOT_FOLDER_INGEST_ROW, False)
    for _ in range(2):
        await _restart()
        assert _states(await adapter_gate.status())["screenshot_folder"] == ("inactive", "adapter_consent_disabled")
        assert (await adapter_gate.admit("screenshot_folder"))[0] == "adapter_consent_disabled"


@pytest.mark.asyncio
async def test_a_revoked_daemon_pairing_reads_as_revoked(client, db, monkeypatch):
    from types import SimpleNamespace
    from src.api import nodes
    from src.extensions import paired_edge
    from src.extensions.node_pairing import PairingLifecycleState
    await _seed()
    adapter = SimpleNamespace(extension_id=paired_edge.DEFAULT_NODE_EXTENSION_ID,
                              reference=paired_edge.DEFAULT_NODE_REFERENCE, name="device")
    monkeypatch.setattr(nodes, "_node_inventory", lambda payload=None: [adapter])
    monkeypatch.setattr(nodes, "_find_adapter", lambda inventory, **_: inventory[0])
    lifecycle = {"value": PairingLifecycleState.PAIRED}
    monkeypatch.setattr(paired_edge, "current_pairing", lambda payload, **_: (
        {}, SimpleNamespace(lifecycle=lifecycle["value"], expires_at=None)))
    await _restart()
    assert _states(await adapter_gate.status())["daemon_ingest"] == ("active", None)
    lifecycle["value"] = PairingLifecycleState.REVOKED
    await _restart()
    assert _states(await adapter_gate.status())["daemon_ingest"] == ("inactive", "adapter_consent_revoked")


# ------------------------------------------------------------------ source inventory

def test_the_adapter_entries_of_the_source_inventory_are_owned():
    from src.runtime_plugins import inventory
    rows = inventory.rows()
    owned = {
        "src.api.observer:router": OBSERVER_DOMAIN, "src.api.selected_context:router": OBSERVER_DOMAIN,
        "src.observer.local_capture_upload:ingest_local_capture": OBSERVER_DOMAIN,
        "src.observer.screenshot_folder_source:scan_screenshot_folder": OBSERVER_DOMAIN,
        "src.scheduler.jobs.screenshot_folder_analysis:run_screenshot_folder_analysis": OBSERVER_DOMAIN,
        "src.runtime_plugins.adapters:_daemon_ingest_consent": OBSERVER_DOMAIN,
        "src.runtime_plugins.application:_full_services[step=adapter_gate.attach]": OBSERVER_DOMAIN,
        "src.api.telegram:router": CHANNELS_DOMAIN}
    for key, domain in owned.items():
        row = rows[key]
        assert isinstance(row, inventory.Owner) and row.domain == domain and row.required is False, key
    # No gap is left on either seam, and #1209 is no longer a gap owner.
    assert not {row.key for row in inventory.GAPS if row.target in ADAPTER_DOMAINS}
    assert "#1209" not in inventory.GAP_OWNERS
    assert not set(ADAPTER_DOMAINS) & set(inventory.PLANNED_SEAMS)


# ------------------------------------------------------------------ review notes on #1356

@pytest.mark.asyncio
async def test_the_boot_window_refuses_adapter_jobs_until_the_gate_is_attached(db, monkeypatch):
    await _seed()
    from src.runtime_plugins.bridge import cordis_host
    from src.scheduler import job_status
    gate = AdapterGate()
    gate.begin()  # what the lifespan does first
    refusal = await gate.admit("screenshot_folder")
    assert (refusal.reason, refusal.fault) == ("adapter_gate_pending", False)
    assert (await gate.status())["adapters"][0]["state"] == "pending"
    # The boot window records nothing (it is not a block anyone has to fix).
    assert (await gate.refuse_job("screenshot_folder_ingest", "screenshot_folder")).reason == "adapter_gate_pending"
    assert await job_status.status_row("screenshot_folder_ingest") is None
    await gate.attach(cordis_host, bundles=None, audit=False)
    assert await gate.admit("screenshot_folder") is None
    gate.detach()
    assert await gate.admit("screenshot_folder") is None and gate.pending is False


# The lifespan order (gate begun, cutover, gate attached, scheduler, lifecycle; lifecycle
# stopped before the gate detaches) is checked behaviourally in test_app.py (#1417).


@pytest.mark.asyncio
async def test_a_headless_boot_refuses_paired_edge_capture_ingest(client, db):
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.profiles import PROFILES
    await _seed()
    for path in ("/api/nodes/edge/heartbeat", "/api/nodes/edge/upload", "/api/nodes/edge/ingest"):
        assert route_adapter_domain(path) == OBSERVER_DOMAIN
    assert route_adapter_domain("/api/nodes/pairings") is None
    # Only the adapter gate changes here: the cockpit stays selected so the #1208 gate serves /api/nodes.
    bundles = tuple(bundle for bundle in PROFILES["local"].bundles if bundle != "seraph-edge")
    await adapter_gate.attach(cordis_host, bundles=bundles, audit=False)
    for path in ("/api/nodes/edge/heartbeat", "/api/nodes/edge/upload", "/api/nodes/edge/ingest"):
        detail = _detail(await client.post(path, json={}))
        assert (detail["code"], detail["domain"]) == ("adapter_bundle_not_selected", OBSERVER_DOMAIN), path
    assert not _adapter_block(await client.get("/api/nodes/pairings"))
    # The headless profile itself: the edge bundle is dropped, so the observer domain refuses ingest.
    await adapter_gate.attach(cordis_host, bundles=PROFILES["headless"].bundles, audit=False)
    assert adapter_gate.check(OBSERVER_DOMAIN).reason == "adapter_bundle_not_selected"


_WITHDRAWALS = ("/api/telegram/revoke", "/api/telegram/consent/telegram_transit/revoke",
                "/api/nodes/pairings/revoke", "/api/nodes/pairings/clear", "/api/nodes/pairings/expire",
                "/api/settings/screen-analysis/disable")


def test_withdrawal_routes_are_never_gated_by_any_interface_or_adapter_domain():
    from src.runtime_plugins.interfaces import is_consent_withdrawal, route_domain
    for path in _WITHDRAWALS:
        assert is_consent_withdrawal(path) and route_domain(path) is None and route_adapter_domain(path) is None
    # Granting consent is never exempt.
    for path in ("/api/telegram/consent", "/api/telegram/pair", "/api/nodes/pairings/pair",
                 "/api/settings/screen-analysis"):
        assert not is_consent_withdrawal(path), path


@pytest.mark.asyncio
async def test_consent_can_be_withdrawn_while_the_http_and_channel_domains_are_blocked(client, db, tmp_path,
                                                                                       monkeypatch):
    from config.settings import settings
    from src.observer.screen_analysis_settings import read_screen_analysis_settings
    # The screen-analysis settings file lives in the workspace: keep this test's write in its own.
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "workspace"))
    from src.runtime_plugins.interfaces import interface_gate
    from src.runtime_plugins.ownership import HTTP_DOMAIN
    await _seed()
    await _set_row(HTTP_DOMAIN, state="blocked", epoch=2)
    await _set_row(CHANNELS_DOMAIN, state="blocked", epoch=2)
    await interface_gate.refresh()
    await adapter_gate.refresh()
    assert _detail(await client.get("/api/tools"))["domain"] == HTTP_DOMAIN
    assert _detail(await client.post("/api/telegram/consent", json={"boundary": "telegram_transit"}))["domain"] in {
        HTTP_DOMAIN, CHANNELS_DOMAIN}
    for path in _WITHDRAWALS:
        response = await client.post(path, json={})
        detail = response.json().get("detail") if response.headers.get("content-type", "").startswith(
            "application/json") else None
        # Each reaches its own handler (whatever that answers here), never a domain gate.
        assert not (response.status_code == 503 and isinstance(detail, dict) and "domain" in detail), path
    disabled = await client.post("/api/settings/screen-analysis/disable")
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    assert read_screen_analysis_settings()["enabled"] is False


@pytest.mark.asyncio
async def test_screen_analysis_can_be_turned_off_under_headless(client, db, tmp_path, monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "workspace"))
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.interfaces import interface_gate
    from src.runtime_plugins.profiles import PROFILES
    await _seed()
    await interface_gate.attach(cordis_host, bundles=PROFILES["headless"].bundles, audit=False)
    # Headless closes every cockpit route, settings writes included...
    assert _detail(await client.put("/api/settings/screen-analysis", json={"enabled": True}))["code"] == (
        "interface_bundle_not_selected")
    # ...but withdrawing consent stays reachable.
    disabled = await client.post("/api/settings/screen-analysis/disable")
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False

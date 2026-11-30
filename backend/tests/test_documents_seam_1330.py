"""#1330: the documents capability seam ``seraph.documents.v1``.

The domain row and its additive optional-domain introduction, its bundle and
operator-only cutover, the inventory mapping, the shared capability-seam
activation rules (``capability_seams.CapabilitySeam``) and every consumer
check: a blocked seam stops a new read, compare or render launch before any
child, claim or Unknown effect, answers its routes with the shared typed 503,
and degrades nothing else.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text, update
from sqlmodel import SQLModel

from src.db.models import RuntimeCompositionState
from src.runtime_plugins import inventory
from src.runtime_plugins.cutover import OPERATOR_ONLY_DOMAINS, PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins import documents
from src.runtime_plugins.capability_seams import ACTIVATED_EVENT, CapabilitySeam, seam, seam_for_path
from src.runtime_plugins.documents import (EXEMPT_ROUTES, PROVIDER_ROLES, ROUTE_PREFIXES, TASK_TOOLS,
                                           UNAVAILABLE_CODE, documents_seam)
from src.runtime_plugins.ownership import (BROWSER_DOMAIN, CAPABILITY_SEAM_DOMAINS, DOCUMENTS_DOMAIN,
                                           DOMAIN_PROVIDERS, DOMAINS, OPTIONAL_DOMAIN_INTRODUCTIONS,
                                           OPTIONAL_DOMAINS, PRE_OPTIONAL_DOMAINS, CompositionBindingError,
                                           introduce_optional_domains_sync, legacy_composition_digest)
from src.runtime_plugins.profiles import BUNDLES, PROFILES
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain
from tests.test_inference_accounting import accounting_db  # noqa: F401 - fixture

BUNDLE = "seraph-capabilities"


def _new_seam() -> CapabilitySeam:
    """An unregistered seam of the same shape as the process one (the registry rejects a duplicate)."""
    return CapabilitySeam(DOCUMENTS_DOMAIN, capability="Documents capability", route_prefixes=ROUTE_PREFIXES,
                          exempt_routes=EXEMPT_ROUTES, details=documents._details)


# ------------------------------------------------------------------ tables

def test_document_prepare_launches_nothing_so_only_build_compare_and_read_are_gated():
    # document_prepare is a private readback (no child), so the seam never refuses it.
    import inspect
    from src.work_board import document_preparation
    assert "create_subprocess_exec" not in inspect.getsource(document_preparation)
    assert set(PROVIDER_ROLES) == {"read", "compare", "render"}


def test_the_documents_row_is_an_optional_capability_seam_in_the_capabilities_bundle():
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[DOCUMENTS_DOMAIN] == "1330"
    assert DOCUMENTS_DOMAIN in CAPABILITY_SEAM_DOMAINS and DOCUMENTS_DOMAIN in OPTIONAL_DOMAINS
    assert DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS)
    assert DOMAIN_BUNDLES[DOCUMENTS_DOMAIN] == BUNDLE == documents_seam.bundle
    # Registered once, found by domain and by its route prefix, never by position.
    assert seam(DOCUMENTS_DOMAIN) is documents_seam
    assert seam_for_path("/api/documents/read") is documents_seam and seam_for_path("/api/documentsx") is None
    assert DOCUMENTS_DOMAIN in next(bundle for bundle in BUNDLES if bundle.name == BUNDLE).domains
    assert not is_pinned_domain(DOCUMENTS_DOMAIN) and DOMAIN_PROVIDERS[DOCUMENTS_DOMAIN] == "python"
    assert set(PROVIDER_ROLES) == {"read", "compare", "render"}
    # Every reviewed profile selects the bundle, so the seam composes through bundles and profiles.
    assert all(BUNDLE in profile.bundles for profile in PROFILES.values())


def test_boot_never_cuts_the_seam_over_and_it_needs_no_other_domain():
    entry = next(item for item in cutover_manifest() if item.domain == DOCUMENTS_DOMAIN)
    assert entry.prerequisites == ()
    assert DOCUMENTS_DOMAIN in OPERATOR_ONLY_DOMAINS and DOCUMENTS_DOMAIN not in PROOF_GATED_DOMAINS
    # No other manifest domain depends on the seam: losing it degrades only documents.
    assert not any(DOCUMENTS_DOMAIN in item.prerequisites for item in cutover_manifest())


def test_every_documents_inventory_row_has_the_seam_as_its_owner():
    owned = {row.key for row in inventory.OWNERS if row.domain == DOCUMENTS_DOMAIN}
    assert {"src.work_board.documents:DocumentService", "src.work_board.documents:DocumentService.parse",
            "src.work_board.document_build_native:invoke", "src.work_board.document_compare_native:execute",
            "src.work_board.document_compare_supervisor:main", "src.work_board.document_compare_child:host_limits",
            "src.work_board.document_read_child:confine", "src.work_board.document_compare_control:retry",
            "src.work_board.document_pairs:probe_upload_profile",
            "src.work_board.documents:shield_positive_cleanup"} <= owned
    assert all(row.bundle == BUNDLE and row.provider == "python" and not row.required
               for row in inventory.OWNERS if row.domain == DOCUMENTS_DOMAIN)
    assert not any(row.target == DOCUMENTS_DOMAIN for row in inventory.GAPS)
    assert DOCUMENTS_DOMAIN not in inventory.PLANNED_SEAMS and "#1330" not in inventory.GAP_OWNERS
    # Every module of the document runtime the scan finds is owned by the seam (or a route of the HTTP interface).
    for row in (*inventory.OWNERS, *inventory.GAPS):
        if row.key.startswith(("src.work_board.document", "src.work_board.documents")):
            assert isinstance(row, inventory.Owner) and row.domain == DOCUMENTS_DOMAIN, row.key


# ------------------------------------------------------------------ migration

def _sync_db(path: Path, domains):
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        for domain in domains:
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref, provider) VALUES (:d, 'legacy', 1, :g, 'ready', NULL, 'python')"),
                {"d": domain, "g": legacy_composition_digest(domain) if domain in DOMAINS else "e" * 64})
    return engine


def _introduced(connection):
    return [json.loads(item) for item in connection.execute(text(
        "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'")).scalars()]


def test_an_install_with_the_other_optional_rows_gains_one_audited_documents_row_once(tmp_path):
    # Slices land in any order: an install that already has every other optional row
    # (the #1327 browser seam, the #1209 observer and channel adapters) gains only documents.
    base = (*PRE_OPTIONAL_DOMAINS, *(domain for domain in OPTIONAL_DOMAINS if domain != DOCUMENTS_DOMAIN))
    assert BROWSER_DOMAIN in base
    engine = _sync_db(tmp_path / "pre.db", base)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == [DOCUMENTS_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []  # idempotent: audited once
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    assert rows[DOCUMENTS_DOMAIN] == ("legacy", 1, legacy_composition_digest(DOCUMENTS_DOMAIN), "ready", None,
                                      "python")
    # No existing owner, epoch, digest or state changes.
    assert {row[0]: tuple(row[1:]) for row in before} == {
        domain: rows[domain] for domain in base}
    assert [(item["runtime_domain"], item["introduced_by"], item["provider"], item["prior_domains"],
             item["optional"]) for item in events] == [(DOCUMENTS_DOMAIN, "1330", "python", len(base), True)]


def test_an_install_with_only_the_documents_row_gains_the_other_optional_rows_and_keeps_it(tmp_path):
    # The documents row present and every other optional row missing: each other one is
    # added once, and the documents row is left exactly as it was.
    base = (*PRE_OPTIONAL_DOMAINS, DOCUMENTS_DOMAIN)
    engine = _sync_db(tmp_path / "only-documents.db", base)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 WHERE runtime_domain = :d"),
                           {"d": DOCUMENTS_DOMAIN})
    others = [domain for domain in OPTIONAL_DOMAINS if domain != DOCUMENTS_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == others
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        epoch = connection.execute(text("SELECT epoch FROM runtime_composition_states WHERE runtime_domain = :d"),
                                   {"d": DOCUMENTS_DOMAIN}).scalar_one()
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert names == set(DOMAINS) and epoch == 3
    assert [item["runtime_domain"] for item in events] == others


@pytest.mark.asyncio
async def test_init_db_re_adds_a_deleted_documents_row_as_its_legacy_owner(db):
    from sqlalchemy import delete, select
    from src.db.engine import get_session, init_db
    from src.db.models import AuditEvent
    await _seed()
    async with get_session() as session:
        await session.execute(delete(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == DOCUMENTS_DOMAIN))
    await init_db()
    async with get_session() as session:
        rows = {row.runtime_domain: row for row in (await session.execute(select(RuntimeCompositionState))).scalars()}
        events = [json.loads(item) for item in (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == "runtime_composition_domain_introduced"))).scalars()]
    assert set(rows) == set(DOMAINS)
    row = rows[DOCUMENTS_DOMAIN]
    assert (row.owner_kind, row.epoch, row.composition_digest, row.state, row.provider) == (
        "legacy", 1, legacy_composition_digest(DOCUMENTS_DOMAIN), "ready", "python")
    assert [(item["introduced_by"], item["optional"]) for item in events
            if item["runtime_domain"] == DOCUMENTS_DOMAIN][-1:] == [("1330", True)]


@pytest.mark.parametrize("domains", [
    tuple(domain for domain in PRE_OPTIONAL_DOMAINS if domain != "seraph.http.v1"),
    (*PRE_OPTIONAL_DOMAINS, "seraph.unknown.v1")], ids=["missing-interface", "unknown-domain"])
def test_any_other_inventory_never_gains_the_documents_row(tmp_path, domains):
    engine = _sync_db(tmp_path / "partial.db", domains)
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert names == set(domains) and events == []


def test_a_tampered_base_inventory_fails_closed_and_adds_nothing(tmp_path):
    engine = _sync_db(tmp_path / "tampered.db", PRE_OPTIONAL_DOMAINS)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET provider = 'node' "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
    with pytest.raises(CompositionBindingError) as refused:
        with engine.begin() as connection:
            introduce_optional_domains_sync(connection)
    assert refused.value.reason_code == "composition_inventory_invalid"
    with engine.connect() as connection:
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
    engine.dispose()
    assert DOCUMENTS_DOMAIN not in names


# ------------------------------------------------------------------ activation

async def _seed():
    from src.db.engine import init_db
    await init_db()


async def _set_row(**values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == DOCUMENTS_DOMAIN).values(**values))


@pytest.mark.asyncio
async def test_an_unattached_seam_lets_every_launch_through_as_before(db):
    item = _new_seam()
    assert item.evaluate() is None
    item.require()
    assert item.status()["state"] == "unmanaged"
    # The process seam, never attached in this test, lets every consumer through too.
    assert documents_seam.phase == "unmanaged" and documents.available()
    documents.require()


@pytest.mark.asyncio
async def test_the_legacy_owner_activates_the_seam_and_init_db_seeds_it(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = _new_seam()
    status = await seam.attach(cordis_host, bundles=PROFILES["local"].bundles, audit=False)
    assert (status["state"], status["owner_kind"], status["epoch"], status["provider"]) == (
        "active", "legacy", 1, "python")
    assert seam.evaluate() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["blocked", "draining"])
async def test_a_non_ready_owner_blocks_new_launches_with_the_typed_503(db, state):
    from src.runtime_plugins.bridge import cordis_host
    from src.work_board.repository import BoardError
    await _seed()
    await _set_row(state=state, epoch=2)
    seam = _new_seam()
    status = await seam.attach(cordis_host, bundles=None, audit=False)
    assert (status["state"], status["reason"], status["recovery_action"]) == (
        state, f"capability_owner_{state}", "finish_owner_transition")
    # The process seam maps the shared block onto the existing BoardError 503 shape.
    await documents_seam.attach(cordis_host, bundles=None, audit=False)
    with pytest.raises(BoardError) as blocked:
        documents.require()
    assert (blocked.value.code, blocked.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert blocked.value.extra == {"domain": DOCUMENTS_DOMAIN, "state": state, "reason": f"capability_owner_{state}",
                                   "recovery_action": "finish_owner_transition"}
    assert not documents.available()
    # The owner comes back ready: a refresh (the operator-transition path) reopens it at once.
    await _set_row(state="ready", epoch=3)
    assert (await seam.refresh())["state"] == "active" and seam.evaluate() is None


@pytest.mark.asyncio
async def test_a_missing_row_or_unreadable_inventory_blocks_and_never_opens(db, monkeypatch):
    from sqlalchemy import delete
    from src.db.engine import get_session
    from src.runtime_plugins import ownership
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    async with get_session() as session:
        await session.execute(delete(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == DOCUMENTS_DOMAIN))
    seam = _new_seam()
    assert (await seam.attach(cordis_host, bundles=None, audit=False))["reason"] == "composition_dependency_missing"

    async def unreadable(_db):
        raise OSError("disk")
    monkeypatch.setattr(ownership, "inventory", unreadable)
    assert (await seam.refresh())["reason"] == "composition_inventory_unavailable"
    assert seam.evaluate() is not None


@pytest.mark.asyncio
async def test_a_refresh_that_escapes_with_an_exception_leaves_the_seam_blocked(db, monkeypatch):
    from src.runtime_plugins import ownership
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = documents_seam
    assert (await seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"

    original = ownership.inventory

    async def cancelled(_db):
        raise asyncio.CancelledError()
    monkeypatch.setattr(ownership, "inventory", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await seam.refresh()
    # The prior activation never survives a refresh that did not finish: the shared seam
    # publishes its block before it awaits anything.
    assert seam.activation is None and seam.evaluate().reason == "capability_not_activated"
    with pytest.raises(Exception) as blocked:
        documents.require()
    assert blocked.value.code == UNAVAILABLE_CODE
    monkeypatch.setattr(ownership, "inventory", original)
    assert (await seam.refresh())["state"] == "active"


@pytest.mark.asyncio
async def test_a_cordis_owner_launches_only_while_the_child_proves_its_plugin(db):
    from tests.test_cordis_services_core import _boot_host
    await _seed()
    digest = "d" * 64
    await _set_row(owner_kind="cordis", epoch=2, composition_digest=digest)
    host = _boot_host({DOCUMENTS_DOMAIN: digest})
    host.boot_nonce = "a" * 64
    seam = _new_seam()
    assert (await seam.attach(host, bundles=None, audit=False))["state"] == "active"
    assert seam.evaluate() is None
    # The child stops admitting: the very next launch is blocked, with no cached proof.
    host.state = "blocked"
    block = seam.evaluate()
    assert (block.reason, block.recovery_action) == ("cordis_boot_proof_missing", "start_cordis_or_roll_back")
    # A restarted child (new boot nonce) no longer binds this activation either.
    host.state = "ready"
    assert seam.evaluate() is None
    host.boot_nonce = "b" * 64
    assert seam.evaluate().reason == "cordis_boot_nonce_changed"
    # A child reporting another digest does not prove this owner either.
    await seam.attach(_boot_host({DOCUMENTS_DOMAIN: "e" * 64}), bundles=None, audit=False)
    assert seam.evaluate().reason == "cordis_boot_proof_missing"


@pytest.mark.asyncio
async def test_a_profile_without_the_capabilities_bundle_blocks_and_refresh_never_widens(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = _new_seam()
    status = await seam.attach(cordis_host, bundles=("seraph-trust", "seraph-domains"), audit=False)
    assert (status["state"], status["reason"]) == ("blocked", "capability_bundle_not_selected")
    assert (await seam.refresh())["reason"] == "capability_bundle_not_selected"
    for name in PROFILES:
        await seam.attach(cordis_host, bundles=PROFILES[name].bundles, audit=False)
        assert seam.evaluate() is None, name


@pytest.mark.asyncio
async def test_attach_audits_the_activation(db):
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import AuditEvent
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = _new_seam()
    await seam.attach(cordis_host, bundles=None)
    async with get_session() as session:
        details = [json.loads(item) for item in (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == ACTIVATED_EVENT))).scalars()]
    assert [(item["domain"], item["state"], item["owner_kind"]) for item in details] == [
        (DOCUMENTS_DOMAIN, "active", "legacy")]


# ------------------------------------------------------------------ consumers

async def _blocked_seam(monkeypatch):
    """Attach the process seam with its owner row blocked."""
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    await _set_row(state="blocked", epoch=2)
    await documents_seam.attach(cordis_host, bundles=None, audit=False)
    assert not documents.available()


async def test_a_seam_closed_inside_the_read_writer_spends_no_attempt_and_launches_no_parser(
        accounting_db, monkeypatch):
    """#1330 admission: the read decides in its admitting writer. A seam that
    closes during that writer (here inside assert_capacity, its last await) is
    refused before parser_attempts, the execution deadline, the request digest
    or the parser writer are spent, and no read child spawns."""
    from tests.test_document_build_storage import setup
    from tests.test_general_documents import fixture_bytes, read_request
    from src.work_board import document_capacity, document_pairs as sources
    from src.work_board.documents import DocumentService, DocumentSourceReserve
    from src.work_board.repository import BoardError
    _token, operator, owner, goal = await setup(accounting_db, monkeypatch)
    sessions = accounting_db[2].accounting_sessions
    raw = fixture_bytes("csv")
    service = DocumentService()
    await service.start()
    try:
        async with sessions() as db:
            reserved = await sources.reserve(db, owner, DocumentSourceReserve(format="csv",
                source={"size_bytes": len(raw), "sha256": sources.sha256(raw)}, goal_id=goal.id,
                goal_revision=1, idempotency_key="seam-read", no_learning=True))
            identifier = reserved["artifact_id"]

            async def stream():
                yield raw
            await sources.upload(db, owner, identifier, reserved["revision"], "source", stream(),
                                 capability=sources.SOURCE_CAPABILITY, upload_profile=service._upload_profile)
            row, _value = await sources.owned(db, owner, identifier, capability=sources.SOURCE_CAPABILITY)
            await sources.complete(db, owner, identifier, row.revision, capability=sources.SOURCE_CAPABILITY)
        async with sessions() as db:
            before_row, before = await sources.owned(db, owner, identifier, capability=sources.SOURCE_CAPABILITY)
            before_revision = before_row.revision
        real_assert = document_capacity.assert_capacity

        async def closing_assert(*args, **kwargs):
            await real_assert(*args, **kwargs)
            documents_seam.begin()  # the seam closes during the admitting writer
        monkeypatch.setattr(document_capacity, "assert_capacity", closing_assert)
        spawned = []

        async def no_spawn(*args, **kwargs):
            spawned.append(args)
            raise AssertionError("no read child may launch")
        monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
        async with sessions() as db:
            with pytest.raises(BoardError) as refused:
                await service.read(db, owner, read_request("csv", identifier), operator=operator)
        assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
        async with sessions() as db:
            after_row, after = await sources.owned(db, owner, identifier, capability=sources.SOURCE_CAPABILITY)
        assert after_row.revision == before_revision and after == before
        assert after.get("parser_attempts", 0) == before.get("parser_attempts", 0) == 0
        assert after.get("live_writer") is None and "execution_deadline" not in after
        assert "read_request_digest" not in after and spawned == []
        assert not service._capacity.locked() and not service._processes
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_a_blocked_seam_stops_a_compare_before_any_claim_or_child(db, monkeypatch):
    from src.work_board import document_compare_native as native
    from src.work_board.repository import BoardError
    from src.workflows.job_runtime import _digest
    await _blocked_seam(monkeypatch)
    spec = SimpleNamespace(inputs={"typed_input_digest": "a" * 64}, run_fingerprint="f" * 64,
                           declared_authority={"execution_expiries": None},
                           identity=SimpleNamespace(job_id="document-compare:job"),
                           deadline_at=datetime.now(timezone.utc) + timedelta(seconds=60))
    projection = {"status": "queued", "input_digest": _digest(spec.inputs), "run_fingerprint": spec.run_fingerprint,
                  "declared_authority": spec.declared_authority, "revision": 3,
                  "deadline_at": spec.deadline_at.isoformat(), "checkpoint_receipts": []}
    reached = []

    class Jobs:
        async def get_job(self, job_id):
            return dict(projection)
        # No claim_job/queue_job/admit_job: reaching any of them would fail loudly.

    monkeypatch.setattr(native, "spec_for", lambda *args, **kwargs: spec)

    async def staged(*args, **kwargs):
        reached.append("stage_current")
    monkeypatch.setattr(native, "stage_current", staged)
    with pytest.raises(BoardError) as blocked:
        await native.execute(SimpleNamespace(task_id="t"), SimpleNamespace(attempt_id="a"), {}, jobs=Jobs(), runner="runner",
                             deadline=spec.deadline_at, admission_only=False)
    assert blocked.value.code == UNAVAILABLE_CODE and reached == []
    # Admission-only and an already-succeeded root are answered as before (no launch is asked for).
    for status, admission_only in (("queued", True), ("succeeded", False)):
        projection["status"] = status
        result = await native.execute(SimpleNamespace(task_id="t"), SimpleNamespace(attempt_id="a"), {}, jobs=Jobs(), runner="runner",
                                      deadline=spec.deadline_at, admission_only=admission_only)
        assert result["job_id"] == "document-compare:job" and reached == []


@pytest.mark.asyncio
async def test_a_blocked_seam_keeps_every_task_descriptor_and_the_tool_set_digest_stable(db, monkeypatch):
    # Withholding the document tools would change every general task's tool-set
    # digest; the seam refuses at the build claim and before the launch instead.
    from src.native_tools.task_adapters import ToolRegistry
    from src.work_board.general_task import GeneralTaskService
    registry = ToolRegistry(); registry.start()
    service = GeneralTaskService(registry); service.start()
    try:
        active = service.snapshot()
        assert TASK_TOOLS <= {item.tool_id for item in active[0]}
        await _blocked_seam(monkeypatch)
        assert service.snapshot() == active
    finally:
        service.stop(); registry.stop()


@pytest.mark.asyncio
async def test_the_read_provider_registers_with_the_seam_while_started(db, monkeypatch):
    from src.work_board import document_pairs as sources
    from src.work_board.documents import DocumentService

    async def no_profile():
        raise OSError("no profile in this test")
    monkeypatch.setattr(sources, "probe_upload_profile", no_profile)
    service = DocumentService()
    await service.start()
    try:
        assert documents._read_provider is service
        assert documents_seam.status()["providers"] == {"read": "ready", "upload_profile": "unavailable"}
    finally:
        await service.stop()
    assert documents._read_provider is None
    assert documents_seam.status()["providers"]["read"] == "unavailable"


@pytest.mark.asyncio
async def test_status_reports_the_seam_and_a_blocked_seam_degrades_nothing_else(client, db):
    await _seed()

    async def documents_status():
        seams = (await client.get("/api/runtime/status")).json()["capability_runtime"]["seams"]
        return next(item for item in seams if item["domain"] == DOCUMENTS_DOMAIN)
    status = await documents_status()
    assert (status["phase"], status["state"], status["bundle"]) == ("attached", "active", BUNDLE)
    assert status["roles"] == ["compare", "read", "render"]
    await _set_row(state="blocked", epoch=2)
    await documents_seam.refresh()
    status = await documents_status()
    assert (status["state"], status["reason"]) == ("blocked", "capability_owner_blocked")
    # Other capabilities and every interface keep serving: the seam is optional.
    assert (await client.get("/api/tools")).status_code == 200
    interfaces = (await client.get("/api/runtime/status")).json()["interface_runtime"]["domains"]
    assert {item["state"] for item in interfaces} == {"active"}


@pytest.mark.asyncio
async def test_a_blocked_seam_answers_its_routes_with_the_typed_503_but_keeps_reads_and_recovery(client, db):
    await _seed()
    await _set_row(state="blocked", epoch=2)
    await documents_seam.refresh()
    # Launching or creating document work answers the shared typed 503 of the seam.
    for method, path in (("POST", "/api/documents/read"), ("POST", "/api/documents/builds"),
                         ("POST", "/api/documents/builds/b1/prepare"), ("POST", "/api/documents/preparations"),
                         ("POST", "/api/documents/sources"), ("PUT", "/api/documents/sources/s1/content"),
                         ("POST", "/api/documents/sources/s1/seal"),
                         ("POST", "/api/documents/sources/s1/selection")):
        response = await client.request(method, path, json={})
        assert response.status_code == 503, (method, path)
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"], detail["recovery_action"]) == (
            "capability_owner_blocked", DOCUMENTS_DOMAIN, "finish_owner_transition"), (method, path)
    # Reads, retirements and reconcile keep serving (whatever their handlers answer).
    for method, path in (("GET", "/api/documents/sources"), ("GET", "/api/documents/builds"),
                         ("GET", "/api/documents/builds/b1/outputs/1"), ("GET", "/api/documents/preparations/t1"),
                         ("DELETE", "/api/documents/builds/b1"), ("DELETE", "/api/documents/sources/s1"),
                         ("POST", "/api/documents/sources/s1/reconcile"),
                         ("POST", "/api/documents/sources/s1/reconcile-upload")):
        response = await client.request(method, path)
        assert not (response.status_code == 503 and DOCUMENTS_DOMAIN in response.text), (method, path)
    # Exemption is per method and exact path.
    for method, path in (("DELETE", "/api/documents/builds/b1/outputs"),
                         ("POST", "/api/documents/sources/s1/reconcile/"), ("PUT", "/api/documents/sources/s1")):
        response = await client.request(method, path)
        assert response.status_code == 503 and response.json()["detail"]["domain"] == DOCUMENTS_DOMAIN, (method, path)


@pytest.mark.asyncio
async def test_begin_closes_the_seam_until_attach_decides_and_detach_closes_it_again(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = _new_seam()
    seam.begin()
    assert seam.evaluate().reason == "capability_not_activated"
    assert (await seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
    await seam.detach()
    assert seam.evaluate().reason == "runtime_stopped"


@pytest.mark.asyncio
async def test_a_failing_details_hook_never_breaks_any_seam_status(db):
    def broken():
        raise RuntimeError("status provider failed")
    item = CapabilitySeam(DOCUMENTS_DOMAIN, capability="Documents capability", details=broken)
    status = item.status()
    assert status["details_unavailable"] is True and status["state"] == "unmanaged"


@pytest.mark.asyncio
async def test_a_blocked_seam_keeps_the_build_preview_serving(client, db, monkeypatch):
    # The preview needs the stable document_build descriptor, so it never answers the
    # misleading 503 document_build_unavailable while the seam is down.
    from src.api import work_board as work_board_api
    from src.native_tools.task_adapters import ToolRegistry
    from src.work_board.general_task import GeneralTaskService
    registry = ToolRegistry(); registry.start()
    service = GeneralTaskService(registry); service.start()
    monkeypatch.setattr(work_board_api.dispatcher, "general_tasks", service)
    await _seed()
    await _set_row(state="blocked", epoch=2)
    await documents_seam.refresh()
    try:
        response = await client.get("/api/documents/builds/missing-build/preview")
    finally:
        service.stop(); registry.stop()
    assert not (response.status_code == 503 and DOCUMENTS_DOMAIN in response.text), response.text
    assert response.json()["detail"]["code"] != "document_build_unavailable", response.text


@pytest.mark.asyncio
async def test_a_blocked_seam_refuses_a_compare_retry_before_spending_its_allowance(db, monkeypatch):
    # POST /api/work-board/tasks/{id}/document-comparison/retry is not under
    # /api/documents/: the retry itself refuses before reading or writing any row.
    from src.work_board import dispatcher as dispatch_module
    from src.work_board.document_compare_control import retry
    from src.work_board.repository import BoardError
    monkeypatch.setattr(dispatch_module, "require_dispatch_active", lambda: None)
    await _blocked_seam(monkeypatch)

    class Jobs:
        def _session(self):
            raise AssertionError("no row may be read or written while the seam is down")
    dispatcher = SimpleNamespace(jobs=Jobs())
    request = SimpleNamespace(idempotency_key="k", expected_revision=1)
    with pytest.raises(BoardError) as refused:
        await retry(dispatcher, SimpleNamespace(), "task-1", request)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)


@pytest.mark.asyncio
async def test_a_seam_closed_inside_the_compare_claim_writer_rolls_the_claim_back(db, monkeypatch):
    """#1330 admission: compare passes its first check, then the seam closes inside
    the claim writer (here in assert_capacity, its last await). The admitting
    decision refuses before the capacity checkpoint: the claim never commits
    (revision, fence, attempt_count and checkpoints unchanged) and nothing spawns."""
    import contextlib
    from src.work_board import document_capacity
    from src.work_board import document_compare_native as native
    from src.work_board.repository import BoardError
    from src.workflows.job_runtime import _digest
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    await documents_seam.attach(cordis_host, bundles=None, audit=False)
    assert documents.available()
    spec = SimpleNamespace(inputs={"typed_input_digest": "a" * 64}, run_fingerprint="f" * 64,
                           declared_authority={"execution_expiries": None},
                           identity=SimpleNamespace(job_id="document-compare:job"),
                           deadline_at=datetime.now(timezone.utc) + timedelta(seconds=300))
    projection = {"status": "queued", "input_digest": _digest(spec.inputs), "run_fingerprint": spec.run_fingerprint,
                  "declared_authority": spec.declared_authority, "revision": 3, "attempt_count": 0,
                  "lease": {"fencing_token": 0}, "deadline_at": spec.deadline_at.isoformat(), "checkpoints": []}
    stored = {"revision": 3, "fencing_token": 0, "attempt_count": 0, "checkpoint_receipts_json": "[]"}

    class Jobs:
        async def get_job(self, job_id):
            return dict(projection)

        @contextlib.asynccontextmanager
        async def _session(self):
            yield SimpleNamespace()

        async def claim_job(self, job_id, *, claim_authority_check, **kwargs):
            # Runs the admitting callback in "the writer"; commits only if it returns.
            run = SimpleNamespace(run_identity=job_id, checkpoint_receipts_json=stored["checkpoint_receipts_json"])
            await claim_authority_check(SimpleNamespace(flush=_noop), run)
            stored.update(revision=stored["revision"] + 1, fencing_token=1, attempt_count=1,
                          checkpoint_receipts_json=run.checkpoint_receipts_json)
            return {**projection, "lease": {"fencing_token": 1}}

    async def _noop(*args, **kwargs):
        return None
    monkeypatch.setattr(native, "spec_for", lambda *args, **kwargs: spec)
    monkeypatch.setattr(native, "stage_current", _noop)
    monkeypatch.setattr(native, "current", _noop)
    monkeypatch.setattr(document_capacity, "stage_capacity", _noop)

    async def closing_assert(*args, **kwargs):
        documents_seam.begin()  # the seam closes inside the claim writer
    monkeypatch.setattr(document_capacity, "assert_capacity", closing_assert)
    spawned = []

    async def no_spawn(*args, **kwargs):
        spawned.append(args)
        raise AssertionError("no compare child may launch")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
    with pytest.raises(BoardError) as refused:
        await native.execute(SimpleNamespace(task_id="t", input_artifact_id="i"), SimpleNamespace(attempt_id="a"),
                             {}, jobs=Jobs(), runner="runner", deadline=spec.deadline_at, admission_only=False)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert stored == {"revision": 3, "fencing_token": 0, "attempt_count": 0, "checkpoint_receipts_json": "[]"}
    assert spawned == []


@pytest.mark.asyncio
async def test_a_seam_closed_inside_the_retry_writer_leaves_the_run_and_task_unchanged(db, monkeypatch):
    """#1330 admission: retry passes its first check, then the seam closes inside
    its writer after current(); the update never runs, so the run row and the
    task revision are unchanged and the single retry allowance is not spent."""
    import contextlib
    from datetime import datetime as dt
    from src.work_board import dispatcher as dispatch_module
    from src.work_board import document_compare_control as control
    from src.work_board.repository import BoardError
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    await documents_seam.attach(cordis_host, bundles=None, audit=False)
    monkeypatch.setattr(dispatch_module, "require_dispatch_active", lambda: None)
    binding = {"job_id": "document-compare:job", "generation": 1, "nonce": "n" * 32}
    run = SimpleNamespace(run_identity="document-compare:job", revision=7, fencing_token=1, attempt_count=1,
                          max_attempts=2, status="unknown_external_effect",
                          deadline_at=dt.now(timezone.utc) + timedelta(seconds=300),
                          checkpoint_receipts_json=json.dumps([{"checkpoint_id": "document-child", "payload": binding}]))
    task = SimpleNamespace(task_id="task-1", task_revision=5)
    executed = []

    class Db:
        async def execute(self, statement, *args, **kwargs):
            if str(statement).startswith("BEGIN"):
                return None
            executed.append(str(statement))
            return SimpleNamespace(rowcount=1)

    class Jobs:
        @contextlib.asynccontextmanager
        async def _session(self):
            yield Db()

    async def bound(db, owner, task_id):
        return task, SimpleNamespace(attempt_id="a"), run

    async def staged(*args, **kwargs):
        return "staged"

    async def closing_current(*args, **kwargs):
        documents_seam.begin()  # the seam closes inside the writer, after current()
    monkeypatch.setattr(control, "bound", bound)
    monkeypatch.setattr(control, "stage", staged)
    monkeypatch.setattr(control, "inputs", lambda task: {})
    monkeypatch.setattr(control, "witness", lambda binding: ({"reason": "document_supervisor_interrupted",
                                                               "parser_exit": -9}, "w" * 64))
    monkeypatch.setattr(control, "current", closing_current)
    before = (run.revision, run.fencing_token, run.attempt_count, run.status, run.checkpoint_receipts_json,
              task.task_revision)
    with pytest.raises(BoardError) as refused:
        await control.retry(SimpleNamespace(jobs=Jobs()), SimpleNamespace(), "task-1",
                            SimpleNamespace(idempotency_key="k", expected_revision=5))
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert executed == []  # neither the run update nor the task revision bump ran
    assert (run.revision, run.fencing_token, run.attempt_count, run.status, run.checkpoint_receipts_json,
            task.task_revision) == before

"""#1330: the documents capability seam ``seraph.documents.v1``.

The domain row and its chained migration, its bundle and operator-only
cutover, the inventory mapping, the seam's activation rules and every
consumer check: a blocked seam stops a new read, compare or render launch
before any child, claim or Unknown effect, and degrades nothing else.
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
from src.runtime_plugins.documents import (BUNDLE, PROVIDER_ROLES, TASK_TOOLS, UNAVAILABLE_CODE, DocumentsSeam,
                                           documents_seam)
from src.runtime_plugins.ownership import (DOCUMENTS_DOMAIN, DOMAIN_PROVIDERS, DOMAINS, PRE_DOCUMENTS_DOMAINS,
                                           CompositionBindingError, introduce_documents_domain_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.profiles import BUNDLES, PROFILES
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain


# ------------------------------------------------------------------ tables

def test_the_documents_row_is_the_next_chained_step_in_the_capabilities_bundle():
    assert DOMAINS == (*PRE_DOCUMENTS_DOMAINS, DOCUMENTS_DOMAIN)
    assert DOMAIN_BUNDLES[DOCUMENTS_DOMAIN] == BUNDLE == "seraph-capabilities"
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


def test_an_exact_post_1208_install_gains_one_audited_documents_row_once(tmp_path):
    engine = _sync_db(tmp_path / "pre.db", PRE_DOCUMENTS_DOMAINS)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_documents_domain_sync(connection) is True
    with engine.begin() as connection:
        assert introduce_documents_domain_sync(connection) is False  # idempotent: audited once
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
        domain: rows[domain] for domain in PRE_DOCUMENTS_DOMAINS}
    assert [(item["runtime_domain"], item["introduced_by"], item["provider"], item["prior_domains"])
            for item in events] == [(DOCUMENTS_DOMAIN, "1330", "python", len(PRE_DOCUMENTS_DOMAINS))]


@pytest.mark.parametrize("domains", [
    tuple(domain for domain in PRE_DOCUMENTS_DOMAINS if domain != "seraph.http.v1"),
    (*PRE_DOCUMENTS_DOMAINS, "seraph.unknown.v1")], ids=["missing-interface", "unknown-domain"])
def test_any_other_inventory_never_gains_the_documents_row(tmp_path, domains):
    engine = _sync_db(tmp_path / "partial.db", domains)
    with engine.begin() as connection:
        assert introduce_documents_domain_sync(connection) is False
        names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert names == set(domains) and events == []


def test_a_tampered_exact_prefix_inventory_fails_closed_and_adds_nothing(tmp_path):
    engine = _sync_db(tmp_path / "tampered.db", PRE_DOCUMENTS_DOMAINS)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET provider = 'node' "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
    with pytest.raises(CompositionBindingError) as refused:
        with engine.begin() as connection:
            introduce_documents_domain_sync(connection)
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
    seam = DocumentsSeam()
    assert seam.check() is None and seam.available()
    seam.require()
    assert seam.status()["state"] == "unmanaged"


@pytest.mark.asyncio
async def test_the_legacy_owner_activates_the_seam_and_init_db_seeds_it(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = DocumentsSeam()
    status = await seam.attach(cordis_host, bundles=PROFILES["local"].bundles, audit=False)
    assert (status["state"], status["owner_kind"], status["epoch"], status["provider"]) == (
        "active", "legacy", 1, "python")
    assert seam.check() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["blocked", "draining"])
async def test_a_non_ready_owner_blocks_new_launches_with_the_typed_503(db, state):
    from src.runtime_plugins.bridge import cordis_host
    from src.work_board.repository import BoardError
    await _seed()
    await _set_row(state=state, epoch=2)
    seam = DocumentsSeam()
    status = await seam.attach(cordis_host, bundles=None, audit=False)
    assert (status["state"], status["reason"], status["recovery_action"]) == (
        state, f"capability_owner_{state}", "finish_owner_transition")
    with pytest.raises(BoardError) as blocked:
        seam.require()
    assert (blocked.value.code, blocked.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert blocked.value.extra == {"domain": DOCUMENTS_DOMAIN, "state": state, "reason": f"capability_owner_{state}",
                                   "recovery_action": "finish_owner_transition"}
    # The owner comes back ready: a refresh (the operator-transition path) reopens it at once.
    await _set_row(state="ready", epoch=3)
    assert (await seam.refresh())["state"] == "active" and seam.check() is None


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
    seam = DocumentsSeam()
    assert (await seam.attach(cordis_host, bundles=None, audit=False))["reason"] == "composition_dependency_missing"

    async def unreadable(_db):
        raise OSError("disk")
    monkeypatch.setattr(ownership, "inventory", unreadable)
    assert (await seam.refresh())["reason"] == "composition_inventory_unavailable"
    assert not seam.available()


@pytest.mark.asyncio
async def test_a_refresh_that_escapes_with_an_exception_leaves_the_seam_blocked(db, monkeypatch):
    from src.runtime_plugins import ownership
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = DocumentsSeam()
    assert (await seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"

    original = ownership.inventory

    async def cancelled(_db):
        raise asyncio.CancelledError()
    monkeypatch.setattr(ownership, "inventory", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await seam.refresh()
    # The prior activation never survives a refresh that did not finish.
    assert seam.activation is None and seam.check().reason == "capability_refresh_pending"
    with pytest.raises(Exception) as blocked:
        seam.require()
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
    seam = DocumentsSeam()
    assert (await seam.attach(host, bundles=None, audit=False))["state"] == "active"
    assert seam.check() is None
    # The child stops admitting: the very next launch is blocked, with no cached proof.
    host.state = "blocked"
    block = seam.check()
    assert (block.reason, block.recovery_action) == ("cordis_boot_proof_missing", "start_cordis_or_roll_back")
    # A child reporting another digest does not prove this owner either.
    await seam.attach(_boot_host({DOCUMENTS_DOMAIN: "e" * 64}), bundles=None, audit=False)
    assert seam.check().reason == "cordis_boot_proof_missing"


@pytest.mark.asyncio
async def test_a_profile_without_the_capabilities_bundle_blocks_and_refresh_never_widens(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    seam = DocumentsSeam()
    status = await seam.attach(cordis_host, bundles=("seraph-trust", "seraph-domains"), audit=False)
    assert (status["state"], status["reason"]) == ("blocked", "capability_bundle_not_selected")
    assert (await seam.refresh())["reason"] == "capability_bundle_not_selected"
    for name in PROFILES:
        await seam.attach(cordis_host, bundles=PROFILES[name].bundles, audit=False)
        assert seam.check() is None, name


@pytest.mark.asyncio
async def test_attach_audits_the_activation(db):
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import AuditEvent
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    await DocumentsSeam().attach(cordis_host, bundles=None)
    async with get_session() as session:
        details = [json.loads(item) for item in (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == "runtime_documents_activated"))).scalars()]
    assert [(item["domain"], item["state"], item["owner_kind"]) for item in details] == [
        (DOCUMENTS_DOMAIN, "active", "legacy")]


# ------------------------------------------------------------------ consumers

async def _blocked_seam(monkeypatch):
    """Attach the process seam with its owner row blocked."""
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    await _set_row(state="blocked", epoch=2)
    await documents_seam.attach(cordis_host, bundles=None, audit=False)
    assert not documents_seam.available()


@pytest.mark.asyncio
async def test_a_blocked_seam_stops_a_read_before_any_child_or_capacity(db, monkeypatch):
    from src.work_board.documents import DocumentReadInput, DocumentService
    from src.work_board.repository import BoardError
    await _blocked_seam(monkeypatch)
    spawned = []

    async def spawn(*args, **kwargs):
        spawned.append(args)
        raise AssertionError("no read child may launch")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    service = DocumentService()
    service._started = True
    request = DocumentReadInput(artifact_ref="document-source:00000000-0000-0000-0000-000000000000", format="csv",
                                selection={"pages": [], "sheets": []})
    with pytest.raises(BoardError) as blocked:
        await service.parse(b"a,b\n1,2\n", request)
    assert (blocked.value.code, blocked.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert spawned == [] and not service._capacity.locked() and not service._processes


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
async def test_a_blocked_seam_withholds_only_the_document_task_tools_precontact(db, monkeypatch):
    from src.native_tools.task_adapters import ToolRegistry
    registry = ToolRegistry(); registry.start()
    try:
        active = registry._entries()
        assert TASK_TOOLS <= set(active)
        await _blocked_seam(monkeypatch)
        blocked = registry._entries()
        # Only the document tools are withheld; every other tool keeps its exact descriptor.
        assert set(active) - set(blocked) == TASK_TOOLS
        assert {key: value[0] for key, value in blocked.items()} == {
            key: value[0] for key, value in active.items() if key not in TASK_TOOLS}
        # An already-bound document invocation is refused before any task, child or Unknown witness.
        descriptor = active["document_build"][0]
        principal = SimpleNamespace(authenticated=True, revoked=False, session_id="s", job_id="job-1", grants=())
        with pytest.raises(PermissionError, match="unavailable"):
            registry.begin_invocation(descriptor, {}, principal=principal, job_id="job-1", fencing_token=1)
    finally:
        registry.stop()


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
        assert documents_seam.read_provider is service
        assert documents_seam.status()["providers"] == {"read": "ready", "upload_profile": "unavailable"}
    finally:
        await service.stop()
    assert documents_seam.read_provider is None
    assert documents_seam.status()["providers"]["read"] == "unavailable"


@pytest.mark.asyncio
async def test_status_reports_the_seam_and_a_blocked_seam_degrades_nothing_else(client, db):
    await _seed()
    status = (await client.get("/api/runtime/status")).json()["documents_runtime"]
    assert (status["managed"], status["state"], status["domain"]) == (True, "active", DOCUMENTS_DOMAIN)
    assert status["roles"] == ["compare", "read", "render"]
    await _set_row(state="blocked", epoch=2)
    await documents_seam.refresh()
    status = (await client.get("/api/runtime/status")).json()["documents_runtime"]
    assert (status["state"], status["reason"]) == ("blocked", "capability_owner_blocked")
    # Other capabilities and every interface keep serving: the seam is optional.
    assert (await client.get("/api/tools")).status_code == 200
    interfaces = (await client.get("/api/runtime/status")).json()["interface_runtime"]["domains"]
    assert {item["state"] for item in interfaces} == {"active"}

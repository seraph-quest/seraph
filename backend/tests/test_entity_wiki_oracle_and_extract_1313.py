"""Tests for #1313 W2-6AB: closing shared-entity 404 oracle and consented zero-LLM daily extraction.

Strictly zero-LLM, zero live network calls, fake_clock, isolated `db` fixture.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import uuid

from apscheduler.triggers.cron import CronTrigger
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import func, select

from config.settings import settings
from src.auth.service import authenticate_token
from src.connectors.sdk import EVIDENCE_KEY, vault_key
from src.db.engine import get_session
from src.db.fact_models import (
    EntityWikiExtractionState,
    MemoryEntityAnchor,
    MemoryFact,
    MemoryFactProposal,
    MemoryFactSource,
)
from src.db.models import (
    AuditEvent,
    ConnectorConnection,
    ConnectorEvidence,
    Memory,
    MemoryEntity,
    MemoryEntityType,
    MemoryKind,
    MemoryStatus,
    OperatorIdentity,
    OperatorSession,
)
from src.memory.entity_wiki_extraction import (
    ENTITY_WIKI_DAILY_EXTRACT_JOB_ID,
    ExtractionRunStatus,
    extract_proposals_for_owner,
    run_entity_wiki_daily_extract_proposals,
    set_extraction_consent_in_session,
)
from src.memory.facts import (
    FactCandidate,
    FactReviewError,
    MAX_EXTRACTION_CHARS,
    OWNER_ENTITY_KEY_PREFIX,
    ensure_owner_entity,
    extract_facts_from_memory_records,
    propose_fact,
    read_entity_facts,
)
from src.memory.repository import memory_repository
from src.runtime_plugins.lifecycle import (
    RETENTION_JOBS,
    SCHEDULER_DOMAIN,
    SCHEDULER_GATED_JOBS,
    job_domain,
)
from src.scheduler import engine as scheduler_engine
from src.vault.repository import vault_repository
from tests.support.application import serving_app
from tests.support.clock import use_fake_clock

ORIGIN = "http://localhost:3001"
TOKENS = ("w2-1313-owner-a", "w2-1313-owner-b")


@pytest.fixture
async def two_owners(db, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_secret", "w2-1313-test-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    async with get_session() as session:
        for token in TOKENS:
            identity = OperatorIdentity()
            session.add(identity)
            await session.flush()
            session.add(
                OperatorSession(
                    operator_identity_id=identity.id,
                    token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                    idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                    absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                )
            )
    owner_a = await authenticate_token(TOKENS[0], touch=False)
    owner_b = await authenticate_token(TOKENS[1], touch=False)
    return owner_a, owner_b


async def _seed_memory(
    owner_session_id: str,
    content: str,
    *,
    created_at: datetime,
    subject_entity_id: str | None = None,
) -> str:
    async with get_session() as db:
        row = Memory(
            content=content,
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner_session_id,
            subject_entity_id=subject_entity_id,
            created_at=created_at,
            updated_at=created_at,
        )
        db.add(row)
        await db.flush()
        return row.id


async def _seed_connector_evidence(
    owner_principal_id: str,
    owner_session_id: str,
    *,
    connector_id: str,
    text: str,
    created_at: datetime,
) -> str:
    data_key = Fernet.generate_key().decode("utf-8")
    cipher_text = Fernet(data_key.encode("utf-8")).encrypt(text.encode("utf-8")).decode("utf-8")
    vault_name = f"conn:{connector_id}:{hashlib.sha256(owner_principal_id.encode()).hexdigest()[:8]}"
    async with get_session() as db:
        conn = await db.scalar(
            select(ConnectorConnection).where(
                ConnectorConnection.owner_principal_id == owner_principal_id,
                ConnectorConnection.connector_id == connector_id,
            )
        )
        if conn is None:
            conn = ConnectorConnection(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                connector_id=connector_id,
                manifest_digest="a" * 64,
                auth_method="oauth_pkce",
                state="ready",
                revision=1,
                vault_secret_key=vault_name,
            )
            db.add(conn)
            await db.flush()
            await vault_repository.create_in(
                db,
                vault_key(conn.vault_secret_key, EVIDENCE_KEY),
                data_key,
                owner_principal_id=owner_principal_id,
            )
        else:
            stored_key = await vault_repository.read_in(
                db,
                vault_key(conn.vault_secret_key, EVIDENCE_KEY),
                owner_principal_id=owner_principal_id,
            )
            assert stored_key is not None
            cipher_text = Fernet(stored_key.encode("utf-8")).encrypt(text.encode("utf-8")).decode("utf-8")

        evidence = ConnectorEvidence(
            owner_principal_id=owner_principal_id,
            connector_id=connector_id,
            connection_id=conn.connection_id,
            connection_revision=1,
            capability_id=f"{connector_id}.read",
            grant_id="grant-1",
            grant_revision=1,
            manifest_digest="a" * 64,
            job_id=f"job-{uuid.uuid4().hex[:8]}",
            data_class="messages",
            provenance_json='{"channel":"eng"}',
            dedupe_digest=hashlib.sha256(f"{owner_principal_id}:{connector_id}:{text}:{uuid.uuid4().hex}".encode()).hexdigest(),
            content_digest="b" * 64,
            body_cipher=cipher_text,
            created_at=created_at,
        )
        db.add(evidence)
        await db.flush()
        return evidence.evidence_id


async def _count(model, *where) -> int:
    async with get_session() as db:
        return int(await db.scalar(select(func.count()).select_from(model).where(*where)) or 0)


# ─── 1. Shared-entity 404 oracle closure & owner-scoped entity anchor API ───


@pytest.mark.asyncio
async def test_shared_entity_404_oracle_is_closed_across_all_paths(two_owners):
    owner_a, owner_b = two_owners
    entity_a = await ensure_owner_entity(
        owner_a,
        canonical_name="Private Person Alpha",
        entity_type=MemoryEntityType.person,
    )
    unanchored = await memory_repository.get_or_create_entity(
        canonical_name="Unanchored Legacy Entity",
        entity_type=MemoryEntityType.person,
    )
    nonexistent_id = "0" * 32
    entity_a_id = entity_a["entity_id"]
    unanchored_id = unanchored.id

    mem_b_id = await _seed_memory(
        owner_b.session_id,
        "Nothing extractable here at all.",
        created_at=datetime(2026, 12, 31, 9, 0, tzinfo=UTC),
    )

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: TOKENS[1]},
    ) as client_b:
        # 1a. GET /api/memory/entities/{id}/facts — identical 404 for foreign, unanchored, and nonexistent.
        responses_facts = [
            await client_b.get(f"/api/memory/entities/{eid}/facts")
            for eid in (entity_a_id, unanchored_id, nonexistent_id)
        ]
        assert all(r.status_code == 404 for r in responses_facts)
        assert len({r.text for r in responses_facts}) == 1
        assert responses_facts[0].json()["detail"] == {"code": "fact_entity_unavailable"}

        # 1b. POST /api/memory/fact-proposals (entity_id) — identical 404.
        responses_propose = [
            await client_b.post(
                "/api/memory/fact-proposals",
                json={
                    "entity_id": eid,
                    "predicate": "role",
                    "value_text": "Probe Value",
                    "request_id": f"probe-{idx}",
                },
            )
            for idx, eid in enumerate((entity_a_id, unanchored_id, nonexistent_id))
        ]
        assert all(r.status_code == 404 for r in responses_propose)
        assert len({r.text for r in responses_propose}) == 1
        assert responses_propose[0].json()["detail"] == {"code": "fact_entity_unavailable"}

        # 1c. POST /api/memory/fact-proposals (object_entity_id) — identical 404.
        own_b = await client_b.post(
            "/api/memory/entities",
            json={"canonical_name": "Owner B Target", "entity_type": "person"},
        )
        assert own_b.status_code == 201
        own_b_id = own_b.json()["entity_id"]
        responses_obj = [
            await client_b.post(
                "/api/memory/fact-proposals",
                json={
                    "entity_id": own_b_id,
                    "object_entity_id": oid,
                    "predicate": "works_on",
                    "value_text": "Probe Object",
                    "request_id": f"probe-obj-{idx}",
                },
            )
            for idx, oid in enumerate((entity_a_id, unanchored_id, nonexistent_id))
        ]
        assert all(r.status_code == 404 for r in responses_obj)
        assert len({r.text for r in responses_obj}) == 1
        assert responses_obj[0].json()["detail"] == {"code": "fact_object_entity_unavailable"}

        # 1d. POST /api/memory/wiki/extract-proposals — identical 404 even with zero extractable facts.
        responses_extract = [
            await client_b.post(
                "/api/memory/wiki/extract-proposals",
                json={
                    "consented": True,
                    "source_kind": "memory",
                    "entity_id": eid,
                    "source_ids": [mem_b_id],
                },
            )
            for eid in (entity_a_id, unanchored_id, nonexistent_id)
        ]
        assert all(r.status_code == 404 for r in responses_extract)
        assert len({r.text for r in responses_extract}) == 1
        assert responses_extract[0].json()["detail"] == {"code": "fact_entity_unavailable"}

        # 1e. PUT /api/memory/wiki/auto-extract/consent (default_entity_id) — identical 404.
        responses_consent = [
            await client_b.put(
                "/api/memory/wiki/auto-extract/consent",
                json={"enabled": True, "default_entity_id": eid},
            )
            for eid in (entity_a_id, unanchored_id, nonexistent_id)
        ]
        assert all(r.status_code == 404 for r in responses_consent)
        assert len({r.text for r in responses_consent}) == 1
        assert responses_consent[0].json()["detail"] == {"code": "fact_entity_unavailable"}

    # Confirm service-level propose_fact rejects unanchored entity with identical code.
    with pytest.raises(FactReviewError) as exc_unanchored:
        await propose_fact(
            owner_b,
            FactCandidate(
                entity_id=unanchored_id,
                predicate="role",
                value_text="X",
                source_kind="operator",
                source_ref="svc-probe-1",
            ),
        )
    with pytest.raises(FactReviewError) as exc_missing:
        await propose_fact(
            owner_b,
            FactCandidate(
                entity_id=nonexistent_id,
                predicate="role",
                value_text="X",
                source_kind="operator",
                source_ref="svc-probe-2",
            ),
        )
    assert exc_unanchored.value.status_code == exc_missing.value.status_code == 404
    assert exc_unanchored.value.code == exc_missing.value.code == "fact_entity_unavailable"


@pytest.mark.asyncio
async def test_owner_scoped_entity_anchor_endpoint_isolation_and_replay(two_owners):
    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
    ) as anon:
        assert (
            await anon.post("/api/memory/entities", json={"canonical_name": "Anon"})
        ).status_code == 401
        assert (await anon.get("/api/memory/entities")).status_code == 401

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: TOKENS[0]},
    ) as client_a, AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: TOKENS[1]},
    ) as client_b:
        # Both owners create the exact same canonical name; they get distinct isolated entity IDs.
        created_a = await client_a.post(
            "/api/memory/entities",
            json={"canonical_name": "  Ada   Lovelace ", "entity_type": "person"},
        )
        assert created_a.status_code == 201, created_a.text
        body_a = created_a.json()
        assert body_a["display_name"] == "Ada Lovelace"
        assert body_a["entity_type"] == "person"
        assert body_a["replayed"] is False

        replay_a = await client_a.post(
            "/api/memory/entities",
            json={"canonical_name": "ada lovelace", "entity_type": "person"},
        )
        assert replay_a.status_code == 201
        assert replay_a.json()["entity_id"] == body_a["entity_id"]
        assert replay_a.json()["replayed"] is True

        created_b = await client_b.post(
            "/api/memory/entities",
            json={"canonical_name": "Ada Lovelace", "entity_type": "person"},
        )
        assert created_b.status_code == 201
        body_b = created_b.json()
        assert body_b["entity_id"] != body_a["entity_id"]
        assert body_b["replayed"] is False

        # Empty anchored entity is readable by its owner (never exposing canonical_name).
        facts_a = await client_a.get(f"/api/memory/entities/{body_a['entity_id']}/facts")
        assert facts_a.status_code == 200
        assert facts_a.json()["facts"] == []
        assert "canonical_name" not in facts_a.json()

        # Lists stay strictly isolated per owner.
        list_a = await client_a.get("/api/memory/entities")
        list_b = await client_b.get("/api/memory/entities")
        assert [e["entity_id"] for e in list_a.json()["entities"]] == [body_a["entity_id"]]
        assert [e["entity_id"] for e in list_b.json()["entities"]] == [body_b["entity_id"]]

    # Audit rows contain IDs only, never the display name.
    async with get_session() as db:
        events = list(
            (await db.scalars(select(AuditEvent).where(AuditEvent.event_type == "memory_entity_anchored"))).all()
        )
    assert len(events) == 2
    for event in events:
        assert "Ada Lovelace" not in (event.details_json or "")
        assert "Ada Lovelace" not in event.summary


# ─── 2. Consented zero-LLM daily proposal-only extraction ───


@pytest.mark.asyncio
async def test_daily_extraction_defaults_disabled_and_is_strict_noop(two_owners):
    owner_a, _ = two_owners
    t0 = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    await _seed_memory(
        owner_a.session_id,
        "Ada works as Principal Architect and prefers crisp status updates.",
        created_at=t0,
    )

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: TOKENS[0]},
    ) as client_a:
        consent_resp = await client_a.get("/api/memory/wiki/auto-extract/consent")
        assert consent_resp.status_code == 200
        consent = consent_resp.json()
        assert consent["enabled"] is False
        assert consent["default_entity_id"] is None
        assert consent["memory_watermark_at"] is None
        assert consent["connector_watermark_at"] is None
        assert consent["allow_model_inference"] is False

    # Running both direct and scheduled entry points while disabled is a complete no-op.
    owner_res = await extract_proposals_for_owner(owner_a.operator_identity_id)
    assert owner_res.status is ExtractionRunStatus.CONSENT_DISABLED
    assert owner_res.consented is False
    assert owner_res.proposed_count == 0
    assert owner_res.watermarks_advanced is False

    sched_res = await run_entity_wiki_daily_extract_proposals()
    assert sched_res["owners_checked"] == 0
    assert sched_res["owners_consented"] == 0
    assert sched_res["proposed_count"] == 0
    assert sched_res["allow_model_inference"] is False
    assert await _count(MemoryFactProposal) == 0
    assert await _count(MemoryFact) == 0
    assert await _count(EntityWikiExtractionState) == 0


@pytest.mark.asyncio
async def test_consented_daily_extraction_is_proposal_only_idempotent_zero_llm_and_revocable(
    two_owners, monkeypatch
):
    owner_a, owner_b = two_owners

    # Fail loudly if ANY model/LLM entry point is ever touched.
    def _forbid_llm(*_args, **_kwargs):
        raise AssertionError("Zero-LLM extraction must never invoke model inference")

    monkeypatch.setattr("src.llm_runtime.completion_with_fallback", _forbid_llm)

    app = serving_app()
    t0 = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)
    with use_fake_clock(start=t0.timestamp()) as clock:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"origin": ORIGIN},
            cookies={settings.operator_auth_cookie_name: TOKENS[0]},
        ) as client_a, AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"origin": ORIGIN},
            cookies={settings.operator_auth_cookie_name: TOKENS[1]},
        ) as client_b:
            # StrictBool rejects truthy non-bool strings/ints.
            bad_toggle = await client_a.put(
                "/api/memory/wiki/auto-extract/consent",
                json={"enabled": "true"},
            )
            assert bad_toggle.status_code == 422

            # Anchor owner A's entity and owner B's entity.
            ent_a = (
                await client_a.post(
                    "/api/memory/entities",
                    json={"canonical_name": "Ada", "entity_type": "person"},
                )
            ).json()["entity_id"]
            ent_b = (
                await client_b.post(
                    "/api/memory/entities",
                    json={"canonical_name": "Bob", "entity_type": "person"},
                )
            ).json()["entity_id"]

            # Seed TWO memories at the EXACT SAME timestamp (tests composite (created_at, id) watermark),
            # one connector evidence for Owner A, and one private memory for Owner B (no consent).
            await _seed_memory(
                owner_a.session_id,
                "Ada works as Principal Architect.",
                created_at=t0,
            )
            await _seed_memory(
                owner_a.session_id,
                "Ada prefers crisp morning updates.",
                created_at=t0,
            )
            await _seed_connector_evidence(
                owner_a.principal.principal_id,
                owner_a.session_id,
                connector_id="slack",
                text="Ada is based in Warsaw and leads seraph-quest/seraph.",
                created_at=t0,
            )
            await _seed_memory(
                owner_b.session_id,
                "Bob works as Secret Competitor.",
                created_at=t0,
            )

            # Owner A explicitly opts in.
            enabled_resp = await client_a.put(
                "/api/memory/wiki/auto-extract/consent",
                json={"enabled": True, "default_entity_id": ent_a},
            )
            assert enabled_resp.status_code == 200, enabled_resp.text
            assert enabled_resp.json()["enabled"] is True
            assert enabled_resp.json()["default_entity_id"] == ent_a
            assert enabled_resp.json()["allow_model_inference"] is False

            # First scheduled run stages PENDING_REVIEW proposals ONLY (never MemoryFact!).
            run1 = await run_entity_wiki_daily_extract_proposals()
            assert run1["owners_checked"] == 1
            assert run1["owners_consented"] == 1
            assert run1["proposed_count"] >= 3
            assert run1["failed_count"] == 0
            assert run1["allow_model_inference"] is False

            assert await _count(MemoryFact) == 0
            assert await _count(MemoryFactSource) == 0
            async with get_session() as db:
                proposals = list((await db.scalars(select(MemoryFactProposal))).all())
            assert len(proposals) == run1["proposed_count"]
            assert all(p.status == "proposed" for p in proposals)
            assert all(p.owner_identity_id == owner_a.operator_identity_id for p in proposals)
            assert all("Secret Competitor" not in p.value_text for p in proposals)

            # Watermarks advanced durably.
            consent_after_1 = (await client_a.get("/api/memory/wiki/auto-extract/consent")).json()
            wm_mem_at = consent_after_1["memory_watermark_at"]
            wm_mem_id = consent_after_1["memory_watermark_id"]
            wm_conn_at = consent_after_1["connector_watermark_at"]
            wm_conn_id = consent_after_1["connector_watermark_id"]
            assert wm_mem_at is not None and wm_mem_id is not None
            assert wm_conn_at is not None and wm_conn_id is not None

            # Second run is strictly idempotent: zero new proposals, watermarks unchanged.
            clock.advance(3600)
            run2 = await run_entity_wiki_daily_extract_proposals()
            assert run2["proposed_count"] == 0
            assert await _count(MemoryFactProposal) == len(proposals)
            consent_after_2 = (await client_a.get("/api/memory/wiki/auto-extract/consent")).json()
            assert consent_after_2["memory_watermark_id"] == wm_mem_id
            assert consent_after_2["connector_watermark_id"] == wm_conn_id

            # New record after watermark IS picked up on third run.
            t1 = datetime.fromtimestamp(clock.now(UTC).timestamp(), tz=UTC)
            await _seed_memory(
                owner_a.session_id,
                "Ada joined the Systems Council.",
                created_at=t1,
            )
            run3 = await run_entity_wiki_daily_extract_proposals()
            assert run3["proposed_count"] == 1
            assert await _count(MemoryFact) == 0

            # Revoke consent immediately stops extraction on next run.
            revoked_resp = await client_a.put(
                "/api/memory/wiki/auto-extract/consent",
                json={"enabled": False},
            )
            assert revoked_resp.status_code == 200
            assert revoked_resp.json()["enabled"] is False
            assert revoked_resp.json()["revoked_at"] is not None
            wm_before_revoke = revoked_resp.json()["memory_watermark_id"]

            clock.advance(3600)
            t2 = datetime.fromtimestamp(clock.now(UTC).timestamp(), tz=UTC)
            await _seed_memory(
                owner_a.session_id,
                "Ada committed to never auto-extracting after revoke.",
                created_at=t2,
            )
            run4 = await run_entity_wiki_daily_extract_proposals()
            assert run4["owners_checked"] == 0
            assert run4["proposed_count"] == 0
            after_revoke_consent = (await client_a.get("/api/memory/wiki/auto-extract/consent")).json()
            assert after_revoke_consent["memory_watermark_id"] == wm_before_revoke
            assert await _count(MemoryFactProposal) == len(proposals) + 1
            assert await _count(MemoryFact) == 0

            # Owner B's consent remains strictly independent and disabled.
            assert (await client_b.get("/api/memory/wiki/auto-extract/consent")).json()["enabled"] is False
            assert await _count(MemoryEntityAnchor, MemoryEntityAnchor.entity_id == ent_b) == 1


@pytest.mark.asyncio
async def test_daily_extract_respects_proposal_cap_and_unanchored_memory_watermark(two_owners):
    owner_a, _ = two_owners
    t0 = datetime(2026, 12, 31, 6, 0, tzinfo=UTC)

    # 1. Consented WITHOUT default_entity_id: skips unanchored memory and keeps watermark intact.
    async with get_session() as db:
        db.add(EntityWikiExtractionState(owner_identity_id=owner_a.operator_identity_id, enabled=True))
    m1_id = await _seed_memory(
        owner_a.session_id,
        "Ada works as Principal Architect.",
        created_at=t0,
    )
    res_no_anchor = await extract_proposals_for_owner(owner_a.operator_identity_id)
    assert res_no_anchor.status is ExtractionRunStatus.NO_ANCHORED_ENTITY
    assert res_no_anchor.proposed_count == 0
    assert res_no_anchor.watermarks_advanced is False

    # 2. Now anchor an entity and set default_entity_id; hit max_proposals=1 cap mid-batch.
    ent = await ensure_owner_entity(
        owner_a,
        canonical_name="Ada",
        entity_type=MemoryEntityType.person,
    )
    m2_id = await _seed_memory(
        owner_a.session_id,
        "Ada prefers short letters.",
        created_at=datetime(2026, 12, 31, 6, 1, tzinfo=UTC),
    )
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        state.default_entity_id = ent["entity_id"]

    res_partial = await extract_proposals_for_owner(owner_a.operator_identity_id, max_proposals=1)
    assert res_partial.status is ExtractionRunStatus.PARTIAL
    assert res_partial.proposed_count == 1
    assert res_partial.watermarks_advanced is True

    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        # Watermark stopped at m1_id, NOT skipping m2_id.
        assert state.memory_watermark_id == m1_id

    res_rest = await extract_proposals_for_owner(owner_a.operator_identity_id, max_proposals=5)
    assert res_rest.status is ExtractionRunStatus.SUCCEEDED
    assert res_rest.proposed_count == 1
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.memory_watermark_id == m2_id


async def test_init_scheduler_registers_daily_extract_without_model_inference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_flags: dict[str, bool] = {}
    real_wrapper = scheduler_engine._async_job_wrapper

    def _spy_wrapper(coro_func, _loop, *, job_id: str, allow_model_inference: bool = False):
        recorded_flags[job_id] = allow_model_inference
        return real_wrapper(coro_func, _loop, job_id=job_id, allow_model_inference=allow_model_inference)

    monkeypatch.setattr("src.runtime_plugins.profiles.scheduler_enabled", lambda: True)
    monkeypatch.setattr("src.runtime_plugins.profiles.screenshot_folder_ingest_enabled", lambda: False)
    monkeypatch.setattr("src.runtime_plugins.profiles.screenshot_observation_digest_enabled", lambda: False)
    monkeypatch.setattr(scheduler_engine, "_async_job_wrapper", _spy_wrapper)

    assert ENTITY_WIKI_DAILY_EXTRACT_JOB_ID == "entity_wiki_daily_extract_proposals"
    assert ENTITY_WIKI_DAILY_EXTRACT_JOB_ID in SCHEDULER_GATED_JOBS
    assert ENTITY_WIKI_DAILY_EXTRACT_JOB_ID not in RETENTION_JOBS
    assert job_domain(ENTITY_WIKI_DAILY_EXTRACT_JOB_ID) == SCHEDULER_DOMAIN

    scheduler = scheduler_engine.init_scheduler()
    try:
        assert scheduler is not None
        job = scheduler.get_job("entity_wiki_daily_extract_proposals")
        assert job is not None
        assert isinstance(job.trigger, CronTrigger)
        assert job.coalesce is True
        assert job.max_instances == 1
        assert job.misfire_grace_time == 300
        assert recorded_flags.get("entity_wiki_daily_extract_proposals") is False
    finally:
        scheduler_engine.shutdown_scheduler()


# ─── 3. Pro-review regression tests (MEDIUM #1-#4 + LOW items) ───


@pytest.mark.asyncio
async def test_owner_scoped_entity_never_leaks_raw_name_or_collides_with_legacy_lookups(two_owners):
    owner_a, _ = two_owners
    secret_name = "Confidential Client X99"
    anchored = await ensure_owner_entity(
        owner_a,
        canonical_name=secret_name,
        entity_type=MemoryEntityType.person,
    )
    entity_id = anchored["entity_id"]
    assert anchored["display_name"] == secret_name

    async with get_session() as db:
        row = await db.get(MemoryEntity, entity_id)
        assert row is not None
        scoped_key = row.canonical_key
        assert scoped_key.startswith(OWNER_ENTITY_KEY_PREFIX)
        parts = scoped_key.split(":")
        assert len(parts) == 3
        assert len(parts[1]) == 64 and len(parts[2]) == 64
        # Raw display name must NEVER appear on the shared memory_entities row.
        assert secret_name not in row.canonical_name
        assert row.canonical_name == scoped_key

    # Legacy global get_or_create_entity with matching aliases or canonical_key must not match/mutate it.
    legacy = await memory_repository.get_or_create_entity(
        canonical_name="Legacy Alias Probe",
        entity_type=MemoryEntityType.person,
        aliases=[secret_name, scoped_key],
    )
    assert legacy.id != entity_id
    async with get_session() as db:
        owner_row = await db.get(MemoryEntity, entity_id)
        assert owner_row is not None
        assert owner_row.aliases_json == "[]"

    # Legacy find_entities_by_names must never return owner-scoped rows.
    found = await memory_repository.find_entities_by_names(
        names=[scoped_key, secret_name],
        entity_type=MemoryEntityType.person,
    )
    assert entity_id not in {ent.id for ent in found.values()}


@pytest.mark.asyncio
async def test_proposal_cap_mid_record_preserves_watermark_and_extracts_remaining_fact(two_owners):
    owner_a, _ = two_owners
    t0 = datetime(2026, 12, 31, 7, 0, tzinfo=UTC)
    ent = await ensure_owner_entity(
        owner_a,
        canonical_name="Ada",
        entity_type=MemoryEntityType.person,
    )
    mem_id = await _seed_memory(
        owner_a.session_id,
        "Ada works as Principal Architect and prefers crisp morning updates.",
        created_at=t0,
    )
    async with get_session() as db:
        db.add(
            EntityWikiExtractionState(
                owner_identity_id=owner_a.operator_identity_id,
                enabled=True,
                default_entity_id=ent["entity_id"],
            )
        )

    # First run with max_proposals=1 proposes fact #1, leaves watermark before mem_id.
    res1 = await extract_proposals_for_owner(owner_a.operator_identity_id, max_proposals=1)
    assert res1.status is ExtractionRunStatus.PARTIAL
    assert res1.proposed_count == 1
    assert res1.watermarks_advanced is False
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.memory_watermark_id is None

    # Second run replays fact #1, proposes fact #2, and advances watermark past mem_id.
    res2 = await extract_proposals_for_owner(owner_a.operator_identity_id, max_proposals=1)
    assert res2.status is ExtractionRunStatus.SUCCEEDED
    assert res2.proposed_count == 1
    assert res2.watermarks_advanced is True
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.memory_watermark_id == mem_id
    assert await _count(MemoryFactProposal, MemoryFactProposal.owner_identity_id == owner_a.operator_identity_id) == 2

    # Same guarantee for ConnectorEvidence with 2 candidates and max_proposals=1.
    ev_id = await _seed_connector_evidence(
        owner_a.principal.principal_id,
        owner_a.session_id,
        connector_id="slack",
        text="Ada is based in Warsaw and leads seraph-quest/seraph.",
        created_at=datetime(2026, 12, 31, 7, 5, tzinfo=UTC),
    )
    ev_res1 = await extract_proposals_for_owner(owner_a.operator_identity_id, max_proposals=1)
    assert ev_res1.status is ExtractionRunStatus.PARTIAL
    assert ev_res1.proposed_count == 1
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.connector_watermark_id is None

    ev_res2 = await extract_proposals_for_owner(owner_a.operator_identity_id, max_proposals=1)
    assert ev_res2.status is ExtractionRunStatus.SUCCEEDED
    assert ev_res2.proposed_count == 1
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.connector_watermark_id == ev_id


@pytest.mark.asyncio
async def test_anchored_memory_after_unanchored_memory_never_jumps_watermark(two_owners):
    owner_a, _ = two_owners
    t0 = datetime(2026, 12, 31, 8, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 31, 8, 1, tzinfo=UTC)
    ent = await ensure_owner_entity(
        owner_a,
        canonical_name="Ada",
        entity_type=MemoryEntityType.person,
    )
    await _seed_memory(
        owner_a.session_id,
        "Ada works as Principal Architect.",
        created_at=t0,
        subject_entity_id=None,
    )
    m2_id = await _seed_memory(
        owner_a.session_id,
        "Ada prefers short letters.",
        created_at=t1,
        subject_entity_id=ent["entity_id"],
    )
    async with get_session() as db:
        db.add(EntityWikiExtractionState(owner_identity_id=owner_a.operator_identity_id, enabled=True))

    res1 = await extract_proposals_for_owner(owner_a.operator_identity_id)
    assert res1.status is ExtractionRunStatus.NO_ANCHORED_ENTITY
    assert res1.proposed_count == 1
    assert res1.watermarks_advanced is False
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.memory_watermark_id is None

    # Configuring default_entity_id later picks up m1 without losing it (and replays m2).
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        state.default_entity_id = ent["entity_id"]
    res2 = await extract_proposals_for_owner(owner_a.operator_identity_id)
    assert res2.status is ExtractionRunStatus.SUCCEEDED
    assert res2.proposed_count == 1
    assert res2.watermarks_advanced is True
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.memory_watermark_id == m2_id


@pytest.mark.asyncio
async def test_truncation_near_max_extraction_chars_never_produces_mid_word_excerpt(two_owners):
    owner_a, _ = two_owners
    ent = await ensure_owner_entity(
        owner_a,
        canonical_name="Ada",
        entity_type=MemoryEntityType.person,
    )
    prefix = "Intro note. "
    target = "role: SuperLongWordStraddlingBoundary"
    pad_len = MAX_EXTRACTION_CHARS - len(prefix) - len("role: SuperLong")
    assert pad_len > 0
    filler = ("note " * ((pad_len // 5) + 1))[:pad_len]
    # Ensure a clean space right before `target` while the word itself straddles offset 24,576.
    long_text = prefix + filler[:-1] + " " + target
    assert len(long_text) > MAX_EXTRACTION_CHARS
    assert long_text[MAX_EXTRACTION_CHARS - 1].isalpha() and long_text[MAX_EXTRACTION_CHARS].isalpha()

    # Direct extractor emits zero mid-word truncated excerpts.
    candidates = extract_facts_from_memory_records(
        [("mem-long-1", long_text)],
        entity_id=ent["entity_id"],
    )
    assert all("SuperLong" not in c.value_text for c in candidates)

    # Full extraction run handles it cleanly and advances watermark without raising.
    mem_id = await _seed_memory(
        owner_a.session_id,
        long_text,
        created_at=datetime(2026, 12, 31, 9, 0, tzinfo=UTC),
    )
    async with get_session() as db:
        db.add(
            EntityWikiExtractionState(
                owner_identity_id=owner_a.operator_identity_id,
                enabled=True,
                default_entity_id=ent["entity_id"],
            )
        )
    res = await extract_proposals_for_owner(owner_a.operator_identity_id)
    assert res.status is ExtractionRunStatus.SUCCEEDED
    assert res.watermarks_advanced is True
    async with get_session() as db:
        state = await db.get(EntityWikiExtractionState, owner_a.operator_identity_id)
        assert state is not None
        assert state.memory_watermark_id == mem_id


@pytest.mark.asyncio
async def test_no_anchored_entity_for_pending_connector_items_and_strict_include_bools(two_owners):
    owner_a, _ = two_owners
    await _seed_connector_evidence(
        owner_a.principal.principal_id,
        owner_a.session_id,
        connector_id="slack",
        text="Ada works as Principal Architect.",
        created_at=datetime(2026, 12, 31, 10, 0, tzinfo=UTC),
    )
    async with get_session() as db:
        db.add(
            EntityWikiExtractionState(
                owner_identity_id=owner_a.operator_identity_id,
                enabled=True,
                default_entity_id=None,
                include_memory=True,
                include_connector_items=True,
            )
        )
    res = await extract_proposals_for_owner(owner_a.operator_identity_id)
    assert res.status is ExtractionRunStatus.NO_ANCHORED_ENTITY
    assert res.proposed_count == 0

    # Strict bool validation on include_memory and include_connector_items.
    async with get_session() as db:
        with pytest.raises(FactReviewError) as err1:
            await set_extraction_consent_in_session(
                db,
                owner_a.operator_identity_id,
                owner_a.principal.principal_id,
                enabled=True,
                include_memory="true",  # type: ignore[arg-type]
            )
        assert (err1.value.code, err1.value.status_code) == ("extraction_consent_invalid", 422)
        with pytest.raises(FactReviewError) as err2:
            await set_extraction_consent_in_session(
                db,
                owner_a.operator_identity_id,
                owner_a.principal.principal_id,
                enabled=True,
                include_connector_items=1,  # type: ignore[arg-type]
            )
        assert (err2.value.code, err2.value.status_code) == ("extraction_consent_invalid", 422)

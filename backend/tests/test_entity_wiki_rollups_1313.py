"""Tests for #1313 final gap: deterministic Entity Wiki daily/weekly rollups and consented extraction endpoint."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import os
from pathlib import Path
import stat

from apscheduler.triggers.cron import CronTrigger
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from config.settings import settings
from src.auth.service import authenticate_token
from src.connectors.sdk import EVIDENCE_KEY, vault_key
from src.db.engine import get_session
from src.db.fact_models import MemoryEntityAnchor, MemoryFact, MemoryFactProposal
from src.db.models import (
    ConnectorConnection,
    ConnectorEvidence,
    Memory,
    MemoryEntityType,
    MemoryKind,
    MemoryStatus,
    MemoryTombstone,
    OperatorIdentity,
    OperatorSession,
)
from src.memory.entity_wiki_rollups import (
    ENTITY_WIKI_DAILY_ROLLUP_JOB_ID,
    ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID,
    EntityWikiRollupError,
    RollupPeriod,
    current_period_key,
    generate_entity_wiki_rollup,
    list_entity_wiki_rollups,
    owner_rollup_namespace,
    read_entity_wiki_rollup,
    run_scheduled_entity_wiki_rollups,
    validate_period_key,
)
from src.memory.facts import (
    FactCandidate,
    FactSourceKind,
    propose_fact,
    review_fact_proposal,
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
OWNER_TOKENS = ("rollup-owner-a-token", "rollup-owner-b-token")
SHARED_SECRET_CANARY = "SHARED_CANONICAL_NAME_SECRET_CANARY_1313"


@pytest.fixture
async def rollup_owners(db, monkeypatch, tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "operator_auth_secret", "rollup-test-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)

    identity_ids: list[str] = []
    async with get_session() as session:
        for token in OWNER_TOKENS:
            identity = OperatorIdentity()
            session.add(identity)
            await session.flush()
            identity_ids.append(identity.id)
            session.add(
                OperatorSession(
                    operator_identity_id=identity.id,
                    token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                    idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                    absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                )
            )
    owner_a = await authenticate_token(OWNER_TOKENS[0], touch=False)
    owner_b = await authenticate_token(OWNER_TOKENS[1], touch=False)
    return owner_a, owner_b, identity_ids[0], identity_ids[1], workspace


async def _accept_operator_fact(
    operator,
    *,
    entity_id: str,
    predicate: str,
    value_text: str,
    request_id: str,
    object_entity_id: str | None = None,
) -> dict:
    proposal = await propose_fact(
        operator,
        FactCandidate(
            entity_id=entity_id,
            predicate=predicate,
            value_text=value_text,
            object_entity_id=object_entity_id,
            source_kind=FactSourceKind.OPERATOR.value,
            source_ref=request_id,
            extractor="operator",
        ),
    )
    return await review_fact_proposal(
        operator,
        proposal["proposal_ref"],
        action="accept",
        expected_revision=proposal["revision"],
        expected_preview_digest=proposal["preview_digest"],
    )


async def _seed_connector_evidence(
    owner_principal_id: str,
    owner_session_id: str,
    *,
    connector_id: str,
    text: str,
) -> str:
    data_key = Fernet.generate_key().decode("utf-8")
    cipher_text = Fernet(data_key.encode("utf-8")).encrypt(text.encode("utf-8")).decode("utf-8")
    async with get_session() as db:
        conn = ConnectorConnection(
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            connector_id=connector_id,
            manifest_digest="a" * 64,
            auth_method="oauth_pkce",
            state="ready",
            revision=1,
            vault_secret_key=f"conn:{connector_id}:{hashlib.sha256(owner_principal_id.encode()).hexdigest()[:8]}",
        )
        db.add(conn)
        await db.flush()
        await vault_repository.create_in(
            db,
            vault_key(conn.vault_secret_key, EVIDENCE_KEY),
            data_key,
            owner_principal_id=owner_principal_id,
        )
        evidence = ConnectorEvidence(
            owner_principal_id=owner_principal_id,
            connector_id=connector_id,
            connection_id=conn.connection_id,
            connection_revision=1,
            capability_id=f"{connector_id}.read",
            grant_id="grant-1",
            grant_revision=1,
            manifest_digest="a" * 64,
            job_id="job-1",
            data_class="messages",
            provenance_json='{"channel":"eng"}',
            dedupe_digest=hashlib.sha256(f"{owner_principal_id}:{connector_id}:{text}".encode("utf-8")).hexdigest(),
            content_digest="b" * 64,
            body_cipher=cipher_text,
        )
        db.add(evidence)
        await db.flush()
        return evidence.evidence_id


@pytest.mark.asyncio
async def test_daily_and_weekly_rollups_deterministic_idempotent_and_isolated(rollup_owners):
    owner_a, owner_b, owner_a_id, owner_b_id, workspace = rollup_owners

    shared_person = await memory_repository.get_or_create_entity(
        canonical_name=SHARED_SECRET_CANARY,
        entity_type=MemoryEntityType.person,
    )
    shared_repo = await memory_repository.get_or_create_entity(
        canonical_name="SECRET_REPO_NAME_CANARY",
        entity_type=MemoryEntityType.project,
    )
    async with get_session() as db:
        for oid, ent in (
            (owner_a_id, shared_person),
            (owner_a_id, shared_repo),
            (owner_b_id, shared_person),
        ):
            db.add(MemoryEntityAnchor(
                owner_identity_id=oid,
                entity_id=ent.id,
                entity_type=getattr(ent.entity_type, "value", str(ent.entity_type)),
                canonical_key=ent.canonical_key,
                display_name=ent.canonical_name,
            ))

    await _accept_operator_fact(
        owner_a,
        entity_id=shared_person.id,
        predicate="role",
        value_text="Principal Architect",
        request_id="req-a-role",
    )
    await _accept_operator_fact(
        owner_a,
        entity_id=shared_person.id,
        predicate="works_on",
        value_text="seraph-quest/seraph",
        request_id="req-a-repo",
        object_entity_id=shared_repo.id,
    )
    await _accept_operator_fact(
        owner_b,
        entity_id=shared_person.id,
        predicate="role",
        value_text="Owner B Private Role",
        request_id="req-b-role",
    )

    # 2026-12-31 is Thursday of ISO week 2026-W53.
    fixed_ts = datetime(2026, 12, 31, 10, 30, tzinfo=UTC).timestamp()
    with use_fake_clock(start=fixed_ts) as clock:
        assert current_period_key(RollupPeriod.DAILY) == "2026-12-31"
        assert current_period_key(RollupPeriod.WEEKLY) == "2026-W53"

        daily_first = await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        clock.advance(3600)
        daily_second = await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        weekly_first = await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.WEEKLY)

        assert daily_first.period is RollupPeriod.DAILY
        assert daily_first.period_key == "2026-12-31"
        assert daily_first.replayed is False
        assert daily_second.replayed is True
        assert daily_second.markdown == daily_first.markdown
        assert daily_second.content_digest == daily_first.content_digest
        assert daily_first.entity_count == 2
        assert daily_first.active_fact_count == 2
        assert daily_first.edge_count == 1
        assert "Principal Architect" in daily_first.markdown
        assert "seraph-quest/seraph" in daily_first.markdown
        assert "Owner B Private Role" not in daily_first.markdown
        assert SHARED_SECRET_CANARY not in daily_first.markdown
        assert "SECRET_REPO_NAME_CANARY" not in daily_first.markdown

        assert weekly_first.period is RollupPeriod.WEEKLY
        assert weekly_first.period_key == "2026-W53"
        assert weekly_first.replayed is False
        assert SHARED_SECRET_CANARY not in weekly_first.markdown
        assert "SECRET_REPO_NAME_CANARY" not in weekly_first.markdown
        assert "Owner B Private Role" not in weekly_first.markdown

        # Verify file permissions (0o700 dirs, 0o600 file) and zero leftover temp files.
        owner_hash = owner_rollup_namespace(owner_a_id)
        daily_path = workspace / daily_first.relative_path
        assert daily_path.exists()
        assert daily_first.relative_path == f"artifacts/entity-wiki/rollups/{owner_hash}/daily/2026-12-31.md"
        assert stat.S_IMODE(daily_path.stat().st_mode) == 0o600
        for ancestor in (
            workspace / "artifacts" / "entity-wiki",
            workspace / "artifacts" / "entity-wiki" / "rollups",
            workspace / "artifacts" / "entity-wiki" / "rollups" / owner_hash,
            daily_path.parent,
        ):
            assert stat.S_IMODE(ancestor.stat().st_mode) == 0o700
        assert [p.name for p in daily_path.parent.iterdir()] == ["2026-12-31.md"]

        # Owner B cannot see or read Owner A's rollups.
        assert list_entity_wiki_rollups(owner_b_id) == []
        with pytest.raises(EntityWikiRollupError) as exc_info:
            read_entity_wiki_rollup(owner_b_id, RollupPeriod.DAILY, "2026-12-31")
        assert exc_info.value.code == "rollup_not_found"
        assert exc_info.value.status_code == 404

        # Adding a new fact changes the archive digest (replayed=False).
        await _accept_operator_fact(
            owner_a,
            entity_id=shared_person.id,
            predicate="located_in",
            value_text="Warsaw",
            request_id="req-a-loc",
        )
        daily_updated = await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        assert daily_updated.replayed is False
        assert daily_updated.content_digest != daily_first.content_digest
        assert daily_updated.active_fact_count == 3
        assert "Warsaw" in daily_updated.markdown

        # Scheduled runner skips revoked OperatorIdentity rows.
        async with get_session() as db:
            revoked = OperatorIdentity(revoked_at=datetime(2026, 12, 30, tzinfo=UTC))
            db.add(revoked)
            await db.flush()
            revoked_id = revoked.id

        summary = await run_scheduled_entity_wiki_rollups(RollupPeriod.DAILY)
        assert summary["owner_count"] == 2
        assert summary["replayed_count"] == 1  # owner_a already up to date
        assert summary["generated_count"] == 1  # owner_b generated
        assert summary["failed_count"] == 0
        assert summary["allow_model_inference"] is False
        assert list_entity_wiki_rollups(revoked_id) == []
        owner_b_rollups = list_entity_wiki_rollups(owner_b_id)
        assert len(owner_b_rollups) == 1
        assert owner_b_rollups[0].period_key == "2026-12-31"
        owner_b_page = read_entity_wiki_rollup(owner_b_id, RollupPeriod.DAILY, "2026-12-31")
        assert "Owner B Private Role" in owner_b_page.markdown
        assert "Principal Architect" not in owner_b_page.markdown
        assert SHARED_SECRET_CANARY not in owner_b_page.markdown


@pytest.mark.asyncio
async def test_rollup_storage_refuses_symlinks_weak_modes_and_traversal(rollup_owners):
    _, _, owner_a_id, _, workspace = rollup_owners
    owner_hash = owner_rollup_namespace(owner_a_id)

    fixed_ts = datetime(2026, 12, 31, 8, 0, tzinfo=UTC).timestamp()
    with use_fake_clock(start=fixed_ts):
        # Traversal / invalid period keys fail closed.
        for bad_key in ("../2026-12-31", "2026/12/31", "2026-13-45", "2026-12-31.md"):
            with pytest.raises(EntityWikiRollupError) as exc_info:
                await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY, period_key=bad_key)
            assert exc_info.value.code == "rollup_period_key_invalid"
            assert exc_info.value.status_code == 422

        # First valid write succeeds.
        rollup = await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        target = workspace / rollup.relative_path
        outside = workspace / "outside-target.md"
        outside.write_text("DO_NOT_OVERWRITE", encoding="utf-8")

        # Symlinked rollup file refused via O_NOFOLLOW.
        target.unlink()
        os.symlink(outside, target)
        with pytest.raises(EntityWikiRollupError) as exc_info:
            await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        assert exc_info.value.code == "rollup_storage_unsafe"
        assert outside.read_text(encoding="utf-8") == "DO_NOT_OVERWRITE"

        with pytest.raises(EntityWikiRollupError) as exc_info:
            list_entity_wiki_rollups(owner_a_id, RollupPeriod.DAILY)
        assert exc_info.value.code == "rollup_storage_unsafe"

        # Symlinked owner directory refused via O_NOFOLLOW.
        target.unlink()
        owner_dir = workspace / "artifacts" / "entity-wiki" / "rollups" / owner_hash
        daily_dir = owner_dir / "daily"
        outside_dir = workspace / "outside-dir"
        outside_dir.mkdir(mode=0o700)
        daily_dir.rmdir()
        os.symlink(outside_dir, daily_dir)
        with pytest.raises(EntityWikiRollupError) as exc_info:
            await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        assert exc_info.value.code == "rollup_storage_unsafe"

        # Weak (0o755) private directory refused fail-closed.
        daily_dir.unlink()
        daily_dir.mkdir(mode=0o755)
        os.chmod(daily_dir, 0o755)
        with pytest.raises(EntityWikiRollupError) as exc_info:
            await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        assert exc_info.value.code == "rollup_storage_unsafe"

        # Weak (0o644) existing rollup file inside a private dir refused fail-closed.
        os.chmod(daily_dir, 0o700)
        weak_file = daily_dir / "2026-12-31.md"
        weak_file.write_text("# stale\n", encoding="utf-8")
        os.chmod(weak_file, 0o644)
        with pytest.raises(EntityWikiRollupError) as exc_info:
            await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY)
        assert exc_info.value.code == "rollup_storage_unsafe"
        with pytest.raises(EntityWikiRollupError) as exc_info:
            list_entity_wiki_rollups(owner_a_id, RollupPeriod.DAILY)
        assert exc_info.value.code == "rollup_storage_unsafe"

        # Non-ASCII digits in period keys rejected strictly.
        for bad_key in ("٢٠٢٦-١٢-٣١", "٢٠٢٦-W٠١"):
            with pytest.raises(EntityWikiRollupError) as exc_info:
                validate_period_key(
                    RollupPeriod.DAILY if "-W" not in bad_key else RollupPeriod.WEEKLY,
                    bad_key,
                )
            assert exc_info.value.code == "rollup_period_key_invalid"


async def test_init_scheduler_registers_entity_wiki_rollups_without_model_inference(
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

    assert ENTITY_WIKI_DAILY_ROLLUP_JOB_ID in SCHEDULER_GATED_JOBS
    assert ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID in SCHEDULER_GATED_JOBS
    assert ENTITY_WIKI_DAILY_ROLLUP_JOB_ID not in RETENTION_JOBS
    assert ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID not in RETENTION_JOBS
    assert job_domain(ENTITY_WIKI_DAILY_ROLLUP_JOB_ID) == SCHEDULER_DOMAIN
    assert job_domain(ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID) == SCHEDULER_DOMAIN

    scheduler = scheduler_engine.init_scheduler()
    try:
        assert scheduler is not None
        for job_id in (ENTITY_WIKI_DAILY_ROLLUP_JOB_ID, ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID):
            job = scheduler.get_job(job_id)
            assert job is not None
            assert isinstance(job.trigger, CronTrigger)
            assert job.coalesce is True
            assert job.max_instances == 1
            assert job.misfire_grace_time == 300
            assert recorded_flags.get(job_id) is False
    finally:
        scheduler_engine.shutdown_scheduler()


@pytest.mark.asyncio
async def test_api_wiki_rollups_and_consented_extract_proposals(rollup_owners):
    owner_a, owner_b, owner_a_id, _, _ = rollup_owners
    entity = await memory_repository.get_or_create_entity(
        canonical_name=SHARED_SECRET_CANARY,
        entity_type=MemoryEntityType.person,
    )
    async with get_session() as db:
        db.add(MemoryEntityAnchor(
            owner_identity_id=owner_a_id,
            entity_id=entity.id,
            entity_type=getattr(entity.entity_type, "value", str(entity.entity_type)),
            canonical_key=entity.canonical_key,
            display_name=entity.canonical_name,
        ))

    async with get_session() as db:
        mem_a = Memory(
            content="Ada works as Principal Architect and prefers crisp status updates.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner_a.session_id,
        )
        mem_b = Memory(
            content="Bob works as Secret Competitor.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner_b.session_id,
        )
        mem_tombstoned = Memory(
            content="Ada is based in Atlantis.",
            kind=MemoryKind.fact,
            status=MemoryStatus.active,
            source_session_id=owner_a.session_id,
        )
        db.add_all([mem_a, mem_b, mem_tombstoned])
        await db.flush()
        mem_a_id = mem_a.id
        mem_b_id = mem_b.id
        mem_tombstoned_id = mem_tombstoned.id
        db.add(MemoryTombstone(memory_id=mem_tombstoned_id, reason="operator_forget"))

    conn_a_id = await _seed_connector_evidence(
        owner_a.principal.principal_id,
        owner_a.session_id,
        connector_id="slack",
        text="Ada is based in Warsaw and leads seraph-quest/seraph.",
    )
    conn_b_id = await _seed_connector_evidence(
        owner_b.principal.principal_id,
        owner_b.session_id,
        connector_id="slack",
        text="Bob is based in SecretBunker.",
    )

    cookies_a = {settings.operator_auth_cookie_name: OWNER_TOKENS[0]}
    cookies_b = {settings.operator_auth_cookie_name: OWNER_TOKENS[1]}
    origin_headers = {"origin": ORIGIN}

    fixed_ts = datetime(2026, 12, 31, 12, 0, tzinfo=UTC).timestamp()
    with use_fake_clock(start=fixed_ts):
        app = serving_app()
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers=origin_headers,
        ) as unauth_client:
            # 1. Unauthenticated access fails closed.
            assert (await unauth_client.get("/api/memory/wiki/rollups")).status_code == 401
            assert (
                await unauth_client.post(
                    "/api/memory/wiki/rollups/generate",
                    json={"period": "daily"},
                )
            ).status_code == 401

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers=origin_headers,
            cookies=cookies_a,
        ) as client_a:
            # 2. Unconsented extract-proposals fails closed (403) and stages nothing.
            refused = await client_a.post(
                "/api/memory/wiki/extract-proposals",
                json={
                    "consented": False,
                    "source_kind": "memory",
                    "entity_id": entity.id,
                    "source_ids": [mem_a_id],
                },
            )
            assert refused.status_code == 403
            assert refused.json()["detail"]["code"] == "extraction_consent_required"
            async with get_session() as db:
                assert list((await db.scalars(select(MemoryFactProposal))).all()) == []
                assert list((await db.scalars(select(MemoryFact))).all()) == []

            # 3. Consented memory extraction stages proposed-only, ignores forged items[].text,
            #    and skips unowned / tombstoned records cleanly.
            extracted_mem = await client_a.post(
                "/api/memory/wiki/extract-proposals",
                json={
                    "consented": True,
                    "source_kind": "memory",
                    "entity_id": entity.id,
                    "items": [
                        {"source_id": mem_a_id, "text": "FORGED_ROLE: King of Nowhere"},
                        {"source_id": mem_b_id},
                        {"source_id": mem_tombstoned_id},
                    ],
                },
            )
            assert extracted_mem.status_code == 201
            payload = extracted_mem.json()
            assert payload["memory_status"] == "proposal_only"
            assert payload["consented"] is True
            assert payload["proposed_count"] >= 2
            assert all(p["state"] == "proposed" for p in payload["proposals"])
            assert all("FORGED_ROLE" not in p["value_text"] for p in payload["proposals"])
            assert all("Secret Competitor" not in p["value_text"] for p in payload["proposals"])
            skipped_refs = {item["source_ref"] for item in payload["skipped"]}
            assert mem_b_id in skipped_refs
            assert mem_tombstoned_id in skipped_refs

            # 4. Consented connector_item extraction stages proposed-only and skips Owner B.
            extracted_conn = await client_a.post(
                "/api/memory/wiki/extract-proposals",
                json={
                    "consented": True,
                    "source_kind": "connector_item",
                    "entity_id": entity.id,
                    "source_ids": [conn_a_id, conn_b_id],
                },
            )
            assert extracted_conn.status_code == 201
            conn_payload = extracted_conn.json()
            assert conn_payload["memory_status"] == "proposal_only"
            assert conn_payload["proposed_count"] >= 1
            assert all(p["state"] == "proposed" for p in conn_payload["proposals"])
            assert all("SecretBunker" not in p["value_text"] for p in conn_payload["proposals"])
            assert {item["source_ref"] for item in conn_payload["skipped"]} == {conn_b_id}

            # Confirm ZERO facts were auto-accepted.
            async with get_session() as db:
                assert list((await db.scalars(select(MemoryFact))).all()) == []

            # Accept one fact so rollups contain real canonical data.
            first_prop = payload["proposals"][0]
            reviewed = await client_a.post(
                f"/api/memory/fact-proposals/{first_prop['proposal_ref']}/review",
                json={
                    "action": "accept",
                    "expected_revision": first_prop["revision"],
                    "expected_preview_digest": first_prop["preview_digest"],
                },
            )
            assert reviewed.status_code == 200

            # Re-posting the same memory source replays idempotently without creating duplicate facts.
            replay_mem = await client_a.post(
                "/api/memory/wiki/extract-proposals",
                json={
                    "consented": True,
                    "source_kind": "memory",
                    "entity_id": entity.id,
                    "source_ids": [mem_a_id],
                },
            )
            assert replay_mem.status_code == 201
            replay_payload = replay_mem.json()
            assert replay_payload["memory_status"] == "proposal_only"
            assert all(p["replayed"] is True for p in replay_payload["proposals"])
            assert any(
                p["proposal_ref"] == first_prop["proposal_ref"] and p["state"] == "accepted"
                for p in replay_payload["proposals"]
            )
            async with get_session() as db:
                assert len(list((await db.scalars(select(MemoryFact))).all())) == 1

            # 5. Generate daily and weekly rollups via HTTP and verify idempotency + filtering.
            bad_period = await client_a.post(
                "/api/memory/wiki/rollups/generate",
                json={"period": "monthly"},
            )
            assert bad_period.status_code == 422

            gen_daily = await client_a.post(
                "/api/memory/wiki/rollups/generate",
                json={"period": "daily"},
            )
            assert gen_daily.status_code == 200
            daily_json = gen_daily.json()
            assert daily_json["period"] == "daily"
            assert daily_json["period_key"] == "2026-12-31"
            assert daily_json["replayed"] is False
            assert SHARED_SECRET_CANARY not in daily_json["markdown"]

            gen_daily_again = await client_a.post(
                "/api/memory/wiki/rollups/generate",
                json={"period": "daily"},
            )
            assert gen_daily_again.status_code == 200
            assert gen_daily_again.json()["replayed"] is True
            assert gen_daily_again.json()["content_digest"] == daily_json["content_digest"]

            gen_weekly = await client_a.post(
                "/api/memory/wiki/rollups/generate",
                json={"period": "weekly"},
            )
            assert gen_weekly.status_code == 200
            assert gen_weekly.json()["period_key"] == "2026-W53"

            list_all = await client_a.get("/api/memory/wiki/rollups")
            assert list_all.status_code == 200
            assert list_all.json()["total"] == 2

            list_daily = await client_a.get("/api/memory/wiki/rollups?period=daily")
            assert list_daily.status_code == 200
            assert [r["period_key"] for r in list_daily.json()["rollups"]] == ["2026-12-31"]

            list_weekly = await client_a.get("/api/memory/wiki/rollups?period=weekly")
            assert list_weekly.status_code == 200
            assert [r["period_key"] for r in list_weekly.json()["rollups"]] == ["2026-W53"]

            # Limit parameter bounds returned rollups (sorted descending by period, period_key).
            list_limited = await client_a.get("/api/memory/wiki/rollups?limit=1")
            assert list_limited.status_code == 200
            assert list_limited.json()["total"] == 1
            assert [r["period_key"] for r in list_limited.json()["rollups"]] == ["2026-W53"]
            assert len(list_entity_wiki_rollups(owner_a_id, limit=1)) == 1

            # StrictBool rejects truthy strings and integers on consent gate.
            for bad_consent in ("true", 1):
                strict_resp = await client_a.post(
                    "/api/memory/wiki/extract-proposals",
                    json={
                        "consented": bad_consent,
                        "source_kind": "memory",
                        "entity_id": entity.id,
                        "source_ids": [mem_a_id],
                    },
                )
                assert strict_resp.status_code == 422

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers=origin_headers,
            cookies=cookies_b,
        ) as client_b:
            # Owner B sees zero of Owner A's rollups.
            list_b = await client_b.get("/api/memory/wiki/rollups")
            assert list_b.status_code == 200
            assert list_b.json()["total"] == 0
            assert list_b.json()["rollups"] == []


async def test_scheduled_rollup_aborts_before_disk_write_when_tick_epoch_moves(rollup_owners):
    from sqlalchemy import update

    from src.db.models import RuntimeCompositionState
    from src.runtime_plugins.lifecycle import Activation, LifecycleBlocked, _TICK
    from src.runtime_plugins.ownership import (
        SCHEDULER_DOMAIN,
        legacy_composition_digest,
        seed_legacy_inventory_sync,
    )

    _, _, owner_a_id, _, workspace = rollup_owners
    async with get_session() as db:
        conn = await db.connection()
        await conn.run_sync(seed_legacy_inventory_sync)
        await db.execute(
            update(RuntimeCompositionState)
            .where(RuntimeCompositionState.runtime_domain == SCHEDULER_DOMAIN)
            .values(epoch=2)
        )
        await db.commit()

    stale_tick = Activation(
        domain=SCHEDULER_DOMAIN,
        owner_kind="legacy",
        epoch=1,
        composition_digest=legacy_composition_digest(SCHEDULER_DOMAIN),
        boot_nonce=None,
        activated_at="2026-12-31T03:30:00Z",
    )
    token = _TICK.set(stale_tick)
    try:
        with pytest.raises(LifecycleBlocked):
            await generate_entity_wiki_rollup(owner_a_id, RollupPeriod.DAILY, period_key="2026-12-30")
    finally:
        _TICK.reset(token)

    owner_hash = owner_rollup_namespace(owner_a_id)
    assert not (workspace / "artifacts" / "entity-wiki" / "rollups" / owner_hash / "daily" / "2026-12-30.md").exists()

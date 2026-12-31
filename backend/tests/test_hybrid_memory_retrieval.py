from unittest.mock import patch

import pytest

from src.agent.session import SessionManager
from src.db.models import MemoryEpisodeType, MemoryKind
from src.memory.hybrid_retrieval import _validate_vector_hits, retrieve_hybrid_memory
from src.memory.repository import memory_repository


@pytest.mark.asyncio
async def test_hybrid_retrieval_combines_semantic_episode_and_vector_hits(async_db):
    sm = SessionManager()
    await sm.get_or_create("s1")
    atlas = await memory_repository.get_or_create_entity(
        canonical_name="Project Atlas",
        entity_type="project",
        aliases=["Atlas"],
    )
    await memory_repository.create_memory(
        content="Atlas launch is the active release project.",
        kind=MemoryKind.project,
        summary="Atlas launch",
        importance=0.8,
        confidence=0.9,
        project_entity_id=atlas.id,
    )
    await memory_repository.create_memory(
        content="Atlas stakeholder brief needs a summary update.",
        kind=MemoryKind.fact,
        summary="Atlas stakeholder brief needs a summary update.",
        embedding_id="vec-atlas-brief",
    )
    await memory_repository.create_episode(
        episode_type=MemoryEpisodeType.workflow,
        session_id="s1",
        summary="Workflow Atlas deploy failed at upload step",
        content="Workflow Atlas deploy failed at the upload artifact step.",
        project_entity_id=atlas.id,
        salience=0.9,
        confidence=0.8,
    )

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=(
            [
                {
                    "id": "vec-atlas-brief",
                    "text": "Atlas stakeholder brief needs a summary update.",
                    "category": "fact",
                    "score": 0.18,
                    "created_at": "2026-03-25T09:00:00+00:00",
                }
            ],
            False,
        ),
    ):
        result = await retrieve_hybrid_memory(
            query="upload status",
            active_projects=("Atlas",),
            limit=6,
        )

    assert "[project] Atlas launch" in result.context
    assert "[episode] Workflow Atlas deploy failed at upload step" in result.context
    assert "[fact] Atlas stakeholder brief needs a summary update." in result.context
    assert {hit.source for hit in result.hits} == {"semantic", "episodic", "vector"}


@pytest.mark.asyncio
async def test_hybrid_retrieval_boosts_active_project_linked_memories_without_lexical_match(async_db):
    atlas = await memory_repository.get_or_create_entity(
        canonical_name="Atlas launch",
        entity_type="project",
    )
    await memory_repository.create_memory(
        content="Prepare the Hermes budget memo.",
        kind=MemoryKind.commitment,
        summary="Prepare the Hermes budget memo",
        importance=0.99,
        confidence=0.8,
    )
    await memory_repository.create_memory(
        content="Send the Atlas checklist before Friday.",
        kind=MemoryKind.commitment,
        summary="Send the Atlas checklist before Friday",
        importance=0.25,
        confidence=0.8,
        project_entity_id=atlas.id,
    )

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=([], False),
    ):
        result = await retrieve_hybrid_memory(
            query="What should I focus on right now?",
            active_projects=("Atlas",),
            limit=4,
        )

    assert result.hits[0].text == "Send the Atlas checklist before Friday"
    assert result.hits[0].source == "semantic"


@pytest.mark.asyncio
async def test_hybrid_retrieval_marks_vector_failures_degraded_but_keeps_lexical_hits(async_db):
    await memory_repository.create_memory(
        content="Review the Atlas launch brief.",
        kind=MemoryKind.commitment,
        summary="Review the Atlas launch brief",
        importance=0.8,
        confidence=0.8,
    )

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=([], True),
    ):
        result = await retrieve_hybrid_memory(
            query="Atlas brief",
            active_projects=(),
            limit=4,
        )

    assert result.degraded is True
    assert result.hits[0].text == "Review the Atlas launch brief"
    assert "[commitment] Review the Atlas launch brief" in result.context


@pytest.mark.asyncio
async def test_hybrid_retrieval_filters_vector_hits_for_non_active_memories(async_db):
    archived = await memory_repository.create_memory(
        content="Atlas launch is delayed.",
        kind=MemoryKind.project,
        summary="Atlas launch delayed",
        importance=0.95,
        embedding_id="vec-archived",
        status="superseded",
    )
    active = await memory_repository.create_memory(
        content="Atlas launch is on track.",
        kind=MemoryKind.project,
        summary="Atlas launch on track",
        importance=0.9,
        embedding_id="vec-active",
    )

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=(
            [
                {
                    "id": "vec-archived",
                    "text": "Atlas launch is delayed.",
                    "category": "fact",
                    "score": 0.11,
                    "created_at": "2026-03-25T09:00:00+00:00",
                },
                {
                    "id": "vec-active",
                    "text": "Atlas launch is on track.",
                    "category": "fact",
                    "score": 0.09,
                    "created_at": "2026-03-25T10:00:00+00:00",
                },
            ],
            False,
        ),
    ):
        result = await retrieve_hybrid_memory(
            query="Atlas launch status",
            active_projects=("Atlas",),
            limit=4,
        )

    assert "Atlas launch is delayed." not in result.context
    assert "Atlas launch is on track." in result.context


@pytest.mark.asyncio
async def test_hybrid_retrieval_filters_vector_hits_when_all_ids_are_non_active(async_db):
    archived = await memory_repository.create_memory(
        content="Atlas launch is delayed.",
        kind=MemoryKind.project,
        summary="Atlas launch delayed",
        importance=0.95,
        embedding_id="vec-archived",
        status="archived",
    )

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=(
            [
                {
                    "id": "vec-archived",
                    "text": "Atlas launch is delayed.",
                    "category": "fact",
                    "score": 0.11,
                    "created_at": "2026-03-25T09:00:00+00:00",
                },
            ],
            False,
        ),
    ):
        result = await retrieve_hybrid_memory(
            query="Atlas launch status",
            active_projects=("Atlas",),
            limit=4,
        )

    assert result.context == ""
    assert result.hits == ()


@pytest.mark.asyncio
async def test_hybrid_retrieval_filters_shared_embedding_hits_when_text_is_stale(async_db):
    atlas = await memory_repository.get_or_create_entity(
        canonical_name="Atlas launch",
        entity_type="project",
    )
    await memory_repository.create_memory(
        content="Atlas launch is delayed.",
        kind=MemoryKind.project,
        summary="Atlas launch delayed",
        importance=0.95,
        embedding_id="vec-shared",
        project_entity_id=atlas.id,
        status="superseded",
    )
    await memory_repository.create_memory(
        content="Atlas launch is on track.",
        kind=MemoryKind.project,
        summary="Atlas launch on track",
        importance=0.9,
        embedding_id="vec-shared",
        project_entity_id=atlas.id,
    )

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=(
            [
                {
                    "id": "vec-shared",
                    "text": "Atlas launch is delayed.",
                    "category": "fact",
                    "score": 0.11,
                    "created_at": "2026-03-25T09:00:00+00:00",
                },
            ],
            False,
        ),
    ):
        result = await retrieve_hybrid_memory(
            query="Atlas launch status",
            active_projects=("Atlas",),
            limit=4,
        )

    assert "Atlas launch is delayed." not in result.context
    assert "[project] Atlas launch on track" in result.context
    assert all(hit.text != "Atlas launch is delayed." for hit in result.hits)


@pytest.mark.asyncio
async def test_hybrid_retrieval_rejects_unknown_identity_vector_hits(async_db):
    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=(
            [
                {
                    "text": "Unknown deleted payload must never be recalled.",
                    "category": "fact",
                    "score": 0.01,
                },
            ],
            False,
        ),
    ):
        result = await retrieve_hybrid_memory(
            query="deleted payload",
            limit=4,
        )

    assert result.context == ""
    assert result.hits == ()


def test_hybrid_retrieval_rejects_malformed_vector_score():
    validated, reason = _validate_vector_hits(
        [
            {
                "id": "vec-invalid",
                "text": "Must never become canonical context.",
                "score": "not-a-number",
            }
        ]
    )

    assert validated == []
    assert reason == "canonical_vector_score_invalid"


@pytest.mark.asyncio
async def test_hybrid_retrieval_returns_empty_degraded_result_for_malformed_vector_score(async_db):
    await memory_repository.create_memory(
        content="Canonical status memory.",
        summary="Canonical status memory.",
        embedding_id="vec-invalid",
    )

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=(
            [
                {
                    "id": "vec-invalid",
                    "text": "Must never become canonical context.",
                    "category": "fact",
                    "score": "not-a-number",
                }
            ],
            False,
        ),
    ):
        result = await retrieve_hybrid_memory(query="status", limit=4)

    assert result.context == ""
    assert result.hits == ()
    assert result.degraded is True
    assert result.diagnostics[0] == {
        "reason": "canonical_vector_score_invalid",
        "status": "degraded_no_learning",
    }


@pytest.mark.asyncio
async def test_hybrid_memory_fts_and_owner_scoped_facts_work_without_vectors(async_db):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import text
    from src.db.fact_models import MemoryFact
    from src.db.models import Memory, MemoryCategory, MemoryEntity, MemoryKind, MemoryStatus, OperatorIdentity, OperatorSession
    from src.memory.retrieval_planner import plan_memory_retrieval
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal

    future = datetime.now(timezone.utc) + timedelta(hours=1)
    async with async_db() as db:
        await db.execute(
            text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5("
                "memory_id UNINDEXED, summary, content)"
            )
        )
        db.add(OperatorIdentity(id="owner-a", kind="local", display_name="Owner A"))
        db.add(OperatorIdentity(id="owner-b", kind="local", display_name="Owner B"))
        db.add(
            OperatorSession(
                id="sess-owner-a",
                token_hash="hash-owner-a",
                principal_id="op-owner-a",
                operator_identity_id="owner-a",
                idle_expires_at=future,
                absolute_expires_at=future,
            )
        )
        db.add(
            MemoryEntity(
                id="entity-seraph",
                canonical_key="project:seraph",
                canonical_name="Seraph",
                entity_type="project",
            )
        )
        mem = Memory(
            id="mem-agi-1",
            content="User wants to become a prolific AI researcher building AGI.",
            summary="Long-term AGI research goal",
            category=MemoryCategory.goal,
            kind=MemoryKind.goal,
            status=MemoryStatus.active,
            importance=0.9,
            confidence=0.95,
        )
        db.add(mem)
        await db.flush()
        await db.execute(
            text(
                "INSERT INTO memory_fts (memory_id, summary, content) "
                "VALUES (:mid, :summary, :content)"
            ),
            {"mid": mem.id, "summary": mem.summary, "content": mem.content},
        )
        db.add(
            MemoryFact(
                fact_id="fact-a-1",
                owner_identity_id="owner-a",
                entity_id="entity-seraph",
                predicate="works_on",
                value_text="Builds autonomous memory and RPG HUD workflows in Seraph",
                claim_key="entity-seraph|works_on|builds-rpg-hud",
                origin_proposal_id="prop-a-1",
                status="active",
            )
        )
        db.add(
            MemoryFact(
                fact_id="fact-b-1",
                owner_identity_id="owner-b",
                entity_id="entity-seraph",
                predicate="works_on",
                value_text="Secret other-owner Seraph workflow",
                claim_key="entity-seraph|works_on|secret-other-owner",
                origin_proposal_id="prop-b-1",
                status="active",
            )
        )

    principal_a = TrustPrincipal(
        principal_id="op-owner-a",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        operator_session_id="sess-owner-a",
    )
    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=([], True),
    ):
        planned = await plan_memory_retrieval(
            query="researcher Seraph workflows",
            trust_principal=principal_a,
        )

    assert "Long-term AGI research goal" in planned.semantic_context
    assert "Project entity-s (works_on): Builds autonomous memory and RPG HUD workflows in Seraph" in planned.semantic_context
    assert "Seraph (works_on):" not in planned.semantic_context
    assert "Secret other-owner Seraph workflow" not in planned.semantic_context


@pytest.mark.asyncio
async def test_unicode_multitable_fts5_diacritics_cjk_and_injection_queries(async_db):
    from datetime import datetime, timedelta, timezone
    from src.db.engine import _ensure_search_indexes
    from src.db.fact_models import MemoryFact
    from src.db.models import MemoryEntity, OperatorIdentity, OperatorSession
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal

    future = datetime.now(timezone.utc) + timedelta(hours=1)
    async with async_db() as db:
        conn = await db.connection()
        await _ensure_search_indexes(conn)
        db.add(OperatorIdentity(id="u-owner-a", kind="local", display_name="Unicode A"))
        db.add(
            OperatorSession(
                id="sess-u-a",
                token_hash="hash-u-a",
                principal_id="op-u-a",
                operator_identity_id="u-owner-a",
                idle_expires_at=future,
                absolute_expires_at=future,
            )
        )
        db.add(
            MemoryEntity(
                id="entity-krakow",
                canonical_key="place:krakow",
                canonical_name="Kraków Café",
                entity_type="project",
            )
        )
        await db.flush()
        db.add(
            MemoryFact(
                fact_id="fact-u-pl",
                owner_identity_id="u-owner-a",
                entity_id="entity-krakow",
                predicate="location",
                value_text="Spotkanie über Kraków żółć café 日本語テスト 東京",
                claim_key="entity-krakow|location|pl",
                origin_proposal_id="prop-u-pl",
                status="active",
            )
        )

    await memory_repository.create_memory(
        content="Notatki z Krakowa: café über żółć oraz projekt 日本語テスト i 東京.",
        kind=MemoryKind.fact,
        summary="Kraków café über notes",
    )
    await memory_repository.create_memory(
        content="Unrelated pantry shopping list for apples.",
        kind=MemoryKind.fact,
        summary="Unrelated apples memory",
    )
    await memory_repository.create_episode(
        episode_type=MemoryEpisodeType.workflow,
        summary="Episode café über Kraków",
        content="日本語テスト 東京 episode body",
    )

    principal_a = TrustPrincipal(
        principal_id="op-u-a",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        operator_session_id="sess-u-a",
    )
    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=([], False),
    ):
        for query in ("krakow", "cafe", "uber", "żółć", "日本語", "東京"):
            result = await retrieve_hybrid_memory(query=query, limit=8, trust_principal=principal_a)
            assert any("Kraków" in hit.text or "日本語" in hit.text or "über" in hit.text for hit in result.hits), f"Missed {query}: {result.hits}"
            assert all("apples" not in hit.text for hit in result.hits), f"Leaked unrelated memory for {query}"

        # Authoritative zero match: must NOT dump top-24 unrelated memories or episodes.
        empty_res = await retrieve_hybrid_memory(query="zzznonexistenttoken999", limit=8, trust_principal=principal_a)
        assert empty_res.hits == ()

        # Punctuation / FTS5 injection / operator queries must not fail or dump unrelated rows.
        for bad_query in ('" OR 1=1 --', "NOT NEAR/3 foo:bar * ^ ()", "???"):
            bad_res = await retrieve_hybrid_memory(query=bad_query, limit=8, trust_principal=principal_a)
            assert all("apples" not in hit.text for hit in bad_res.hits)


@pytest.mark.asyncio
async def test_fts5_owner_isolation_before_ranking_triggers_upgrade_and_fallback(async_db):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import text
    from src.db.engine import _ensure_search_indexes
    from src.db.fact_models import MemoryFact
    from src.db.models import MemoryEntity, OperatorIdentity, OperatorSession
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal

    future = datetime.now(timezone.utc) + timedelta(hours=1)
    async with async_db() as db:
        conn = await db.connection()
        # Simulate legacy FTS5 table missing remove_diacritics 2 to verify upgrade + backfill.
        await conn.exec_driver_sql("DROP TRIGGER IF EXISTS memory_fts_ai")
        await conn.exec_driver_sql("DROP TRIGGER IF EXISTS memory_fts_au")
        await conn.exec_driver_sql("DROP TRIGGER IF EXISTS memory_fts_ad")
        await conn.exec_driver_sql("DROP TABLE IF EXISTS memory_fts")
        await conn.exec_driver_sql(
            "CREATE VIRTUAL TABLE memory_fts USING fts5(memory_id UNINDEXED, summary, content)"
        )
        # Simulate pre-existing legacy memory_facts_fts_entity_au trigger and
        # stale canonical_name row while remove_diacritics 2 is already set.
        await conn.exec_driver_sql(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_facts_fts USING fts5("
            "fact_id UNINDEXED, owner_identity_id UNINDEXED, entity_name, predicate, value_text, "
            "tokenize='unicode61 remove_diacritics 2')"
        )
        await conn.exec_driver_sql(
            "INSERT INTO memory_facts_fts (fact_id, owner_identity_id, entity_name, predicate, value_text) "
            "VALUES ('fact-stale', 'iso-a', 'LegacyLeakedEntity', 'notes', 'old value')"
        )
        await conn.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS memory_facts_fts_entity_au "
            "AFTER UPDATE OF canonical_name ON memory_entities "
            "BEGIN DELETE FROM memory_facts_fts WHERE fact_id = ''; END"
        )
        await _ensure_search_indexes(conn)
        await _ensure_search_indexes(conn)  # idempotent second pass

        stale_rows = (
            await conn.exec_driver_sql(
                "SELECT fact_id FROM memory_facts_fts WHERE memory_facts_fts MATCH '\"LegacyLeakedEntity\"'"
            )
        ).all()
        assert stale_rows == []

        schema_sql = (
            await conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'memory_fts'"
            )
        ).scalar_one()
        assert "remove_diacritics 2" in schema_sql.lower()

        db.add(OperatorIdentity(id="iso-a", kind="local", display_name="Iso A"))
        db.add(OperatorIdentity(id="iso-b", kind="local", display_name="Iso B"))
        db.add(
            OperatorSession(
                id="sess-iso-a",
                token_hash="hash-iso-a",
                principal_id="op-iso-a",
                operator_identity_id="iso-a",
                idle_expires_at=future,
                absolute_expires_at=future,
            )
        )
        db.add(
            MemoryEntity(
                id="entity-iso",
                canonical_key="project:iso",
                canonical_name="OldEntityName",
                entity_type="project",
            )
        )
        await db.flush()
        # 15 high-match facts for owner B, 1 for owner A: owner B must NOT starve limit=1.
        for idx in range(15):
            db.add(
                MemoryFact(
                    fact_id=f"fact-b-{idx}",
                    owner_identity_id="iso-b",
                    entity_id="entity-iso",
                    predicate="notes",
                    value_text="quartzsignal quartzsignal quartzsignal",
                    claim_key=f"entity-iso|notes|b-{idx}",
                    origin_proposal_id=f"prop-b-{idx}",
                    status="active",
                )
            )
        db.add(
            MemoryFact(
                fact_id="fact-a-only",
                owner_identity_id="iso-a",
                entity_id="entity-iso",
                predicate="notes",
                value_text="quartzsignal owner A entry",
                claim_key="entity-iso|notes|a-only",
                origin_proposal_id="prop-a-only",
                status="active",
            )
        )
        await db.flush()
        # Legacy memory_facts_fts_entity_au trigger must not exist so shared
        # entity renames never become a cross-owner FTS5 oracle.
        entity_trigger = (
            await db.execute(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'trigger' AND name = 'memory_facts_fts_entity_au'"
                )
            )
        ).first()
        assert entity_trigger is None
        await db.execute(
            text("UPDATE memory_entities SET canonical_name = 'RenamedSignalEntity' WHERE id = 'entity-iso'")
        )
        # Updating Owner A's own fact keeps memory_facts_fts synced via memory_facts_fts_au.
        await db.execute(
            text(
                "UPDATE memory_facts SET value_text = 'quartzsignal owner A entry syncedtoken' "
                "WHERE fact_id = 'fact-a-only'"
            )
        )

    await memory_repository.create_memory(
        content="Fallback needle alpha entry.",
        kind=MemoryKind.fact,
        summary="Fallback needle alpha",
    )
    await memory_repository.create_memory(
        content="Unrelated filler entry.",
        kind=MemoryKind.fact,
        summary="Unrelated filler",
    )

    principal_a = TrustPrincipal(
        principal_id="op-iso-a",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        operator_session_id="sess-iso-a",
    )
    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=([], False),
    ):
        res = await retrieve_hybrid_memory(query="quartzsignal", limit=1, trust_principal=principal_a)
        assert len(res.hits) == 1
        assert "Project entity-i (notes):" in res.hits[0].text
        assert "RenamedSignalEntity" not in res.hits[0].text
        assert "owner A entry" in res.hits[0].text

        renamed_res = await retrieve_hybrid_memory(query="RenamedSignalEntity", limit=3, trust_principal=principal_a)
        assert renamed_res.hits == ()

        synced_res = await retrieve_hybrid_memory(query="syncedtoken", limit=3, trust_principal=principal_a)
        assert len(synced_res.hits) == 1
        assert "syncedtoken" in synced_res.hits[0].text

    # Simulate OperationalError (missing memory_fts) -> LIKE fallback still finds matching row, never unrelated rows.
    async with async_db() as db:
        await db.execute(text("DROP TRIGGER IF EXISTS memory_fts_ai"))
        await db.execute(text("DROP TRIGGER IF EXISTS memory_fts_au"))
        await db.execute(text("DROP TRIGGER IF EXISTS memory_fts_ad"))
        await db.execute(text("DROP TABLE IF EXISTS memory_fts"))

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=([], False),
    ):
        fb_res = await retrieve_hybrid_memory(query="needle alpha", limit=5, trust_principal=principal_a)
        assert any("Fallback needle alpha" in hit.text for hit in fb_res.hits)
        assert all("Unrelated filler" not in hit.text for hit in fb_res.hits)


@pytest.mark.asyncio
async def test_fts5_archive_delete_triggers_and_deterministic_rrf_corroboration(async_db):
    from sqlalchemy import text
    from src.db.engine import _ensure_search_indexes
    from src.db.models import MemoryStatus

    async with async_db() as db:
        conn = await db.connection()
        await _ensure_search_indexes(conn)

    mem_vec_res = await memory_repository.create_memory(
        content="Chronicle beacon calibration routine.",
        kind=MemoryKind.fact,
        summary="Chronicle beacon calibration",
        embedding_id="vec-chronicle-1",
        importance=0.5,
        confidence=0.8,
    )
    mem_lex_res = await memory_repository.create_memory(
        content="Chronicle lantern calibration routine.",
        kind=MemoryKind.fact,
        summary="Chronicle lantern calibration",
        importance=0.5,
        confidence=0.8,
    )
    mem_lex_id = mem_lex_res.memory_id
    mem_vec_embedding_id = "vec-chronicle-1"
    ep = await memory_repository.create_episode(
        episode_type=MemoryEpisodeType.workflow,
        summary="Chronicle original epword",
        content="Initial episode text",
    )

    # Archive removes from memory_fts; episode update/delete keeps memory_episodes_fts synced.
    async with async_db() as db:
        await db.execute(
            text("UPDATE memories SET status = :st WHERE id = :mid"),
            {"st": MemoryStatus.archived.value, "mid": mem_lex_id},
        )
        await db.execute(
            text("UPDATE memory_episodes SET summary = 'Chronicle updated epword' WHERE id = :eid"),
            {"eid": ep.id},
        )
        await db.flush()
        archived_rows = (
            await db.execute(text("SELECT memory_id FROM memory_fts WHERE memory_id = :mid"), {"mid": mem_lex_id})
        ).all()
        assert archived_rows == []
        old_ep_rows = (
            await db.execute(text("SELECT episode_id FROM memory_episodes_fts WHERE memory_episodes_fts MATCH '\"epword\"' AND episode_id = :eid"), {"eid": ep.id})
        ).all()
        assert len(old_ep_rows) == 1
        old_token = (
            await db.execute(text("SELECT episode_id FROM memory_episodes_fts WHERE memory_episodes_fts MATCH '\"original\"'"))
        ).all()
        assert old_token == []
        await db.execute(text("DELETE FROM memory_episodes WHERE id = :eid"), {"eid": ep.id})
        await db.flush()
        deleted_ep_rows = (
            await db.execute(text("SELECT episode_id FROM memory_episodes_fts WHERE episode_id = :eid"), {"eid": ep.id})
        ).all()
        assert deleted_ep_rows == []

    # Re-activate mem_lex and compare deterministic RRF corroboration (FTS + vector vs FTS only).
    async with async_db() as db:
        await db.execute(
            text("UPDATE memories SET status = :st WHERE id = :mid"),
            {"st": MemoryStatus.active.value, "mid": mem_lex_id},
        )
        await db.flush()
        reactivated_rows = (
            await db.execute(text("SELECT memory_id FROM memory_fts WHERE memory_id = :mid"), {"mid": mem_lex_id})
        ).all()
        assert len(reactivated_rows) == 1

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=(
            [
                {
                    "id": mem_vec_embedding_id,
                    "text": "Chronicle beacon calibration",
                    "category": "fact",
                    "score": 0.25,
                    "created_at": "2026-12-18T12:00:00+00:00",
                }
            ],
            False,
        ),
    ):
        first = await retrieve_hybrid_memory(query="chronicle calibration", limit=5)
        second = await retrieve_hybrid_memory(query="chronicle calibration", limit=5)

    assert [(h.text, h.source, round(h.score, 6)) for h in first.hits] == [
        (h.text, h.source, round(h.score, 6)) for h in second.hits
    ]
    assert first.hits[0].text == "Chronicle beacon calibration"
    by_text = {h.text: h.score for h in first.hits}
    assert by_text["Chronicle beacon calibration"] > by_text["Chronicle lantern calibration"]


@pytest.mark.asyncio
async def test_memories_fts_filters_tombstones_and_offer_only_before_limit(async_db):
    from sqlalchemy import text
    from src.db.engine import _ensure_search_indexes
    from src.db.models import Memory, MemoryCategory, MemoryStatus, MemoryTombstone

    async with async_db() as db:
        conn = await db.connection()
        await _ensure_search_indexes(conn)
        # Insert 26 high-scoring active tombstoned rows that would fill limit=24 if filtered after LIMIT.
        for idx in range(26):
            mid = f"mem-tomb-{idx}"
            db.add(
                Memory(
                    id=mid,
                    content="obsidianbeacon obsidianbeacon obsidianbeacon",
                    summary=f"obsidianbeacon tomb {idx}",
                    category=MemoryCategory.fact,
                    kind=MemoryKind.fact,
                    status=MemoryStatus.active,
                )
            )
            await db.flush()
            db.add(
                MemoryTombstone(
                    memory_id=mid,
                    action="forget",
                    actor="operator",
                    reason="test tombstone",
                )
            )
        # Legitimate active ordinary memory matching once.
        db.add(
            Memory(
                id="mem-live-obsidian",
                content="Legitimate obsidianbeacon note for recall.",
                summary="Legitimate obsidianbeacon note",
                category=MemoryCategory.fact,
                kind=MemoryKind.fact,
                status=MemoryStatus.active,
            )
        )
        await db.flush()
        # Sanity check raw FTS contains all 27 rows.
        raw_count = (
            await db.execute(
                text("SELECT COUNT(*) FROM memory_fts WHERE memory_fts MATCH '\"obsidianbeacon\"*'")
            )
        ).scalar_one()
        assert raw_count == 27

    with patch(
        "src.memory.hybrid_retrieval.search_with_status",
        return_value=([], False),
    ):
        res = await retrieve_hybrid_memory(query="obsidianbeacon", limit=4)

    assert len(res.hits) == 1
    assert res.hits[0].text == "Legitimate obsidianbeacon note"


@pytest.mark.asyncio
async def test_memory_providers_caches_extension_state_payload_once_per_call(async_db):
    from src.db.models import MemoryCategory
    from src.memory import providers as mem_providers
    from src.memory.types import ConsolidatedMemoryItem

    class _DummyAdapter:
        name = "dummy-mem"
        provider_kind = "mcp"
        capabilities = ("retrieval", "consolidation")

        def health(self):
            return {"runtime_state": "ready"}

        async def retrieve(self, **_kwargs):
            return mem_providers.MemoryProviderRetrievalResult()

        async def writeback(self, **_kwargs):
            return mem_providers.MemoryProviderWritebackResult(stored_count=1)

    inventory = {
        "providers": [
            {
                "name": "dummy-a",
                "extension_id": "ext-a",
                "enabled": True,
                "configured": True,
                "runtime_state": "ready",
                "capabilities": ["retrieval", "consolidation"],
                "capability_states": {"retrieval": "ready", "consolidation": "ready"},
            },
            {
                "name": "dummy-b",
                "extension_id": "ext-b",
                "enabled": True,
                "configured": True,
                "runtime_state": "ready",
                "capabilities": ["retrieval", "consolidation"],
                "capability_states": {"retrieval": "ready", "consolidation": "ready"},
            },
        ]
    }
    state_calls = 0

    def _counting_state():
        nonlocal state_calls
        state_calls += 1
        return {"extensions": {}}

    with (
        patch.object(mem_providers, "list_memory_provider_inventory", return_value=inventory),
        patch.object(mem_providers, "get_memory_provider_adapter", return_value=_DummyAdapter()),
        patch.object(mem_providers, "load_extension_state_payload", side_effect=_counting_state),
    ):
        await mem_providers.retrieve_additive_memory_provider_context(query="test recall")
        assert state_calls == 1
        await mem_providers.writeback_additive_memory_providers(
            memories=(
                ConsolidatedMemoryItem(
                    text="Durable memory fact for mirror check.",
                    category=MemoryCategory.fact,
                    kind=MemoryKind.fact,
                    summary="Durable fact",
                    confidence=0.9,
                    importance=0.9,
                ),
            ),
            session_id="s1",
            trigger="manual",
        )
        assert state_calls == 2

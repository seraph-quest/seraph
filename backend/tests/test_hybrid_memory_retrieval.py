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
    assert "Seraph (works_on): Builds autonomous memory and RPG HUD workflows in Seraph" in planned.semantic_context
    assert "Secret other-owner Seraph workflow" not in planned.semantic_context

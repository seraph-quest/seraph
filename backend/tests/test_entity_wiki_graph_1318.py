"""Entity Wiki Knowledge Graph API & projection tests (#1318).

Covers owner scoping, anti-leakage on shared MemoryEntity rows, category /
entity_id / search filtering, limit & truncated semantics, foreign entity_id
404 fail-closed behavior, 5,000-node projection correctness, and zero N+1
query count.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event

from config.settings import settings
from src.auth.service import authenticate_token
from src.db.engine import get_session
from src.db.fact_models import MemoryEntityAnchor, MemoryFact
from src.db.models import MemoryEntity, MemoryEntityType, OperatorIdentity, OperatorSession
from src.memory.entity_wiki import (
    DEFAULT_GRAPH_NODE_LIMIT,
    MAX_GRAPH_NODE_LIMIT,
    WikiCategory,
    get_entity_wiki_service,
)
from src.memory.facts import FactCandidate, FactReviewError, propose_fact, review_fact_proposal
from src.memory.repository import memory_repository
from tests.support.application import serving_app

ORIGIN = "http://localhost:3001"
GRAPH_TOKENS = ("graph-1318-token-0", "graph-1318-token-1")


@pytest.fixture
async def graph_owners(db, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_secret", "graph-1318-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    async with get_session() as session:
        for token in GRAPH_TOKENS:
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
    return tuple([await authenticate_token(token, touch=False) for token in GRAPH_TOKENS])


async def _accept_fact(operator, candidate: FactCandidate) -> dict:
    proposal = await propose_fact(operator, candidate)
    return await review_fact_proposal(
        operator,
        proposal["proposal_ref"],
        action="accept",
        expected_revision=proposal["revision"],
        expected_preview_digest=proposal["preview_digest"],
    )


@pytest.mark.asyncio
async def test_graph_filtering_truncation_owner_isolation_and_bounds(graph_owners):
    owner_a, owner_b = graph_owners
    alice = await memory_repository.get_or_create_entity(
        canonical_name="SharedSecretAliceX42",
        entity_type=MemoryEntityType.person,
    )
    apollo = await memory_repository.get_or_create_entity(
        canonical_name="Project Apollo",
        entity_type=MemoryEntityType.project,
    )
    repo = await memory_repository.get_or_create_entity(
        canonical_name="seraph-quest/seraph",
        entity_type=MemoryEntityType.project,
    )
    decision = await memory_repository.get_or_create_entity(
        canonical_name="Decision: Graph Cache",
        entity_type=MemoryEntityType.obligation,
    )
    async with get_session() as db:
        for oid, ent in (
            (owner_a.operator_identity_id, alice),
            (owner_a.operator_identity_id, apollo),
            (owner_a.operator_identity_id, repo),
            (owner_a.operator_identity_id, decision),
            (owner_b.operator_identity_id, decision),
        ):
            db.add(MemoryEntityAnchor(
                owner_identity_id=oid,
                entity_id=ent.id,
                entity_type=getattr(ent.entity_type, "value", str(ent.entity_type)),
                canonical_key=ent.canonical_key,
                display_name=ent.canonical_name,
            ))

    await _accept_fact(
        owner_a,
        FactCandidate(
            entity_id=alice.id,
            predicate="role",
            value_text="Principal Systems Architect",
            source_kind="operator",
            source_ref="op-g-1",
        ),
    )
    await _accept_fact(
        owner_a,
        FactCandidate(
            entity_id=alice.id,
            predicate="works_on",
            value_text="Apollo Core",
            object_entity_id=apollo.id,
            source_kind="operator",
            source_ref="op-g-2",
        ),
    )
    await _accept_fact(
        owner_a,
        FactCandidate(
            entity_id=apollo.id,
            predicate="works_on",
            value_text="seraph-quest/seraph",
            object_entity_id=repo.id,
            source_kind="operator",
            source_ref="op-g-3",
        ),
    )
    await _accept_fact(
        owner_a,
        FactCandidate(
            entity_id=decision.id,
            predicate="committed_to",
            value_text="Use Canvas 2D frustum culling",
            object_entity_id=repo.id,
            source_kind="operator",
            source_ref="op-g-4",
        ),
    )

    # Owner B anchors only on decision with non-matching note; cannot see Alice/Apollo/Repo or leak Alice's shared name.
    await _accept_fact(
        owner_b,
        FactCandidate(
            entity_id=decision.id,
            predicate="note",
            value_text="Owner B independent decision",
            source_kind="operator",
            source_ref="op-b-1",
        ),
    )

    app = serving_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: GRAPH_TOKENS[0]},
    ) as client_a:
        full_resp = await client_a.get("/api/memory/wiki/graph")
        assert full_resp.status_code == 200, full_resp.text
        full = full_resp.json()
        assert full["total_node_count"] == 4
        assert full["total_edge_count"] == 3
        assert full["truncated"] is False
        assert len(full["nodes"]) == 4
        assert len(full["edges"]) == 3
        assert full["category_counts"] == {
            WikiCategory.PEOPLE.value: 1,
            WikiCategory.PROJECTS.value: 1,
            WikiCategory.REPOS.value: 1,
            WikiCategory.DECISIONS.value: 1,
        }

        # Truncation keeps category_counts + totals honest and drops dangling edges.
        trunc_resp = await client_a.get("/api/memory/wiki/graph", params={"limit": 2})
        assert trunc_resp.status_code == 200, trunc_resp.text
        trunc = trunc_resp.json()
        assert trunc["truncated"] is True
        assert trunc["total_node_count"] == 4
        assert trunc["total_edge_count"] == 3
        assert len(trunc["nodes"]) == 2
        assert trunc["category_counts"] == full["category_counts"]
        included_ids = {node["entity_id"] for node in trunc["nodes"]}
        for edge in trunc["edges"]:
            assert edge["source_entity_id"] in included_ids
            assert edge["target_entity_id"] in included_ids

        # Category filter returns category nodes + connected neighbors while preserving full category_counts.
        cat_resp = await client_a.get("/api/memory/wiki/graph", params={"category": "People"})
        assert cat_resp.status_code == 200, cat_resp.text
        cat_data = cat_resp.json()
        assert cat_data["truncated"] is False
        assert {n["entity_id"] for n in cat_data["nodes"]} == {alice.id, apollo.id}
        assert len(cat_data["edges"]) == 1
        assert cat_data["category_counts"] == full["category_counts"]

        # Search filter matches owner-scoped fact value_text / display name, drops dangling edges, preserves category_counts.
        q_resp = await client_a.get("/api/memory/wiki/graph", params={"q": "Systems Architect"})
        assert q_resp.status_code == 200, q_resp.text
        q_data = q_resp.json()
        assert [n["entity_id"] for n in q_data["nodes"]] == [alice.id]
        assert q_data["edges"] == []
        assert q_data["total_node_count"] == 1
        assert q_data["total_edge_count"] == 0
        assert q_data["truncated"] is False
        assert q_data["category_counts"] == full["category_counts"]

        # Search filter matching two linked nodes preserves their edge.
        linked_q = await client_a.get("/api/memory/wiki/graph", params={"q": "apollo"})
        assert linked_q.status_code == 200, linked_q.text
        linked_data = linked_q.json()
        assert {n["entity_id"] for n in linked_data["nodes"]} == {alice.id, apollo.id}
        assert len(linked_data["edges"]) == 1

        # entity_id scoping returns node + immediate neighborhood while preserving full category_counts.
        ent_resp = await client_a.get("/api/memory/wiki/graph", params={"entity_id": alice.id})
        assert ent_resp.status_code == 200, ent_resp.text
        ent_data = ent_resp.json()
        assert {n["entity_id"] for n in ent_data["nodes"]} == {alice.id, apollo.id}
        assert len(ent_data["edges"]) == 1
        assert ent_data["category_counts"] == full["category_counts"]

        # HTTP bounds validation on limit.
        assert (await client_a.get("/api/memory/wiki/graph", params={"limit": 0})).status_code == 422
        assert (
            await client_a.get("/api/memory/wiki/graph", params={"limit": MAX_GRAPH_NODE_LIMIT + 1})
        ).status_code == 422

    # Owner B gets 404 on foreign entity_id and cannot search Owner A's shared entity name.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"origin": ORIGIN},
        cookies={settings.operator_auth_cookie_name: GRAPH_TOKENS[1]},
    ) as client_b:
        foreign = await client_b.get("/api/memory/wiki/graph", params={"entity_id": alice.id})
        assert foreign.status_code == 404
        assert foreign.json()["detail"] == {"code": "fact_entity_unavailable"}

        b_leak = await client_b.get("/api/memory/wiki/graph", params={"q": "SharedSecretAliceX42"})
        assert b_leak.status_code == 200
        assert b_leak.json()["nodes"] == []
        assert b_leak.json()["total_node_count"] == 0

        b_own = await client_b.get("/api/memory/wiki/graph")
        assert b_own.status_code == 200
        assert [n["entity_id"] for n in b_own.json()["nodes"]] == [decision.id]

    # Service raises fail-closed 404 on foreign entity_id.
    with pytest.raises(FactReviewError) as exc_info:
        await get_entity_wiki_service().get_entity_graph(owner_b, entity_id=alice.id)
    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "fact_entity_unavailable"


@pytest.mark.asyncio
async def test_graph_5000_node_projection_and_no_n_plus_one(graph_owners):
    owner, _ = graph_owners
    owner_id = owner.operator_identity_id
    node_count = DEFAULT_GRAPH_NODE_LIMIT
    assert node_count == 5000

    entity_types = (
        MemoryEntityType.person,
        MemoryEntityType.project,
        MemoryEntityType.project,
        MemoryEntityType.obligation,
    )
    entities: list[MemoryEntity] = []
    facts: list[MemoryFact] = []
    entity_ids: list[str] = []

    for i in range(node_count):
        eid = f"g1318-{i:05d}"
        entity_ids.append(eid)
        entities.append(
            MemoryEntity(
                id=eid,
                canonical_name=f"Entity {i:05d}",
                canonical_key=f"entity-key-{i:05d}-{uuid.uuid4().hex[:6]}",
                entity_type=entity_types[i % 4],
            )
        )

    for i in range(node_count):
        # 1 link edge per node to form 5,000 directed edges across the 5,000 entities.
        target_id = entity_ids[(i + 1) % node_count]
        facts.append(
            MemoryFact(
                fact_id=f"gf1318-{i:05d}",
                owner_identity_id=owner_id,
                entity_id=entity_ids[i],
                predicate="works_on",
                value_text=f"Item {i:05d}",
                claim_key=hashlib.sha256(f"claim-1318-{i:05d}".encode("utf-8")).hexdigest(),
                object_entity_id=target_id,
                status="active",
                revision=1,
                origin_proposal_id=f"gp1318-{i:05d}",
                operator_edited=False,
            )
        )

    async with get_session() as session:
        session.add_all(entities)
        await session.flush()
        session.add_all(facts)

    # Track SQL SELECT count to verify zero N+1 behavior.
    select_statements: list[str] = []

    def _count_select(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            select_statements.append(statement)

    async with get_session() as probe_session:
        sync_engine = probe_session.bind.sync_engine

    event.listen(sync_engine, "before_cursor_execute", _count_select)
    try:
        full_graph = await get_entity_wiki_service().get_entity_graph(owner)
    finally:
        event.remove(sync_engine, "before_cursor_execute", _count_select)

    fact_selects = [s for s in select_statements if "FROM memory_facts" in s]
    entity_selects = [s for s in select_statements if "FROM memory_entities" in s]
    assert len(fact_selects) == 1, f"Expected 1 memory_facts query, got {len(fact_selects)}"
    assert len(entity_selects) == 1, f"Expected 1 memory_entities query, got {len(entity_selects)}"
    assert len(select_statements) <= 8, f"Expected constant owner-scoped queries, got {len(select_statements)}"
    assert full_graph["total_node_count"] == node_count
    assert full_graph["total_edge_count"] == node_count
    assert full_graph["truncated"] is False
    assert len(full_graph["nodes"]) == node_count
    assert len(full_graph["edges"]) == node_count

    # Verify truncated projection drops dangling edges and preserves totals.
    truncated_graph = await get_entity_wiki_service().get_entity_graph(owner, limit=500)
    assert truncated_graph["truncated"] is True
    assert truncated_graph["total_node_count"] == node_count
    assert truncated_graph["total_edge_count"] == node_count
    assert len(truncated_graph["nodes"]) == 500
    included = {node["entity_id"] for node in truncated_graph["nodes"]}
    assert all(
        edge["source_entity_id"] in included and edge["target_entity_id"] in included
        for edge in truncated_graph["edges"]
    )

"""Sourced entity facts, slice 1 (#1313): store, reviewed path, owner-scoped read.

No model, provider or network is involved: facts come only from operator
statements and operator reviews.
"""

import ast
import base64
import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlmodel import SQLModel

from src.db.engine import get_session
from src.db.fact_models import MemoryEntityAnchor, MemoryFact, MemoryFactProposal, MemoryFactSource
from src.db.models import AuditEvent, MemoryEntityType, OperatorIdentity, OperatorSession
from src.memory.facts import (
    FactCandidate,
    FactReviewError,
    ensure_owner_entity,
    list_fact_proposals,
    propose_fact,
    read_entity_facts,
    review_fact_proposal,
    revise_fact_proposal,
)
from src.memory.repository import memory_repository

SRC = Path(__file__).resolve().parents[1] / "src"
TOKENS = ("fact-test-token-0", "fact-test-token-1")


@pytest.fixture
async def fact_owners(db):
    from src.auth.service import authenticate_token

    async with get_session() as session:
        for token in TOKENS:
            identity = OperatorIdentity()
            session.add(identity)
            session.add(OperatorSession(
                operator_identity_id=identity.id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            ))
    return tuple([await authenticate_token(token, touch=False) for token in TOKENS])


async def _anchor_for_owner(owner_identity_id: str, entity) -> None:
    async with get_session() as session:
        session.add(MemoryEntityAnchor(
            owner_identity_id=owner_identity_id,
            entity_id=entity.id,
            entity_type=getattr(entity.entity_type, "value", str(entity.entity_type)),
            canonical_key=entity.canonical_key,
            display_name=entity.canonical_name,
        ))


@pytest.fixture
async def ada(db, fact_owners):
    operator, _ = fact_owners
    entity = await memory_repository.get_or_create_entity(canonical_name="Ada Lovelace",
                                                          entity_type=MemoryEntityType.person)
    await _anchor_for_owner(operator.operator_identity_id, entity)
    return entity


@pytest.fixture
async def engine_project(db, fact_owners):
    operator, _ = fact_owners
    entity = await memory_repository.get_or_create_entity(canonical_name="Analytical Engine",
                                                          entity_type=MemoryEntityType.project)
    await _anchor_for_owner(operator.operator_identity_id, entity)
    return entity


def _stated(entity_id, predicate, value, request_id, **extra):
    return FactCandidate(entity_id=entity_id, predicate=predicate, value_text=value, source_kind="operator",
                         source_ref=request_id, **extra)


async def _accept(operator, proposal):
    return await review_fact_proposal(operator, proposal["proposal_ref"], action="accept",
                                      expected_revision=proposal["revision"],
                                      expected_preview_digest=proposal["preview_digest"])


async def _count(model, *where):
    async with get_session() as session:
        return await session.scalar(select(func.count()).select_from(model).where(*where))


async def _code(awaitable):
    with pytest.raises(FactReviewError) as raised:
        await awaitable
    return raised.value.code


def test_fact_tables_are_canonical_metadata():
    assert {"memory_fact_proposals", "memory_facts", "memory_fact_sources"} <= set(SQLModel.metadata.tables)


async def test_proposal_writes_no_fact_and_review_writes_one_sourced_fact(fact_owners, ada):
    operator, _ = fact_owners
    proposal = await propose_fact(operator, _stated(ada.id, "role", "  Mathematician  ", "req-1"))
    assert proposal["state"] == "proposed" and proposal["revision"] == 1
    assert proposal["memory_status"] == "proposal_only" and proposal["value_text"] == "Mathematician"
    assert await _count(MemoryFact) == 0 and await _count(MemoryFactSource) == 0

    result = await _accept(operator, proposal)
    assert result["state"] == "accepted" and result["memory_status"] == "reviewed_update"
    assert result["record_ref"] and result["receipt_ref"]

    page = await read_entity_facts(operator, ada.id)
    assert page["entity_id"] == ada.id and page["entity_type"] == "person"
    assert "canonical_name" not in page
    [fact] = page["facts"]
    assert fact["fact_id"] == result["record_ref"]
    assert (fact["predicate"], fact["value_text"], fact["status"]) == ("role", "Mathematician", "active")
    assert fact["operator_edited"] is True and fact["origin_proposal_id"] == proposal["proposal_ref"]
    assert fact["sources"] == [{"source_kind": "operator", "source_ref": "req-1", "source_excerpt": None,
                                "proposal_id": proposal["proposal_ref"], "added_by": "operator_review"}]

    async with get_session() as session:
        events = (await session.scalars(select(AuditEvent).where(AuditEvent.tool_name == "memory.facts")
                                        .order_by(AuditEvent.event_type))).all()
    assert [event.event_type for event in events] == ["memory_fact_accepted", "memory_fact_proposed"]
    assert result["receipt_ref"] in {event.id for event in events}
    for event in events:
        # Audit rows carry ids and codes only, never the fact text.
        assert "Mathematician" not in (event.details_json or "") and "Mathematician" not in event.summary


async def test_replays_and_one_review_per_claim(fact_owners, ada):
    operator, _ = fact_owners
    first = await propose_fact(operator, _stated(ada.id, "works_on", "Notes on the Engine", "req-1"))
    again = await propose_fact(operator, _stated(ada.id, "works_on", "Notes on the Engine", "req-1"))
    assert again["proposal_ref"] == first["proposal_ref"] and again["replayed"] is True
    # The same claim from another request, in another case and spacing, is the pending proposal.
    same_claim = await propose_fact(operator, _stated(ada.id, "works_on", "notes  ON the engine", "req-2"))
    assert same_claim["proposal_ref"] == first["proposal_ref"] and same_claim["replayed"] is True
    assert await _count(MemoryFactProposal) == 1

    accepted = await _accept(operator, first)
    replay = await _accept(operator, first)
    assert replay["replayed"] is True and replay["record_ref"] == accepted["record_ref"]
    assert await _count(MemoryFact) == 1
    assert await _code(propose_fact(operator, _stated(ada.id, "works_on", "Notes on the Engine",
                                                      "req-3"))) == "fact_claim_already_active"


async def test_review_is_bound_to_the_revision_and_preview_the_operator_saw(fact_owners, ada):
    operator, _ = fact_owners
    proposal = await propose_fact(operator, _stated(ada.id, "prefers", "Long letters", "req-1"))
    ref = proposal["proposal_ref"]
    assert await _code(review_fact_proposal(operator, ref, action="accept", expected_revision=2,
                                            expected_preview_digest=proposal["preview_digest"])) == "fact_proposal_changed"
    assert await _code(review_fact_proposal(operator, ref, action="accept", expected_revision=1,
                                            expected_preview_digest="0" * 64)) == "fact_proposal_changed"

    edited = await revise_fact_proposal(operator, ref, expected_revision=1,
                                        expected_preview_digest=proposal["preview_digest"],
                                        value_text="Short letters")
    assert edited["revision"] == 2 and edited["operator_edited"] is True
    assert edited["preview_digest"] != proposal["preview_digest"]
    # The preview seen before the edit no longer admits a review.
    assert await _code(_accept(operator, proposal)) == "fact_proposal_changed"
    assert await _count(MemoryFact) == 0

    await _accept(operator, edited)
    [fact] = (await read_entity_facts(operator, ada.id))["facts"]
    assert fact["value_text"] == "Short letters" and fact["operator_edited"] is True
    assert await _code(revise_fact_proposal(operator, ref, expected_revision=2,
                                            expected_preview_digest=edited["preview_digest"],
                                            value_text="Other")) == "fact_proposal_not_pending"


async def test_reject_records_no_learning(fact_owners, ada):
    operator, _ = fact_owners
    proposal = await propose_fact(operator, _stated(ada.id, "note", "Prefers tea", "req-1"))
    rejected = await review_fact_proposal(operator, proposal["proposal_ref"], action="reject",
                                          expected_revision=1, expected_preview_digest=proposal["preview_digest"])
    assert rejected["state"] == "rejected" and rejected["record_ref"] is None
    assert rejected["memory_status"] == "no_learning" and rejected["receipt_ref"]
    assert await _count(MemoryFact) == 0
    assert await _code(_accept(operator, proposal)) == "fact_proposal_not_pending"
    assert (await list_fact_proposals(operator))["proposals"] == []
    [listed] = (await list_fact_proposals(operator, status="rejected"))["proposals"]
    assert listed["proposal_ref"] == proposal["proposal_ref"]
    assert await _code(review_fact_proposal(operator, proposal["proposal_ref"], action="delete",
                                            expected_revision=1,
                                            expected_preview_digest=proposal["preview_digest"])) == "fact_review_action_unknown"


async def test_single_valued_predicate_changes_only_by_correction(fact_owners, ada):
    operator, _ = fact_owners
    first = await _accept(operator, await propose_fact(operator, _stated(ada.id, "role", "Mathematician", "req-1")))
    rival = await propose_fact(operator, _stated(ada.id, "role", "Poet", "req-2"))
    assert await _code(_accept(operator, rival)) == "fact_conflicts_with_active"
    await review_fact_proposal(operator, rival["proposal_ref"], action="reject", expected_revision=1,
                               expected_preview_digest=rival["preview_digest"])

    correction = await propose_fact(operator, _stated(ada.id, "role", "Programmer", "req-3",
                                                      corrects_fact_id=first["record_ref"]))
    corrected = await _accept(operator, correction)
    [active] = (await read_entity_facts(operator, ada.id))["facts"]
    assert active["fact_id"] == corrected["record_ref"] and active["value_text"] == "Programmer"
    history = {fact["fact_id"]: fact for fact in (await read_entity_facts(operator, ada.id,
                                                                          include_history=True))["facts"]}
    old = history[first["record_ref"]]
    assert old["status"] == "superseded" and old["superseded_by_fact_id"] == corrected["record_ref"]
    assert old["revision"] == 2
    # A correction must target an active fact of the same entity and predicate.
    assert await _code(propose_fact(operator, _stated(ada.id, "role", "Analyst", "req-4",
                                                      corrects_fact_id=first["record_ref"]))) == "fact_correction_target_unavailable"


async def test_multi_valued_facts_and_object_entities(fact_owners, ada, engine_project):
    operator, _ = fact_owners
    for index, value in enumerate(("Analytical Engine", "Difference Engine")):
        await _accept(operator, await propose_fact(operator, _stated(
            ada.id, "works_on", value, f"req-{index}",
            object_entity_id=engine_project.id if index == 0 else None)))
    facts = (await read_entity_facts(operator, ada.id))["facts"]
    assert sorted(fact["value_text"] for fact in facts) == ["Analytical Engine", "Difference Engine"]
    assert {fact["object_entity_id"] for fact in facts} == {engine_project.id, None}
    assert await _code(propose_fact(operator, _stated(ada.id, "works_on", "Itself", "req-9",
                                                      object_entity_id=ada.id))) == "fact_object_entity_invalid"


async def test_another_owner_sees_nothing_and_gets_no_existence_hint(fact_owners, ada):
    operator, other = fact_owners
    proposal = await propose_fact(operator, _stated(ada.id, "role", "Mathematician", "req-1"))
    await _accept(operator, await propose_fact(operator, _stated(ada.id, "note", "Wrote notes", "req-2")))

    assert await _code(read_entity_facts(other, ada.id)) == "fact_entity_unavailable"
    assert await _code(read_entity_facts(operator, "0" * 32)) == "fact_entity_unavailable"
    assert await _code(propose_fact(other, _stated(ada.id, "role", "Mathematician", "req-1"))) == "fact_entity_unavailable"
    assert await _code(propose_fact(other, _stated("0" * 32, "role", "Mathematician", "req-1"))) == "fact_entity_unavailable"
    assert await _code(_accept(other, proposal)) == "fact_proposal_not_found"
    assert await _code(revise_fact_proposal(other, proposal["proposal_ref"], expected_revision=1,
                                            expected_preview_digest=proposal["preview_digest"],
                                            value_text="Poet")) == "fact_proposal_not_found"
    assert (await list_fact_proposals(other))["proposals"] == []

    # The other owner creates their own isolated anchor (distinct entity_id, zero cross-owner leak).
    other_ada = await ensure_owner_entity(other, canonical_name="Ada Lovelace",
                                          entity_type=MemoryEntityType.person)
    assert other_ada["entity_id"] != ada.id
    theirs = await propose_fact(other, _stated(other_ada["entity_id"], "role", "Mathematician", "req-1"))
    assert theirs["proposal_ref"] != proposal["proposal_ref"]
    await _accept(other, theirs)
    assert [fact["value_text"] for fact in (await read_entity_facts(other, other_ada["entity_id"]))["facts"]] == ["Mathematician"]
    assert [fact["predicate"] for fact in (await read_entity_facts(operator, ada.id))["facts"]] == ["note"]


async def test_only_enabled_sources_and_closed_vocabulary(fact_owners, ada, monkeypatch):
    import src.memory.facts as facts_module

    operator, _ = fact_owners
    unknown_source = FactCandidate(entity_id=ada.id, predicate="role", value_text="Mathematician",
                                   source_kind="external_url", source_ref="url-1",
                                   source_excerpt="Ada is a mathematician", extractor="conversation.v1")
    assert await _code(propose_fact(operator, unknown_source)) == "fact_source_kind_unknown"
    # Both memory and connector_item are enabled with atomic deletion cascades (#1313); missing rows fail closed.
    memory_source = FactCandidate(entity_id=ada.id, predicate="role", value_text="Mathematician",
                                  source_kind="memory", source_ref="memory-1",
                                  source_excerpt="Ada is a mathematician", extractor="deterministic.memory.v1")
    assert await _code(propose_fact(operator, memory_source)) == "fact_source_unavailable"
    connector_source = FactCandidate(entity_id=ada.id, predicate="role", value_text="Mathematician",
                                     source_kind="connector_item", source_ref="evidence-1",
                                     source_excerpt="Ada is a mathematician", extractor="deterministic.connector.slack.v1")
    assert await _code(propose_fact(operator, connector_source)) == "fact_source_unavailable"
    # The enabled-source gate still refuses any kind temporarily removed from ENABLED_SOURCE_KINDS.
    with monkeypatch.context() as scoped:
        scoped.setattr(facts_module, "ENABLED_SOURCE_KINDS", frozenset({"operator", "conversation_message"}))
        assert await _code(propose_fact(operator, memory_source)) == "fact_source_kind_not_enabled"
    assert await _code(propose_fact(operator, _stated(ada.id, "role", "x", "req-1",
                                                      source_excerpt="copied"))) == "fact_source_excerpt_invalid"
    assert await _code(propose_fact(operator, _stated(ada.id, "age", "36", "req-1"))) == "fact_predicate_unknown"
    assert await _code(propose_fact(operator, _stated(ada.id, "role", "   ", "req-1"))) == "fact_value_invalid"
    assert await _code(propose_fact(operator, _stated(ada.id, "role", "x" * 501, "req-1"))) == "fact_value_invalid"
    assert await _code(propose_fact(operator, _stated(ada.id, "role", "x", "bad ref"))) == "fact_source_ref_invalid"
    assert await _code(propose_fact(operator, _stated("0" * 32, "role", "x", "req-1"))) == "fact_entity_unavailable"
    assert await _count(MemoryFactProposal) == 0


async def test_http_propose_review_and_read(fact_owners, ada, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from config.settings import settings
    from tests.support.application import serving_app

    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    async with AsyncClient(transport=ASGITransport(app=serving_app()), base_url="http://test",
                           headers={"origin": "http://localhost:3001"},
                           cookies={settings.operator_auth_cookie_name: TOKENS[0]}) as client:
        created = await client.post("/api/memory/fact-proposals", json={
            "entity_id": ada.id, "predicate": "role", "value_text": "Mathematician", "request_id": "ui-1"})
        assert created.status_code == 201, created.text
        proposal = created.json()
        # The HTTP route only takes operator statements; it has no source fields.
        bad = await client.post("/api/memory/fact-proposals", json={
            "entity_id": ada.id, "predicate": "role", "value_text": "x", "request_id": "ui-2",
            "source_kind": "conversation_message"})
        assert bad.status_code == 422
        pending = await client.get("/api/memory/fact-proposals")
        assert [row["proposal_ref"] for row in pending.json()["proposals"]] == [proposal["proposal_ref"]]
        stale = await client.post(f"/api/memory/fact-proposals/{proposal['proposal_ref']}/review", json={
            "action": "accept", "expected_revision": 1, "expected_preview_digest": "0" * 64})
        assert stale.status_code == 409 and stale.json()["detail"] == {"code": "fact_proposal_changed"}
        reviewed = await client.post(f"/api/memory/fact-proposals/{proposal['proposal_ref']}/review", json={
            "action": "accept", "expected_revision": 1, "expected_preview_digest": proposal["preview_digest"]})
        assert reviewed.status_code == 200, reviewed.text
        page = await client.get(f"/api/memory/entities/{ada.id}/facts")
        assert page.status_code == 200
        assert [fact["value_text"] for fact in page.json()["facts"]] == ["Mathematician"]
        missing = await client.get(f"/api/memory/entities/{'0' * 32}/facts")
        assert missing.status_code == 404 and missing.json()["detail"] == {"code": "fact_entity_unavailable"}
    async with AsyncClient(transport=ASGITransport(app=serving_app()), base_url="http://test",
                           headers={"origin": "http://localhost:3001"},
                           cookies={settings.operator_auth_cookie_name: TOKENS[1]}) as client:
        foreign = await client.get(f"/api/memory/entities/{ada.id}/facts")
        assert foreign.status_code == 404 and foreign.json()["detail"] == {"code": "fact_entity_unavailable"}


async def test_a_correction_is_never_folded_into_another_pending_proposal(fact_owners, ada):
    operator, _ = fact_owners
    first = await _accept(operator, await propose_fact(operator, _stated(ada.id, "role", "Mathematician", "req-1")))
    plain = await propose_fact(operator, _stated(ada.id, "role", "Programmer", "req-2"))
    # Same claim as the pending plain proposal, but it names a fact to correct: replaying would lose that.
    assert await _code(propose_fact(operator, _stated(ada.id, "role", "Programmer", "req-3",
                                                      corrects_fact_id=first["record_ref"]))) == "fact_claim_pending"
    assert await _code(propose_fact(operator, _stated(ada.id, "role", "Programmer", "req-2",
                                                      corrects_fact_id=first["record_ref"]))) == "fact_request_conflict"
    assert await _count(MemoryFactProposal, MemoryFactProposal.status == "proposed") == 1

    await review_fact_proposal(operator, plain["proposal_ref"], action="reject", expected_revision=1,
                               expected_preview_digest=plain["preview_digest"])
    correction = await propose_fact(operator, _stated(ada.id, "role", "Programmer", "req-3",
                                                      corrects_fact_id=first["record_ref"]))
    assert correction["corrects_fact_id"] == first["record_ref"] and correction["replayed"] is False
    await _accept(operator, correction)
    [active] = (await read_entity_facts(operator, ada.id))["facts"]
    assert active["value_text"] == "Programmer"


async def test_a_revoked_session_is_an_authentication_failure(fact_owners, ada):
    from src.auth.service import revoke_session

    operator, _ = fact_owners
    await propose_fact(operator, _stated(ada.id, "note", "Wrote notes", "req-1"))
    await revoke_session(operator.session_id)
    for call in (read_entity_facts(operator, ada.id), list_fact_proposals(operator),
                 propose_fact(operator, _stated(ada.id, "note", "More notes", "req-2"))):
        with pytest.raises(FactReviewError) as raised:
            await call
        assert (raised.value.code, raised.value.status_code) == ("authentication_required", 401)
    assert await _count(MemoryFactProposal) == 1


async def test_fact_reads_and_proposal_lists_are_keyset_paged(fact_owners, ada):
    operator, _ = fact_owners
    values = ("Analytical Engine", "Difference Engine", "Notes", "Bernoulli numbers", "Looms")
    for index, value in enumerate(values[:3]):
        await _accept(operator, await propose_fact(operator, _stated(ada.id, "works_on", value, f"req-{index}")))
    await _accept(operator, await propose_fact(operator, _stated(ada.id, "note", values[3], "req-3")))

    seen, cursor, pages = [], None, 0
    while True:
        page = await read_entity_facts(operator, ada.id, limit=2, cursor=cursor)
        assert len(page["facts"]) <= 2
        seen += [(fact["predicate"], fact["value_text"]) for fact in page["facts"]]
        pages += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert pages == 2
    assert len(seen) == len(set(seen)) == 4
    assert [predicate for predicate, _ in seen] == ["note", "works_on", "works_on", "works_on"]
    assert sorted(value for _, value in seen) == sorted(values[:4])

    pending = [await propose_fact(operator, _stated(ada.id, "prefers", value, f"p-{index}"))
               for index, value in enumerate(("Tea", "Letters", "Mornings"))]
    first = await list_fact_proposals(operator, limit=2)
    assert [row["proposal_ref"] for row in first["proposals"]] == [row["proposal_ref"] for row in pending[:2]]
    second = await list_fact_proposals(operator, limit=2, cursor=first["next_cursor"])
    assert [row["proposal_ref"] for row in second["proposals"]] == [pending[2]["proposal_ref"]]
    assert second["next_cursor"] is None

    assert await _code(read_entity_facts(operator, ada.id, cursor="not-a-cursor")) == "fact_cursor_invalid"
    wrong_shape = base64.urlsafe_b64encode(b'["only-one"]').decode().rstrip("=")
    assert await _code(list_fact_proposals(operator, cursor=wrong_shape)) == "fact_cursor_invalid"
    assert await _code(read_entity_facts(operator, ada.id, cursor=first["next_cursor"])) == "fact_cursor_invalid"
    assert await _code(read_entity_facts(operator, ada.id, limit=0)) == "fact_page_limit_invalid"
    assert await _code(list_fact_proposals(operator, limit=51)) == "fact_page_limit_invalid"


_FACT_MODELS = frozenset({"MemoryFact", "MemoryFactSource"})
_FACT_TABLES = re.compile(r"\b(insert\s+(or\s+\w+\s+)?into|replace\s+into|update)\s+[\"'`]?memory_fact(s|_sources)\b",
                          re.IGNORECASE)


def _fact_writes(tree: ast.AST) -> list[tuple[str, str]]:
    """(enclosing function, kind) for every construction, Core insert or raw SQL write of fact rows."""
    found = []

    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else None)
            if name in _FACT_MODELS:
                found.append((function, f"construct {name}"))
            if name in {"insert", "update"} and any(
                    isinstance(arg, (ast.Name, ast.Attribute)) and getattr(arg, "id", getattr(arg, "attr", None))
                    in _FACT_MODELS for arg in node.args):
                found.append((function, f"core {name}"))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _FACT_TABLES.search(node.value):
            found.append((function, "raw sql"))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return found


def test_facts_have_one_writer():
    """Only the reviewed path creates fact rows, so no other code writes a fact silently."""
    writes = {}
    for path in SRC.rglob("*.py"):
        rows = _fact_writes(ast.parse(path.read_text(encoding="utf-8")))
        if rows:
            writes[path.relative_to(SRC).as_posix()] = rows
    assert set(writes) == {"memory/facts.py"}, writes
    # The review is the only writer of facts. The deletion cascade may only hand an
    # operator-edited fact the operator's own review as its source.
    assert set(writes["memory/facts.py"]) == {
        ("apply_fact_review_in_session", "construct MemoryFact"),
        ("apply_fact_review_in_session", "construct MemoryFactSource"),
        ("remove_conversation_sources_in_session", "construct MemoryFactSource"),
    }


def test_writer_guard_sees_core_inserts_and_raw_sql():
    sample = ast.parse(
        "def a():\n    MemoryFact(fact_id='x')\n"
        "def b(db):\n    db.execute(insert(MemoryFactSource).values())\n"
        "def c(db):\n    db.exec_driver_sql('INSERT INTO memory_facts (fact_id) VALUES (1)')\n"
        "def d(db):\n    db.exec_driver_sql('insert or replace into \"memory_fact_sources\" values (1)')\n"
        "def e(db):\n    db.exec_driver_sql('SELECT * FROM memory_facts')\n")
    assert _fact_writes(sample) == [("a", "construct MemoryFact"), ("b", "core insert"), ("c", "raw sql"),
                                    ("d", "raw sql")]

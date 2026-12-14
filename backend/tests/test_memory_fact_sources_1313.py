"""Conversation sources for entity facts and their deletion cascade (#1313 slice 2a).

No model, provider or network: candidates are built by hand, standing in for
a scripted extractor.
"""

import pytest
from sqlalchemy import delete, select

from src.agent.session import session_manager
from src.db.engine import get_session
from src.db.fact_models import MemoryFact, MemoryFactProposal, MemoryFactSource
from src.db.models import AuditEvent, Message
from src.memory.facts import (
    FactCandidate,
    FactReviewError,
    propose_fact,
    read_entity_facts,
    review_fact_proposal,
    revise_fact_proposal,
)
from tests.test_memory_facts_1313 import ada, fact_owners  # noqa: F401 - shared isolated fixtures

SECRET_LINE = "Ada said she now leads the Analytical Engine notes and prefers long letters."


async def _conversation(owner, name, lines, *, lineage=True):
    conversation = await session_manager.get_or_create(name)
    ids = []
    async with get_session() as db:
        for index, line in enumerate(lines):
            message = Message(session_id=conversation.id, role="user", content=line,
                              operator_session_id=owner.session_id if lineage else None,
                              owner_principal_id=owner.principal.principal_id if lineage else None)
            db.add(message)
            ids.append(message.id)
    return conversation.id, ids


def _cited(entity_id, predicate, value, message_id, excerpt, **extra):
    return FactCandidate(entity_id=entity_id, predicate=predicate, value_text=value,
                         source_kind="conversation_message", source_ref=message_id, source_excerpt=excerpt,
                         extractor="conversation.v1", **extra)


async def _code(awaitable):
    with pytest.raises(FactReviewError) as raised:
        await awaitable
    return raised.value.code


async def _accept(operator, proposal):
    return await review_fact_proposal(operator, proposal["proposal_ref"], action="accept",
                                      expected_revision=proposal["revision"],
                                      expected_preview_digest=proposal["preview_digest"])


async def test_a_message_source_must_be_the_owners_and_quote_it_verbatim(fact_owners, ada):
    operator, other = fact_owners
    _, [mine] = await _conversation(operator, "mine", [SECRET_LINE])
    _, [theirs] = await _conversation(other, "theirs", [SECRET_LINE])
    _, [unowned] = await _conversation(operator, "legacy", [SECRET_LINE], lineage=False)

    # Spacing and case may differ; the words must be there.
    proposal = await propose_fact(operator, _cited(ada.id, "works_on", "Analytical Engine notes", mine,
                                                   "LEADS the  Analytical Engine notes"))
    assert proposal["source"] == {"source_kind": "conversation_message", "source_ref": mine,
                                  "source_excerpt": "LEADS the Analytical Engine notes"}
    assert await _code(propose_fact(operator, _cited(ada.id, "role", "Poet", mine,
                                                     "she is a poet"))) == "fact_source_excerpt_mismatch"
    for ref in (theirs, unowned, "0" * 32):
        assert await _code(propose_fact(operator, _cited(ada.id, "role", "Leader", ref,
                                                         "leads"))) == "fact_source_unavailable"
    missing_excerpt = FactCandidate(entity_id=ada.id, predicate="role", value_text="Leader",
                                    source_kind="conversation_message", source_ref=mine)
    assert await _code(propose_fact(operator, missing_excerpt)) == "fact_source_excerpt_invalid"

    accepted = await _accept(operator, proposal)
    [fact] = (await read_entity_facts(operator, ada.id))["facts"]
    assert fact["fact_id"] == accepted["record_ref"] and fact["operator_edited"] is False
    assert fact["sources"][0]["source_ref"] == mine and fact["sources"][0]["added_by"] == "operator_review"


async def test_accept_rechecks_the_source(fact_owners, ada):
    operator, _ = fact_owners
    _, [message] = await _conversation(operator, "c", [SECRET_LINE])
    proposal = await propose_fact(operator, _cited(ada.id, "prefers", "Long letters", message, "long letters"))
    async with get_session() as db:
        # A removal that bypassed the cascade still cannot turn into a fact.
        await db.execute(delete(Message).where(Message.id == message))
    assert await _code(_accept(operator, proposal)) == "fact_source_unavailable"
    async with get_session() as db:
        assert (await db.scalars(select(MemoryFact))).all() == []


async def test_deleting_a_conversation_removes_its_evidence(fact_owners, ada):
    operator, _ = fact_owners
    session_id, [first, second, third, fourth] = await _conversation(operator, "doomed", [
        "Ada leads the Analytical Engine notes.", "Ada prefers long letters.",
        "Ada is a member of the Royal Society circle.", "Ada lives in London these days.",
    ])
    _, [kept_message] = await _conversation(operator, "kept", ["Ada is committed to the Bernoulli table."])

    plain = await _accept(operator, await propose_fact(operator, _cited(
        ada.id, "works_on", "Analytical Engine notes", first, "leads the Analytical Engine notes")))
    to_edit = await propose_fact(operator, _cited(ada.id, "prefers", "Long letters", second, "prefers long letters"))
    edited = await revise_fact_proposal(operator, to_edit["proposal_ref"], expected_revision=1,
                                        expected_preview_digest=to_edit["preview_digest"],
                                        value_text="Long handwritten letters")
    edited_fact = await _accept(operator, edited)
    pending = await propose_fact(operator, _cited(ada.id, "member_of", "Royal Society circle", third,
                                                  "member of the Royal Society circle"))
    rejected = await propose_fact(operator, _cited(ada.id, "located_in", "London", fourth, "lives in London"))
    await review_fact_proposal(operator, rejected["proposal_ref"], action="reject", expected_revision=1,
                               expected_preview_digest=rejected["preview_digest"])
    elsewhere = await _accept(operator, await propose_fact(operator, _cited(
        ada.id, "committed_to", "Bernoulli table", kept_message, "committed to the Bernoulli table")))

    assert await session_manager.delete(session_id) is True

    history = {fact["fact_id"]: fact for fact in
               (await read_entity_facts(operator, ada.id, include_history=True))["facts"]}
    assert history[plain["record_ref"]]["status"] == "retracted"
    assert history[plain["record_ref"]]["sources"] == []
    kept = history[edited_fact["record_ref"]]
    assert kept["status"] == "active" and kept["value_text"] == "Long handwritten letters"
    assert [(source["source_kind"], source["added_by"]) for source in kept["sources"]] == [
        ("operator", "operator_edit_kept")]
    untouched = history[elsewhere["record_ref"]]
    assert untouched["status"] == "active" and [source["source_ref"] for source in untouched["sources"]] == [kept_message]
    active = (await read_entity_facts(operator, ada.id))["facts"]
    assert sorted(fact["fact_id"] for fact in active) == sorted([edited_fact["record_ref"], elsewhere["record_ref"]])

    async with get_session() as db:
        proposals = {row.proposal_id: row for row in (await db.scalars(select(MemoryFactProposal))).all()}
        audit = (await db.scalars(select(AuditEvent).where(
            AuditEvent.event_type == "memory_fact_sources_removed"))).all()
        fact_rows = (await db.scalars(select(MemoryFact))).all()
        source_rows = (await db.scalars(select(MemoryFactSource))).all()
    assert proposals[pending["proposal_ref"]].status == "withdrawn"
    assert proposals[pending["proposal_ref"]].value_text == ""
    assert proposals[rejected["proposal_ref"]].status == "rejected"
    assert proposals[rejected["proposal_ref"]].value_text == ""
    for ref in (pending, rejected, to_edit):
        assert proposals[ref["proposal_ref"]].source_excerpt is None
    assert proposals[_proposal_of(proposals, elsewhere)].source_excerpt == "committed to the Bernoulli table"

    # No text copied from the deleted conversation survives in the fact tables.
    # Accepted values stay (the operator reviewed them); copied excerpts and unreviewed values go.
    removed = ("leads the analytical engine notes", "prefers long letters", "member of the royal society",
               "royal society", "lives in london", "london")
    stored = " ".join(
        [f"{row.value_text} {row.source_excerpt}" for row in proposals.values()]
        + [f"{row.source_excerpt}" for row in source_rows])
    for fragment in removed:
        assert fragment.lower() not in stored.lower(), fragment
    assert {row.status for row in fact_rows} == {"retracted", "active"}

    [event] = audit
    assert '"facts_retracted":1' in event.details_json and '"proposals_withdrawn":1' in event.details_json
    assert '"facts_kept_by_operator":1' in event.details_json and '"sources_removed":2' in event.details_json
    for line in ("Analytical", "letters", "Royal", "London"):
        assert line not in event.details_json

    # The withdrawn claim no longer holds the pending slot; a new message can cite it again.
    _, [fresh] = await _conversation(operator, "fresh", ["Ada joined the Royal Society circle."])
    again = await propose_fact(operator, _cited(ada.id, "member_of", "Royal Society circle", fresh,
                                                "joined the Royal Society circle"))
    assert again["proposal_ref"] != pending["proposal_ref"] and again["state"] == "proposed"
    # The deleted message cannot be cited any more.
    assert await _code(propose_fact(operator, _cited(ada.id, "member_of", "Royal Society circle", third,
                                                     "member of the Royal Society circle"))) == "fact_source_unavailable"


def _proposal_of(proposals, accepted):
    [proposal_id] = [row.proposal_id for row in proposals.values() if row.accepted_fact_id == accepted["record_ref"]]
    return proposal_id

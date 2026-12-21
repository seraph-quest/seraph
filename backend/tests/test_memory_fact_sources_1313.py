"""Conversation sources for entity facts and their deletion cascade (#1313 slice 2a).

No model, provider or network: candidates are built by hand, standing in for
a scripted extractor.
"""

import pytest
from sqlalchemy import delete, event, select

from src.agent.session import session_manager
from src.db.engine import get_session
from src.db.fact_models import MemoryFact, MemoryFactProposal, MemoryFactSource
from src.db.models import AuditEvent, Memory, MemoryStatus, MemoryTombstone, Message
from src.memory.facts import (
    FactCandidate,
    FactReviewError,
    REMOVED_PREFIX,
    propose_fact,
    quoted_slice,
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

    # Spacing and case may differ; the words must be there. The stored excerpt is the
    # message's own words, not the extractor's casing or spacing.
    proposal = await propose_fact(operator, _cited(ada.id, "works_on", "Analytical Engine notes", mine,
                                                   "LEADS the  Analytical Engine notes"))
    assert proposal["source"] == {"source_kind": "conversation_message", "source_ref": mine,
                                   "source_excerpt": "leads the Analytical Engine notes"}
    assert await _code(propose_fact(operator, _cited(ada.id, "role", "Poet", mine,
                                                     "she is a poet"))) == "fact_source_excerpt_mismatch"
    # Present in the message but only inside a word: not a quote.
    assert await _code(propose_fact(operator, _cited(ada.id, "works_on", "Engine notes", mine,
                                                    "nalytical Engine notes"))) == "fact_source_excerpt_invalid"
    for ref in (theirs, unowned, "0" * 32):
        assert await _code(propose_fact(operator, _cited(ada.id, "role", "Leader", ref,
                                                          "leads the Analytical Engine notes"))) == \
            "fact_source_unavailable"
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

    # Keys and digests that hashed the removed text become random tokens.
    for ref in (pending, rejected):
        row = proposals[ref["proposal_ref"]]
        assert row.claim_key.startswith(REMOVED_PREFIX)
        assert row.original_claim_key.startswith(REMOVED_PREFIX)
        assert row.request_idempotency_key.startswith(REMOVED_PREFIX)
        assert row.preview_digest.startswith(REMOVED_PREFIX)
    # Accepted after an edit: the reviewed claim stays, the pre-edit value is gone.
    edited_row = proposals[to_edit["proposal_ref"]]
    assert edited_row.status == "accepted"
    assert not edited_row.claim_key.startswith(REMOVED_PREFIX)
    assert edited_row.original_claim_key.startswith(REMOVED_PREFIX)
    assert edited_row.preview_digest.startswith(REMOVED_PREFIX)

    # The decided proposal replays its decision on status and revision alone.
    replay = await review_fact_proposal(operator, to_edit["proposal_ref"], action="accept",
                                        expected_revision=edited["revision"],
                                        expected_preview_digest=edited["preview_digest"])
    assert replay["replayed"] is True and replay["record_ref"] == edited_fact["record_ref"]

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
    assert '"corrections_withdrawn":0' in event.details_json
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


async def test_a_pending_correction_of_a_retracted_fact_is_withdrawn(fact_owners, ada):
    operator, _ = fact_owners
    session_id, [source_message] = await _conversation(operator, "doomed", ["Ada leads the Engine notes."])
    _, [kept_message] = await _conversation(operator, "kept", ["Ada also works on the Difference Engine notes."])
    fact = await _accept(operator, await propose_fact(operator, _cited(
        ada.id, "works_on", "Engine notes", source_message, "leads the Engine notes")))
    # The correction cites a kept message, so only its retracted target dooms it.
    correction = await propose_fact(operator, _cited(ada.id, "works_on", "Difference Engine notes", kept_message,
                                                    "works on the Difference Engine notes",
                                                    corrects_fact_id=fact["record_ref"]))

    assert await session_manager.delete(session_id) is True

    history = {item["fact_id"]: item for item in
               (await read_entity_facts(operator, ada.id, include_history=True))["facts"]}
    assert history[fact["record_ref"]]["status"] == "retracted"

    async with get_session() as db:
        row = await db.get(MemoryFactProposal, correction["proposal_ref"])
        audit = (await db.scalars(select(AuditEvent).where(
            AuditEvent.event_type == "memory_fact_sources_removed"))).all()
    assert row.status == "withdrawn" and row.revision == correction["revision"] + 1
    # Its own evidence survived, so its keys and digest stay honest.
    assert row.source_excerpt == "works on the Difference Engine notes"
    assert not row.preview_digest.startswith(REMOVED_PREFIX)
    [event] = audit
    assert '"corrections_withdrawn":1' in event.details_json and '"proposals_withdrawn":0' in event.details_json


async def test_a_quote_too_short_is_not_evidence(fact_owners, ada):
    operator, _ = fact_owners
    _, [message] = await _conversation(operator, "tea", ["Ada likes tea."])
    short = FactCandidate(entity_id=ada.id, predicate="prefers", value_text="Tea",
                          source_kind="conversation_message", source_ref=message,
                          source_excerpt=" tea ", extractor="conversation.v1")
    assert await _code(propose_fact(operator, short)) == "fact_source_excerpt_invalid"
    enough = await propose_fact(operator, _cited(ada.id, "prefers", "Tea", message, "likes tea"))
    assert enough["source"]["source_excerpt"] == "likes tea"


def test_quoted_slice_matches_whole_words_across_case_and_spacing():
    message = "Ada  leads the ANALYTICAL engine notes."
    # Case and spacing fold; the answer is the message's own words.
    assert quoted_slice(message, "LEADS the analytical  ENGINE") == "leads the ANALYTICAL engine"
    # A fragment inside a word is not a quote.
    assert quoted_slice(message, "nalytical") is None
    # An empty or whitespace-only excerpt quotes nothing.
    assert quoted_slice(message, "   ") is None
    # The message's own edges are boundaries too.
    assert quoted_slice("Tea is fine", "Tea is fine") == "Tea is fine"


async def test_before_commit_hook_checks_out_only_one_connection(fact_owners):
    """_facts_before_commit_hook must inspect session.connection(), not the Engine."""
    async with get_session() as db:
        memory = Memory(content="Temporary note", summary="Temporary note", status=MemoryStatus.active)
        db.add(memory)
        await db.flush()
        memory_id = memory.id
        sync_engine = db.get_bind()

    checkouts = 0

    def on_checkout(*_args):
        nonlocal checkouts
        checkouts += 1

    event.listen(sync_engine, "checkout", on_checkout)
    try:
        async with get_session() as db:
            row = (await db.execute(select(Memory).where(Memory.id == memory_id))).scalars().first()
            assert row is not None
            row.status = MemoryStatus.archived
            db.add(MemoryTombstone(memory_id=memory_id, actor="operator:test", reason="delete_export"))
            await db.commit()
    finally:
        event.remove(sync_engine, "checkout", on_checkout)

    assert checkouts == 1

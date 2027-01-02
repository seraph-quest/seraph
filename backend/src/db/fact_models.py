"""Sourced entity facts (#1313 slice 1) in the canonical Seraph state store.

A fact is written only by an operator review of a proposal
(``src.memory.facts.apply_fact_review_in_session``). Every fact keeps at
least one source row that points back to its evidence. Rows are owned by the
stable operator identity, as the Coach journal and task methods are, so a
re-login keeps them visible. Nothing here expires: there is no TTL column.
"""

from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import Index, text
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _uuid() -> str:
    return uuid.uuid4().hex


class MemoryFactProposal(SQLModel, table=True):
    """One reviewable candidate fact with exactly one cited source."""

    __tablename__ = "memory_fact_proposals"
    __table_args__ = (
        # One request (owner, original claim, source) is one proposal; a replay finds it.
        Index("ux_memory_fact_proposals_owner_request", "owner_identity_id", "request_idempotency_key", unique=True),
        # One pending proposal per claim, so one claim never needs two reviews.
        Index("ux_memory_fact_proposals_owner_pending_claim", "owner_identity_id", "claim_key", unique=True,
              sqlite_where=text("status = 'proposed'")),
        Index("ix_memory_fact_proposals_owner_entity_status", "owner_identity_id", "entity_id", "status"),
    )

    proposal_id: str = Field(default_factory=_uuid, primary_key=True)
    schema_version: str = Field(default="entity_fact_proposal.v1")
    owner_identity_id: str = Field(foreign_key="operator_identities.id", index=True)
    entity_id: str = Field(foreign_key="memory_entities.id", index=True)
    object_entity_id: Optional[str] = Field(default=None, foreign_key="memory_entities.id", index=True)
    predicate: str
    value_text: str
    claim_key: str = Field(index=True)
    original_claim_key: str = Field(index=True)
    request_idempotency_key: str
    source_kind: str
    source_ref: str
    source_excerpt: Optional[str] = Field(default=None)
    extractor: str = Field(default="operator")
    corrects_fact_id: Optional[str] = Field(default=None, index=True)
    preview_digest: str
    operator_edited: bool = Field(default=False)
    status: str = Field(default="proposed", index=True)
    revision: int = Field(default=1)
    accepted_fact_id: Optional[str] = Field(default=None, index=True)
    reviewed_by_principal_id: Optional[str] = Field(default=None)
    reviewed_at: Optional[datetime] = Field(default=None)
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class MemoryFact(SQLModel, table=True):
    """An accepted fact about one entity. Only an operator review creates one."""

    __tablename__ = "memory_facts"
    __table_args__ = (
        # One active fact per claim per owner.
        Index("ux_memory_facts_owner_active_claim", "owner_identity_id", "claim_key", unique=True,
              sqlite_where=text("status = 'active'")),
        Index("ix_memory_facts_owner_entity_status", "owner_identity_id", "entity_id", "status"),
    )

    fact_id: str = Field(default_factory=_uuid, primary_key=True)
    owner_identity_id: str = Field(foreign_key="operator_identities.id", index=True)
    entity_id: str = Field(foreign_key="memory_entities.id", index=True)
    object_entity_id: Optional[str] = Field(default=None, foreign_key="memory_entities.id", index=True)
    predicate: str
    value_text: str
    claim_key: str = Field(index=True)
    status: str = Field(default="active", index=True)
    superseded_by_fact_id: Optional[str] = Field(default=None, index=True)
    origin_proposal_id: str = Field(index=True)
    operator_edited: bool = Field(default=False)
    revision: int = Field(default=1)
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class MemoryEntityAnchor(SQLModel, table=True):
    """Explicit owner anchor binding an OperatorIdentity to a MemoryEntity (#1313).

    Prevents cross-owner existence oracles on the shared ``memory_entities`` table.
    """

    __tablename__ = "memory_entity_anchors"
    __table_args__ = (
        Index("ux_memory_entity_anchors_owner_entity", "owner_identity_id", "entity_id", unique=True),
        Index("ux_memory_entity_anchors_owner_type_key", "owner_identity_id", "entity_type", "canonical_key", unique=True),
    )

    id: str = Field(default_factory=_uuid, primary_key=True)
    owner_identity_id: str = Field(foreign_key="operator_identities.id", index=True)
    entity_id: str = Field(foreign_key="memory_entities.id", index=True)
    entity_type: str = Field(default="person", index=True)
    canonical_key: str = Field(index=True)
    display_name: str
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class EntityWikiExtractionState(SQLModel, table=True):
    """Per-owner opt-in consent and durable scan watermarks for daily extraction (#1313).

    Consent defaults strictly to ``False``; no scheduled extraction runs until
    the owner explicitly opts in.
    """

    __tablename__ = "entity_wiki_extraction_states"

    owner_identity_id: str = Field(foreign_key="operator_identities.id", primary_key=True)
    enabled: bool = Field(default=False)
    default_entity_id: Optional[str] = Field(default=None, foreign_key="memory_entities.id", index=True)
    include_memory: bool = Field(default=True)
    include_connector_items: bool = Field(default=True)
    memory_watermark_at: Optional[datetime] = Field(default=None)
    memory_watermark_id: Optional[str] = Field(default=None)
    connector_watermark_at: Optional[datetime] = Field(default=None)
    connector_watermark_id: Optional[str] = Field(default=None)
    last_run_at: Optional[datetime] = Field(default=None)
    last_run_status: Optional[str] = Field(default=None)
    last_proposed_count: int = Field(default=0)
    last_skipped_count: int = Field(default=0)
    consented_at: Optional[datetime] = Field(default=None)
    revoked_at: Optional[datetime] = Field(default=None)
    revision: int = Field(default=1)
    updated_at: datetime = Field(default_factory=_now)


class MemoryFactSource(SQLModel, table=True):
    """The way back from a fact to one piece of its evidence."""

    __tablename__ = "memory_fact_sources"
    __table_args__ = (
        Index("ux_memory_fact_sources_fact_source", "fact_id", "source_kind", "source_ref", unique=True),
        Index("ix_memory_fact_sources_owner_source", "owner_identity_id", "source_kind", "source_ref"),
    )

    id: str = Field(default_factory=_uuid, primary_key=True)
    fact_id: str = Field(foreign_key="memory_facts.fact_id", index=True)
    owner_identity_id: str = Field(foreign_key="operator_identities.id", index=True)
    source_kind: str
    source_ref: str
    source_excerpt: Optional[str] = Field(default=None)
    proposal_id: str = Field(index=True)
    added_by: str = Field(default="operator_review")
    created_at: datetime = Field(default_factory=_now)

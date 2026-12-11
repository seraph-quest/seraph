"""Private Coach journal rows in the canonical Seraph state store."""

from sqlalchemy import Column, Index, Text
from sqlmodel import Field, SQLModel


class CoachJournalItem(SQLModel, table=True):
    __tablename__ = "coach_journal_items"
    __table_args__ = (
        Index("ix_coach_journal_owner_visibility", "owner_identity_id", "collection", "deleted_at"),
    )

    owner_identity_id: str = Field(primary_key=True, foreign_key="operator_identities.id")
    collection: str = Field(primary_key=True)
    item_key: str = Field(primary_key=True)
    document_json: str = Field(sa_column=Column(Text, nullable=False))
    deleted_at: int | None = None
    goal_id: str | None = Field(default=None, foreign_key="goals.id", ondelete="SET NULL")


class CoachKeelImport(SQLModel, table=True):
    __tablename__ = "coach_keel_imports"

    owner_identity_id: str = Field(primary_key=True, foreign_key="operator_identities.id")
    source_fingerprint: str
    counts_json: str = Field(sa_column=Column(Text, nullable=False))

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
    revision: int = Field(default=1)
    kept_from_revision: int | None = None
    goal_id: str | None = Field(default=None, foreign_key="goals.id", ondelete="SET NULL")
    goal_revision: int | None = None


class CoachKeelImport(SQLModel, table=True):
    """Historical table from the retired Keel SQLite import; kept inert for additive schema parity."""

    __tablename__ = "coach_keel_imports"

    owner_identity_id: str = Field(primary_key=True, foreign_key="operator_identities.id")
    source_fingerprint: str
    counts_json: str = Field(sa_column=Column(Text, nullable=False))


async def ensure_coach_search(conn) -> None:
    """Maintain the private FTS index alongside canonical Coach records."""
    await conn.exec_driver_sql("""
        CREATE VIRTUAL TABLE IF NOT EXISTS coach_journal_fts USING fts5(
            owner_identity_id UNINDEXED, item_key UNINDEXED, title, body,
            tokenize = 'porter unicode61'
        )
    """)
    index_new = """
        INSERT INTO coach_journal_fts (owner_identity_id, item_key, title, body)
        SELECT NEW.owner_identity_id, NEW.item_key,
               json_extract(NEW.document_json, '$.title'),
               json_extract(NEW.document_json, '$.data')
        WHERE NEW.collection = 'records' AND NEW.deleted_at IS NULL;
    """
    remove_old = """
        DELETE FROM coach_journal_fts
        WHERE owner_identity_id = OLD.owner_identity_id AND item_key = OLD.item_key
              AND OLD.collection = 'records';
    """
    await conn.exec_driver_sql(f"""
        CREATE TRIGGER IF NOT EXISTS coach_journal_search_insert
        AFTER INSERT ON coach_journal_items BEGIN {index_new} END
    """)
    await conn.exec_driver_sql(f"""
        CREATE TRIGGER IF NOT EXISTS coach_journal_search_update
        AFTER UPDATE ON coach_journal_items BEGIN {remove_old} {index_new} END
    """)
    await conn.exec_driver_sql(f"""
        CREATE TRIGGER IF NOT EXISTS coach_journal_search_delete
        AFTER DELETE ON coach_journal_items BEGIN {remove_old} END
    """)

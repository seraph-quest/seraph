"""Connector evidence with provenance (#1309, slice 3; design §1.3 ``evidence``, §2.2 step 3, question 14).

A read capability whose manifest declares ``evidence`` (provenance fields and a
dedupe key) turns its items into ``ConnectorEvidence`` rows. Rows are written
only by the read runner's adoption, inside the job ledger's writer
transaction that re-checks the connection and the grant (``store_in``).

* Provenance is exactly the manifest's fields, as short provider ids.
* The dedupe digest is the sha256 of (connector, capability, dedupe key
  values); it is unique per connection and capability, so re-reading the same
  items adds no row (the first adopted copy stays).
* The text is stored only encrypted with the vault cipher, next to its sha256.
* Disconnect purges the text of every row of the connection
  (``purge_connection``) and keeps provenance and digests.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Iterable, Mapping

from .sdk import ConnectorRefused
from .store import begin_write, now

MAX_ITEMS = 1000
MAX_TEXT = 256 * 1024
MAX_PROVENANCE_VALUE = 512


@dataclass(frozen=True)
class EvidenceItem:
    """One item a provider read: provenance, its data class and its text (never in ``repr``)."""
    provenance: Mapping[str, str]
    data_class: str
    text: str = field(default="", repr=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_items(capability: Any, items: Any) -> tuple[EvidenceItem, ...]:
    """The provider's items, checked against the manifest; else ``connector_read_result_invalid``."""
    if not isinstance(items, (list, tuple)) or len(items) > MAX_ITEMS:
        raise ConnectorRefused("connector_read_result_invalid")
    fields = set(capability.evidence_provenance)
    checked = []
    for item in items:
        if (not isinstance(item, EvidenceItem) or not isinstance(item.provenance, Mapping)
                or item.data_class not in capability.data_classes or type(item.text) is not str
                or len(item.text) > MAX_TEXT):
            raise ConnectorRefused("connector_read_result_invalid")
        if capability.stores_evidence and set(item.provenance) != fields:
            raise ConnectorRefused("connector_read_result_invalid")
        for value in item.provenance.values():
            if (type(value) is not str or not 1 <= len(value) <= MAX_PROVENANCE_VALUE
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ConnectorRefused("connector_read_result_invalid")
        checked.append(EvidenceItem(dict(item.provenance), item.data_class, item.text))
    return tuple(checked)


def dedupe_digest(connector_id: str, capability: Any, item: EvidenceItem) -> str:
    return _digest([connector_id, capability.capability_id,
                    [item.provenance[name] for name in capability.evidence_dedupe_key]])


def content_digest(item: EvidenceItem) -> str:
    return hashlib.sha256(item.text.encode()).hexdigest()


def items_digest(items: Iterable[EvidenceItem]) -> str:
    """What a read job adopted, as one digest (its job ledger readback)."""
    return _digest([[dict(sorted(item.provenance.items())), item.data_class, content_digest(item)] for item in items])


@dataclass(frozen=True)
class StoreOutcome:
    stored: tuple[str, ...]
    deduped: int


async def store_in(db: Any, items: tuple[EvidenceItem, ...], *, owner_principal_id: str, connector_id: str,
                   connection: Any, capability: Any, grant: Any, manifest_digest: str, job_id: str) -> StoreOutcome:
    """Insert the items not already stored for this connection and capability, inside the caller's transaction."""
    from sqlalchemy import select
    from src.db.models import ConnectorEvidence
    from src.vault import encrypt
    wanted: dict[str, EvidenceItem] = {}
    for item in items:
        wanted.setdefault(dedupe_digest(connector_id, capability, item), item)
    existing = set()
    if wanted:
        existing = set((await db.execute(select(ConnectorEvidence.dedupe_digest).where(
            ConnectorEvidence.connection_id == connection.connection_id,
            ConnectorEvidence.capability_id == capability.capability_id,
            ConnectorEvidence.dedupe_digest.in_(list(wanted))))).scalars().all())
    stored = []
    for digest, item in wanted.items():
        if digest in existing:
            continue
        row = ConnectorEvidence(owner_principal_id=owner_principal_id, connector_id=connector_id,
                                connection_id=connection.connection_id, connection_revision=connection.revision,
                                capability_id=capability.capability_id, grant_id=grant.grant_id,
                                grant_revision=grant.revision, manifest_digest=manifest_digest, job_id=job_id,
                                data_class=item.data_class,
                                provenance_json=json.dumps(dict(item.provenance), sort_keys=True),
                                dedupe_digest=digest, content_digest=content_digest(item),
                                body_cipher=encrypt(item.text), created_at=now())
        db.add(row)
        stored.append(row.evidence_id)
    return StoreOutcome(tuple(stored), len(items) - len(stored))


async def purge_connection(connection_id: str) -> int:
    """Disconnect step 3: drop the text of every evidence row of the connection; provenance and digests stay."""
    from sqlalchemy import update
    from src.db.engine import get_session
    from src.db.models import ConnectorEvidence
    async with get_session() as db:
        await begin_write(db)
        result = await db.execute(update(ConnectorEvidence).where(
            ConnectorEvidence.connection_id == connection_id, ConnectorEvidence.body_cipher.is_not(None))
            .values(body_cipher=None, purged_at=now()).execution_options(synchronize_session=False))
        return int(result.rowcount or 0)


async def list_evidence(owner_principal_id: str, connection_id: str) -> list[dict[str, Any]]:
    """Owner-scoped projection: provenance, digests and whether the text is still held; never the text."""
    from sqlalchemy import select
    from src.db.engine import get_session
    from src.db.models import ConnectorEvidence
    async with get_session() as db:
        rows = (await db.execute(select(ConnectorEvidence).where(
            ConnectorEvidence.owner_principal_id == owner_principal_id,
            ConnectorEvidence.connection_id == connection_id).order_by(
            ConnectorEvidence.created_at, ConnectorEvidence.evidence_id))).scalars().all()
        return [{"evidence_id": row.evidence_id, "connector_id": row.connector_id, "capability_id": row.capability_id,
                 "grant_id": row.grant_id, "job_id": row.job_id, "data_class": row.data_class,
                 "provenance": json.loads(row.provenance_json), "dedupe_digest": row.dedupe_digest,
                 "content_digest": row.content_digest, "text_held": row.body_cipher is not None,
                 "purged": row.purged_at is not None} for row in rows]


async def read_text(owner_principal_id: str, evidence_id: str) -> str | None:
    """The decrypted text of one owned evidence row; None once purged or when not the owner's."""
    from src.db.engine import get_session
    from src.db.models import ConnectorEvidence
    from src.vault import decrypt
    async with get_session() as db:
        row = await db.get(ConnectorEvidence, evidence_id)
        if row is None or row.owner_principal_id != owner_principal_id or row.body_cipher is None:
            return None
        return decrypt(row.body_cipher)


__all__ = ["EvidenceItem", "MAX_ITEMS", "MAX_TEXT", "StoreOutcome", "content_digest", "dedupe_digest",
           "items_digest", "list_evidence", "purge_connection", "read_text", "store_in", "validate_items"]

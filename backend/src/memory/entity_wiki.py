"""Canonical Markdown Entity Wiki and Knowledge-Graph projection (#1313, #1318).

Projects owner-scoped ``MemoryFact`` rows and linked ``MemoryEntity`` records
into deterministic Markdown wiki pages across four typed categories
(``People``, ``Projects``, ``Repos``, ``Decisions``) and typed graph edges
(``EntityGraphEdge``).

Every mutation (edit/correct or forget) routes exclusively through the
canonical reviewed/retraction cores in ``src.memory.facts`` so no unreviewed
prose is ever written over canonical facts.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import re
from typing import Any
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from src.db.engine import get_session
from src.db.fact_models import MemoryFact, MemoryFactSource
from src.db.models import MemoryEntity, MemoryEntityType
from src.memory.facts import (
    FactCandidate,
    FactReviewError,
    FactSourceKind,
    PAGE_MAX,
    _owner,
    _writer,
    apply_fact_review_in_session,
    propose_fact_in_session,
    retract_fact_in_session,
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u200e\u200f\u202a-\u202e\u2066-\u2069]+")
_MD_ESCAPE_RE = re.compile(r"([\\`\[\]()!<>*_|#])")
_BACKTICK_RUN_RE = re.compile(r"`+")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_INCOMING_LABEL_PREDICATE_ORDER: tuple[str, ...] = ("works_on", "member_of", "located_in")
DEFAULT_GRAPH_NODE_LIMIT = 5000
MAX_GRAPH_NODE_LIMIT = 10000


class WikiCategory(StrEnum):
    """Typed entity wiki categories."""

    PEOPLE = "People"
    PROJECTS = "Projects"
    REPOS = "Repos"
    DECISIONS = "Decisions"


@dataclass(frozen=True)
class FactCitation:
    """Exact provenance citation backing one wiki fact line."""

    source_kind: str
    source_id: str
    excerpt: str | None
    proposal_id: str
    added_by: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "excerpt": self.excerpt,
            "proposal_id": self.proposal_id,
            "added_by": self.added_by,
        }


@dataclass(frozen=True)
class WikiFactEntry:
    """One canonical entity fact projected for the Entity Wiki."""

    fact_id: str
    entity_id: str
    predicate: str
    value_text: str
    object_entity_id: str | None
    object_entity_name: str | None
    status: str
    revision: int
    operator_edited: bool
    superseded_by_fact_id: str | None
    origin_proposal_id: str
    citations: tuple[FactCitation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "fact_id": self.fact_id,
            "entity_id": self.entity_id,
            "predicate": self.predicate,
            "value_text": self.value_text,
            "object_entity_id": self.object_entity_id,
            "object_entity_name": self.object_entity_name,
            "status": self.status,
            "revision": self.revision,
            "operator_edited": self.operator_edited,
            "superseded_by_fact_id": self.superseded_by_fact_id,
            "origin_proposal_id": self.origin_proposal_id,
            "citations": [citation.to_dict() for citation in self.citations],
        }


@dataclass(frozen=True)
class EntityGraphEdge:
    """Typed directed relationship edge between two wiki entities (#1318)."""

    source_entity_id: str
    target_entity_id: str
    predicate: str
    evidence_count: int
    fact_ids: tuple[str, ...]
    source_entity_name: str = ""
    target_entity_name: str = ""
    source_category: str = ""
    target_category: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_entity_id": self.source_entity_id,
            "target_entity_id": self.target_entity_id,
            "source_entity_name": self.source_entity_name,
            "target_entity_name": self.target_entity_name,
            "source_category": self.source_category,
            "target_category": self.target_category,
            "predicate": self.predicate,
            "evidence_count": self.evidence_count,
            "fact_ids": list(self.fact_ids),
        }


@dataclass(frozen=True)
class EntityWikiSummary:
    """Index card for one entity in the Entity Wiki directory."""

    entity_id: str
    canonical_name: str
    entity_type: str
    category: WikiCategory
    active_fact_count: int
    edge_count: int
    updated_at: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "canonical_name": self.canonical_name,
            "entity_type": self.entity_type,
            "category": self.category.value,
            "active_fact_count": self.active_fact_count,
            "edge_count": self.edge_count,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class EntityWikiPage:
    """Full deterministic Entity Wiki projection for one owner-anchored entity."""

    entity_id: str
    canonical_name: str
    entity_type: str
    category: WikiCategory
    markdown: str
    facts: tuple[WikiFactEntry, ...]
    history: tuple[WikiFactEntry, ...]
    neighbors: tuple[EntityGraphEdge, ...]
    content_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "canonical_name": self.canonical_name,
            "entity_type": self.entity_type,
            "category": self.category.value,
            "markdown": self.markdown,
            "facts": [fact.to_dict() for fact in self.facts],
            "history": [fact.to_dict() for fact in self.history],
            "neighbors": [edge.to_dict() for edge in self.neighbors],
            "content_digest": self.content_digest,
        }


def _sanitize_inline(text: str | None) -> str:
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(text or ""))
    return " ".join(cleaned.split())


def _escape_md_text(text: str | None) -> str:
    """Escape Markdown structural characters in inline interpolated text."""
    return _MD_ESCAPE_RE.sub(r"\\\1", _sanitize_inline(text))


def _md_code_span(text: str | None) -> str:
    """Safely fence an inline Markdown code span against embedded backticks."""
    cleaned = _sanitize_inline(text)
    max_run = max((len(match.group(0)) for match in _BACKTICK_RUN_RE.finditer(cleaned)), default=0)
    fence = "`" * (max_run + 1)
    if not cleaned or cleaned.startswith("`") or cleaned.endswith("`") or cleaned.startswith(" ") or cleaned.endswith(" "):
        return f"{fence} {cleaned} {fence}"
    return f"{fence}{cleaned}{fence}"


def _entity_type_str(entity: MemoryEntity) -> str:
    raw_type = entity.entity_type
    return raw_type.value if isinstance(raw_type, MemoryEntityType) else str(raw_type or "entity").lower()


def _owner_entity_display_name(
    entity: MemoryEntity,
    incoming_facts: Sequence[MemoryFact],
) -> str:
    """Derive an owner-scoped display label without reading shared MemoryEntity.canonical_name.

    The shared ``MemoryEntity`` table has no ``owner_identity_id`` (see ``facts.py``),
    so labels are built exclusively from this owner's own active facts pointing to
    the entity, falling back to an owner-safe type + ID prefix label.
    """
    candidates: list[tuple[int, int, str, str, str]] = []
    for fact in incoming_facts:
        if fact.status != "active":
            continue
        if fact.predicate not in _INCOMING_LABEL_PREDICATE_ORDER:
            continue
        label = _sanitize_inline(fact.value_text)
        if not label or len(label) > 80:
            continue
        rank = _INCOMING_LABEL_PREDICATE_ORDER.index(fact.predicate)
        candidates.append((rank, len(label), label.casefold(), fact.fact_id, label))
    if candidates:
        candidates.sort()
        return candidates[0][4]
    entity_type = _entity_type_str(entity)
    return f"{entity_type.title()} {entity.id[:8]}"


def classify_entity_category(
    entity: MemoryEntity,
    facts: Sequence[MemoryFact] = (),
    *,
    owner_label: str = "",
    incoming_facts: Sequence[MemoryFact] = (),
) -> WikiCategory:
    """Deterministically map an entity into People/Projects/Repos/Decisions from owner-safe fields.

    Uses only ``entity.entity_type`` plus this owner's own facts/label (never shared
    ``MemoryEntity.canonical_name`` or ``canonical_key``).
    """
    entity_type = _entity_type_str(entity)
    safe_label = _sanitize_inline(owner_label)
    lowered_label = safe_label.casefold()
    self_describing_values = [
        _sanitize_inline(fact.value_text)
        for fact in (
            *(fact for fact in facts if fact.object_entity_id is None),
            *incoming_facts,
        )
        if fact.status == "active"
    ]

    if lowered_label.startswith("repo:"):
        return WikiCategory.REPOS
    if lowered_label.startswith("decision:"):
        return WikiCategory.DECISIONS
    if entity_type in {MemoryEntityType.project.value, MemoryEntityType.organization.value}:
        if _REPO_SLUG_RE.fullmatch(safe_label) or any(
            _REPO_SLUG_RE.fullmatch(val) or val.casefold().startswith("repo:")
            for val in self_describing_values
        ):
            return WikiCategory.REPOS
        return WikiCategory.PROJECTS
    if entity_type in {MemoryEntityType.obligation.value, MemoryEntityType.thread.value}:
        return WikiCategory.DECISIONS
    if entity_type == MemoryEntityType.person.value:
        return WikiCategory.PEOPLE
    if entity_type == MemoryEntityType.routine.value:
        active = [fact for fact in facts if fact.status == "active"]
        if active and all(fact.predicate == "committed_to" for fact in active):
            return WikiCategory.DECISIONS
        return WikiCategory.PROJECTS
    return WikiCategory.PROJECTS


def render_entity_wiki_page(
    *,
    entity_id: str,
    canonical_name: str,
    entity_type: str,
    category: WikiCategory,
    facts: Sequence[WikiFactEntry],
    neighbors: Sequence[EntityGraphEdge] = (),
    history: Sequence[WikiFactEntry] = (),
) -> str:
    """Deterministically render an Entity Wiki Markdown page with escaped inline citations."""
    safe_name = _escape_md_text(canonical_name) or _escape_md_text(entity_id)
    safe_type_span = _md_code_span(entity_type or "unknown")
    safe_entity_id_span = _md_code_span(entity_id)
    lines: list[str] = [
        f"# {safe_name}",
        "",
        f"- Category: {category.value}",
        f"- Entity ID: {safe_entity_id_span}",
        f"- Type: {safe_type_span}",
        "",
        "## Verified Facts",
        "",
    ]

    sorted_facts = sorted(
        facts,
        key=lambda item: (item.predicate, item.value_text.casefold(), item.fact_id),
    )
    if not sorted_facts:
        lines.append("_No active verified facts recorded for this entity._")
        lines.append("")
    else:
        current_predicate: str | None = None
        for fact in sorted_facts:
            if fact.predicate != current_predicate:
                current_predicate = fact.predicate
                lines.append(f"### {_escape_md_text(current_predicate)}")
            safe_val = _escape_md_text(fact.value_text)
            link_suffix = ""
            if fact.object_entity_id:
                linked_name = _escape_md_text(fact.object_entity_name) or _escape_md_text(fact.object_entity_id)
                link_suffix = f" _(linked: {linked_name} [{_md_code_span(fact.object_entity_id)}])_"
            sorted_citations = sorted(
                fact.citations,
                key=lambda item: (item.source_kind, item.source_id, item.excerpt or ""),
            )
            if sorted_citations:
                citation_parts: list[str] = []
                for citation in sorted_citations:
                    excerpt_text = (
                        f'"{_escape_md_text(citation.excerpt)}"'
                        if citation.excerpt
                        else "(operator statement)"
                    )
                    citation_parts.append(
                        f"[source: {_md_code_span(citation.source_kind)} / {_md_code_span(citation.source_id)} | excerpt: {excerpt_text}]"
                    )
                citation_block = " ".join(citation_parts)
            else:
                citation_block = "[source: `unattributed` / `none` | excerpt: (no active citation)]"
            lines.append(f"- {safe_val}{link_suffix} — {citation_block} (rev {fact.revision})")
        lines.append("")

    lines.append("## Related Entities")
    lines.append("")
    sorted_neighbors = sorted(
        neighbors,
        key=lambda edge: (edge.predicate, edge.source_entity_id, edge.target_entity_id),
    )
    if not sorted_neighbors:
        lines.append("_No linked entity relationships._")
        lines.append("")
    else:
        for edge in sorted_neighbors:
            src_label = _escape_md_text(edge.source_entity_name) or _escape_md_text(edge.source_entity_id)
            dst_label = _escape_md_text(edge.target_entity_name) or _escape_md_text(edge.target_entity_id)
            fact_refs = ", ".join(_md_code_span(fid) for fid in sorted(edge.fact_ids))
            lines.append(
                f"- {src_label} ({_md_code_span(edge.source_entity_id)}) --[{_escape_md_text(edge.predicate)}]--> "
                f"{dst_label} ({_md_code_span(edge.target_entity_id)}) "
                f"(evidence: {edge.evidence_count}; facts: {fact_refs})"
            )
        lines.append("")

    sorted_history = sorted(
        history,
        key=lambda item: (item.predicate, item.revision, item.fact_id),
    )
    if sorted_history:
        lines.append("## Revision History")
        lines.append("")
        for item in sorted_history:
            safe_val = _escape_md_text(item.value_text)
            superseded_note = (
                f" -> superseded by {_md_code_span(item.superseded_by_fact_id)}"
                if item.superseded_by_fact_id
                else ""
            )
            lines.append(
                f"- [{_escape_md_text(item.status)}] {_md_code_span(item.predicate)}: {safe_val} "
                f"(fact {_md_code_span(item.fact_id)}, rev {item.revision}{superseded_note})"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _build_edges_from_facts(
    active_facts: Sequence[MemoryFact],
    entities_by_id: dict[str, MemoryEntity],
    categories_by_id: dict[str, WikiCategory],
    display_names_by_id: dict[str, str],
) -> list[EntityGraphEdge]:
    grouped: dict[tuple[str, str, str], list[str]] = {}
    for fact in active_facts:
        if not fact.object_entity_id:
            continue
        if fact.entity_id not in entities_by_id or fact.object_entity_id not in entities_by_id:
            continue
        key = (fact.entity_id, fact.object_entity_id, fact.predicate)
        grouped.setdefault(key, []).append(fact.fact_id)

    edges: list[EntityGraphEdge] = []
    for (src_id, dst_id, predicate), raw_fact_ids in sorted(grouped.items()):
        sorted_ids = tuple(sorted(set(raw_fact_ids)))
        edges.append(
            EntityGraphEdge(
                source_entity_id=src_id,
                target_entity_id=dst_id,
                predicate=predicate,
                evidence_count=len(sorted_ids),
                fact_ids=sorted_ids,
                source_entity_name=display_names_by_id.get(src_id, src_id),
                target_entity_name=display_names_by_id.get(dst_id, dst_id),
                source_category=categories_by_id[src_id].value,
                target_category=categories_by_id[dst_id].value,
            )
        )
    return edges


async def _load_owner_entity_scope(
    db: AsyncSession,
    owner_identity_id: str,
) -> tuple[dict[str, MemoryEntity], list[MemoryFact], dict[str, WikiCategory], dict[str, str]]:
    """Load every entity anchored strictly to owner_identity_id's accepted MemoryFact rows."""
    owner_facts = list(
        (
            await db.scalars(
                select(MemoryFact).where(col(MemoryFact.owner_identity_id) == owner_identity_id)
            )
        ).all()
    )
    anchored_ids: set[str] = set()
    facts_by_entity: dict[str, list[MemoryFact]] = {}
    incoming_by_entity: dict[str, list[MemoryFact]] = {}
    for fact in owner_facts:
        anchored_ids.add(fact.entity_id)
        facts_by_entity.setdefault(fact.entity_id, []).append(fact)
        if fact.object_entity_id:
            anchored_ids.add(fact.object_entity_id)
            incoming_by_entity.setdefault(fact.object_entity_id, []).append(fact)

    if not anchored_ids:
        return {}, owner_facts, {}, {}

    entities = list(
        (
            await db.scalars(
                select(MemoryEntity).where(col(MemoryEntity.id).in_(sorted(anchored_ids)))
            )
        ).all()
    )
    entities_by_id = {entity.id: entity for entity in entities}
    display_names_by_id = {
        entity.id: _owner_entity_display_name(entity, incoming_by_entity.get(entity.id, ()))
        for entity in entities
    }
    categories_by_id = {
        entity.id: classify_entity_category(
            entity,
            facts_by_entity.get(entity.id, ()),
            owner_label=display_names_by_id[entity.id],
            incoming_facts=incoming_by_entity.get(entity.id, ()),
        )
        for entity in entities
    }
    return entities_by_id, owner_facts, categories_by_id, display_names_by_id


async def _build_wiki_page_in_session(
    db: AsyncSession,
    owner_identity_id: str,
    entity_id: str,
    *,
    include_history: bool = True,
) -> EntityWikiPage:
    entities_by_id, owner_facts, categories_by_id, display_names_by_id = await _load_owner_entity_scope(
        db, owner_identity_id
    )
    entity = entities_by_id.get(entity_id)
    if entity is None:
        raise FactReviewError("fact_entity_unavailable", 404)

    entity_facts = [fact for fact in owner_facts if fact.entity_id == entity_id]
    active_all_facts = [fact for fact in owner_facts if fact.status == "active"]
    relevant_fact_ids = [fact.fact_id for fact in entity_facts]
    citations_by_fact: dict[str, list[FactCitation]] = {fid: [] for fid in relevant_fact_ids}
    if relevant_fact_ids:
        sources = list(
            (
                await db.scalars(
                    select(MemoryFactSource)
                    .where(
                        col(MemoryFactSource.owner_identity_id) == owner_identity_id,
                        col(MemoryFactSource.fact_id).in_(relevant_fact_ids),
                    )
                    .order_by(col(MemoryFactSource.created_at), col(MemoryFactSource.id))
                )
            ).all()
        )
        for src in sources:
            citations_by_fact.setdefault(src.fact_id, []).append(
                FactCitation(
                    source_kind=src.source_kind,
                    source_id=src.source_ref,
                    excerpt=src.source_excerpt,
                    proposal_id=src.proposal_id,
                    added_by=src.added_by,
                )
            )

    active_entries: list[WikiFactEntry] = []
    history_entries: list[WikiFactEntry] = []
    for fact in entity_facts:
        object_name = None
        if fact.object_entity_id and fact.object_entity_id in display_names_by_id:
            object_name = display_names_by_id[fact.object_entity_id]
        entry = WikiFactEntry(
            fact_id=fact.fact_id,
            entity_id=fact.entity_id,
            predicate=fact.predicate,
            value_text=fact.value_text,
            object_entity_id=fact.object_entity_id,
            object_entity_name=object_name,
            status=fact.status,
            revision=fact.revision,
            operator_edited=fact.operator_edited,
            superseded_by_fact_id=fact.superseded_by_fact_id,
            origin_proposal_id=fact.origin_proposal_id,
            citations=tuple(citations_by_fact.get(fact.fact_id, ())),
        )
        if fact.status == "active":
            active_entries.append(entry)
        elif include_history:
            history_entries.append(entry)

    active_entries.sort(key=lambda item: (item.predicate, item.value_text.casefold(), item.fact_id))
    history_entries.sort(key=lambda item: (item.predicate, item.revision, item.fact_id))

    all_edges = _build_edges_from_facts(
        active_all_facts, entities_by_id, categories_by_id, display_names_by_id
    )
    neighbors = tuple(
        edge
        for edge in all_edges
        if edge.source_entity_id == entity_id or edge.target_entity_id == entity_id
    )

    category = categories_by_id[entity_id]
    entity_type_str = _entity_type_str(entity)
    display_name = display_names_by_id[entity_id]
    markdown = render_entity_wiki_page(
        entity_id=entity.id,
        canonical_name=display_name,
        entity_type=entity_type_str,
        category=category,
        facts=active_entries,
        neighbors=neighbors,
        history=history_entries,
    )
    digest = hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    return EntityWikiPage(
        entity_id=entity.id,
        canonical_name=display_name,
        entity_type=entity_type_str,
        category=category,
        markdown=markdown,
        facts=tuple(active_entries),
        history=tuple(history_entries),
        neighbors=neighbors,
        content_digest=digest,
    )


class EntityWikiService:
    """Stateless canonical projection and operator-reviewed mutation service for the Entity Wiki."""

    async def list_entities(
        self,
        operator: Any,
        *,
        category: WikiCategory | None = None,
        query: str | None = None,
        limit: int = PAGE_MAX,
    ) -> dict[str, Any]:
        bounded_limit = max(1, min(int(limit), PAGE_MAX))
        needle = _sanitize_inline(query).casefold() if query else ""
        async with get_session() as db:
            owner = await _owner(db, operator)
            entities_by_id, owner_facts, categories_by_id, display_names_by_id = (
                await _load_owner_entity_scope(db, owner)
            )
            active_facts = [fact for fact in owner_facts if fact.status == "active"]
            all_edges = _build_edges_from_facts(
                active_facts, entities_by_id, categories_by_id, display_names_by_id
            )

            active_counts: dict[str, int] = {}
            latest_updated: dict[str, str] = {}
            for fact in owner_facts:
                ts = fact.updated_at.isoformat() if fact.updated_at else ""
                if ts and ts > latest_updated.get(fact.entity_id, ""):
                    latest_updated[fact.entity_id] = ts
                if fact.object_entity_id and ts and ts > latest_updated.get(fact.object_entity_id, ""):
                    latest_updated[fact.object_entity_id] = ts
            for fact in active_facts:
                active_counts[fact.entity_id] = active_counts.get(fact.entity_id, 0) + 1

            edge_counts: dict[str, int] = {}
            for edge in all_edges:
                edge_counts[edge.source_entity_id] = edge_counts.get(edge.source_entity_id, 0) + 1
                edge_counts[edge.target_entity_id] = edge_counts.get(edge.target_entity_id, 0) + 1

            category_counts = {cat.value: 0 for cat in WikiCategory}
            summaries: list[EntityWikiSummary] = []
            for entity_id, entity in entities_by_id.items():
                cat = categories_by_id[entity_id]
                category_counts[cat.value] += 1
                if category is not None and cat is not category:
                    continue
                display_name = display_names_by_id[entity_id]
                if needle:
                    fact_hit = any(
                        fact.entity_id == entity_id and needle in fact.value_text.casefold()
                        for fact in active_facts
                    )
                    if needle not in display_name.casefold() and not fact_hit:
                        continue
                entity_type_str = _entity_type_str(entity)
                summaries.append(
                    EntityWikiSummary(
                        entity_id=entity_id,
                        canonical_name=display_name,
                        entity_type=entity_type_str,
                        category=cat,
                        active_fact_count=active_counts.get(entity_id, 0),
                        edge_count=edge_counts.get(entity_id, 0),
                        updated_at=latest_updated.get(entity_id),
                    )
                )

            summaries.sort(key=lambda item: (item.category.value, item.canonical_name.casefold(), item.entity_id))
            return {
                "entities": [item.to_dict() for item in summaries[:bounded_limit]],
                "total": len(summaries),
                "category_counts": category_counts,
            }

    async def get_entity_page(
        self,
        operator: Any,
        entity_id: str,
        *,
        include_history: bool = True,
    ) -> dict[str, Any]:
        async with get_session() as db:
            owner = await _owner(db, operator)
            page = await _build_wiki_page_in_session(db, owner, entity_id, include_history=include_history)
            return page.to_dict()

    async def edit_entity_fact(
        self,
        operator: Any,
        entity_id: str,
        fact_id: str,
        *,
        value_text: str,
        expected_revision: int,
        request_id: str | None = None,
        object_entity_id: str | None = None,
        keep_object_entity: bool = True,
    ) -> dict[str, Any]:
        """Operator-reviewed correction of one active entity fact through canonical memory/facts.py."""
        async with get_session() as db:
            await _writer(db)
            owner = await _owner(db, operator)
            actor = operator.principal.principal_id

            existing = await db.get(MemoryFact, fact_id)
            if (
                existing is None
                or existing.owner_identity_id != owner
                or existing.entity_id != entity_id
            ):
                raise FactReviewError("fact_not_found", 404)
            if existing.status != "active":
                raise FactReviewError("fact_not_active", 409)
            if existing.revision != expected_revision:
                raise FactReviewError("fact_revision_conflict", 409)

            resolved_object_id = existing.object_entity_id if keep_object_entity else object_entity_id
            source_ref = (request_id or f"wiki-edit-{uuid.uuid4().hex}").strip()
            candidate = FactCandidate(
                entity_id=entity_id,
                predicate=existing.predicate,
                value_text=value_text,
                source_kind=FactSourceKind.OPERATOR.value,
                source_ref=source_ref,
                object_entity_id=resolved_object_id,
                extractor="entity_wiki",
                corrects_fact_id=fact_id,
            )
            proposal = await propose_fact_in_session(db, owner, actor, candidate)
            review = await apply_fact_review_in_session(
                db,
                owner,
                actor,
                proposal["proposal_ref"],
                action="accept",
                expected_revision=proposal["revision"],
                expected_preview_digest=proposal["preview_digest"],
            )
            sync_session = getattr(db, "sync_session", None)
            if sync_session is not None:
                sync_session.info["_fact_cascade_invalidate_snapshots"] = True
            page = await _build_wiki_page_in_session(db, owner, entity_id, include_history=True)
            return {
                "status": "updated",
                "superseded_fact_id": fact_id,
                "fact_id": review["record_ref"],
                "proposal_ref": proposal["proposal_ref"],
                "receipt_ref": review["receipt_ref"],
                "page": page.to_dict(),
            }

    async def forget_entity_fact(
        self,
        operator: Any,
        entity_id: str,
        fact_id: str,
        *,
        expected_revision: int | None = None,
        reason: str = "operator_forget",
    ) -> dict[str, Any]:
        """Operator-reviewed retraction of one active entity fact through canonical memory/facts.py."""
        async with get_session() as db:
            await _writer(db)
            owner = await _owner(db, operator)
            actor = operator.principal.principal_id
            result = await retract_fact_in_session(
                db,
                owner,
                actor,
                fact_id,
                entity_id=entity_id,
                expected_revision=expected_revision,
                reason=reason,
            )
            page = await _build_wiki_page_in_session(db, owner, entity_id, include_history=True)
            return {
                **result,
                "page": page.to_dict(),
            }

    async def get_entity_graph(
        self,
        operator: Any,
        *,
        category: WikiCategory | None = None,
        entity_id: str | None = None,
        query: str | None = None,
        limit: int = DEFAULT_GRAPH_NODE_LIMIT,
    ) -> dict[str, Any]:
        bounded_limit = max(1, min(int(limit), MAX_GRAPH_NODE_LIMIT))
        needle = _sanitize_inline(query).casefold() if query else ""
        async with get_session() as db:
            owner = await _owner(db, operator)
            entities_by_id, owner_facts, categories_by_id, display_names_by_id = (
                await _load_owner_entity_scope(db, owner)
            )
            if entity_id is not None and entity_id not in entities_by_id:
                raise FactReviewError("fact_entity_unavailable", 404)

            active_facts = [fact for fact in owner_facts if fact.status == "active"]
            edges = _build_edges_from_facts(
                active_facts, entities_by_id, categories_by_id, display_names_by_id
            )
            if entity_id is not None:
                edges = [
                    edge
                    for edge in edges
                    if edge.source_entity_id == entity_id or edge.target_entity_id == entity_id
                ]
            if category is not None:
                edges = [
                    edge
                    for edge in edges
                    if edge.source_category == category.value or edge.target_category == category.value
                ]

            if entity_id is not None:
                node_ids = {entity_id}
                for edge in edges:
                    node_ids.add(edge.source_entity_id)
                    node_ids.add(edge.target_entity_id)
            elif category is not None:
                node_ids = {
                    eid for eid, cat in categories_by_id.items() if cat is category
                }
                for edge in edges:
                    node_ids.add(edge.source_entity_id)
                    node_ids.add(edge.target_entity_id)
            else:
                node_ids = set(entities_by_id.keys())

            active_counts: dict[str, int] = {}
            fact_text_by_entity: dict[str, list[str]] = {}
            for fact in active_facts:
                active_counts[fact.entity_id] = active_counts.get(fact.entity_id, 0) + 1
                if needle:
                    fact_text_by_entity.setdefault(fact.entity_id, []).append(
                        f"{fact.predicate} {fact.value_text}".casefold()
                    )

            if needle:
                matched_ids: set[str] = set()
                for nid in node_ids:
                    if nid not in entities_by_id:
                        continue
                    if (
                        needle in display_names_by_id[nid].casefold()
                        or needle in nid.casefold()
                        or any(needle in text for text in fact_text_by_entity.get(nid, ()))
                    ):
                        matched_ids.add(nid)
                node_ids = matched_ids
                edges = [
                    edge
                    for edge in edges
                    if edge.source_entity_id in node_ids and edge.target_entity_id in node_ids
                ]

            all_nodes: list[dict[str, Any]] = []
            for nid in sorted(node_ids):
                entity = entities_by_id.get(nid)
                if entity is None:
                    continue
                entity_type_str = _entity_type_str(entity)
                all_nodes.append(
                    {
                        "entity_id": nid,
                        "canonical_name": display_names_by_id[nid],
                        "entity_type": entity_type_str,
                        "category": categories_by_id[nid].value,
                        "active_fact_count": active_counts.get(nid, 0),
                    }
                )
            all_nodes.sort(
                key=lambda item: (
                    str(item["category"]),
                    str(item["canonical_name"]).casefold(),
                    str(item["entity_id"]),
                )
            )
            category_counts = {cat.value: 0 for cat in WikiCategory}
            for cat in categories_by_id.values():
                category_counts[cat.value] = category_counts.get(cat.value, 0) + 1

            total_node_count = len(all_nodes)
            total_edge_count = len(edges)
            truncated = total_node_count > bounded_limit
            if truncated:
                nodes = all_nodes[:bounded_limit]
                included_ids = {str(node["entity_id"]) for node in nodes}
                edges = [
                    edge
                    for edge in edges
                    if edge.source_entity_id in included_ids and edge.target_entity_id in included_ids
                ]
            else:
                nodes = all_nodes

            return {
                "nodes": nodes,
                "edges": [edge.to_dict() for edge in edges],
                "category_counts": category_counts,
                "total_node_count": total_node_count,
                "total_edge_count": total_edge_count,
                "truncated": truncated,
            }


def get_entity_wiki_service() -> EntityWikiService:
    """Return a stateless EntityWikiService instance."""
    return EntityWikiService()

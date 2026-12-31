"""Deterministic daily and weekly Entity Wiki summary rollup archiving (#1313).

Generates owner-scoped Markdown summary rollups strictly from active canonical
``MemoryFact`` rows and owner-safe ``entity_wiki`` projections — never reading
shared ``MemoryEntity.canonical_name`` or ``canonical_key``.

Zero LLM inference, zero network access, and clock reads exclusively via
``src.utils.clock.get_clock()``.

Archived layout under the canonical workspace root:
``artifacts/entity-wiki/rollups/{owner_hash}/{daily,weekly}/{period_key}.md``
with ``dir_fd`` + ``O_NOFOLLOW`` traversal, ``0o700`` private directory checks,
``0o600`` atomic temp-file + rename writes, and SHA-256 ``content_digest``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from enum import StrEnum
import errno
import hashlib
import logging
import os
from pathlib import Path
import re
import secrets
import stat
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from config.settings import settings
from src.audit.runtime import log_scheduler_job_event
from src.db.engine import get_session
from src.db.fact_models import MemoryFact, MemoryFactSource
from src.db.models import OperatorIdentity
from src.memory.entity_wiki import (
    EntityGraphEdge,
    FactCitation,
    WikiCategory,
    _build_edges_from_facts,
    _entity_type_str,
    _escape_md_text,
    _load_owner_entity_scope,
    _md_code_span,
    _sanitize_inline,
)
from src.runtime_plugins.lifecycle import (
    LifecycleBlocked,
    assert_tick_fence,
    current_tick,
    fenced_step,
)
from src.utils.clock import get_clock
from src.workspace import canonical_workspace_root

logger = logging.getLogger(__name__)

ENTITY_WIKI_DAILY_ROLLUP_JOB_ID = "entity_wiki_daily_rollup"
ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID = "entity_wiki_weekly_rollup"

_MAX_ROLLUP_BYTES = 2 * 1024 * 1024  # 2 MiB hard read/write cap
_OWNER_HASH_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
_DAILY_KEY_RE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})$", re.ASCII)
_WEEKLY_KEY_RE = re.compile(r"^([0-9]{4})-W(0[1-9]|[1-4][0-9]|5[0-3])$", re.ASCII)
_HEADER_INT_RE = {
    "entity_count": re.compile(r"^- Entities: ([0-9]+)$", re.MULTILINE | re.ASCII),
    "active_fact_count": re.compile(r"^- Active Facts: ([0-9]+)$", re.MULTILINE | re.ASCII),
    "edge_count": re.compile(r"^- Relationships: ([0-9]+)$", re.MULTILINE | re.ASCII),
}
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_OPEN_FLAGS = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
_FILE_READ_FLAGS = os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC
_TMP_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC


class RollupPeriod(StrEnum):
    """Supported deterministic Entity Wiki rollup cadences."""

    DAILY = "daily"
    WEEKLY = "weekly"


class EntityWikiRollupError(ValueError):
    """Typed failure raised for unsafe storage, invalid period keys, or missing rollups."""

    def __init__(self, code: str, status_code: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class EntityWikiRollupSummary:
    """Metadata summary for one archived Entity Wiki rollup file."""

    period: RollupPeriod
    period_key: str
    relative_path: str
    content_digest: str
    entity_count: int
    active_fact_count: int
    edge_count: int
    size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period.value,
            "period_key": self.period_key,
            "relative_path": self.relative_path,
            "content_digest": self.content_digest,
            "entity_count": self.entity_count,
            "active_fact_count": self.active_fact_count,
            "edge_count": self.edge_count,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class EntityWikiRollup:
    """Full archived deterministic Entity Wiki rollup payload."""

    period: RollupPeriod
    period_key: str
    relative_path: str
    markdown: str
    content_digest: str
    entity_count: int
    active_fact_count: int
    edge_count: int
    size_bytes: int
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "period": self.period.value,
            "period_key": self.period_key,
            "relative_path": self.relative_path,
            "markdown": self.markdown,
            "content_digest": self.content_digest,
            "entity_count": self.entity_count,
            "active_fact_count": self.active_fact_count,
            "edge_count": self.edge_count,
            "size_bytes": self.size_bytes,
            "replayed": self.replayed,
        }


def owner_rollup_namespace(owner_identity_id: str) -> str:
    """Return the fixed 64-hex directory namespace for one operator identity."""
    clean = str(owner_identity_id or "").strip()
    if not clean:
        raise EntityWikiRollupError("rollup_owner_invalid", 400)
    return hashlib.sha256(f"seraph:entity-wiki-rollup:v1:{clean}".encode("utf-8")).hexdigest()


def current_period_key(period: RollupPeriod, now: datetime | None = None) -> str:
    """Compute the UTC rollup key via the clock seam (``YYYY-MM-DD`` or ``YYYY-Www``)."""
    instant = now if now is not None else get_clock().now(timezone.utc)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    utc_dt = instant.astimezone(timezone.utc)
    if period is RollupPeriod.DAILY:
        return utc_dt.strftime("%Y-%m-%d")
    if period is RollupPeriod.WEEKLY:
        iso = utc_dt.isocalendar()
        return f"{iso.year:04d}-W{iso.week:02d}"
    raise EntityWikiRollupError("rollup_period_invalid", 422)


def validate_period_key(period: RollupPeriod, period_key: str) -> str:
    """Strictly validate a daily or ISO-week period key (no traversal or extra chars)."""
    candidate = str(period_key or "").strip()
    if period is RollupPeriod.DAILY:
        match = _DAILY_KEY_RE.fullmatch(candidate)
        if not match:
            raise EntityWikiRollupError("rollup_period_key_invalid", 422)
        try:
            date.fromisoformat(candidate)
        except ValueError as exc:
            raise EntityWikiRollupError("rollup_period_key_invalid", 422) from exc
        return candidate
    if period is RollupPeriod.WEEKLY:
        match = _WEEKLY_KEY_RE.fullmatch(candidate)
        if not match:
            raise EntityWikiRollupError("rollup_period_key_invalid", 422)
        year = int(match.group(1))
        week = int(match.group(2))
        try:
            date.fromisocalendar(year, week, 1)
        except ValueError as exc:
            raise EntityWikiRollupError("rollup_period_key_invalid", 422) from exc
        return candidate
    raise EntityWikiRollupError("rollup_period_invalid", 422)


def _validate_filename(period: RollupPeriod, filename: str) -> str | None:
    if not filename.endswith(".md") or "/" in filename or "\\" in filename or "\x00" in filename:
        return None
    stem = filename[:-3]
    try:
        return validate_period_key(period, stem)
    except EntityWikiRollupError:
        return None


def _relative_rollup_path(owner_hash: str, period: RollupPeriod, period_key: str) -> str:
    if not _OWNER_HASH_RE.fullmatch(owner_hash):
        raise EntityWikiRollupError("rollup_owner_invalid", 400)
    safe_key = validate_period_key(period, period_key)
    return f"artifacts/entity-wiki/rollups/{owner_hash}/{period.value}/{safe_key}.md"


def _verify_private_dir(fd: int, *, require_private: bool) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise EntityWikiRollupError("rollup_storage_unsafe", 500)
    getuid = getattr(os, "getuid", None)
    if getuid is not None and st.st_uid != getuid():
        raise EntityWikiRollupError("rollup_storage_unsafe", 500)
    if require_private and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise EntityWikiRollupError("rollup_storage_unsafe", 500)


def _open_or_create_subdir_fd(
    parent_fd: int,
    segment: str,
    *,
    create: bool,
    mode: int,
    require_private: bool,
) -> int | None:
    if not segment or segment in {".", ".."} or "/" in segment or "\\" in segment or "\x00" in segment:
        raise EntityWikiRollupError("rollup_storage_unsafe", 500)
    if create:
        try:
            os.mkdir(segment, mode, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc
    try:
        child_fd = os.open(segment, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            return None
        raise EntityWikiRollupError("rollup_storage_unsafe", 500)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc
        raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc
    try:
        _verify_private_dir(child_fd, require_private=require_private)
    except Exception:
        os.close(child_fd)
        raise
    return child_fd


def _open_owner_period_dir_fd(
    owner_hash: str,
    period: RollupPeriod,
    *,
    create: bool,
    workspace_dir: str | Path | None = None,
) -> int | None:
    if not _OWNER_HASH_RE.fullmatch(owner_hash):
        raise EntityWikiRollupError("rollup_owner_invalid", 400)
    workspace_root = canonical_workspace_root(
        workspace_dir if workspace_dir is not None else settings.workspace_dir
    )
    if create:
        try:
            workspace_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc
    try:
        cur_fd = os.open(workspace_root, _DIR_OPEN_FLAGS)
    except FileNotFoundError:
        if not create:
            return None
        raise EntityWikiRollupError("rollup_storage_unsafe", 500)
    except OSError as exc:
        raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc

    # ``artifacts/`` may already exist with 0o755 (matching local_drafts.py);
    # every rollup-owned directory below it MUST be strictly 0o700.
    segments: tuple[tuple[str, int, bool], ...] = (
        ("artifacts", 0o755, False),
        ("entity-wiki", 0o700, True),
        ("rollups", 0o700, True),
        (owner_hash, 0o700, True),
        (period.value, 0o700, True),
    )
    for segment, mode, require_private in segments:
        try:
            next_fd = _open_or_create_subdir_fd(
                cur_fd,
                segment,
                create=create,
                mode=mode,
                require_private=require_private,
            )
        finally:
            os.close(cur_fd)
        if next_fd is None:
            return None
        cur_fd = next_fd
    return cur_fd


def _read_regular_file_fd(dir_fd: int, filename: str) -> bytes | None:
    try:
        file_fd = os.open(filename, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
            raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc
        raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc
    try:
        before = os.fstat(file_fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_size > _MAX_ROLLUP_BYTES
            or (hasattr(os, "getuid") and before.st_uid != os.getuid())
            or (stat.S_IMODE(before.st_mode) & 0o077 != 0)
        ):
            raise EntityWikiRollupError("rollup_storage_unsafe", 500)
        chunks: list[bytes] = []
        total = 0
        while total <= _MAX_ROLLUP_BYTES:
            chunk = os.read(file_fd, min(8192, _MAX_ROLLUP_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > _MAX_ROLLUP_BYTES:
            raise EntityWikiRollupError("rollup_too_large", 413)
        after = os.fstat(file_fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise EntityWikiRollupError("rollup_storage_unsafe", 500)
        return b"".join(chunks)
    finally:
        os.close(file_fd)


def _write_rollup_atomic_fd(dir_fd: int, filename: str, encoded: bytes) -> bool:
    """Write ``encoded`` atomically via ``O_NOFOLLOW`` + temp rename.

    Returns ``True`` when the existing file already matched byte-for-byte
    (idempotent replay), ``False`` when newly written or updated.
    """
    if len(encoded) > _MAX_ROLLUP_BYTES:
        raise EntityWikiRollupError("rollup_too_large", 413)

    existing = _read_regular_file_fd(dir_fd, filename)
    if existing is not None and existing == encoded:
        return True

    tmp_name = f".{filename}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    try:
        fd = os.open(tmp_name, _TMP_WRITE_FLAGS, 0o600, dir_fd=dir_fd)
    except OSError as exc:
        raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc

    replaced = False
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            chunk = os.write(fd, view[written:])
            if chunk <= 0:
                raise OSError("short write")
            written += chunk
        os.fsync(fd)
        tmp_fd, fd = fd, -1
        os.close(tmp_fd)
        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        os.fsync(dir_fd)
    except OSError as exc:
        raise EntityWikiRollupError("rollup_storage_unsafe", 500) from exc
    finally:
        if fd >= 0:
            os.close(fd)
        if not replaced:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
    return False


def _parse_header_counts(markdown: str) -> tuple[int, int, int]:
    values: dict[str, int] = {}
    for field, pattern in _HEADER_INT_RE.items():
        match = pattern.search(markdown)
        values[field] = int(match.group(1)) if match else 0
    return values["entity_count"], values["active_fact_count"], values["edge_count"]


@dataclass(frozen=True)
class _RollupEntityRecord:
    entity_id: str
    display_name: str
    entity_type: str
    category: WikiCategory
    facts: tuple[tuple[MemoryFact, tuple[FactCitation, ...]], ...]


def render_entity_wiki_rollup(
    *,
    period: RollupPeriod,
    period_key: str,
    entities: Sequence[_RollupEntityRecord],
    edges: Sequence[EntityGraphEdge],
) -> tuple[str, int, int, int]:
    """Deterministically render an Entity Wiki summary rollup as Markdown."""
    safe_key = validate_period_key(period, period_key)
    label = "Daily" if period is RollupPeriod.DAILY else "Weekly"

    sorted_entities = sorted(
        entities,
        key=lambda item: (item.category.value, item.display_name.casefold(), item.entity_id),
    )
    sorted_edges = sorted(
        edges,
        key=lambda edge: (edge.predicate, edge.source_entity_id, edge.target_entity_id),
    )
    category_counts = {cat: 0 for cat in WikiCategory}
    by_category: dict[WikiCategory, list[_RollupEntityRecord]] = {cat: [] for cat in WikiCategory}
    active_fact_count = 0
    for item in sorted_entities:
        category_counts[item.category] += 1
        by_category[item.category].append(item)
        active_fact_count += len(item.facts)

    entity_count = len(sorted_entities)
    edge_count = len(sorted_edges)

    lines: list[str] = [
        f"# Entity Wiki {label} Rollup: {safe_key}",
        "",
        f"- Period: {period.value}",
        f"- Period Key: {_md_code_span(safe_key)}",
        f"- Entities: {entity_count}",
        f"- Active Facts: {active_fact_count}",
        f"- Relationships: {edge_count}",
        "",
        "## Category Counts",
        "",
    ]
    for cat in WikiCategory:
        lines.append(f"- {cat.value}: {category_counts[cat]}")
    lines.extend(["", "## Entities", ""])

    if not sorted_entities:
        lines.append("_No active verified facts recorded._")
        lines.append("")
    else:
        for cat in WikiCategory:
            members = by_category[cat]
            if not members:
                continue
            lines.append(f"### {cat.value}")
            lines.append("")
            for item in members:
                safe_name = _escape_md_text(item.display_name) or _escape_md_text(item.entity_id)
                lines.append(
                    f"#### {safe_name} ({_md_code_span(item.entity_id)})"
                )
                lines.append(f"- Type: {_md_code_span(item.entity_type)}")
                lines.append(f"- Active facts: {len(item.facts)}")
                sorted_facts = sorted(
                    item.facts,
                    key=lambda pair: (
                        pair[0].predicate,
                        _sanitize_inline(pair[0].value_text).casefold(),
                        pair[0].fact_id,
                    ),
                )
                if not sorted_facts:
                    lines.append("- _Referenced by active relationship._")
                for fact, citations in sorted_facts:
                    safe_val = _escape_md_text(fact.value_text)
                    sorted_citations = sorted(
                        citations,
                        key=lambda cit: (cit.source_kind, cit.source_id, cit.excerpt or ""),
                    )
                    if sorted_citations:
                        cit_parts = [
                            (
                                f"[source: {_md_code_span(cit.source_kind)} / {_md_code_span(cit.source_id)} "
                                f'| excerpt: "{_escape_md_text(cit.excerpt)}"]'
                                if cit.excerpt
                                else (
                                    f"[source: {_md_code_span(cit.source_kind)} / {_md_code_span(cit.source_id)} "
                                    "| excerpt: (operator statement)]"
                                )
                            )
                            for cit in sorted_citations
                        ]
                        citation_block = " ".join(cit_parts)
                    else:
                        citation_block = "[source: `unattributed` / `none` | excerpt: (no active citation)]"
                    lines.append(
                        f"- {_md_code_span(fact.predicate)}: {safe_val} — {citation_block} (rev {fact.revision})"
                    )
                lines.append("")

    lines.append("## Relationships")
    lines.append("")
    if not sorted_edges:
        lines.append("_No active entity relationships._")
    else:
        for edge in sorted_edges:
            src_label = _escape_md_text(edge.source_entity_name) or _escape_md_text(edge.source_entity_id)
            dst_label = _escape_md_text(edge.target_entity_name) or _escape_md_text(edge.target_entity_id)
            fact_refs = ", ".join(_md_code_span(fid) for fid in sorted(edge.fact_ids))
            lines.append(
                f"- {src_label} ({_md_code_span(edge.source_entity_id)}) --[{_escape_md_text(edge.predicate)}]--> "
                f"{dst_label} ({_md_code_span(edge.target_entity_id)}) "
                f"(evidence: {edge.evidence_count}; facts: {fact_refs})"
            )

    markdown = "\n".join(lines).rstrip() + "\n"
    return markdown, entity_count, active_fact_count, edge_count


async def _build_owner_rollup_markdown(
    db: AsyncSession,
    owner_identity_id: str,
    period: RollupPeriod,
    period_key: str,
) -> tuple[str, int, int, int]:
    """Load active canonical facts via owner-safe projections (no canonical_name read)."""
    entities_by_id, owner_facts, categories_by_id, display_names_by_id = (
        await _load_owner_entity_scope(db, owner_identity_id)
    )
    active_facts = [fact for fact in owner_facts if fact.status == "active"]

    active_entity_ids: set[str] = set()
    active_facts_by_entity: dict[str, list[MemoryFact]] = {}
    for fact in active_facts:
        if fact.entity_id in entities_by_id:
            active_entity_ids.add(fact.entity_id)
            active_facts_by_entity.setdefault(fact.entity_id, []).append(fact)
        if fact.object_entity_id and fact.object_entity_id in entities_by_id:
            active_entity_ids.add(fact.object_entity_id)

    relevant_fact_ids = [fact.fact_id for fact in active_facts]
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

    active_entities_by_id = {eid: entities_by_id[eid] for eid in active_entity_ids}
    edges = _build_edges_from_facts(
        active_facts,
        active_entities_by_id,
        categories_by_id,
        display_names_by_id,
    )

    records: list[_RollupEntityRecord] = []
    for eid in sorted(active_entity_ids):
        entity = active_entities_by_id[eid]
        fact_pairs = tuple(
            (fact, tuple(citations_by_fact.get(fact.fact_id, ())))
            for fact in active_facts_by_entity.get(eid, ())
        )
        records.append(
            _RollupEntityRecord(
                entity_id=eid,
                display_name=display_names_by_id[eid],
                entity_type=_entity_type_str(entity),
                category=categories_by_id[eid],
                facts=fact_pairs,
            )
        )

    return render_entity_wiki_rollup(
        period=period,
        period_key=period_key,
        entities=records,
        edges=edges,
    )


def _write_owner_rollup_file(
    owner_hash: str,
    period: RollupPeriod,
    filename: str,
    encoded: bytes,
    *,
    workspace_dir: str | Path | None = None,
) -> bool:
    period_fd = _open_owner_period_dir_fd(
        owner_hash,
        period,
        create=True,
        workspace_dir=workspace_dir,
    )
    if period_fd is None:
        raise EntityWikiRollupError("rollup_storage_unsafe", 500)
    try:
        return _write_rollup_atomic_fd(period_fd, filename, encoded)
    finally:
        os.close(period_fd)


async def generate_entity_wiki_rollup(
    owner_identity_id: str,
    period: RollupPeriod,
    *,
    period_key: str | None = None,
    workspace_dir: str | Path | None = None,
) -> EntityWikiRollup:
    """Generate and atomically archive one deterministic Entity Wiki rollup for an owner."""
    if not isinstance(period, RollupPeriod):
        raise EntityWikiRollupError("rollup_period_invalid", 422)
    owner_hash = owner_rollup_namespace(owner_identity_id)
    resolved_key = (
        validate_period_key(period, period_key)
        if period_key is not None
        else current_period_key(period)
    )
    rel_path = _relative_rollup_path(owner_hash, period, resolved_key)

    async with get_session() as db:
        markdown, entity_count, active_fact_count, edge_count = (
            await _build_owner_rollup_markdown(db, owner_identity_id, period, resolved_key)
        )

    encoded = markdown.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()

    if current_tick() is not None:
        async with get_session() as fence_db:
            await assert_tick_fence(fence_db)

    replayed = await asyncio.to_thread(
        _write_owner_rollup_file,
        owner_hash,
        period,
        f"{resolved_key}.md",
        encoded,
        workspace_dir=workspace_dir,
    )

    return EntityWikiRollup(
        period=period,
        period_key=resolved_key,
        relative_path=rel_path,
        markdown=markdown,
        content_digest=digest,
        entity_count=entity_count,
        active_fact_count=active_fact_count,
        edge_count=edge_count,
        size_bytes=len(encoded),
        replayed=replayed,
    )


def list_entity_wiki_rollups(
    owner_identity_id: str,
    period: RollupPeriod | None = None,
    *,
    limit: int = 100,
    workspace_dir: str | Path | None = None,
) -> list[EntityWikiRollupSummary]:
    """List up to ``limit`` most-recent archived Entity Wiki rollups for ``owner_identity_id``."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise EntityWikiRollupError("rollup_limit_invalid", 422)
    owner_hash = owner_rollup_namespace(owner_identity_id)
    periods: tuple[RollupPeriod, ...]
    if period is None:
        periods = (RollupPeriod.DAILY, RollupPeriod.WEEKLY)
    elif isinstance(period, RollupPeriod):
        periods = (period,)
    else:
        raise EntityWikiRollupError("rollup_period_invalid", 422)

    candidates: list[tuple[RollupPeriod, str, str]] = []
    for item_period in periods:
        period_fd = _open_owner_period_dir_fd(
            owner_hash,
            item_period,
            create=False,
            workspace_dir=workspace_dir,
        )
        if period_fd is None:
            continue
        try:
            for entry in os.listdir(period_fd):
                period_key = _validate_filename(item_period, entry)
                if period_key is not None:
                    candidates.append((item_period, period_key, entry))
        finally:
            os.close(period_fd)

    candidates.sort(key=lambda item: (item[0].value, item[1]), reverse=True)
    selected = candidates[:limit]

    grouped: dict[RollupPeriod, list[tuple[str, str]]] = {}
    for item_period, period_key, entry in selected:
        grouped.setdefault(item_period, []).append((period_key, entry))

    summaries: list[EntityWikiRollupSummary] = []
    for item_period, items in grouped.items():
        period_fd = _open_owner_period_dir_fd(
            owner_hash,
            item_period,
            create=False,
            workspace_dir=workspace_dir,
        )
        if period_fd is None:
            continue
        try:
            for period_key, entry in items:
                raw = _read_regular_file_fd(period_fd, entry)
                if raw is None:
                    continue
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise EntityWikiRollupError("rollup_content_corrupt", 500) from exc
                entity_count, active_fact_count, edge_count = _parse_header_counts(text)
                summaries.append(
                    EntityWikiRollupSummary(
                        period=item_period,
                        period_key=period_key,
                        relative_path=_relative_rollup_path(owner_hash, item_period, period_key),
                        content_digest=hashlib.sha256(raw).hexdigest(),
                        entity_count=entity_count,
                        active_fact_count=active_fact_count,
                        edge_count=edge_count,
                        size_bytes=len(raw),
                    )
                )
        finally:
            os.close(period_fd)

    summaries.sort(key=lambda item: (item.period.value, item.period_key), reverse=True)
    return summaries


def read_entity_wiki_rollup(
    owner_identity_id: str,
    period: RollupPeriod,
    period_key: str,
    *,
    workspace_dir: str | Path | None = None,
) -> EntityWikiRollup:
    """Read one archived Entity Wiki rollup strictly for ``owner_identity_id``."""
    if not isinstance(period, RollupPeriod):
        raise EntityWikiRollupError("rollup_period_invalid", 422)
    owner_hash = owner_rollup_namespace(owner_identity_id)
    safe_key = validate_period_key(period, period_key)
    period_fd = _open_owner_period_dir_fd(
        owner_hash,
        period,
        create=False,
        workspace_dir=workspace_dir,
    )
    if period_fd is None:
        raise EntityWikiRollupError("rollup_not_found", 404)
    try:
        raw = _read_regular_file_fd(period_fd, f"{safe_key}.md")
    finally:
        os.close(period_fd)
    if raw is None:
        raise EntityWikiRollupError("rollup_not_found", 404)
    try:
        markdown = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EntityWikiRollupError("rollup_content_corrupt", 500) from exc
    entity_count, active_fact_count, edge_count = _parse_header_counts(markdown)
    return EntityWikiRollup(
        period=period,
        period_key=safe_key,
        relative_path=_relative_rollup_path(owner_hash, period, safe_key),
        markdown=markdown,
        content_digest=hashlib.sha256(raw).hexdigest(),
        entity_count=entity_count,
        active_fact_count=active_fact_count,
        edge_count=edge_count,
        size_bytes=len(raw),
        replayed=True,
    )


async def run_scheduled_entity_wiki_rollups(
    period: RollupPeriod,
    *,
    period_key: str | None = None,
    workspace_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Generate deterministic rollups for every active ``OperatorIdentity`` (zero inference)."""
    if not isinstance(period, RollupPeriod):
        raise EntityWikiRollupError("rollup_period_invalid", 422)
    job_name = (
        ENTITY_WIKI_DAILY_ROLLUP_JOB_ID
        if period is RollupPeriod.DAILY
        else ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID
    )
    started_at = get_clock().perf_counter()
    resolved_key = (
        validate_period_key(period, period_key)
        if period_key is not None
        else current_period_key(period)
    )
    generated_count = 0
    replayed_count = 0
    failed_count = 0

    try:
        if current_tick() is not None:
            async with get_session() as fence_db:
                await assert_tick_fence(fence_db)

        async with get_session() as db:
            owner_ids = list(
                (
                    await db.scalars(
                        select(col(OperatorIdentity.id))
                        .where(col(OperatorIdentity.revoked_at).is_(None))
                        .order_by(col(OperatorIdentity.id))
                    )
                ).all()
            )

        for owner_id in owner_ids:
            try:
                if current_tick() is not None:
                    async with get_session() as fence_db:
                        await assert_tick_fence(fence_db)
                with fenced_step():
                    rollup = await generate_entity_wiki_rollup(
                        owner_id,
                        period,
                        period_key=resolved_key,
                        workspace_dir=workspace_dir,
                    )
                if rollup.replayed:
                    replayed_count += 1
                else:
                    generated_count += 1
            except LifecycleBlocked:
                raise
            except Exception:
                failed_count += 1
                logger.exception(
                    "%s failed for one owner namespace",
                    job_name,
                )

        summary: dict[str, Any] = {
            "period": period.value,
            "period_key": resolved_key,
            "owner_count": len(owner_ids),
            "generated_count": generated_count,
            "replayed_count": replayed_count,
            "failed_count": failed_count,
            "allow_model_inference": False,
            "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
        }
        await log_scheduler_job_event(
            job_name=job_name,
            outcome="succeeded" if failed_count == 0 else "failed",
            details=summary,
        )
        return summary
    except LifecycleBlocked as exc:
        await log_scheduler_job_event(
            job_name=job_name,
            outcome="blocked",
            details={
                "period": period.value,
                "period_key": resolved_key,
                "reason": exc.reason_code,
                "allow_model_inference": False,
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
            },
        )
        raise


async def run_entity_wiki_daily_rollup() -> dict[str, Any]:
    """Scheduled entry point for the daily Entity Wiki summary rollup job."""
    return await run_scheduled_entity_wiki_rollups(RollupPeriod.DAILY)


async def run_entity_wiki_weekly_rollup() -> dict[str, Any]:
    """Scheduled entry point for the weekly Entity Wiki summary rollup job."""
    return await run_scheduled_entity_wiki_rollups(RollupPeriod.WEEKLY)


__all__ = [
    "ENTITY_WIKI_DAILY_ROLLUP_JOB_ID",
    "ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID",
    "EntityWikiRollup",
    "EntityWikiRollupError",
    "EntityWikiRollupSummary",
    "RollupPeriod",
    "current_period_key",
    "generate_entity_wiki_rollup",
    "list_entity_wiki_rollups",
    "owner_rollup_namespace",
    "read_entity_wiki_rollup",
    "render_entity_wiki_rollup",
    "run_entity_wiki_daily_rollup",
    "run_entity_wiki_weekly_rollup",
    "run_scheduled_entity_wiki_rollups",
    "validate_period_key",
]

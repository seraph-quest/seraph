from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json

from sqlalchemy.exc import OperationalError, SQLAlchemyError

from src.db.engine import is_database_locked
from src.db.models import MemoryKind, MemorySnapshot, MemorySnapshotKind
from src.memory.repository import memory_repository
from src.memory.soul import read_soul


@dataclass(frozen=True)
class ChatPrefixSnapshotBudgets:
    """Bounded budgets for the prompt-cache-stable chat guardian prefix."""

    limit_per_kind: int = 4
    procedural_limit: int = 8
    max_chars: int = 6000

    def __getitem__(self, key: str) -> int:
        if key in ("limit_per_kind", "procedural_limit", "max_chars"):
            return int(getattr(self, key))
        raise KeyError(key)


CHAT_PREFIX_SNAPSHOT_BUDGETS = ChatPrefixSnapshotBudgets()


@dataclass(frozen=True)
class ChatGuardianPrefix:
    """Byte-stable, tombstone-bound guardian prefix for prompt-cache reuse."""

    content: str
    source_hash: str
    tombstone_revision: str


_CHAT_PREFIX_CACHE_KEY_PREFIX = "chat_prefix:"
_SESSION_BOUNDED_SNAPSHOT_CACHE: dict[str, tuple[str, str]] = {}
# A chat turn waits at most this long to persist the snapshot cache (#1074).
_SNAPSHOT_SAVE_WAIT_MS = 250


def _extract_soul_section_lines(soul_context: str, section: str, *, limit: int) -> tuple[str, ...]:
    header = f"## {section}".lower()
    lines = soul_context.splitlines()
    in_section = False
    extracted: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if line.lower().startswith("## "):
            if line.lower() == header:
                in_section = True
                continue
            if in_section:
                break
        if not in_section or not line or line.startswith("("):
            continue
        if line.startswith("- "):
            extracted.append(line[2:].strip())
        else:
            extracted.append(line)
        if len(extracted) >= limit:
            break
    return tuple(extracted)


def _dedupe_preserve(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        normalized = " ".join(item.strip().split())
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return tuple(ordered)


def _memory_snapshot_text(memory) -> str:
    if memory.kind == MemoryKind.procedural:
        return (memory.content or memory.summary or "").strip()
    return (memory.summary or memory.content or "").strip()


async def _reconcile_snapshot_memory() -> tuple[bool, dict[str, object]]:
    try:
        receipt = await memory_repository.reconcile_memory_tombstones()
    except SQLAlchemyError:
        return False, {"status": "degraded_no_learning"}
    return receipt.get("status") == "ready", receipt


async def _snapshot_tombstone_revision() -> str | None:
    try:
        return await memory_repository.get_memory_tombstone_revision()
    except SQLAlchemyError:
        return None


def _empty_snapshot() -> MemorySnapshot:
    return MemorySnapshot(
        kind=MemorySnapshotKind.bounded_guardian_context,
        content="",
        source_hash=None,
    )


async def render_bounded_guardian_snapshot(
    *,
    soul_context: str | None = None,
) -> tuple[str, str]:
    memory_read_ready, _receipt = await _reconcile_snapshot_memory()
    if not memory_read_ready:
        return "", hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest()

    revision_before = await _snapshot_tombstone_revision()
    if revision_before is None:
        return "", hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest()

    resolved_soul = soul_context if isinstance(soul_context, str) else read_soul()
    try:
        grouped = await memory_repository.list_memories_by_kinds(
            kinds=(
                MemoryKind.goal,
                MemoryKind.commitment,
                MemoryKind.preference,
                MemoryKind.communication_preference,
                MemoryKind.project,
                MemoryKind.collaborator,
                MemoryKind.obligation,
                MemoryKind.routine,
            ),
            limit_per_kind=2,
            for_model_context=True,
        )
        procedural_memories = await memory_repository.list_memories(
            kind=MemoryKind.procedural,
            limit=4,
            for_model_context=True,
        )
    except SQLAlchemyError:
        return "", hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest()

    revision_after = await _snapshot_tombstone_revision()
    if revision_after is None or revision_after != revision_before:
        return "", hashlib.sha256(b"guardian_snapshot_memory_changed").hexdigest()

    identity_bits = _extract_soul_section_lines(resolved_soul, "Identity", limit=3)
    goal_bits = _dedupe_preserve(
        list(_extract_soul_section_lines(resolved_soul, "Goals", limit=3))
        + [
            _memory_snapshot_text(memory)
            for kind in ("goal", "commitment")
            for memory in grouped.get(kind, [])
        ]
    )
    preference_bits = _dedupe_preserve(
        list(_extract_soul_section_lines(resolved_soul, "Personality Notes", limit=2))
        + [
            _memory_snapshot_text(memory)
            for kind in ("preference", "communication_preference")
            for memory in grouped.get(kind, [])
        ]
    )
    procedural_bits = _dedupe_preserve(
        [_memory_snapshot_text(memory) for memory in procedural_memories]
    )
    project_bits = _dedupe_preserve(
        [_memory_snapshot_text(memory) for memory in grouped.get("project", [])]
    )
    collaborator_bits = _dedupe_preserve(
        [_memory_snapshot_text(memory) for memory in grouped.get("collaborator", [])]
    )
    cadence_bits = _dedupe_preserve(
        [
            _memory_snapshot_text(memory)
            for kind in ("obligation", "routine")
            for memory in grouped.get(kind, [])
        ]
    )

    lines: list[str] = []
    if identity_bits:
        lines.append(f"- Identity: {' | '.join(identity_bits)}")
    if goal_bits:
        lines.append(f"- Goal memory: {' | '.join(goal_bits)}")
    if preference_bits:
        lines.append(f"- Preferences: {' | '.join(preference_bits)}")
    if procedural_bits:
        lines.append(f"- Delivery guidance: {' | '.join(procedural_bits)}")
    if project_bits:
        lines.append(f"- Active projects: {' | '.join(project_bits)}")
    if collaborator_bits:
        lines.append(f"- Collaborators: {' | '.join(collaborator_bits)}")
    if cadence_bits:
        lines.append(f"- Routines and obligations: {' | '.join(cadence_bits)}")

    payload = {
        "identity": list(identity_bits),
        "goal_memory": list(goal_bits),
        "preferences": list(preference_bits),
        "delivery_guidance": list(procedural_bits),
        "active_projects": list(project_bits),
        "collaborators": list(collaborator_bits),
        "routines_and_obligations": list(cadence_bits),
    }
    content = "\n".join(lines[:7])
    source_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return content, source_hash


async def refresh_bounded_guardian_snapshot(
    *,
    soul_context: str | None = None,
):
    try:
        content, source_hash = await render_bounded_guardian_snapshot(soul_context=soul_context)
        revision = await _snapshot_tombstone_revision()
        if revision is None:
            return _empty_snapshot()
        current = await memory_repository.get_snapshot(MemorySnapshotKind.bounded_guardian_context)
        if current is not None and current.source_hash == source_hash and current.content == content:
            return current
        return await memory_repository.save_snapshot(
            kind=MemorySnapshotKind.bounded_guardian_context,
            content=content,
            source_hash=source_hash,
            canonical_tombstone_revision=revision,
        )
    except (SQLAlchemyError, RuntimeError):
        return _empty_snapshot()


async def get_or_create_bounded_guardian_snapshot(
    *,
    soul_context: str | None = None,
    session_id: str | None = None,
) -> str:
    memory_read_ready, receipt = await _reconcile_snapshot_memory()
    if not memory_read_ready:
        if session_id is not None:
            _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(session_id, None)
        return ""
    if int(receipt.get("reapplied_count") or 0) > 0:
        _SESSION_BOUNDED_SNAPSHOT_CACHE.clear()

    if session_id is not None:
        cached = _SESSION_BOUNDED_SNAPSHOT_CACHE.get(session_id)
        if cached is not None:
            cached_content, cached_revision = cached
            current_revision = await _snapshot_tombstone_revision()
            if current_revision is None:
                _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(session_id, None)
                return ""
            if cached_revision == current_revision and cached_content.strip():
                return cached_content
            _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(session_id, None)

    try:
        # Pin the tombstone revision before rendering: a forget committing
        # during the render must invalidate this content, not be masked by a
        # revision read afterwards.
        revision = await _snapshot_tombstone_revision()
        if revision is None:
            return ""
        content, source_hash = await render_bounded_guardian_snapshot(soul_context=soul_context)
        current = await memory_repository.get_snapshot(MemorySnapshotKind.bounded_guardian_context)
        if current is None or current.source_hash != source_hash or current.content != content:
            try:
                current = await memory_repository.save_snapshot(
                    kind=MemorySnapshotKind.bounded_guardian_context,
                    content=content,
                    source_hash=source_hash,
                    canonical_tombstone_revision=revision,
                    lock_wait_ms=_SNAPSHOT_SAVE_WAIT_MS,
                )
            except OperationalError as exc:
                if not is_database_locked(exc):
                    raise
                # The persisted snapshot is only a cache. Serve the rendered
                # content only if no forget has committed since it was pinned;
                # the writer holding the lock may be that forget (#1074).
                if await _snapshot_tombstone_revision() != revision:
                    return ""
                return content
    except (SQLAlchemyError, RuntimeError):
        if session_id is not None:
            _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(session_id, None)
        return ""
    if session_id is not None and current.content.strip():
        _SESSION_BOUNDED_SNAPSHOT_CACHE[session_id] = (
            current.content,
            str(current.canonical_tombstone_revision or revision),
        )
        return current.content
    if current is not None and current.content.strip():
        return current.content
    snapshot = await refresh_bounded_guardian_snapshot(soul_context=soul_context)
    if session_id is not None and snapshot.content.strip():
        snapshot_revision = snapshot.canonical_tombstone_revision
        if snapshot_revision is not None:
            _SESSION_BOUNDED_SNAPSHOT_CACHE[session_id] = (
                snapshot.content,
                snapshot_revision,
            )
    return snapshot.content


def _reset_bounded_guardian_snapshot_cache() -> None:
    _SESSION_BOUNDED_SNAPSHOT_CACHE.clear()


def _chat_prefix_cache_key(session_id: str) -> str:
    return f"{_CHAT_PREFIX_CACHE_KEY_PREFIX}{session_id}"


def _pack_chat_prefix_meta(revision: str, source_hash: str, soul_hash: str) -> str:
    return json.dumps(
        {"r": revision, "s": source_hash, "u": soul_hash},
        separators=(",", ":"),
        ensure_ascii=True,
    )


def _unpack_chat_prefix_meta(raw: str) -> tuple[str, str, str] | None:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    revision = parsed.get("r")
    source_hash = parsed.get("s")
    soul_hash = parsed.get("u")
    if not (
        isinstance(revision, str)
        and isinstance(source_hash, str)
        and isinstance(soul_hash, str)
    ):
        return None
    return revision, source_hash, soul_hash


def _sorted_dedupe(items: list[str]) -> tuple[str, ...]:
    unique = _dedupe_preserve(items)
    return tuple(sorted(unique, key=lambda item: (item.casefold(), item)))


def _truncate_prefix_chars(content: str, max_chars: int) -> str:
    if len(content) <= max_chars:
        return content
    return content[:max_chars].rstrip()


async def _load_owner_top_facts_slice(
    *,
    owner_identity_id: str | None = None,
    limit: int = 6,
) -> tuple[str, ...]:
    """Load a compact, deterministically sorted owner-scoped fact slice (no shared canonical_name)."""
    from sqlmodel import col, select

    from src.db.engine import get_session
    from src.db.fact_models import MemoryFact
    from src.db.models import MemoryEntity
    from src.memory.entity_wiki import _owner_entity_display_name
    from src.memory.hybrid_retrieval import _resolve_owner_identity_id

    try:
        async with get_session() as db:
            resolved_owner_id = await _resolve_owner_identity_id(db, owner_identity_id)
            if not resolved_owner_id:
                return ()
            rows = (
                await db.execute(
                    select(MemoryFact, MemoryEntity)
                    .join(MemoryEntity, col(MemoryFact.entity_id) == col(MemoryEntity.id))
                    .where(col(MemoryFact.owner_identity_id) == resolved_owner_id)
                    .where(col(MemoryFact.status) == "active")
                    .order_by(
                        col(MemoryFact.predicate).asc(),
                        col(MemoryFact.value_text).asc(),
                        col(MemoryFact.fact_id).asc(),
                    )
                    .limit(max(1, min(int(limit), 12)))
                )
            ).all()
    except SQLAlchemyError:
        return ()

    rendered: list[str] = []
    for fact, entity in rows:
        label = _owner_entity_display_name(entity, ())
        value = " ".join(str(fact.value_text or "").strip().split())[:120]
        predicate = " ".join(str(fact.predicate or "").strip().split())[:48]
        if label and predicate and value:
            rendered.append(f"{label} ({predicate}): {value}")
    return _sorted_dedupe(rendered)


async def render_chat_guardian_prefix(
    *,
    soul_context: str | None = None,
    owner_identity_id: str | None = None,
) -> tuple[str, str, str | None]:
    """Render a deterministically sorted, char-bounded guardian prefix."""
    memory_read_ready, _receipt = await _reconcile_snapshot_memory()
    if not memory_read_ready:
        return "", hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest(), None

    revision_before = await _snapshot_tombstone_revision()
    if revision_before is None:
        return "", hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest(), None

    resolved_soul = soul_context if isinstance(soul_context, str) else read_soul()
    try:
        grouped = await memory_repository.list_memories_by_kinds(
            kinds=(
                MemoryKind.goal,
                MemoryKind.commitment,
                MemoryKind.preference,
                MemoryKind.communication_preference,
                MemoryKind.project,
                MemoryKind.collaborator,
                MemoryKind.obligation,
                MemoryKind.routine,
            ),
            limit_per_kind=CHAT_PREFIX_SNAPSHOT_BUDGETS.limit_per_kind,
            for_model_context=True,
        )
        procedural_memories = await memory_repository.list_memories(
            kind=MemoryKind.procedural,
            limit=CHAT_PREFIX_SNAPSHOT_BUDGETS.procedural_limit,
            for_model_context=True,
        )
    except SQLAlchemyError:
        return "", hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest(), None

    revision_after = await _snapshot_tombstone_revision()
    if revision_after is None or revision_after != revision_before:
        return "", hashlib.sha256(b"guardian_snapshot_memory_changed").hexdigest(), None

    identity_bits = _extract_soul_section_lines(
        resolved_soul,
        "Identity",
        limit=CHAT_PREFIX_SNAPSHOT_BUDGETS.limit_per_kind,
    )
    goal_bits = _dedupe_preserve(
        list(_extract_soul_section_lines(resolved_soul, "Goals", limit=CHAT_PREFIX_SNAPSHOT_BUDGETS.limit_per_kind))
        + list(
            _sorted_dedupe(
                [
                    _memory_snapshot_text(memory)
                    for kind in ("goal", "commitment")
                    for memory in grouped.get(kind, [])
                ]
            )
        )
    )
    preference_bits = _dedupe_preserve(
        list(
            _extract_soul_section_lines(
                resolved_soul,
                "Personality Notes",
                limit=CHAT_PREFIX_SNAPSHOT_BUDGETS.limit_per_kind,
            )
        )
        + list(
            _sorted_dedupe(
                [
                    _memory_snapshot_text(memory)
                    for kind in ("preference", "communication_preference")
                    for memory in grouped.get(kind, [])
                ]
            )
        )
    )
    procedural_bits = _sorted_dedupe([_memory_snapshot_text(memory) for memory in procedural_memories])
    project_bits = _sorted_dedupe([_memory_snapshot_text(memory) for memory in grouped.get("project", [])])
    collaborator_bits = _sorted_dedupe([_memory_snapshot_text(memory) for memory in grouped.get("collaborator", [])])
    cadence_bits = _sorted_dedupe(
        [
            _memory_snapshot_text(memory)
            for kind in ("obligation", "routine")
            for memory in grouped.get(kind, [])
        ]
    )
    fact_bits = await _load_owner_top_facts_slice(
        owner_identity_id=owner_identity_id,
        limit=CHAT_PREFIX_SNAPSHOT_BUDGETS.limit_per_kind + 2,
    )

    lines: list[str] = []
    if identity_bits:
        lines.append(f"- Identity: {' | '.join(identity_bits)}")
    if goal_bits:
        lines.append(f"- Goal memory: {' | '.join(goal_bits)}")
    if preference_bits:
        lines.append(f"- Preferences: {' | '.join(preference_bits)}")
    if procedural_bits:
        lines.append(f"- Delivery guidance: {' | '.join(procedural_bits)}")
    if project_bits:
        lines.append(f"- Active projects: {' | '.join(project_bits)}")
    if collaborator_bits:
        lines.append(f"- Collaborators: {' | '.join(collaborator_bits)}")
    if cadence_bits:
        lines.append(f"- Routines and obligations: {' | '.join(cadence_bits)}")
    if fact_bits:
        lines.append(f"- Entity facts: {' | '.join(fact_bits)}")

    content = _truncate_prefix_chars("\n".join(lines), CHAT_PREFIX_SNAPSHOT_BUDGETS.max_chars)
    payload = {
        "content": content,
        "identity": list(identity_bits),
        "goal_memory": list(goal_bits),
        "preferences": list(preference_bits),
        "delivery_guidance": list(procedural_bits),
        "active_projects": list(project_bits),
        "collaborators": list(collaborator_bits),
        "routines_and_obligations": list(cadence_bits),
        **({"entity_facts": list(fact_bits)} if fact_bits else {}),
    }
    source_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return content, source_hash, revision_after


async def get_cached_chat_guardian_prefix(
    session_id: str,
    *,
    soul_context: str | None = None,
    force_refresh: bool = False,
) -> ChatGuardianPrefix:
    """Return a byte-stable cached chat guardian prefix bound to tombstone revision.

    Cached in ``_SESSION_BOUNDED_SNAPSHOT_CACHE`` and invalidated immediately
    when ``canonical_tombstone_revision``, soul input, or cache state changes.
    """
    normalized_session = str(session_id or "").strip()
    cache_key = _chat_prefix_cache_key(normalized_session) if normalized_session else None
    memory_read_ready, receipt = await _reconcile_snapshot_memory()
    if not memory_read_ready:
        if cache_key is not None:
            _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(cache_key, None)
        return ChatGuardianPrefix(
            content="",
            source_hash=hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest(),
            tombstone_revision="",
        )
    reapplied_count = receipt.get("reapplied_count")
    if isinstance(reapplied_count, int) and reapplied_count > 0:
        _SESSION_BOUNDED_SNAPSHOT_CACHE.clear()

    current_revision = await _snapshot_tombstone_revision()
    if current_revision is None:
        if cache_key is not None:
            _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(cache_key, None)
        return ChatGuardianPrefix(
            content="",
            source_hash=hashlib.sha256(b"guardian_snapshot_memory_unavailable").hexdigest(),
            tombstone_revision="",
        )

    resolved_soul = soul_context if isinstance(soul_context, str) else read_soul()
    soul_hash = hashlib.sha256(resolved_soul.encode("utf-8")).hexdigest()[:16]

    if not force_refresh and cache_key is not None:
        cached = _SESSION_BOUNDED_SNAPSHOT_CACHE.get(cache_key)
        if cached is not None:
            cached_content, packed_meta = cached
            unpacked = _unpack_chat_prefix_meta(packed_meta)
            if unpacked is not None:
                cached_revision, cached_source_hash, cached_soul_hash = unpacked
                if cached_revision == current_revision and cached_soul_hash == soul_hash:
                    return ChatGuardianPrefix(
                        content=cached_content,
                        source_hash=cached_source_hash,
                        tombstone_revision=cached_revision,
                    )
            _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(cache_key, None)

    content, source_hash, rendered_revision = await render_chat_guardian_prefix(
        soul_context=resolved_soul,
    )
    if rendered_revision is None:
        if cache_key is not None:
            _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(cache_key, None)
        return ChatGuardianPrefix(
            content="",
            source_hash=source_hash,
            tombstone_revision="",
        )
    if cache_key is not None:
        _SESSION_BOUNDED_SNAPSHOT_CACHE[cache_key] = (
            content,
            _pack_chat_prefix_meta(rendered_revision, source_hash, soul_hash),
        )
    return ChatGuardianPrefix(
        content=content,
        source_hash=source_hash,
        tombstone_revision=rendered_revision,
    )


def get_cached_chat_guardian_prefix_sync(session_id: str) -> ChatGuardianPrefix | None:
    """Read an already-populated session chat prefix without blocking I/O."""
    normalized = str(session_id or "").strip()
    if not normalized:
        return None
    cached = _SESSION_BOUNDED_SNAPSHOT_CACHE.get(_chat_prefix_cache_key(normalized))
    if cached is not None:
        content, packed_meta = cached
        unpacked = _unpack_chat_prefix_meta(packed_meta)
        if unpacked is not None:
            revision, source_hash, _soul_hash = unpacked
            return ChatGuardianPrefix(
                content=content,
                source_hash=source_hash,
                tombstone_revision=revision,
            )
    legacy = _SESSION_BOUNDED_SNAPSHOT_CACHE.get(normalized)
    if legacy is not None:
        content, revision = legacy
        return ChatGuardianPrefix(
            content=content,
            source_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            tombstone_revision=revision,
        )
    return None


def invalidate_bounded_guardian_snapshot_cache(*, session_id: str | None = None) -> None:
    if session_id is None:
        _SESSION_BOUNDED_SNAPSHOT_CACHE.clear()
        return
    _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(session_id, None)
    _SESSION_BOUNDED_SNAPSHOT_CACHE.pop(_chat_prefix_cache_key(session_id), None)

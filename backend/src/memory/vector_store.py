import os
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

import pyarrow as pa
import pyarrow.compute as pc

from config.settings import settings
from src.audit.runtime import log_integration_event_sync, read_path_audit_wait_ms, read_path_audits
from src.memory.embedder import EmbeddingMetadata, EmbeddingUnavailableError, embed, embedding_metadata
from src.model_fabric.configuration import OPENROUTER_SETUP_V2_SCHEMA_VERSION, read_model_fabric_configuration
from src.workspace import WorkspaceStateClass, canonical_workspace_registry, canonical_workspace_root

if TYPE_CHECKING:
    import lancedb

logger = logging.getLogger(__name__)

_TABLE_NAME = "memories"
_TABLE_NAME_PREFIX = f"{_TABLE_NAME}__"

# Historical schema retained only for explicitly non-OpenRouter compatibility
# tests and old data reads. Active vectors use a model/dimension namespace.
_SCHEMA = pa.schema([
    pa.field("id", pa.string()),
    pa.field("text", pa.string()),
    pa.field("category", pa.string()),
    pa.field("source_session_id", pa.string()),
    pa.field("vector", pa.list_(pa.float32(), 384)),
    pa.field("created_at", pa.string()),
])


def _schema_for_embedding(metadata: EmbeddingMetadata | None) -> pa.Schema:
    """Build a schema whose vector width is tied to one embedding namespace.

    Historical ``memories`` data is not selected by active paths. New
    OpenRouter vectors are written to a model/dimension-qualified table so a
    model switch cannot mix incompatible vector spaces.
    """
    if metadata is None:
        raise EmbeddingUnavailableError(
            "embedding_metadata_required",
            stage="metadata",
        )
    return pa.schema([
        pa.field("id", pa.string()),
        pa.field("text", pa.string()),
        pa.field("category", pa.string()),
        pa.field("source_session_id", pa.string()),
        pa.field("vector", pa.list_(pa.float32(), metadata.dimension)),
        pa.field("created_at", pa.string()),
        pa.field("embedding_namespace", pa.string()),
        pa.field("embedding_model", pa.string()),
        pa.field("embedding_schema_version", pa.string()),
        pa.field("embedding_dimension", pa.int32()),
    ])


def _table_name(metadata: EmbeddingMetadata | None) -> str:
    if metadata is None:
        raise EmbeddingUnavailableError(
            "embedding_metadata_required",
            stage="metadata",
        )
    return f"{_TABLE_NAME_PREFIX}{metadata.namespace}"


def _active_embedding_metadata() -> EmbeddingMetadata | None:
    metadata = embedding_metadata()
    if metadata is None:
        raise EmbeddingUnavailableError(
            "embedding_metadata_required",
            stage="metadata",
        )
    return metadata

_db: Optional["lancedb.DBConnection"] = None
_db_lock = threading.Lock()
# Serialises every lance mutation in this process (#1119): adds, upserts,
# deletes, table creation and the purge's version cleanup.  The cleanup runs
# with ``delete_unverified=True``, which would otherwise delete the data file
# of an ``add`` still in progress and leave a manifest pointing at nothing.
# Reentrant: ``add_memory`` holds it while ``_get_or_create_table`` runs.
_write_lock = threading.RLock()


def _lance_dir() -> str:
    """Resolve the derived vector store below the canonical workspace root."""
    workspace_root = canonical_workspace_root(settings.workspace_dir)
    registry = canonical_workspace_registry(workspace_root)
    if registry.classify_path("lance") is not WorkspaceStateClass.DERIVED:
        raise RuntimeError("vector store path is not owned by derived workspace state")
    return str(workspace_root / "lance")


def _log_vector_store_event(outcome: str, details: dict | None = None, *, lock_wait_ms: int | None = None) -> None:
    log_integration_event_sync(
        integration_type="vector_store",
        name=_TABLE_NAME,
        outcome=outcome,
        details=details,
        lock_wait_ms=lock_wait_ms,
    )


def _safe_query_length(query: object) -> int | None:
    try:
        return len(query)  # type: ignore[arg-type]
    except Exception:
        return None


def _get_db() -> "lancedb.DBConnection":
    """Lazy-open the LanceDB connection (thread-safe)."""
    global _db
    if _db is None:
        with _db_lock:
            if _db is None:
                # Imported on first use: importing lancedb starts its process-lifetime event-loop thread,
                # and importing the application starts nothing (#1211).
                import lancedb

                lance_dir = _lance_dir()
                os.makedirs(lance_dir, exist_ok=True)
                _db = lancedb.connect(lance_dir)
                logger.info("LanceDB connected at %s", lance_dir)
    return _db


def _get_or_create_table(*, metadata: EmbeddingMetadata | None = None):
    """Get the active embedding namespace table, creating it if necessary."""
    if metadata is None:
        metadata = _active_embedding_metadata()
    db = _get_db()
    table_name = _table_name(metadata)
    # Opening an existing table is a read: recall must not wait behind a
    # purge rewrite or an add holding the write lock (#1421). Only creation
    # takes the lock, and rechecks under it.
    if table_name in db.table_names():
        return db.open_table(table_name)
    with _write_lock:
        if table_name in db.table_names():
            return db.open_table(table_name)
        return db.create_table(table_name, schema=_schema_for_embedding(metadata))


def _local_onnx_mode() -> bool:
    """True when the local CPU ONNX embedding provider owns the embedding slot."""
    from src.memory.embedder import local_onnx_embedding_selected
    from src.model_fabric.retirement import openrouter_retired
    return openrouter_retired() and local_onnx_embedding_selected()


def _near_tee_mode() -> bool:
    """ADR-035: with OpenRouter retired, a configured NEAR TEE or own-server
    embedding slot owns the remote-egress vector namespace."""
    from src.memory.embedder import governed_embedding_configured, local_onnx_embedding_selected
    from src.model_fabric.retirement import openrouter_retired
    # ADR-040: the operator's own server is a slot provider like NEAR TEE.
    # Local ONNX runs entirely on local CPU with zero remote egress and uses
    # its own direct verified-bundle path below.
    return openrouter_retired() and governed_embedding_configured() and not local_onnx_embedding_selected()


def _near_tee_index_metadata() -> EmbeddingMetadata:
    """The NEAR namespace when its proof and completed index both exist.

    Raises a typed, content-safe reason otherwise; callers degrade to lexical
    recall and nothing is embedded or re-embedded automatically.
    """
    from src.memory.embedder import is_governed_embedding_provider
    from src.memory.near_embedding_reindex import namespace_complete
    metadata = embedding_metadata()
    if metadata is None or not is_governed_embedding_provider(metadata.provider):
        raise EmbeddingUnavailableError("embedding_proof_required", stage="metadata")
    if not namespace_complete(metadata.namespace):
        raise EmbeddingUnavailableError("embedding_target_index_required", stage="metadata")
    return metadata


def namespace_row_texts(metadata: EmbeddingMetadata) -> dict[str, str]:
    """Existing (id -> text) rows of one namespace table; the re-index checkpoint."""
    db = _get_db()
    table_name = _table_name(metadata)
    if table_name not in db.table_names():
        return {}
    table = db.open_table(table_name)
    if table.schema.field("vector").type.list_size != metadata.dimension:
        raise EmbeddingUnavailableError("embedding_target_index_unusable", stage="metadata")
    data = table.to_arrow().select(["id", "text"]).to_pylist()
    return {str(row["id"]): str(row["text"]) for row in data}


def _quoted_ids(ids: list[str]) -> str:
    if any(not isinstance(item, str) or not item or not item.replace("-", "").replace("_", "").isalnum() for item in ids):
        raise EmbeddingUnavailableError("embedding_row_id_invalid", stage="metadata")
    return ", ".join(f"'{item}'" for item in ids)


def _delete_rows_at_rest(db, table_name: str, ids: list[str]) -> int:
    """Remove rows so their text is gone from every lance file (#1119).

    A Lance ``delete`` only writes a deletion vector, and ``optimize`` only
    rewrites a fragment once enough of it is deleted, so a deleted row's text
    can stay in a data file indefinitely.  Instead the live rows are written
    as a new table version, and every older version (with its data files) is
    pruned.  The caller holds ``_write_lock``.
    """
    table = db.open_table(table_name)
    matched = table.count_rows(f"id IN ({_quoted_ids(ids)})")
    if matched:
        live = table.to_arrow()
        keep = live.filter(pc.invert(pc.is_in(live["id"], value_set=pa.array(ids, type=pa.string()))))
        db.create_table(table_name, data=keep, schema=table.schema, mode="overwrite")
        table = db.open_table(table_name)
    # Prune every version older than the current one (zero is not a time
    # guard: it means "all of them"), including versions a failed earlier
    # purge left behind.
    table.optimize(cleanup_older_than=timedelta(0), delete_unverified=True)
    return matched


def delete_namespace_rows(metadata: EmbeddingMetadata, ids: list[str]) -> None:
    """Remove derived rows whose canonical memory is no longer active."""
    db = _get_db()
    table_name = _table_name(metadata)
    with _write_lock:
        if ids and table_name in db.table_names():
            _delete_rows_at_rest(db, table_name, ids)


def purge_memory_vectors(ids: list[str]) -> int:
    """Remove every derived vector row keyed by ``ids`` from every namespace.

    Forget/tombstone owners call this with a memory's id and its
    ``embedding_id``: ``add_memory`` keys rows by the embedding id and the
    NEAR re-index keys them by the memory id.  The text is removed at rest,
    not only hidden.  A missing store holds nothing, so it is not created.
    Returns the number of rows removed; raises on any store failure so the
    caller keeps its purge pending.
    """
    unique_ids = sorted({item for item in ids if item})
    if not unique_ids:
        return 0
    if not os.path.isdir(_lance_dir()):
        return 0
    db = _get_db()
    removed = 0
    with _write_lock:
        for table_name in db.table_names():
            if table_name != _TABLE_NAME and not table_name.startswith(_TABLE_NAME_PREFIX):
                continue
            removed += _delete_rows_at_rest(db, table_name, unique_ids)
    _log_vector_store_event("succeeded", details={"operation": "purge", "removed_rows": removed})
    return removed


def write_namespace_rows(metadata: EmbeddingMetadata, rows: list[dict]) -> int:
    """Idempotent upsert of re-indexed canonical memories into one namespace."""
    if any(len(row["vector"]) != metadata.dimension for row in rows):
        raise EmbeddingUnavailableError("embedding_dimension_mismatch", stage="metadata")
    ids = [row["id"] for row in rows]
    if not ids:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    with _write_lock:
        table = _get_or_create_table(metadata=metadata)
        table.delete(f"id IN ({_quoted_ids(ids)})")
        table.add([{"id": row["id"], "text": row["text"], "category": row["category"], "source_session_id": "",
            "vector": row["vector"], "created_at": now, "embedding_namespace": metadata.namespace,
            "embedding_model": metadata.model, "embedding_schema_version": metadata.schema_version,
            "embedding_dimension": metadata.dimension} for row in rows])
    return len(rows)


def add_memory(
    text: str,
    category: str = "fact",
    source_session_id: str = "",
) -> str:
    """Embed text and store as a memory. Returns the memory ID or empty string on failure."""
    near_metadata = None
    try:
        if _local_onnx_mode():
            from src.memory.local_onnx_embedder import embed_batch_local_onnx
            vectors, metadata = embed_batch_local_onnx([text])
            vector = vectors[0]
        else:
            if _near_tee_mode():
                # Only a proven, fully re-indexed NEAR namespace accepts new
                # vectors; otherwise the canonical memory is picked up by the
                # next operator-started re-index (no contact here).
                near_metadata = _near_tee_index_metadata()
            vector = embed(text)
            metadata = _active_embedding_metadata()
        # Dedup lookup and insert are one critical section with the purge.
        with _write_lock:
            table = _get_or_create_table(metadata=metadata)

            # Dedup: skip if a very similar memory already exists
            try:
                if table.count_rows() > 0:
                    results = table.search(vector).limit(1).to_list()
                    if results and results[0].get("_distance", 1.0) < 0.05:
                        logger.info(
                            "Skipping duplicate memory (distance=%.4f, existing=%s)",
                            results[0]["_distance"],
                            results[0]["id"][:8],
                        )
                        _log_vector_store_event(
                            "succeeded",
                            details={
                                "operation": "add",
                                "category": category,
                                "deduplicated": True,
                                "source_session_id": source_session_id or None,
                            },
                        )
                        return results[0]["id"]
            except Exception:
                logger.debug("Dedup check failed, proceeding with insert", exc_info=True)

            memory_id = uuid.uuid4().hex

            row = {
                "id": memory_id,
                "text": text,
                "category": category,
                "source_session_id": source_session_id,
                "vector": vector,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if metadata is not None:
                row.update(
                    {
                        "embedding_namespace": metadata.namespace,
                        "embedding_model": metadata.model,
                        "embedding_schema_version": metadata.schema_version,
                        "embedding_dimension": metadata.dimension,
                    }
                )
            if _active_embedding_metadata() != metadata or len(vector) != metadata.dimension:
                raise EmbeddingUnavailableError("embedding_binding_changed", stage="metadata")
            table.add([row])

        logger.info("Added memory %s (category=%s)", memory_id[:8], category)
        _log_vector_store_event(
            "succeeded",
            details={
                "operation": "add",
                "category": category,
                "deduplicated": False,
                "source_session_id": source_session_id or None,
            },
        )
        return memory_id
    except Exception as exc:
        if near_metadata is not None:
            # A canonical memory now lacks its vector: the namespace is no
            # longer complete and recall degrades to lexical until a re-index.
            try:
                from src.memory.near_embedding_reindex import mark_namespace_incomplete
                mark_namespace_incomplete(near_metadata, "near_tee_index_vector_missing")
            except Exception:
                logger.warning("could not mark the NEAR namespace incomplete", exc_info=True)
        logger.exception("Failed to add memory")
        _log_vector_store_event(
            "failed",
            details={
                "operation": "add",
                "category": category,
                "source_session_id": source_session_id or None,
                "error": str(exc),
            },
        )
        return ""


def search_with_status(
    query: str,
    top_k: int = 0,
    category_filter: Optional[str] = None,
) -> tuple[list[dict], bool]:
    """Search memories by semantic similarity on a read path (#1074).

    Its diagnostic audits, including the query embedding's, are bounded and
    deferred under contention instead of stalling a chat turn.
    """
    with read_path_audits():
        return _search_with_status(query, top_k, category_filter)


def _search_with_status(
    query: str,
    top_k: int = 0,
    category_filter: Optional[str] = None,
) -> tuple[list[dict], bool]:
    """Search memories by semantic similarity.

    Returns list of dicts with: id, text, category, score, created_at.
    Returns `(results, degraded)` where degraded is true on fail-open fallback.
    """
    try:
        if top_k <= 0:
            top_k = settings.memory_search_top_k

        if not isinstance(query, str):
            _log_vector_store_event(
                "empty_result",
                details={
                    "operation": "search",
                    "reason": "invalid_query",
                    "query_length": None,
                    "category_filter": category_filter,
                    "top_k": top_k,
                },
                lock_wait_ms=read_path_audit_wait_ms(),
            )
            return [], False

        configured = read_model_fabric_configuration()
        setup = configured.openrouter_setup
        v2 = setup is not None and setup.schema_version == OPENROUTER_SETUP_V2_SCHEMA_VERSION
        if _local_onnx_mode():
            # Local CPU ONNX: embed locally when bundle is verified; propagate
            # tamper/integrity errors loudly and degrade cleanly to lexical
            # recall only when genuinely uninstalled.
            from src.memory.local_onnx_embedder import embed_batch_local_onnx
            metadata = embedding_metadata()
            if metadata is None:
                raise EmbeddingUnavailableError("local_onnx_bundle_missing", stage="metadata")
            db = _get_db()
            table_name = _table_name(metadata)
            if table_name not in db.table_names():
                raise EmbeddingUnavailableError("embedding_target_index_required", stage="metadata")
            table = db.open_table(table_name)
            if table.schema.field("vector").type.list_size != metadata.dimension:
                raise EmbeddingUnavailableError("embedding_target_index_unusable", stage="metadata")
            query_vectors, post_metadata = embed_batch_local_onnx([query])
            query_vector = query_vectors[0]
            if post_metadata != metadata or len(query_vector) != metadata.dimension:
                raise EmbeddingUnavailableError("embedding_binding_changed", stage="metadata")
        elif _near_tee_mode():
            # ADR-035: never query a non-NEAR namespace with a NEAR model.
            metadata = _near_tee_index_metadata()
            db = _get_db()
            table_name = _table_name(metadata)
            if table_name not in db.table_names():
                raise EmbeddingUnavailableError("embedding_target_index_required", stage="metadata")
            table = db.open_table(table_name)
            if table.schema.field("vector").type.list_size != metadata.dimension:
                raise EmbeddingUnavailableError("embedding_target_index_unusable", stage="metadata")
            query_vector = embed(query)
            if _active_embedding_metadata() != metadata or len(query_vector) != metadata.dimension:
                raise EmbeddingUnavailableError("embedding_binding_changed", stage="metadata")
        elif v2:
            metadata = _active_embedding_metadata()
            db = _get_db()
            table_name = _table_name(metadata)
            if table_name not in db.table_names():
                raise EmbeddingUnavailableError("embedding_target_index_required", stage="metadata")
            table = db.open_table(table_name)
            if table.schema.field("vector").type.list_size != metadata.dimension or table.count_rows() == 0:
                raise EmbeddingUnavailableError("embedding_target_index_unusable", stage="metadata")
            query_vector = embed(query)
            if _active_embedding_metadata() != metadata or len(query_vector) != metadata.dimension:
                raise EmbeddingUnavailableError("embedding_binding_changed", stage="metadata")
        else:
            if (
                getattr(configured, "status", None) in {"missing", "ready"}
                and not getattr(configured, "egress_revoked", False)
                and setup is None
                and embedding_metadata() is None
            ):
                # No active local ONNX, NEAR TEE, own-server, or legacy setup:
                # degrade cleanly to lexical FTS5 recall with zero provider errors.
                return [], False
            query_vector = embed(query)
            metadata = _active_embedding_metadata()
            table = _get_or_create_table(metadata=metadata)

        if table.count_rows() == 0:
            _log_vector_store_event(
                "empty_result",
                details={
                    "operation": "search",
                    "reason": "empty_table",
                    "query_length": _safe_query_length(query),
                    "category_filter": category_filter,
                    "top_k": top_k,
                },
                lock_wait_ms=read_path_audit_wait_ms(),
            )
            return [], True

        results = table.search(query_vector).limit(top_k)

        if category_filter:
            # Use parameterized filter to prevent injection
            allowed_categories = {"fact", "preference", "pattern", "goal", "reflection"}
            if category_filter not in allowed_categories:
                return []
            results = results.where(f"category = '{category_filter}'")

        rows = results.to_list()

        if not rows:
            _log_vector_store_event(
                "empty_result",
                details={
                    "operation": "search",
                    "reason": "no_match",
                    "query_length": _safe_query_length(query),
                    "category_filter": category_filter,
                    "top_k": top_k,
                },
                lock_wait_ms=read_path_audit_wait_ms(),
            )
            return [], False

        _log_vector_store_event(
            "succeeded",
            details={
                "operation": "search",
                "query_length": _safe_query_length(query),
                "category_filter": category_filter,
                "top_k": top_k,
                "result_count": len(rows),
            },
            lock_wait_ms=read_path_audit_wait_ms(),
        )

        return [
            {
                "id": r["id"],
                "text": r["text"],
                "category": r["category"],
                "score": r.get("_distance", 0.0),
                "created_at": r["created_at"],
            }
            for r in rows
        ], False
    except Exception as exc:
        from src.memory.local_onnx_embedder import LocalOnnxIntegrityError
        if isinstance(exc, LocalOnnxIntegrityError):
            logger.error("Local ONNX bundle integrity check failed during search: %s", exc.reason_code)
            _log_vector_store_event(
                "failed",
                details={
                    "operation": "search",
                    "query_length": _safe_query_length(query),
                    "category_filter": category_filter,
                    "top_k": top_k,
                    "reason_code": exc.reason_code,
                    "error": exc.reason_code,
                    "integrity_error": True,
                },
                lock_wait_ms=read_path_audit_wait_ms(),
            )
            raise
        logger.exception("Failed to search memories")
        _log_vector_store_event(
            "failed",
            details={
                "operation": "search",
                "query_length": _safe_query_length(query),
                "category_filter": category_filter,
                "top_k": top_k,
                "error": str(exc),
            },
            lock_wait_ms=read_path_audit_wait_ms(),
        )
        return [], True


def search(
    query: str,
    top_k: int = 0,
    category_filter: Optional[str] = None,
) -> list[dict]:
    """Search memories by semantic similarity.

    Returns list of dicts with: id, text, category, score, created_at.
    Returns [] on any failure.
    """
    results, _degraded = search_with_status(query, top_k, category_filter)
    return results


def search_formatted(
    query: str,
    top_k: int = 0,
    category_filter: Optional[str] = None,
) -> str:
    """Search memories and return a formatted string for agent context.

    Returns "" on any failure.
    """
    try:
        results, _degraded = search_with_status(query, top_k, category_filter)
        if not results:
            return ""
        lines = []
        for r in results:
            lines.append(f"- [{r['category']}] {r['text']}")
        return "\n".join(lines)
    except Exception:
        logger.exception("Failed to format memory search results")
        return ""


def _reset_vector_store_state() -> None:
    """Reset cached DB state for tests and deterministic evals."""
    global _db
    with _db_lock:
        _db = None

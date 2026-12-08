"""Stored results of Gmail and Calendar reads whose account was disconnected.

A read keeps its encrypted result in ``artifacts/mail/private``. The link from a
file to its account is durable and not secret: the file name follows from the
job id, and the job's declared authority names the opaque ``connection_id``
(job inputs are stored redacted and cannot be used). Reads stored before this
module existed carry the same link.

Only a disconnected connection selects anything, and that state is final, so
results of an active connection are never touched. No timer is involved: the
removal runs at Disconnect, when a read ends after Disconnect, and at startup.
What is left is always counted from the folder itself.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timezone
import json
import logging
import os
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import func, select

from config.settings import settings
from src.db.engine import get_session
from src.db.models import GoogleServiceConnection, WorkflowRunState
from src.integrations.connection_sync import MAX_PAGES, SYNC_KIND, page_identity
from src.integrations.gmail_controls import MAIL_SOURCE_VERSION, _artifact_path
from src.utils.clock import get_clock
from src.workspace import canonical_workspace_root

logger = logging.getLogger(__name__)

# Neither state ever becomes active again (a setup only activates "preparing").
DISCONNECTED_STATES = ("revoked", "blocked_cleanup")
_WRITING = ("accepted", "queued", "running")
_RESULT_TYPES = {"mail_source_result", "connected_source_page"}
_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class _Read:
    run_id: str
    connection_id: str
    paths: tuple[str, ...]
    status: str
    receipts: str | None


async def _reads(*, connection_id: str | None = None, run_id: str | None = None) -> list[_Read]:
    """Every read of a disconnected connection, whatever its outcome."""
    authority = func.iif(func.json_valid(WorkflowRunState.declared_authority_json),
                         WorkflowRunState.declared_authority_json, "{}")
    query = (
        select(WorkflowRunState.run_identity, WorkflowRunState.job_kind, GoogleServiceConnection.connection_id,
               WorkflowRunState.status, WorkflowRunState.artifact_receipts_json)
        .join(GoogleServiceConnection, GoogleServiceConnection.connection_id == func.json_extract(authority, "$.connection_id"))
        .where(
            (WorkflowRunState.capability_version == MAIL_SOURCE_VERSION) | (WorkflowRunState.job_kind == SYNC_KIND),
            GoogleServiceConnection.state.in_(DISCONNECTED_STATES),
            GoogleServiceConnection.owner_principal_id == WorkflowRunState.owner_principal_id,
            GoogleServiceConnection.owner_session_id == WorkflowRunState.operator_session_id,
        )
        .order_by(WorkflowRunState.run_identity)
    )
    if connection_id is not None:
        query = query.where(GoogleServiceConnection.connection_id == connection_id)
    if run_id is not None:
        query = query.where(WorkflowRunState.run_identity == run_id)
    async with get_session() as db:
        rows = (await db.execute(query)).all()
    return [
        _Read(run, connection, tuple(
            _artifact_path(identity) for identity in
            ([page_identity(run, page) for page in range(1, MAX_PAGES + 1)] if kind == SYNC_KIND else [run])),
            status, receipts)
        for run, kind, connection, status, receipts in rows
    ]


def _open_folder() -> int | None:
    """The private folder, or ``None`` when no read was ever stored. Any other problem raises."""
    descriptor = os.open(canonical_workspace_root(settings.workspace_dir), _FLAGS)
    for component in PurePosixPath(_artifact_path("")).parent.parts:
        try:
            following = os.open(component, _FLAGS, dir_fd=descriptor)
        except FileNotFoundError:
            return None
        finally:
            os.close(descriptor)
        descriptor = following
    return descriptor


def _files(folder: int, reads: list[_Read]) -> list[tuple[str, str]]:
    """(connection id, file name) of each stored result, including one whose publishing was interrupted."""
    owners = {PurePosixPath(path).name: read.connection_id for read in reads for path in read.paths}
    found = []
    for name in sorted(os.listdir(folder)):
        # gmail_controls._publish_artifact writes ".<final name>.<sha16>.tmp" first.
        final = name[1:].rsplit(".", 2)[0] if name.startswith(".") and name.endswith(".tmp") else name
        if final in owners:
            found.append((owners[final], name))
    return found


async def stored_read_counts() -> dict[str, int | None]:
    """Files still stored per disconnected connection; ``None`` when the folder cannot be read."""
    reads = await _reads()
    if not reads:
        return {}
    try:
        folder = _open_folder()
        if folder is None:
            return {}
        try:
            files = _files(folder, reads)
        finally:
            os.close(folder)
    except (OSError, ValueError):
        return {read.connection_id: None for read in reads}
    counts: dict[str, int | None] = {}
    for connection_id, _name in files:
        counts[connection_id] = (counts.get(connection_id) or 0) + 1
    return counts


async def remove_stored_reads(*, connection_id: str | None = None, run_id: str | None = None) -> int:
    """Delete the stored results of disconnected connections and return how many files are left."""
    reads = await _reads(connection_id=connection_id, run_id=run_id)
    if not reads:
        return 0
    folder = _open_folder()
    left: set[str] = set()
    if folder is not None:
        try:
            found = _files(folder, reads)
            for _connection, name in found:
                try:
                    os.unlink(name, dir_fd=folder)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("A stored read of a disconnected account could not be deleted", exc_info=True)
            if found:
                os.fsync(folder)
            left = {name for _connection, name in _files(folder, reads)}
        finally:
            os.close(folder)
    await _mark_removed(reads, left)
    return len(left)


def _marked(raw: str | None, gone: set[str]) -> str | None:
    """The receipts with each removed file marked, or ``None`` when there is nothing to change."""
    try:
        receipts = json.loads(raw or "[]")
    except ValueError:
        return None
    changed = False
    for receipt in receipts if isinstance(receipts, list) else []:
        if (isinstance(receipt, dict) and receipt.get("artifact_type") in _RESULT_TYPES
                and receipt.get("file_path") in gone and receipt.get("exists") is not False):
            receipt.update(state="redacted", exists=False, redacted_at=get_clock().now(timezone.utc).isoformat())
            changed = True
    return json.dumps(receipts, separators=(",", ":")) if changed else None


async def _mark_removed(reads: list[_Read], left: set[str]) -> None:
    """Say in each ended job's receipt that its file is gone; a running job still owns its receipts."""
    from src.scheduler.governed_schedules import _begin_serialized
    due = {}
    for read in reads:
        gone = {path for path in read.paths if PurePosixPath(path).name not in left}
        if read.status not in _WRITING and _marked(read.receipts, gone) is not None:
            due[read.run_id] = gone
    if not due:
        return
    async with get_session() as db:
        await _begin_serialized(db)
        for run_id, gone in due.items():
            row = (await db.execute(select(WorkflowRunState).where(
                WorkflowRunState.run_identity == run_id, WorkflowRunState.status.not_in(_WRITING))
                .execution_options(populate_existing=True))).scalar_one_or_none()
            marked = _marked(row.artifact_receipts_json, gone) if row is not None else None
            if marked is not None:
                row.artifact_receipts_json = marked


async def remove_after_disconnect(connection_id: str) -> dict[str, Any]:
    """The answer Disconnect gives about stored results. The disconnect itself stands whatever happens here."""
    try:
        return {"remaining": await remove_stored_reads(connection_id=connection_id)}
    except Exception:
        logger.warning("Stored reads of a disconnected account could not be checked", exc_info=True)
        return {"remaining": None}  # unknown, never "none"


async def is_disconnected(connection_id: str) -> bool:
    async with get_session() as db:
        state = (await db.execute(select(GoogleServiceConnection.state).where(
            GoogleServiceConnection.connection_id == connection_id))).scalar_one_or_none()
    return state in DISCONNECTED_STATES


async def drop_if_disconnected(connection_id: str, run_id: str) -> bool:
    """Called when a read has ended: drop what it stored if its account was disconnected meanwhile.

    Disconnect commits its state before it looks for files, and a read looks at
    that state after its last write, so one of the two always sees the other.
    """
    if not await is_disconnected(connection_id):
        return False
    try:
        if await remove_stored_reads(connection_id=connection_id, run_id=run_id):
            logger.warning("A late read of a disconnected account is still stored; it is shown under Permissions")
    except Exception:
        logger.warning("A late read of a disconnected account could not be removed", exc_info=True)
    return True

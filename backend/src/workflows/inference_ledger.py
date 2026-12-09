"""Bounded verification for the inference spend ledger (#1086).

Every accounting writer used to load, re-validate and re-hash the whole ledger
under ``BEGIN IMMEDIATE``, so each writer-lock hold grew with ledger size.
Ledger digest v2 (``src.workspace.accounting_witness``) makes the check
incremental without weakening what admission trusts:

* **Fast verification** (every accounting writer and reader, #1095). The external witness
  must equal the account witness. The ordered root of the stored row digests
  plus the account record (including its running totals) must reproduce the
  account digest. Every row the operation reads to decide, or modifies, must
  hash to its stored digest. Decisions read only the running totals, so
  editing an untouched row cannot change one.
* **Full verification** re-validates every row's evidence and group key and
  recomputes every row digest from content and the totals from every row. It
  runs off the writer lock, over one read snapshot on a worker thread
  (``verify_offline``): at startup before the first writer, after a commit once
  ``FULL_VERIFICATION_WRITES`` ledger writes followed the revision the last
  pass read (or no pass ran yet), and from the 10-minute scheduler job, which
  also finds an edit while nothing is written. No writer waits for a pass, and
  the age of the last one never sends a writer down the full path. The whole
  ledger is read under the lock only for an event that needs it: a failed fast
  check, a failed or unreadable snapshot pass (checked again before it
  reseals), or a v1 or digest-less ledger that has to be sealed forward once.

Scoped reads select rows by unhashed or content columns (the private
``group_lookup_key``, owner, job). Each must return exactly the count sealed in
the totals for its scope (per group key, discovery-service rows), recovery and
research cancel load only the open rows they could act on and check the count
of open rows per state against the sealed counts, and the near-text outstanding check reads its sealed per-owner count
instead of a query, so a row hidden by editing an untouched row's columns is
found again (the ledger reseals from content, #1284) rather than skipped. An
edit that keeps those open counts equal on a row recovery or cancel does not
load (its job, or offsetting states) is recorded by the next full verification;
decisions follow stored content either way. The
programme lineage check also takes each row's programme from its
digest-covered evidence, not only the unsealed run row. A content edit to a
row no operation reads is caught at the next full verification and cannot
change any admission decision.

Accepted residual (#1095): consumer reads outside the accounting writer path
(guardian opportunity runtime, research snapshot and coordinator close-out,
repository source recovery) read request records without digest checks. They
classify job or display state only and never admit a provider call; a row
hidden from them is caught by the next full verification.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import asyncio
import bisect
import json
import logging
import threading
import time
from typing import Any

from sqlalchemy import inspect, text

from src.db.models import InferenceAccountingOwner, InferenceCostReservation
from src.workspace import accounting_witness as witness_codec

logger = logging.getLogger(__name__)

# Ledger writes (account revisions) after the last verified snapshot before a
# commit starts the next off-lock pass. One request makes about three.
FULL_VERIFICATION_WRITES = 256
_DERIVED_COLUMNS = frozenset({"group_lookup_key", witness_codec.ROW_DIGEST_COLUMN})
_SESSION_KEY = "inference_ledger_state"

# Process-local, per (workspace root, deployment id): the account revision the
# last full pass checked; and the workspace roots with a pass running.
_checked_revision: dict[tuple[str, str], int] = {}
_running_pass: set[str] = set()
_pass_lock = threading.Lock()
# Test-only: also compute every hot-path decision from the full ledger with
# the pre-#1086 code and fail on any difference.
SHADOW_FULL_LEDGER = False


V1_LEDGER_SKIPPED = "v1_ledger_skipped"


class LedgerVerificationError(Exception):
    """A continuity failure detected by ledger verification."""


class DigestIndex:
    """Stored row digests in ``operation_id`` order, plus their concatenation.

    The root is the hash of that concatenation, so a persist only splices the
    changed digests in instead of re-sorting and re-joining the ledger.
    """

    def __init__(self, order: list[str], digests: list[str], joined: str):
        self._order, self._digests, self._joined = order, digests, joined

    @classmethod
    def build(cls, pairs) -> "DigestIndex | None":
        pairs = list(pairs)
        order = [operation_id for operation_id, _ in pairs]
        digests = [digest for _, digest in pairs]
        joined = witness_codec._joined_row_digests(digests)
        # operation_id is the primary key, so sorted order is also unique.
        if joined is None or order != sorted(order):
            return None
        return cls(order, digests, joined)

    def _position(self, operation_id: str) -> int:
        return bisect.bisect_left(self._order, operation_id)

    def get(self, operation_id: str) -> str | None:
        position = self._position(operation_id)
        if position < len(self._order) and self._order[position] == operation_id:
            return self._digests[position]
        return None

    def __contains__(self, operation_id: str) -> bool:
        return self.get(operation_id) is not None

    def __getitem__(self, operation_id: str) -> str:
        digest = self.get(operation_id)
        if digest is None:
            raise KeyError(operation_id)
        return digest

    def __setitem__(self, operation_id: str, digest: str) -> None:
        if not witness_codec.valid_row_digest(digest):
            raise LedgerVerificationError("ledger_row_digest_invalid")
        position = self._position(operation_id)
        start = position * 64
        if position < len(self._order) and self._order[position] == operation_id:
            self._digests[position] = digest
            self._joined = self._joined[:start] + digest + self._joined[start + 64:]
        else:
            self._order.insert(position, operation_id)
            self._digests.insert(position, digest)
            self._joined = self._joined[:start] + digest + self._joined[start:]

    def __len__(self) -> int:
        return len(self._order)

    def root(self) -> str:
        return witness_codec.rows_root_from_joined(self._joined, len(self._order))


@dataclass
class LedgerState:
    """What one transaction verified, reused by its persist."""

    digests: DigestIndex
    totals: dict[str, Any]
    full: bool
    rows: list[InferenceCostReservation] | None = None
    # Verified content of every row read or about to change (R2), keyed by
    # operation id; the persist compares each pre-image against ``digests``.
    pre_images: dict[str, dict[str, Any]] = field(default_factory=dict)
    # v1 ledger or rows without a stored digest: the persist seals every row.
    backfill: bool = False


def _key(workspace, account) -> tuple[str, str]:
    return (str(workspace.host_root), str(account.deployment_id))


def record_full_verification(workspace, account) -> None:
    _checked_revision[_key(workspace, account)] = account.revision


def forget_full_verification(workspace) -> None:
    """A pass found a failure: the next write asks again until one is settled."""
    for key in [key for key in _checked_revision if key[0] == str(workspace.host_root)]:
        _checked_revision.pop(key, None)


def full_verification_due(workspace, account) -> bool:
    """Whether a commit should start an off-lock pass; never a reason to wait.

    A revision below the checked one (a restored database, or a reseal that
    rolled back) is unknown content, so it is due too.
    """
    last = _checked_revision.get(_key(workspace, account))
    return last is None or not 0 <= account.revision - last < FULL_VERIFICATION_WRITES


def claim_full_pass(workspace) -> bool:
    """One pass at a time per workspace, whoever starts it; pair with ``release_full_pass``."""
    with _pass_lock:
        if str(workspace.host_root) in _running_pass:
            return False
        _running_pass.add(str(workspace.host_root))
        return True


def release_full_pass(workspace) -> None:
    with _pass_lock:
        _running_pass.discard(str(workspace.host_root))


def start_due_full_pass(workspace, account, run_pass) -> None:
    """Run ``run_pass()`` on a tracked thread if a pass is due and none is running.

    Its own thread and event loop, not a task: a synchronous caller's write
    runs on a loop that closes right after it, which would cancel a task.
    Never raises: the write that asks for the pass is already committed.
    """
    from src.utils.background import start_tracked_thread
    if not full_verification_due(workspace, account) or not claim_full_pass(workspace):
        return

    def run() -> None:
        try:
            asyncio.run(run_pass())
        except Exception:
            logger.warning("Inference ledger full pass failed", exc_info=True)
        finally:
            release_full_pass(workspace)
    try:
        start_tracked_thread(run, name="inference-ledger-full-pass")
    except Exception:
        release_full_pass(workspace)
        logger.warning("Inference ledger full pass could not start; the next write asks again", exc_info=True)


def reset_process_state() -> None:
    _checked_revision.clear()
    _running_pass.clear()


def row_values(row: InferenceCostReservation) -> dict[str, Any]:
    return row.model_dump(mode="json", exclude=set(_DERIVED_COLUMNS))


def _pre_image(row: InferenceCostReservation) -> dict[str, Any]:
    state = inspect(row)
    values = row_values(row)
    for attribute in state.mapper.column_attrs:
        name = attribute.key
        if name in _DERIVED_COLUMNS:
            continue
        history = state.attrs[name].history
        if history.deleted:
            original = history.deleted[0]
            values[name] = original.isoformat() if hasattr(original, "isoformat") else original
    return values


def _content_changed(row: InferenceCostReservation) -> bool:
    state = inspect(row)
    if state.pending:
        return True
    return any(state.attrs[attribute.key].history.has_changes()
        for attribute in state.mapper.column_attrs if attribute.key not in _DERIVED_COLUMNS)


def _differs_from_pre_image(state: "LedgerState", row: InferenceCostReservation) -> bool:
    """True when a loaded row's content moved off its verified pre-image."""
    pre = state.pre_images.get(row.operation_id)
    return pre is not None and row_values(row) != pre


async def scan_row_digests(db) -> tuple[DigestIndex | None, bool]:
    """Stored row digests in ``operation_id`` order; False if any is unusable."""
    # Index-only scan of (operation_id, ledger_row_digest), returned as one row
    # of two JSON arrays. Fetched row by row, the driver gives up and retakes
    # the interpreter lock for each, and beside a running full pass (pure
    # computation on another thread) a writer held its lock until that ended.
    # A digest or id that is not text gives a null digest: unusable, as a
    # missing one is (SQLite's JSON functions would decode some blobs).
    query = ("SELECT json_group_array(CASE WHEN typeof(operation_id) = 'text' THEN operation_id END), "
        "json_group_array(CASE WHEN typeof(operation_id) = 'text' AND typeof(digest) = 'text' THEN digest END) "
        "FROM (SELECT operation_id, "
        "ledger_row_digest AS digest FROM inference_cost_reservations ORDER BY operation_id)")
    fetched = None
    connection_factory = getattr(db, "connection", None)
    if connection_factory is not None:
        connection = await connection_factory()
        raw = await connection.get_raw_connection()
        driver = getattr(raw, "driver_connection", None)
        if driver is not None and hasattr(driver, "execute"):
            cursor = await driver.execute(query)
            fetched = await cursor.fetchall()
            await cursor.close()
    if fetched is None:
        fetched = (await db.execute(text(query))).fetchall()
    ((operation_ids, digests),) = fetched
    index = DigestIndex.build(zip(json.loads(operation_ids), json.loads(digests), strict=True))
    return index, index is not None


def _root(digests: DigestIndex) -> str:
    return digests.root()


def parse_totals(account) -> dict[str, Any]:
    try:
        totals = json.loads(account.ledger_totals_json)
    except (TypeError, ValueError) as exc:
        raise LedgerVerificationError("ledger_totals_unavailable") from exc
    if not isinstance(totals, dict) or totals.get("schema_version") not in {1, witness_codec.LEDGER_TOTALS_VERSION}:
        raise LedgerVerificationError("ledger_totals_unavailable")
    return totals


def totals_current(account) -> bool:
    """Sealed totals already use the current schema (else verify in full and reseal)."""
    try:
        return parse_totals(account).get("schema_version") == witness_codec.LEDGER_TOTALS_VERSION
    except LedgerVerificationError:
        return False


def verify_fast(account, receipt_witness, digests: DigestIndex) -> dict[str, Any]:
    """Witness + root + account record; returns the trusted running totals."""
    from src.workflows.inference_accounting import _witness
    if receipt_witness != _witness(account):
        raise LedgerVerificationError("ledger_witness_mismatch")
    if not witness_codec.is_v2_digest(account.ledger_digest):
        raise LedgerVerificationError("ledger_digest_v1")
    expected = witness_codec.v2_ledger_digest(account.model_dump(mode="json"), _root(digests))
    if expected != account.ledger_digest:
        raise LedgerVerificationError("ledger_root_mismatch")
    totals = parse_totals(account)
    if totals.get("row_count") != len(digests):
        raise LedgerVerificationError("ledger_totals_mismatch")
    return totals


def verify_full(account, rows, receipt_witness) -> dict[str, Any]:
    """``receipt_witness`` may be a callable, read only after row evidence passes."""
    from src.workflows.general_task_accounting import entry_for
    from src.workflows.inference_accounting import _witness
    from src.workflows.inference_group_lookup import assert_group_lookup
    # Original evidence failures take precedence over derived lookup drift,
    # including drift on an earlier reservation in this complete ledger.
    for row in rows:
        entry_for(row)
    for row in rows:
        assert_group_lookup(row)
    if callable(receipt_witness):
        receipt_witness = receipt_witness()
    if account is None or receipt_witness != _witness(account):
        raise LedgerVerificationError("ledger_witness_mismatch")
    values = [row_values(row) for row in rows]
    if witness_codec.ledger_digest(account.model_dump(mode="json"), values) != account.ledger_digest:
        raise LedgerVerificationError("ledger_digest_mismatch")
    for row, value in zip(rows, values):
        if row.ledger_row_digest is not None and row.ledger_row_digest != witness_codec.row_digest(value):
            raise LedgerVerificationError("ledger_row_digest_mismatch")
    recomputed = witness_codec.ledger_totals(values)
    if witness_codec.is_v2_digest(account.ledger_digest):
        # Stored totals verify in the schema they were sealed with; an older
        # schema is resealed forward by the next persist (#1284).
        stored = parse_totals(account)
        if stored != witness_codec.ledger_totals(values, stored["schema_version"]):
            raise LedgerVerificationError("ledger_totals_mismatch")
    return recomputed


def verify_loaded_rows(state: LedgerState, rows) -> None:
    """R2: a row read to decide or about to change must match its digest."""
    for row in rows:
        if row is None or row.operation_id in state.pre_images:
            continue
        values = row_values(row)
        stored = state.digests.get(row.operation_id)
        if stored is None or stored != witness_codec.row_digest(values):
            raise LedgerVerificationError("ledger_row_digest_mismatch")
        state.pre_images[row.operation_id] = values


async def persist(db, workspace, account) -> list[InferenceCostReservation]:
    """Seal this session's reservation changes; returns the content-changed rows.

    The changed set comes from the session (R3). Each modified row's verified
    pre-image must hash to the digest this transaction verified (R2); the
    running totals move by post-image minus pre-image here and only here.
    """
    from datetime import datetime, timezone
    from src.workflows.inference_group_lookup import assert_group_lookup, classify_group_lookup
    state: LedgerState | None = db.info.get(_SESSION_KEY)
    if state is None:
        raise LedgerVerificationError("ledger_state_unavailable")
    dirty = [item for item in (*db.new, *db.dirty) if isinstance(item, InferenceCostReservation)]
    if any(isinstance(item, InferenceAccountingOwner) and item is not account for item in (*db.new, *db.dirty)):
        raise LedgerVerificationError("ledger_owner_ambiguous")
    # #1301: an autoflush inside a read-then-write loop takes a changed row
    # out of ``db.dirty`` and clears its attribute history. A loaded row whose
    # content differs from its verified pre-image is changed all the same.
    tracked = {id(item) for item in dirty}
    for item in list(db.identity_map.values()):
        if (isinstance(item, InferenceCostReservation) and id(item) not in tracked
                and not inspect(item).pending and _differs_from_pre_image(state, item)):
            dirty.append(item)
    totals = state.totals
    changed = []
    for row in dirty:
        if inspect(row).pending and row.group_lookup_key is None:
            row.group_lookup_key = classify_group_lookup(row)
        assert_group_lookup(row)
        if not _content_changed(row) and not _differs_from_pre_image(state, row):
            continue
        post = row_values(row)
        if inspect(row).pending:
            if row.operation_id in state.digests:
                raise LedgerVerificationError("ledger_operation_duplicate")
        else:
            pre = state.pre_images.get(row.operation_id) or _pre_image(row)
            if state.digests.get(row.operation_id) != witness_codec.row_digest(pre):
                raise LedgerVerificationError("ledger_row_digest_mismatch")
            witness_codec.apply_ledger_contribution(totals, witness_codec.ledger_record(pre), -1)
        witness_codec.apply_ledger_contribution(totals, witness_codec.ledger_record(post), 1)
        digest = witness_codec.row_digest(post)
        row.ledger_row_digest = digest
        state.digests[row.operation_id] = digest
        state.pre_images[row.operation_id] = post
        changed.append(row)
    if state.backfill:
        # Derived-only: sealing stored digests never changes financial content.
        for row in state.rows or ():
            if row.ledger_row_digest != state.digests[row.operation_id]:
                row.ledger_row_digest = state.digests[row.operation_id]
        state.backfill = False
    account.ledger_totals_json = json.dumps(totals, sort_keys=True, separators=(",", ":"))
    account.revision += 1
    # Normalize SQLite datetimes before hashing so reopen has identical
    # bytes. All timestamps describe UTC regardless of storage timezone.
    account.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await db.flush()
    account.ledger_digest = witness_codec.v2_ledger_digest(account.model_dump(mode="json"), _root(state.digests))
    db.add(account)
    await db.flush()
    if SHADOW_FULL_LEDGER:
        await _shadow_check_totals(db, account)
    return changed


def full_state(account, rows) -> LedgerState:
    """State for a transaction that loaded the whole ledger (verified separately)."""
    ordered = sorted(rows, key=lambda item: item.operation_id)
    values = {row.operation_id: row_values(row) for row in ordered}
    computed = {operation_id: witness_codec.row_digest(value) for operation_id, value in values.items()}
    digests = DigestIndex.build(computed.items())
    backfill = account is None or not witness_codec.is_v2_digest(account.ledger_digest) or not totals_current(account) or any(
        row.ledger_row_digest != computed[row.operation_id] for row in ordered)
    return LedgerState(digests=digests, totals=witness_codec.ledger_totals(list(values.values())),
        full=True, rows=list(ordered), pre_images=values, backfill=backfill)


async def _shadow_check_totals(db, account) -> None:
    from sqlmodel import select
    rows = list((await db.execute(select(InferenceCostReservation))).scalars())
    recomputed = witness_codec.ledger_totals([row_values(row) for row in rows])
    if parse_totals(account) != recomputed:
        raise AssertionError(f"ledger totals drifted: {account.ledger_totals_json} != {recomputed}")
    for row in rows:
        if row.ledger_row_digest != witness_codec.row_digest(row_values(row)):
            raise AssertionError(f"ledger row digest drifted: {row.operation_id}")


def read_snapshot(database_path) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """The account and every row as one committed state; None without exactly one account."""
    import sqlite3
    connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        owners = connection.execute("SELECT * FROM inference_accounting_owners").fetchall()
        if len(owners) != 1:
            return None
        return dict(owners[0]), [dict(row) for row in connection.execute(
            "SELECT * FROM inference_cost_reservations ORDER BY operation_id")]
    finally:
        connection.close()


# A pass gives way after this many rows (well under a millisecond of work).
_ROWS_PER_TURN = 8


def _give_way() -> None:
    """Let a waiting thread take the interpreter lock.

    A computing thread otherwise keeps it for 5 ms each time, and a writer
    needs it about a hundred times while it holds the database lock. Not zero:
    the waiter has to wake up before this thread asks for the lock again.
    """
    time.sleep(0.00005)


def _in_turns(rows):
    for index, row in enumerate(rows, 1):
        yield row
        if index % _ROWS_PER_TURN == 0:
            _give_way()


def verify_offline(database_path) -> tuple[str | None, str | None, int | None]:
    """DB-internal full verification on a worker thread (stdlib sqlite3).

    Never compares the external witness: writers persist it before commit, so
    an unserialized reader can legitimately see it ahead (R6). Returns
    ``(deployment_id, failure_reason_or_None, revision)``.
    """
    from types import SimpleNamespace
    from src.workflows.general_task_accounting import entry_for
    from src.workflows.inference_group_lookup import assert_group_lookup
    snapshot = read_snapshot(database_path)
    if snapshot is None:
        return None, None, None
    account, rows = snapshot
    deployment_id, revision = account["deployment_id"], account["revision"]
    if not witness_codec.is_v2_digest(account["ledger_digest"]):
        # Not verified here: a v1 ledger is fully checked by every writer
        # until startup recovery migrates it, so no pass may be recorded.
        return deployment_id, V1_LEDGER_SKIPPED, revision
    try:
        for row in _in_turns(rows):
            namespace = SimpleNamespace(**row)
            entry_for(namespace)
            assert_group_lookup(namespace)
        # ``read_snapshot`` returns the rows in ``operation_id`` order.
        computed = [witness_codec.row_digest(row) for row in _in_turns(rows)]
        if witness_codec.v2_ledger_digest(account, witness_codec.rows_root(computed)) != account["ledger_digest"]:
            return deployment_id, "ledger_digest_mismatch", revision
        if computed != [row["ledger_row_digest"] for row in rows]:
            return deployment_id, "ledger_row_digest_mismatch", revision
        stored = json.loads(account["ledger_totals_json"])
        if not isinstance(stored, dict) or stored != witness_codec.ledger_totals(_in_turns(rows), stored.get("schema_version")):
            return deployment_id, "ledger_totals_mismatch", revision
    except Exception as exc:  # any evidence/decoding failure is a verification failure
        return deployment_id, f"ledger_evidence_invalid:{type(exc).__name__}", revision
    return deployment_id, None, revision


async def shadow_compare_helper(scoped, full) -> None:
    """Test-only oracle: a scoped helper call must equal its full-ledger call."""
    if not SHADOW_FULL_LEDGER:
        return

    async def outcome(call):
        try:
            return ("ok", await call())
        except Exception as exc:  # compare the denial, not the traceback
            return ("raised", type(exc).__name__, getattr(exc, "code", str(exc)))

    left, right = await outcome(scoped), await outcome(full)
    if left != right:
        raise AssertionError(f"scoped ledger helper drift: {left} != {right}")

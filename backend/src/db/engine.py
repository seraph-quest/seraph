import asyncio
import json
import logging
import os
import sys
import threading
import time
import uuid
import weakref
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, Token
from typing import AsyncGenerator, Callable, Iterable, Iterator

from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from config.settings import settings
from src.db.connection import OwningQueuePool, open_connection
from src.workspace import canonical_workspace_database_path, canonical_workspace_registry

_db_path = str(canonical_workspace_database_path(settings.workspace_dir))
_db_url = f"sqlite+aiosqlite:///{_db_path}"

_SQLITE_BUSY_TIMEOUT_MS = 5000
_BOUNDED_LOCK_WAIT_MARKER = "seraph_bounded_lock_wait"


def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
    cursor.close()


def _restore_sqlite_busy_timeout(dbapi_connection, connection_record, _connection_proxy) -> None:
    # A best-effort writer shortened this pooled connection's lock wait; give
    # the standard wait back before any other caller can use the connection.
    if connection_record.info.pop(_BOUNDED_LOCK_WAIT_MARKER, False):
        cursor = dbapi_connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        cursor.close()


logger = logging.getLogger(__name__)

# Writer-lock hold diagnostics (#1074): time each write transaction from its
# first lock-taking statement to commit/rollback, and name the call site only
# when it held SQLite's writer lock long enough to stall other requests.
_WRITE_HOLD_WARN_SECONDS = 1.0
_WRITE_STARTED_AT = "seraph_write_started_at"
# The asyncio task that started each open write transaction. A task that holds
# SQLite's writer lock and then writes on a second connection waits out the
# whole busy timeout behind itself; ``current_task_holds_write`` lets a
# best-effort writer (the runtime audit) defer instead.
_WRITE_TASK = "seraph_write_task"
_tasks_holding_write: "weakref.WeakKeyDictionary[asyncio.Task, int]" = weakref.WeakKeyDictionary()
# Futures that ``wait_for_write_to_end`` callers await, one per holding task.
_write_end_waiters: "weakref.WeakKeyDictionary[asyncio.Task, asyncio.Future]" = weakref.WeakKeyDictionary()
_WRITE_STATEMENTS = ("BEGIN IMMEDIATE", "INSERT", "UPDATE", "DELETE", "REPLACE")
_CODE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) + os.sep


def _running_task() -> asyncio.Task | None:
    try:
        return asyncio.current_task()
    except RuntimeError:  # a worker thread without an event loop
        return None


def _note_write_start(conn, _cursor, statement, _parameters, _context, _executemany) -> None:
    if _WRITE_STARTED_AT not in conn.info and statement.lstrip()[:15].upper().startswith(_WRITE_STATEMENTS):
        conn.info[_WRITE_STARTED_AT] = time.monotonic()
        task = _running_task()
        # The task stays marked until checkin, not just to the COMMIT event:
        # that event fires before the DBAPI commit, while SQLite still holds
        # the lock. One mark per connection, however many transactions it runs.
        if task is not None and _WRITE_TASK not in conn.info:
            conn.info[_WRITE_TASK] = task
            _tasks_holding_write[task] = _tasks_holding_write.get(task, 0) + 1


def _release_write_task(info) -> None:
    task = info.pop(_WRITE_TASK, None)
    if task is None:
        return
    remaining = _tasks_holding_write.get(task, 0) - 1
    if remaining > 0:
        _tasks_holding_write[task] = remaining
    else:
        _tasks_holding_write.pop(task, None)
        _wake_write_end_waiter(task)


def _wake_write_end_waiter(task) -> None:
    waiter = _write_end_waiters.pop(task, None)
    if waiter is None or waiter.done():
        return
    try:
        # A connection's checkin can run on another thread (garbage collection).
        waiter.get_loop().call_soon_threadsafe(_resolve_waiter, waiter, task)
    except RuntimeError:  # that loop has closed: nothing can still be waiting
        pass


def _resolve_waiter(waiter: asyncio.Future, task) -> None:
    # Woken by a release: drop the done callback, or a long-lived holder that
    # defers on every pass collects one per wait. Not while a newer waiter for
    # the same task is registered: removal strips every copy, and that waiter
    # still needs the task's end to wake it.
    if task not in _write_end_waiters:
        task.remove_done_callback(_wake_write_end_waiter)
    if not waiter.done():
        waiter.set_result(None)


def current_task_holds_write() -> bool:
    """Whether the running task has a write transaction open on some connection.

    Counted from the first write statement until the connection is checked in.
    Sessions check in at commit and rollback. A connection kept checked out
    past its commit (``engine.connect()`` with a mid-life commit) still counts
    until it is returned, so a best-effort write deferred in that window is
    written later, not lost.

    A write on another connection would then wait for a lock its own caller
    holds: the full busy timeout, and then fail.
    """
    task = _running_task()
    return task is not None and _tasks_holding_write.get(task, 0) > 0


async def wait_for_write_to_end(task: asyncio.Task) -> None:
    """Return once ``task`` holds no open write transaction, or has finished.

    A connection the garbage collector reclaims without a checkin can keep a
    finished task's mark, so the task's end also releases the wait.

    ``task`` itself must never await this (directly, or through an untimed
    ``drain_tracked_tasks``) while it holds the write: it would wait on itself.
    """
    if task.done() or _tasks_holding_write.get(task, 0) <= 0:
        return
    waiter = _write_end_waiters.get(task)
    if waiter is None:
        waiter = asyncio.get_running_loop().create_future()
        _write_end_waiters[task] = waiter
        task.add_done_callback(_wake_write_end_waiter)
    await asyncio.shield(waiter)


def _write_call_site() -> str:
    # Async callers run SQLAlchemy inside a greenlet; their frames live on the
    # parent greenlet's stack, so walk the whole chain.
    import greenlet

    frames = []
    current = greenlet.getcurrent()
    while current is not None:
        frame = sys._getframe() if current is greenlet.getcurrent() else current.gr_frame
        while frame is not None:
            name = frame.f_code.co_filename
            if name.startswith(_CODE_ROOT) and "site-packages" not in name and name != __file__:
                frames.append(f"{name[len(_CODE_ROOT):]}:{frame.f_lineno}:{frame.f_code.co_name}")
            frame = frame.f_back
        current = current.parent
    return " <- ".join(frames[:4]) or "unknown"


def _warn_if_long_hold(started: float) -> None:
    held = time.monotonic() - started
    if held >= _WRITE_HOLD_WARN_SECONDS:
        logger.warning("SQLite writer lock held %.2fs by %s", held, _write_call_site())


def _report_write_hold(conn) -> None:
    # #1404: a connection invalidated mid-statement (a query cancelled by a
    # ``wait_for`` bound) has no live DBAPI connection. Reading ``conn.info``
    # would try to revalidate it and raise ``PendingRollbackError`` inside this
    # rollback event, aborting the rollback of the cancelled unit of work. Its
    # write-start mark stays on the pool record and is reported at checkin
    # (``_forget_write_start``, #1408).
    if conn.invalidated:
        return
    started = conn.info.pop(_WRITE_STARTED_AT, None)
    if started is not None:
        _warn_if_long_hold(started)


def _forget_write_start(_dbapi_connection, connection_record) -> None:
    # #1408: a mark still present here belongs to a write transaction that
    # ended without a commit/rollback report (its connection was invalidated
    # by a cancellation). Report a long hold before dropping the mark.
    _release_write_task(connection_record.info)
    started = connection_record.info.pop(_WRITE_STARTED_AT, None)
    if started is not None:
        _warn_if_long_hold(started)


def mark_write_transactions(sync_engine) -> None:
    """Track each transaction's first write, for ``transaction_wrote`` and the long-hold warning."""
    event.listen(sync_engine, "before_cursor_execute", _note_write_start)
    event.listen(sync_engine, "commit", _report_write_hold)
    event.listen(sync_engine, "rollback", _report_write_hold)
    event.listen(sync_engine, "checkin", _forget_write_start)


def create_database_engine(url: str) -> AsyncEngine:
    """Build a Seraph SQLite engine with the production pool and connection setup.

    The canonical engine below is built here. Tests build their per-test file
    databases with the same function, so they get the same pool, pragmas
    (foreign keys, WAL, busy timeout) and writer-lock diagnostics (#1222), and
    connections whose close releases their locks (#1361).
    """
    database_engine = create_async_engine(
        url,
        echo=settings.database_echo,
        connect_args={"check_same_thread": False, "async_creator_fn": open_connection},
        poolclass=OwningQueuePool,
        pool_size=20,
        max_overflow=0,
        pool_timeout=3,
        pool_pre_ping=True,
    )
    sync_engine = database_engine.sync_engine
    event.listen(sync_engine, "connect", _configure_sqlite_connection)
    event.listen(sync_engine, "checkout", _restore_sqlite_busy_timeout)
    mark_write_transactions(sync_engine)
    return database_engine


engine = create_database_engine(_db_url)


async def bound_lock_wait(session: AsyncSession, milliseconds: int) -> None:
    """Shorten SQLite's lock wait for the rest of this session's work.

    Only for best-effort writes on read paths (#702): a foreign writer then
    costs the request ``milliseconds`` instead of the standard busy timeout,
    and the caller degrades instead of queueing every request behind it. The
    pool restores the standard wait when the connection is next checked out.
    """
    connection = await session.connection()
    if connection.dialect.name != "sqlite":
        return
    sync_engine = connection.engine.sync_engine
    if not event.contains(sync_engine, "checkout", _restore_sqlite_busy_timeout):
        event.listen(sync_engine, "checkout", _restore_sqlite_busy_timeout)
    connection.info[_BOUNDED_LOCK_WAIT_MARKER] = True
    await connection.exec_driver_sql(f"PRAGMA busy_timeout={int(milliseconds)}")


def is_database_locked(exc: BaseException) -> bool:
    """Whether ``exc`` is SQLite lock contention rather than a real fault."""
    message = str(getattr(exc, "orig", None) or exc).lower()
    return "database is locked" in message or "database table is locked" in message


async def commit_or_defer(session: AsyncSession, milliseconds: int) -> bool:
    """Commit housekeeping done on a read path, or drop it under contention.

    Returns False (after rolling back) when another writer holds SQLite's lock
    for longer than ``milliseconds``; the caller must already present the
    outcome to its reader without relying on the write (#1074).
    """
    await bound_lock_wait(session, milliseconds)
    try:
        await session.commit()
    except OperationalError as exc:
        if not is_database_locked(exc):
            raise
        await session.rollback()
        return False
    return True


async_session_factory = sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)

_session_factory_override: ContextVar[Callable[[], AsyncSession] | None] = ContextVar(
    "seraph_session_factory_override", default=None
)

# A commit guard (#1025): a sync check run inside the transaction, before it
# commits, by every session ``session_scope`` opened while the guard was set in
# the opening task's context. The lifecycle uses it to fence each ``run_pass``
# step's own transactions to the live dispatch epoch. A raise rolls the
# transaction back. ``commit_guard(None)`` opens unguarded sessions inside a
# guarded scope (for status writes that must land while a domain is blocked).
_commit_guard: ContextVar[Callable[[object], None] | None] = ContextVar("seraph_commit_guard", default=None)
_COMMIT_GUARD_KEY = "seraph_commit_guard"


@contextmanager
def commit_guard(guard: Callable[[object], None] | None) -> Iterator[None]:
    token = _commit_guard.set(guard)
    try:
        yield
    finally:
        _commit_guard.reset(token)


def transaction_wrote(sync_session) -> bool:
    """Whether the session's open transaction already ran a lock-taking (write) statement.

    It reads the marker ``_note_write_start`` sets for a statement that starts
    with ``INSERT``/``UPDATE``/``DELETE``/``REPLACE``/``BEGIN IMMEDIATE`` (ORM
    flushes and executemany included). Known limit: a write whose SQL starts
    otherwise (a ``WITH ...`` CTE write, or a leading comment) is not marked,
    so a commit guard does not see it; Seraph's writers do not emit those.
    """
    if not sync_session.in_transaction():
        return False
    return _WRITE_STARTED_AT in sync_session.connection().info


def _run_commit_guard(sync_session) -> None:
    guard = sync_session.info.get(_COMMIT_GUARD_KEY)
    if guard is None:
        return
    # Pending ORM changes are written now, so the guard sees whether this transaction writes.
    # SQLAlchemy permits flush and SELECT in before_commit; the guard's read runs on the
    # transaction's own connection, so it adds no lock and no lock-ordering edge.
    sync_session.flush()
    guard(sync_session)


from sqlalchemy.orm import Session as _OrmSession  # noqa: E402

event.listen(_OrmSession, "before_commit", _run_commit_guard)


class StateProviderUnavailable(RuntimeError):
    """The canonical state provider is failed or shutting down (#1024)."""

    def __init__(self, reason_code: str = "state_provider_unavailable"):
        super().__init__(reason_code)
        self.reason_code = reason_code


# Tri-state ``get_session`` gate owned by the provider worker (#1024).
# ``None``: no worker is attached (tests, host CLIs, migrations, any process
# that never constructs the worker) and the gate is open, as before. While a
# worker is attached it is open in ``activating`` (init_db and the activation
# predicates need sessions) and ``active``; ``failed`` and ``deactivating``
# refuse typed before a session is yielded. ``maintenance`` (the in-process
# maintenance handoff, #1024) also refuses new sessions while in-flight ones
# drain and the state provider's maintenance step runs.
_STATE_GATE: list[str | None] = [None, None]
_CLOSED_GATES = frozenset({"failed", "deactivating", "maintenance"})


class _SessionCounter:
    """Default-factory sessions currently open, across threads and loops.

    The maintenance handoff waits for this to reach zero after the gate
    closed. A waiter is woken through its own loop (``call_soon_threadsafe``)
    when the last session closes: a cause, never a poll or a sleep.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.open = 0
        self.waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def admit(self) -> None:
        # The gate check and the count are one step under the lock, so a
        # session either counts before the gate closes or is refused.
        with self.lock:
            _require_state_gate_open()
            self.open += 1

    def leave(self) -> None:
        with self.lock:
            self.open -= 1
            waiters = self.waiters if self.open == 0 else []
            if waiters:
                self.waiters = []
        for loop, event in waiters:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # that waiter's loop already closed; it is gone

    async def drained(self, event: asyncio.Event | None = None) -> None:
        # ``event`` may also be set by its owner to stop waiting (shutdown abort).
        event = event or asyncio.Event()
        with self.lock:
            if self.open == 0:
                return
            self.waiters.append((asyncio.get_running_loop(), event))
        try:
            await event.wait()
        finally:
            with self.lock:
                self.waiters = [item for item in self.waiters if item[1] is not event]


_OPEN_SESSIONS = _SessionCounter()
# The state provider's own resume checks run while the gate is still
# ``maintenance``: only code inside ``state_provider_scope`` passes it. Tasks
# created inside the scope inherit it (a ContextVar); the resume step creates
# none beyond its predicates and audit write, and the bypass never applies to
# a ``failed`` or ``deactivating`` gate.
_STATE_PROVIDER_SCOPE: ContextVar[bool] = ContextVar("seraph_state_provider_scope", default=False)


# Maintenance control (#1024): while a step is still draining (nothing copied
# yet), only the authentication of the maintenance status and abort routes may
# open sessions through a ``maintenance`` gate; the drain waits for them too.
_MAINTENANCE_CONTROL_OPEN: list[bool] = [False]
_MAINTENANCE_CONTROL_SCOPE: ContextVar[bool] = ContextVar("seraph_maintenance_control_scope", default=False)


def set_maintenance_control(open_: bool) -> int:
    """Open or close control admission; returns the sessions open at that same instant."""
    with _OPEN_SESSIONS.lock:
        _MAINTENANCE_CONTROL_OPEN[0] = bool(open_)
        return _OPEN_SESSIONS.open


@contextmanager
def maintenance_control_scope() -> Iterator[None]:
    """Authenticate a maintenance status or abort request while a step drains."""
    token = _MAINTENANCE_CONTROL_SCOPE.set(True)
    try:
        yield
    finally:
        _MAINTENANCE_CONTROL_SCOPE.reset(token)


def open_session_count() -> int:
    """Default-factory sessions open right now (what a maintenance drain waits for)."""
    with _OPEN_SESSIONS.lock:
        return _OPEN_SESSIONS.open


@contextmanager
def state_provider_scope() -> Iterator[None]:
    """Let the state provider's resume predicates open sessions through a ``maintenance`` gate."""
    token = _STATE_PROVIDER_SCOPE.set(True)
    try:
        yield
    finally:
        _STATE_PROVIDER_SCOPE.reset(token)


def set_state_gate(state: str | None, reason_code: str | None = None) -> None:
    if state not in {None, "activating", "active", "failed", "deactivating", "maintenance"}:
        raise ValueError("unknown state gate")
    with _OPEN_SESSIONS.lock:
        _STATE_GATE[:] = [state, reason_code]


async def drain_open_sessions(wake: asyncio.Event | None = None) -> None:
    """Wait until every default-factory session closed, or ``wake`` is set by its owner.

    Only with the gate closed. The caller tells the two apart.
    """
    if _STATE_GATE[0] not in _CLOSED_GATES:
        raise RuntimeError("drain requires a closed state gate")
    await _OPEN_SESSIONS.drained(wake)


def state_gate() -> tuple[str | None, str | None]:
    return _STATE_GATE[0], _STATE_GATE[1]


def _require_state_gate_open() -> None:
    state, reason = _STATE_GATE
    if state == "maintenance" and (_STATE_PROVIDER_SCOPE.get() or (
            _MAINTENANCE_CONTROL_SCOPE.get() and _MAINTENANCE_CONTROL_OPEN[0])):
        return
    if state in _CLOSED_GATES:
        raise StateProviderUnavailable(reason or f"state_provider_{state}")


@contextmanager
def override_session_factory(
    factory: Callable[[], AsyncSession],
) -> Iterator[None]:
    """Override the database session factory only in the current task context.

    This is used by isolated runtime evaluations. Context variables keep live
    application requests running concurrently on the canonical workspace DB.
    Child tasks created by the isolated operation inherit the scoped factory.
    """
    token: Token[Callable[[], AsyncSession] | None] = _session_factory_override.set(
        factory
    )
    try:
        yield
    finally:
        _session_factory_override.reset(token)


OPERATOR_REQUIRED_TABLES = (
    "programme_digest_receipts",
    "programme_follow_through",
    "programme_finding_actions",
    "programme_notification_preferences",
    "sessions",
    "messages",
    "approval_requests",
    "audit_events",
    "workflow_run_states",
    "workflow_step_states",
    "queued_insights",
    "native_notification_outbox",
    "native_notification_delivery_attempts",
    "telegram_transport_states",
    "telegram_inbound_updates",
    "telegram_transport_outbox",
    "telegram_delivery_attempts",
    "telegram_task_callbacks",
    "guardian_interventions",
    "strategy_deltas",
    "guardian_source_watches",
    "guardian_source_baselines",
    "guardian_decision_packets",
    "guardian_inbox_dispositions",
    "guardian_inbox_actions",
    "github_followthrough_connections",
    "guardian_routines",
    "guardian_routine_versions",
    "work_board_routine_bindings",
    "procedure_v2_bindings",
    "memory_tombstones",
    "audio_ingress_jobs",
    "audio_consent_grants",
    "model_audio_documentation_attestations",
    "model_audio_documentation_sources",
    "work_board_tasks",
    "work_board_input_artifacts",
    "work_board_attempts",
    "work_board_review_intents",
    "work_board_links",
    "work_board_comments",
    "work_board_events",
    "work_board_evidence_dependencies",
    "work_board_proposals",
    "work_board_handoffs",
    "memory_proposals",
    "work_board_decision_receipts",
    "google_service_connections",
    "calendar_read_consents",
    "calendar_reschedule_consents",
    "mail_label_bindings",
    "mail_read_consents",
    "mail_message_bindings",
    "mail_watch_states",
    "calendar_event_bindings",
    "calendar_prep_receipts",
    "governed_schedule_bindings",
    "governed_schedule_occurrences",
    "repo_repair_source_packets",
    "repo_repair_proposals",
    "repo_repair_egress_consents",
)

_LEGACY_WORKFLOW_STATUS_MAP = {
    "completed": "succeeded",
    "succeeded": "succeeded",
    "failed": "failed",
    "degraded": "degraded",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "queued": "queued",
    "awaiting_approval": "awaiting_approval",
    "paused": "paused",
    "blocked": "blocked",
    "accepted": "accepted",
    "pending": "accepted",
}

_SINGLE_OPERATOR_PRINCIPAL_ID = "operator:single"


def _map_legacy_workflow_status(status: str | None) -> tuple[str, str | None]:
    """Map a legacy workflow status into the bounded durable state machine."""
    original_status = str(status or "unknown")
    if original_status == "running":
        return "blocked", "migration_requires_reconciliation"
    if original_status not in _LEGACY_WORKFLOW_STATUS_MAP:
        return "blocked", "legacy_status_unmapped"
    return _LEGACY_WORKFLOW_STATUS_MAP[original_status], None


async def _ensure_inference_group_lookup(conn) -> None:
    """Add and classify the private hint without rewriting financial evidence."""
    columns = {row[1] for row in (await conn.exec_driver_sql(
        "PRAGMA table_info(inference_cost_reservations)")).fetchall()}
    if not columns:
        return
    if "group_lookup_key" not in columns:
        await conn.exec_driver_sql(
            "ALTER TABLE inference_cost_reservations ADD COLUMN group_lookup_key VARCHAR")
    from types import SimpleNamespace
    from src.workflows.inference_group_lookup import classify_group_lookup, INDEX_NAME
    cursor = None
    while True:
        query = "SELECT * FROM inference_cost_reservations WHERE group_lookup_key IS NULL"
        parameters = {}
        if cursor is not None:
            query += " AND operation_id > :cursor"
            parameters["cursor"] = cursor
        result = await conn.execute(text(query + " ORDER BY operation_id LIMIT 128"), parameters)
        batch = result.mappings().all()
        if not batch:
            break
        for row in batch:
            await conn.execute(text("UPDATE inference_cost_reservations SET group_lookup_key = :key "
                "WHERE operation_id = :operation AND group_lookup_key IS NULL"),
                {"key": classify_group_lookup(SimpleNamespace(**row)), "operation": row["operation_id"]})
        cursor = batch[-1]["operation_id"]
    await conn.exec_driver_sql(f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} "
        "ON inference_cost_reservations (owner_id, group_lookup_key)")


async def _ensure_inference_ledger_v2_columns(conn) -> None:
    """Add the #1086 derived row digest and running totals (filled by the ledger writer)."""
    reservation_columns = {row[1] for row in (await conn.exec_driver_sql(
        "PRAGMA table_info(inference_cost_reservations)")).fetchall()}
    if reservation_columns and "ledger_row_digest" not in reservation_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE inference_cost_reservations ADD COLUMN ledger_row_digest VARCHAR")
    if reservation_columns:
        await conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_inference_cost_reservations_row_digest "
            "ON inference_cost_reservations (operation_id, ledger_row_digest)")
    owner_columns = {row[1] for row in (await conn.exec_driver_sql(
        "PRAGMA table_info(inference_accounting_owners)")).fetchall()}
    if owner_columns and "ledger_totals_json" not in owner_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE inference_accounting_owners ADD COLUMN ledger_totals_json VARCHAR NOT NULL DEFAULT ''")


async def _ensure_legacy_columns(conn) -> None:
    """Backfill columns for older local SQLite databases."""
    async def _table_columns(table_name: str) -> set[str]:
        result = await conn.exec_driver_sql(f"PRAGMA table_info({table_name})")
        return {row[1] for row in result.fetchall()}

    # #1309 slice 5: the connection a Reconnect replaces (bound at sign-in start).
    connector_columns = await _table_columns("connector_connections")
    if connector_columns and "replaces_connection_id" not in connector_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE connector_connections ADD COLUMN replaces_connection_id VARCHAR")

    goal_columns = await _table_columns("goals")
    if goal_columns and "revision" not in goal_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE goals ADD COLUMN revision INTEGER DEFAULT 1"
        )
    if goal_columns and "revision" in await _table_columns("goals"):
        await conn.exec_driver_sql(
            "UPDATE goals SET revision = 1 WHERE revision IS NULL OR revision < 1"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_goals_revision ON goals (revision)"
        )
    if goal_columns and "success_criterion_json" not in goal_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE goals ADD COLUMN success_criterion_json VARCHAR"
        )
    if goal_columns and "proactive_enabled" not in goal_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE goals ADD COLUMN proactive_enabled BOOLEAN DEFAULT 0"
        )
    if goal_columns and "proactive_enabled" in await _table_columns("goals"):
        await conn.exec_driver_sql(
            "UPDATE goals SET proactive_enabled = 0 WHERE proactive_enabled IS NULL"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_goals_proactive_enabled ON goals (proactive_enabled)"
        )
    goal_columns = await _table_columns("goals")
    if goal_columns and "owner_principal_id" not in goal_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE goals ADD COLUMN owner_principal_id VARCHAR"
        )
    if goal_columns and "owner_session_id" not in goal_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE goals ADD COLUMN owner_session_id VARCHAR"
        )
    if goal_columns and "admission_budget_json" not in goal_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE goals ADD COLUMN admission_budget_json VARCHAR"
        )
    if goal_columns and "owner_principal_id" in await _table_columns("goals"):
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_goals_owner_principal_id ON goals (owner_principal_id)"
        )
    if goal_columns and "owner_session_id" in await _table_columns("goals"):
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_goals_owner_session_id ON goals (owner_session_id)"
        )

    user_profile_columns = await _table_columns("user_profiles")
    if user_profile_columns and "tool_policy_mode" not in user_profile_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE user_profiles ADD COLUMN tool_policy_mode VARCHAR DEFAULT 'full'"
        )
    if user_profile_columns and "mcp_policy_mode" not in user_profile_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE user_profiles ADD COLUMN mcp_policy_mode VARCHAR DEFAULT 'full'"
        )
    if user_profile_columns and "approval_mode" not in user_profile_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE user_profiles ADD COLUMN approval_mode VARCHAR DEFAULT 'high_risk'"
        )

    queued_insight_columns = await _table_columns("queued_insights")
    if queued_insight_columns and "intervention_id" not in queued_insight_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE queued_insights ADD COLUMN intervention_id VARCHAR"
        )
    if queued_insight_columns and "session_id" not in queued_insight_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE queued_insights ADD COLUMN session_id VARCHAR"
        )
    if queued_insight_columns and "owner_principal_id" not in queued_insight_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE queued_insights ADD COLUMN owner_principal_id VARCHAR"
        )
    if queued_insight_columns and "operator_session_id" not in queued_insight_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE queued_insights ADD COLUMN operator_session_id VARCHAR"
        )
    if queued_insight_columns and "goal_revision" not in queued_insight_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE queued_insights ADD COLUMN goal_revision INTEGER"
        )
    if queued_insight_columns and "expiry_from" not in queued_insight_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE queued_insights ADD COLUMN expiry_from DATETIME"
        )

    guardian_intervention_columns = await _table_columns("guardian_interventions")
    if guardian_intervention_columns and "active_project" not in guardian_intervention_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE guardian_interventions ADD COLUMN active_project VARCHAR"
        )
    if guardian_intervention_columns and "active_project" in await _table_columns(
        "guardian_interventions"
    ):
        await conn.exec_driver_sql(
            """
            CREATE INDEX IF NOT EXISTS ix_guardian_interventions_active_project
            ON guardian_interventions (active_project)
            """
        )

    memory_columns = await _table_columns("memories")
    if memory_columns and "kind" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN kind VARCHAR DEFAULT 'fact'"
        )
    if memory_columns and "kind" in await _table_columns("memories"):
        await conn.exec_driver_sql(
            """
            UPDATE memories
            SET kind = CASE category
                WHEN 'preference' THEN 'preference'
                WHEN 'pattern' THEN 'pattern'
                WHEN 'goal' THEN 'goal'
                WHEN 'reflection' THEN 'reflection'
                ELSE 'fact'
            END
            WHERE kind IS NULL
               OR kind = ''
               OR (kind = 'fact' AND category IN ('preference', 'pattern', 'goal', 'reflection'))
            """
        )
    if memory_columns and "summary" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN summary VARCHAR"
        )
    if memory_columns and "confidence" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN confidence FLOAT DEFAULT 0.5"
        )
    if memory_columns and "importance" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN importance FLOAT DEFAULT 0.5"
        )
    if memory_columns and "reinforcement" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN reinforcement FLOAT DEFAULT 1.0"
        )
    if memory_columns and "status" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN status VARCHAR DEFAULT 'active'"
        )
    if memory_columns and "subject_entity_id" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN subject_entity_id VARCHAR"
        )
    if memory_columns and "project_entity_id" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN project_entity_id VARCHAR"
        )
    if memory_columns and "metadata_json" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN metadata_json VARCHAR"
        )
    if memory_columns and "scope_key" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN scope_key VARCHAR"
        )
    if memory_columns and "updated_at" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN updated_at DATETIME"
        )
        await conn.exec_driver_sql(
            "UPDATE memories SET updated_at = created_at WHERE updated_at IS NULL"
        )
    if memory_columns and "last_confirmed_at" not in memory_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE memories ADD COLUMN last_confirmed_at DATETIME"
        )

    async def _add_missing_columns(
        table_name: str,
        definitions: dict[str, str],
    ) -> set[str]:
        columns = await _table_columns(table_name)
        if not columns:
            return columns
        for column, sql_type in definitions.items():
            if column not in columns:
                await conn.exec_driver_sql(
                    f"ALTER TABLE {table_name} ADD COLUMN {column} {sql_type}"
                )
                columns.add(column)
        return columns

    await _add_missing_columns(
        "memory_snapshots",
        {"canonical_tombstone_revision": "VARCHAR"},
    )
    await _add_missing_columns("work_board_input_artifacts", {
        "document_metadata_json": "VARCHAR",
        "document_reserved_bytes": "INTEGER DEFAULT 0",
    })
    await _add_missing_columns("github_followthrough_connections", {
        "consent_id": "VARCHAR", "consent_owner_session_id": "VARCHAR",
        "consent_actions_json": "VARCHAR", "consent_issued_at": "DATETIME",
        "consent_expires_at": "DATETIME", "consent_connection_revision": "INTEGER",
        "consent_payload_digest": "VARCHAR", "consent_revoked_at": "DATETIME",
    })

    await _add_missing_columns(
        "guardian_decision_packets",
        {"inbox_pending": "BOOLEAN DEFAULT 0", "opportunity_snapshot_artifact_id": "VARCHAR",
         "opportunity_snapshot_sha256": "VARCHAR"},
    )
    await _add_missing_columns("goals", {
        "guardian_policy_json": "VARCHAR", "guardian_policy_revision": "INTEGER NOT NULL DEFAULT 0",
        "goal_programmes_json": "VARCHAR",
    })
    await _add_missing_columns("guardian_interventions", {
        "owner_principal_id": "VARCHAR", "original_root_id": "VARCHAR", "goal_id": "VARCHAR",
        "goal_revision": "INTEGER", "opportunity_id": "VARCHAR", "delivery_status": "VARCHAR",
        "outcome_binding_json": "VARCHAR", "feedback_revision": "INTEGER NOT NULL DEFAULT 0",
        "feedback_history_json": "VARCHAR",
        # Older intervention tables predate this existing nullable projection.
        "feedback_at": "DATETIME",
    })
    if await _table_columns("guardian_interventions"):
        await conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_guardian_interventions_opportunity_feedback "
            "ON guardian_interventions (intervention_type, owner_principal_id, original_root_id, goal_id, "
            "goal_revision, feedback_at, id)")
    if await _table_columns("guardian_opportunities"):
        await conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ux_guardian_opportunity_owner_dedupe "
                                   "ON guardian_opportunities (owner_principal_id, dedupe_key)")
        await conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_guardian_opportunity_owner_goal_created "
                                   "ON guardian_opportunities (owner_principal_id, goal_id, created_at, id)")
        await conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_guardian_opportunity_status_created "
                                   "ON guardian_opportunities (status, created_at, id)")
    if await _table_columns("guardian_decision_packets"):
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_guardian_decision_packets_inbox_pending_updated "
            "ON guardian_decision_packets (inbox_pending, updated_at, id)"
        )


    session_columns = await _add_missing_columns(
        "sessions",
        {"owner_principal_id": "VARCHAR", "continuity_task_id": "VARCHAR REFERENCES work_board_tasks(task_id)"},
    )
    if "continuity_task_id" in session_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_sessions_continuity_task_id ON sessions (continuity_task_id)"
        )
    if "owner_principal_id" in session_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_sessions_owner_principal_id "
            "ON sessions (owner_principal_id)"
        )
        # Prior to the owner column, sessions represented cockpit conversations
        # and service-bound placeholder references alike.  Only rows with a
        # persisted user/assistant transcript are provably conversations, so
        # claim those legacy rows for the canonical single operator.  Empty
        # placeholders created by service/job references remain ownerless and
        # remain blocked at authenticated ingress. The role label retained on
        # transcripts is migration metadata, never attributable to a new root.
        message_columns = await _table_columns("messages")
        if (
            message_columns
            and {"session_id", "role"}.issubset(message_columns)
            and bool(settings.operator_auth_secret or settings.operator_auth_secret_hash)
        ):
            await conn.exec_driver_sql(
                "UPDATE sessions SET owner_principal_id = "
                ":owner_principal_id "
                "WHERE owner_principal_id IS NULL AND EXISTS ("
                "SELECT 1 FROM messages "
                "WHERE messages.session_id = sessions.id "
                "AND messages.role IN ('user', 'assistant')"
                ")",
                {"owner_principal_id": _SINGLE_OPERATOR_PRINCIPAL_ID},
            )

    # #750 adds queryable lineage to the existing transcript and durable
    # surfaces.  The session primary key remains the canonical conversation;
    # these additive fields are receipts, never an alternate identity store.
    message_lineage_columns = await _add_missing_columns(
        "messages",
        {
            "conversation_id": "VARCHAR",
            "thread_id": "VARCHAR",
            "owner_principal_id": "VARCHAR",
            "operator_session_id": "VARCHAR",
            "device_id": "VARCHAR",
            "channel": "VARCHAR",
            "transport": "VARCHAR",
            "correlation_id": "VARCHAR",
            "causation_id": "VARCHAR",
            "attachment_refs_json": "VARCHAR DEFAULT '[]'",
        },
    )
    for column in (
        "conversation_id",
        "thread_id",
        "owner_principal_id",
        "operator_session_id",
        "correlation_id",
    ):
        if column in message_lineage_columns:
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_messages_{column} ON messages ({column})"
            )

    approval_lineage_columns = await _add_missing_columns(
        "approval_requests",
        {
            "conversation_id": "VARCHAR",
            "thread_id": "VARCHAR",
            "owner_principal_id": "VARCHAR",
            "operator_session_id": "VARCHAR",
            "device_id": "VARCHAR",
            "channel": "VARCHAR DEFAULT 'web'",
            "transport": "VARCHAR DEFAULT 'rest'",
            "correlation_id": "VARCHAR",
            "causation_id": "VARCHAR",
            "attachment_refs_json": "VARCHAR DEFAULT '[]'",
            "challenge": "VARCHAR",
            "action": "VARCHAR",
            "expires_at": "DATETIME",
        },
    )
    for column in (
        "conversation_id",
        "thread_id",
        "owner_principal_id",
        "operator_session_id",
        "correlation_id",
        "action",
        "expires_at",
    ):
        if column in approval_lineage_columns:
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_approval_requests_{column} "
                f"ON approval_requests ({column})"
            )

    outbox_lineage_columns = await _add_missing_columns(
        "native_notification_outbox",
        {
            "goal_id": "VARCHAR",
            "goal_revision": "INTEGER",
            "budget_period_key": "VARCHAR",
            "budget_limit": "INTEGER",
            "operator_session_id": "VARCHAR",
            "device_id": "VARCHAR",
            "channel": "VARCHAR DEFAULT 'native_notification'",
            "transport": "VARCHAR DEFAULT 'native_notification'",
            "conversation_id": "VARCHAR",
            "correlation_id": "VARCHAR",
            "causation_id": "VARCHAR",
            "attachment_refs_json": "VARCHAR DEFAULT '[]'",
            "degraded_state": "VARCHAR",
        },
    )
    for column in (
        "goal_id",
        "goal_revision",
        "budget_period_key",
        "budget_limit",
        "operator_session_id",
        "device_id",
        "channel",
        "transport",
        "conversation_id",
        "correlation_id",
        "causation_id",
        "degraded_state",
    ):
        if column in outbox_lineage_columns:
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_native_notification_outbox_{column} "
                f"ON native_notification_outbox ({column})"
            )

    insight_budget_columns = await _add_missing_columns(
        "queued_insights",
        {
            "goal_id": "VARCHAR",
            "goal_revision": "INTEGER",
            "budget_period_key": "VARCHAR",
            "budget_limit": "INTEGER",
        },
    )
    for column in ("goal_id", "goal_revision", "budget_period_key", "budget_limit"):
        if column in insight_budget_columns:
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_queued_insights_{column} "
                f"ON queued_insights ({column})"
            )

    proof_columns = await _add_missing_columns(
        "model_capability_proofs",
        {
            "receipt_id": "VARCHAR DEFAULT 'legacy-unbound'",
            # A syntactically bounded sentinel keeps legacy rows ORM-readable but
            # cannot authorize them because it is not linked to a real receipt.
            "receipt_hash": (
                "VARCHAR DEFAULT "
                "'0000000000000000000000000000000000000000000000000000000000000000'"
            ),
        },
    )
    if "receipt_id" in proof_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_model_capability_proofs_receipt_id "
            "ON model_capability_proofs (receipt_id)"
        )

    # #751 keeps the requested capability durable so restart/process recovery
    # cannot silently reinterpret an audio request as chat.
    audio_ingress_columns = await _add_missing_columns(
        "audio_ingress_jobs",
        {
            "requested_capability": "VARCHAR DEFAULT 'chat'",
            "provider_status": "VARCHAR DEFAULT 'unverified'",
            "transport_status": "VARCHAR DEFAULT 'unknown'",
            "transport_lease_id": "VARCHAR",
            "cleanup_status": "VARCHAR DEFAULT 'complete'",
            "workflow_job_id": "VARCHAR REFERENCES workflow_run_states(run_identity)",
            "execution_binding_digest": "VARCHAR",
            "revision": "INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0)",
        },
    )
    audio_grant_columns = await _add_missing_columns("audio_consent_grants", {"audio_execution_binding_json": "VARCHAR"})
    # Preserve exact original authority even when a legacy database cannot
    # acquire new table constraints through additive ALTER TABLE.
    if "workflow_job_id" in audio_ingress_columns:
        await conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ux_audio_ingress_jobs_workflow_job_id ON audio_ingress_jobs (workflow_job_id)")
        await conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS audio_binding_immutable
        BEFORE UPDATE OF workflow_job_id, execution_binding_digest ON audio_ingress_jobs
        WHEN OLD.workflow_job_id IS NOT NULL AND
        (NEW.workflow_job_id IS NOT OLD.workflow_job_id OR NEW.execution_binding_digest IS NOT OLD.execution_binding_digest)
        BEGIN SELECT RAISE(ABORT, 'audio binding is immutable'); END""")
    if "audio_execution_binding_json" in audio_grant_columns:
        await conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS audio_grant_binding_immutable
        BEFORE UPDATE OF audio_execution_binding_json ON audio_consent_grants
        WHEN OLD.audio_execution_binding_json IS NOT NULL AND
        NEW.audio_execution_binding_json IS NOT OLD.audio_execution_binding_json
        BEGIN SELECT RAISE(ABORT, 'audio grant binding is immutable'); END""")
    if "requested_capability" in audio_ingress_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_audio_ingress_jobs_requested_capability "
            "ON audio_ingress_jobs (requested_capability)"
        )
    for column in ("provider_status", "transport_status", "transport_lease_id", "cleanup_status"):
        if column in audio_ingress_columns:
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_audio_ingress_jobs_{column} "
                f"ON audio_ingress_jobs ({column})"
            )
    if "receipt_hash" in proof_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_model_capability_proofs_receipt_hash "
            "ON model_capability_proofs (receipt_hash)"
        )

    route_columns = await _add_missing_columns(
        "model_route_receipts",
        {
            "runtime_path": "VARCHAR DEFAULT 'legacy_unknown'",
            "fallback_used": "BOOLEAN DEFAULT 0",
            "fallback_reason_code": "VARCHAR",
            "degradation_codes_json": "VARCHAR DEFAULT '[]'",
            "cost_kind": "VARCHAR DEFAULT 'unknown'",
            "cost_amount": "FLOAT",
            "cost_currency": "VARCHAR",
            "cost_source": "VARCHAR",
            "cost_source_updated_at": "DATETIME",
            "usage_input_tokens": "INTEGER",
            "usage_output_tokens": "INTEGER",
            "usage_total_tokens": "INTEGER",
            # #1111: content origins of the request; NULL on older receipts.
            "content_origins_json": "VARCHAR",
        },
    )
    if "runtime_path" in route_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_model_route_receipts_runtime_path "
            "ON model_route_receipts (runtime_path)"
        )

    await _add_missing_columns(
        "model_route_attempt_receipts",
        {
            "degradation_code": "VARCHAR",
            "usage_input_tokens": "INTEGER",
            "usage_output_tokens": "INTEGER",
            "usage_total_tokens": "INTEGER",
            "cost_kind": "VARCHAR DEFAULT 'unknown'",
            "cost_amount": "FLOAT",
            "cost_currency": "VARCHAR",
            "cost_source": "VARCHAR",
            "cost_source_updated_at": "DATETIME",
        },
    )

    # #743 adds the durable invocation contract to the existing workflow state
    # table.  The migration is additive: legacy workflow projections retain
    # their original status/payload and are handled by the legacy serializer;
    # only rows admitted through DurableJobRepository receive a binding and
    # participate in the typed lifecycle.
    workflow_job_columns = await _add_missing_columns(
        "workflow_run_states",
        {
            "record_schema_version": "INTEGER DEFAULT 1",
            "parent_job_id": "VARCHAR",
            "parent_fencing_token": "INTEGER",
            "job_kind": "VARCHAR DEFAULT 'workflow'",
            "owner_kind": "VARCHAR DEFAULT 'legacy'",
            "owner_principal_id": "VARCHAR",
            "service_id": "VARCHAR",
            # Keep execution conversation and browser operator authentication
            # as separate durable bindings for recovery authorization.
            "conversation_id": "VARCHAR",
            "operator_session_id": "VARCHAR",
            "goal_id": "VARCHAR",
            "goal_revision": "INTEGER",
            "plan_revision": "INTEGER",
            "candidate_id": "VARCHAR",
            "source_task_id": "VARCHAR",
            "composition_binding_json": "VARCHAR",
            "selected_context_reserved_bytes": "INTEGER",
            "capability_version": "VARCHAR DEFAULT 'workflow-v1'",
            "input_digest": "VARCHAR",
            "authority_digest": "VARCHAR",
            "budget_digest": "VARCHAR",
            "idempotency_scope": "VARCHAR",
            "idempotency_key": "VARCHAR",
            "idempotency_binding": "VARCHAR",
            "priority": "INTEGER DEFAULT 50",
            "dependencies_json": "VARCHAR DEFAULT '[]'",
            "resource_claims_json": "VARCHAR DEFAULT '[]'",
            "declared_authority_json": "VARCHAR",
            "deadline_at": "DATETIME",
            "lease_owner": "VARCHAR",
            "lease_expires_at": "DATETIME",
            "fencing_token": "INTEGER DEFAULT 0",
            "revision": "INTEGER DEFAULT 0",
            "attempt_count": "INTEGER DEFAULT 0",
            "max_attempts": "INTEGER DEFAULT 1",
            "failure_reason": "VARCHAR",
            "checkpoint_receipts_json": "VARCHAR DEFAULT '[]'",
            "artifact_receipts_json": "VARCHAR DEFAULT '[]'",
            "effect_receipts_json": "VARCHAR DEFAULT '[]'",
            "github_read_revision_json": "VARCHAR",
            "github_read_observation_history_json": "VARCHAR",
            "github_capacity_closure_json": "VARCHAR",
            "result_digest": "VARCHAR",
            "result_summary": "VARCHAR",
        },
    )
    for column in ("conversation_id", "operator_session_id"):
        if column in workflow_job_columns:
            await conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_workflow_run_states_{column} "
                f"ON workflow_run_states ({column})"
            )
    if workflow_job_columns:
        # On a fresh workspace metadata.create_all owns table/index creation.
        # This pre-create migration only indexes an already existing table.
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_workflow_run_states_source_task "
            "ON workflow_run_states (job_kind, owner_principal_id, operator_session_id, source_task_id)"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_workflow_run_states_selected_context_quota "
            "ON workflow_run_states (job_kind, owner_principal_id, selected_context_reserved_bytes)"
        )
    if workflow_job_columns and "revision" in await _table_columns("workflow_run_states"):
        await conn.exec_driver_sql(
            "UPDATE workflow_run_states SET revision = 0 "
            "WHERE revision IS NULL OR revision < 0"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_workflow_run_states_revision "
            "ON workflow_run_states (revision)"
        )
    # ``_add_missing_columns`` returns the existing set as well as newly added
    # columns, so this index is recreated on every startup even when a prior
    # migration already added the idempotency fields.
    if workflow_job_columns and "idempotency_binding" in workflow_job_columns:
        # Never let the unique index hide or discard a legacy dedupe conflict.
        # Ambiguous bindings need operator reconciliation while the table is
        # still readable; creating the index first would abort startup with a
        # backend-specific integrity error and obscure the affected rows.
        duplicate_bindings = await conn.exec_driver_sql(
            "SELECT idempotency_binding, COUNT(*) "
            "FROM workflow_run_states "
            "WHERE idempotency_binding IS NOT NULL "
            "GROUP BY idempotency_binding "
            "HAVING COUNT(*) > 1"
        )
        if duplicate_bindings.fetchall():
            duplicate_rows = await conn.exec_driver_sql(
                "SELECT id, status, run_fingerprint, metadata_json, idempotency_binding "
                "FROM workflow_run_states "
                "WHERE idempotency_binding IN ("
                "SELECT idempotency_binding FROM workflow_run_states "
                "WHERE idempotency_binding IS NOT NULL "
                "GROUP BY idempotency_binding HAVING COUNT(*) > 1"
                ")"
            )
            for row in duplicate_rows.fetchall():
                metadata = {}
                if row[3]:
                    try:
                        parsed = json.loads(row[3])
                        if isinstance(parsed, dict):
                            metadata = parsed
                    except (TypeError, json.JSONDecodeError):
                        metadata = {}
                metadata["durable_job_migration"] = {
                    "version": 1,
                    "original_status": str(row[1] or "unknown"),
                    "original_payload_digest": str(row[2] or ""),
                    "original_idempotency_binding": str(row[4] or ""),
                    "idempotency_conflict": True,
                    "preserved": True,
                    "operator_action": "reconcile_duplicate_idempotency_binding",
                }
                await conn.exec_driver_sql(
                    "UPDATE workflow_run_states SET status = 'blocked', "
                    "failure_reason = 'idempotency_binding_conflict', "
                    "record_schema_version = 2, idempotency_binding = NULL, "
                    "metadata_json = :metadata "
                    "WHERE id = :id",
                    {
                        "metadata": json.dumps(metadata, ensure_ascii=True, sort_keys=True),
                        "id": row[0],
                    },
                )
            # Each conflict is now a visible blocked v2 row with its original
            # binding retained in migration metadata. Clearing only the
            # ambiguous index value lets the new unique index protect future
            # admissions without dropping or silently merging either row.
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "ux_workflow_run_states_idempotency_binding "
            "ON workflow_run_states (idempotency_binding) "
            "WHERE idempotency_binding IS NOT NULL"
        )
        legacy_result = await conn.exec_driver_sql(
            "SELECT id, status, run_fingerprint, metadata_json "
            "FROM workflow_run_states "
            "WHERE record_schema_version = 1 AND idempotency_binding IS NULL"
        )
        legacy_rows = legacy_result.fetchall()
        for row in legacy_rows:
            metadata = {}
            if row[3]:
                try:
                    parsed = json.loads(row[3])
                    if isinstance(parsed, dict):
                        metadata = parsed
                except (TypeError, json.JSONDecodeError):
                    metadata = {}
            migration_marker = metadata.get("durable_job_migration")
            if isinstance(migration_marker, dict) and migration_marker.get("version") == 1:
                continue
            original_status = str(row[1] or "unknown")
            migrated_status, failure_reason = _map_legacy_workflow_status(original_status)
            metadata["durable_job_migration"] = {
                "version": 1,
                "original_status": original_status,
                "original_payload_digest": str(row[2] or ""),
                "preserved": True,
            }
            await conn.exec_driver_sql(
                "UPDATE workflow_run_states SET status = :status, "
                "failure_reason = :failure_reason, metadata_json = :metadata "
                "WHERE id = :id",
                {
                    "status": migrated_status,
                    "failure_reason": failure_reason,
                    "metadata": json.dumps(metadata, ensure_ascii=True, sort_keys=True),
                    "id": row[0],
                },
            )

async def _ensure_operator_session_columns(conn) -> None:
    """Add the stable-owner bearer tombstone marker before table indexes load.

    Existing SQLite workspaces need an additive non-null server-default column
    before ``SQLModel.metadata.create_all`` materializes the model index. The
    information-schema branch keeps the same migration safe for PostgreSQL
    deployments without changing any existing session rows.
    """

    dialect = str(getattr(conn.dialect, "name", "")).lower()
    if dialect == "sqlite":
        result = await conn.exec_driver_sql("PRAGMA table_info(operator_sessions)")
        existing = {row[1] for row in result.fetchall()}
    else:
        result = await conn.exec_driver_sql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'operator_sessions'"
        )
        existing = {row[0] for row in result.fetchall()}
    if not existing:
        return
    if "operator_identity_id" not in existing:
        await conn.exec_driver_sql(
            "ALTER TABLE operator_sessions ADD COLUMN operator_identity_id VARCHAR"
        )
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_operator_sessions_operator_identity_id "
        "ON operator_sessions (operator_identity_id)"
    )
    if "is_bearer_tombstone" not in existing:
        if dialect == "sqlite":
            await conn.exec_driver_sql(
                "ALTER TABLE operator_sessions ADD COLUMN "
                "is_bearer_tombstone BOOLEAN NOT NULL DEFAULT 0"
            )
        else:
            await conn.exec_driver_sql(
                "ALTER TABLE operator_sessions ADD COLUMN "
                "is_bearer_tombstone BOOLEAN NOT NULL DEFAULT FALSE"
            )
    default_literal = "0" if dialect == "sqlite" else "FALSE"
    await conn.exec_driver_sql(
        "UPDATE operator_sessions SET is_bearer_tombstone = "
        f"{default_literal} WHERE is_bearer_tombstone IS NULL"
    )
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_operator_sessions_is_bearer_tombstone "
        "ON operator_sessions (is_bearer_tombstone)"
    )
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_operator_sessions_replacement_state "
        "ON operator_sessions (replaced_by_id, is_bearer_tombstone, revoked_at)"
    )


async def _ensure_vault_owner(conn) -> None:
    columns = {row[1] for row in (await conn.exec_driver_sql("PRAGMA table_info(secrets)")).fetchall()}
    if not columns:
        return
    if "owner_principal_id" not in columns:
        await conn.exec_driver_sql("ALTER TABLE secrets ADD COLUMN owner_principal_id VARCHAR")
    if "revoked_at" not in columns:
        await conn.exec_driver_sql("ALTER TABLE secrets ADD COLUMN revoked_at DATETIME")
    await conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_secrets_owner_principal_id ON secrets (owner_principal_id)")
    await conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_secrets_revoked_at ON secrets (revoked_at)")


OPERATOR_PRINCIPAL_SCHEMA = 900
# #1211 R3: written once by the legacy owner retirement (``cutover.run_legacy_retirement``), never by
# ``init_db``. Releases up to v2026.12.2 refuse any workspace above 900, so going back needs the
# pre-retirement backup.
LEGACY_RETIRED_SCHEMA = 901


async def _ensure_operator_principals(conn) -> None:
    """Forward-only owner migration; never transfer old execution envelopes.

    Legacy bearer authority is revoked before the principal-required issuance
    fence is installed. An old binary therefore cannot authenticate old tokens
    or insert a new shared-role session into this SQLite workspace.
    """
    if conn.dialect.name != "sqlite":
        raise RuntimeError("operator principal migration requires canonical SQLite")
    version = (await conn.exec_driver_sql("PRAGMA user_version")).scalar_one()
    if version > LEGACY_RETIRED_SCHEMA:
        raise RuntimeError("workspace requires a newer compatible runtime; restore backup for downgrade")
    columns = {row[1] for row in (await conn.exec_driver_sql("PRAGMA table_info(operator_sessions)")).fetchall()}
    if not columns:
        return
    migrating = "principal_id" not in columns
    if migrating:
        await conn.exec_driver_sql("ALTER TABLE operator_sessions ADD COLUMN principal_id VARCHAR")
        await conn.exec_driver_sql("ALTER TABLE operator_sessions ADD COLUMN legacy_owner_principal_id VARCHAR")
        # These two credential key formats are emitted by paired_edge.py and
        # telegram_transport.py. Invalidate only exact legacy generations; old
        # readers ignore revoked_at, so their ciphertext must also be unusable.
        secret_columns = {row[1] for row in (await conn.exec_driver_sql("PRAGMA table_info(secrets)")).fetchall()}
        if {"key", "encrypted_value", "revoked_at", "owner_principal_id"}.issubset(secret_columns):
            await conn.exec_driver_sql(
                "UPDATE secrets SET revoked_at = CURRENT_TIMESTAMP, encrypted_value = 'revoked:operator-principal-migration' "
                "WHERE owner_principal_id IS NULL AND revoked_at IS NULL AND ("
                "(substr(key,1,20) = 'seraph-node-pairing-' AND length(key) = 60 AND substr(key,21) NOT GLOB '*[^0-9a-f]*') OR "
                "(substr(key,1,25) = 'telegram.transport.token:' AND length(key) = 89 AND substr(key,26) NOT GLOB '*[^0-9a-f]*'))"
            )
        await conn.exec_driver_sql(
            "UPDATE operator_sessions SET principal_id = 'operator:root:' || id, "
            "legacy_owner_principal_id = CASE WHEN is_bearer_tombstone = 0 THEN 'operator:single' ELSE NULL END, "
            "revoked_at = COALESCE(revoked_at, CURRENT_TIMESTAMP)"
        )
    invalid = (await conn.exec_driver_sql(
        "SELECT id FROM operator_sessions WHERE principal_id IS NULL "
        "OR principal_id NOT LIKE 'operator:root:%' OR length(principal_id) < 20 "
        "OR length(principal_id) > 128 OR substr(principal_id, 15) GLOB '*[^A-Za-z0-9_-]*' LIMIT 1"
    )).first()
    duplicate = (await conn.exec_driver_sql(
        "SELECT principal_id FROM operator_sessions GROUP BY principal_id HAVING count(*) > 1 LIMIT 1"
    )).first()
    if invalid or duplicate:
        raise RuntimeError("operator_principal_migration_required: malformed or duplicate principal; restore backup")
    await conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ix_operator_sessions_principal_id ON operator_sessions (principal_id)")
    for event in ("INSERT", "UPDATE OF principal_id"):
        trigger = "operator_principal_required_" + ("insert" if event == "INSERT" else "update")
        await conn.exec_driver_sql(
            f"CREATE TRIGGER IF NOT EXISTS {trigger} BEFORE {event} ON operator_sessions "
            "WHEN NEW.principal_id IS NULL OR NEW.principal_id NOT LIKE 'operator:root:%' "
            "OR length(NEW.principal_id) < 20 OR length(NEW.principal_id) > 128 "
            "OR substr(NEW.principal_id, 15) GLOB '*[^A-Za-z0-9_-]*' "
            "BEGIN SELECT RAISE(ABORT, 'operator_principal_migration_required'); END"
        )
    # Never lowered: a retired workspace (901) keeps its forward-only marker.
    await conn.exec_driver_sql(f"PRAGMA user_version = {max(int(version), OPERATOR_PRINCIPAL_SCHEMA)}")


async def _ensure_telegram_transport_columns(conn) -> None:
    """Add fields introduced after the initial #752 transport migration.

    ``SQLModel.metadata.create_all`` creates new tables but does not alter an
    existing SQLite table.  Keep this additive and idempotent so a workspace
    that already exercised the provider-free transport can restart safely
    after lease/readback hardening lands.
    """
    definitions = {
        "telegram_task_callbacks": {
            "workflow_run_id": "VARCHAR",
            "workflow_binding_digest": "VARCHAR",
        },
        "telegram_transport_states": {
            "last_update_at": "DATETIME",
            "last_error": "VARCHAR",
            "capture_binding_json": "VARCHAR",
        },
        "telegram_transport_outbox": {
            "task_control_markup_json": "VARCHAR",
            "task_control_markup_digest": "VARCHAR",
            "lease_owner": "VARCHAR",
            "lease_expires_at": "DATETIME",
            "fencing_token": "INTEGER DEFAULT 0",
            "deadline_at": "DATETIME",
            "cancelled_at": "DATETIME",
        },
        "telegram_delivery_attempts": {
            "lease_owner": "VARCHAR",
            "fencing_token": "INTEGER DEFAULT 0",
        },
    }
    for table_name, columns_to_add in definitions.items():
        result = await conn.exec_driver_sql(f"PRAGMA table_info({table_name})")
        existing = {row[1] for row in result.fetchall()}
        if not existing:
            continue
        for column, sql_type in columns_to_add.items():
            if column not in existing:
                await conn.exec_driver_sql(
                    f"ALTER TABLE {table_name} ADD COLUMN {column} {sql_type}"
                )


async def _ensure_m5_indexes(conn) -> None:
    """Reassert the bounded M5 lookup indexes on an existing workspace."""

    # Recovery keeps the blocked/expired source projection and writes a new
    # proposal generation with the same preview digest.  Replace the original
    # pre-recovery index shape on existing SQLite workspaces before recreating
    # it with the terminal-row exclusion.
    await conn.exec_driver_sql(
        "DROP INDEX IF EXISTS ux_memory_proposals_owner_attempt_preview"
    )
    statements = (
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_memory_proposals_owner_attempt_preview "
        "ON memory_proposals (owner_principal_id, owner_session_id, source_task_id, source_attempt_id, preview_text_digest) "
        "WHERE preview_text_digest IS NOT NULL AND status NOT IN ('blocked', 'expired')",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_memory_proposals_owner_attempt_no_learning "
        "ON memory_proposals (owner_principal_id, owner_session_id, source_task_id, source_attempt_id) "
        "WHERE status = 'no_learning'",
        "CREATE INDEX IF NOT EXISTS ix_memory_proposals_exact_comparison "
        "ON memory_proposals (owner_principal_id, owner_session_id, goal_id, goal_revision, "
        "capability_id, capability_version, typed_input_digest, source_context_digest, status, proposal_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_work_board_decision_receipts_binding "
        "ON work_board_decision_receipts (receipt_binding_digest)",
        "CREATE INDEX IF NOT EXISTS ix_work_board_decision_receipts_exact_intent "
        "ON work_board_decision_receipts (owner_principal_id, owner_session_id, later_task_id, "
        "later_task_revision, task_intent_digest, goal_id, goal_revision, capability_id, "
        "capability_version, typed_input_digest, source_context_digest, receipt_id)",
    )
    for statement in statements:
        await conn.exec_driver_sql(statement)


async def _ensure_m5_columns(conn) -> None:
    """Additive M5 columns for workspaces created by an earlier M5 build."""

    result = await conn.exec_driver_sql("PRAGMA table_info(memory_proposals)")
    existing = {row[1] for row in result.fetchall()}
    columns_to_add = {
        "candidate_set_digest": "VARCHAR DEFAULT ''",
        "acceptance_binding_digest": "VARCHAR",
        "artifact_ref": "VARCHAR",
        "artifact_digest": "VARCHAR",
        "rollback_reason": "VARCHAR DEFAULT ''",
        "recovered_from_proposal_id": "VARCHAR",
    }
    for column_name, sql_type in columns_to_add.items():
        if existing and column_name not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE memory_proposals ADD COLUMN {column_name} {sql_type}"
            )

    result = await conn.exec_driver_sql("PRAGMA table_info(work_board_decision_receipts)")
    receipt_columns = {row[1] for row in result.fetchall()}
    if receipt_columns and "candidate_set_digest" not in receipt_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE work_board_decision_receipts ADD COLUMN candidate_set_digest VARCHAR DEFAULT ''"
        )
    if receipt_columns and "receipt_integrity_mac" not in receipt_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE work_board_decision_receipts ADD COLUMN receipt_integrity_mac VARCHAR"
        )


async def _ensure_repo_repair_columns(conn) -> None:
    """Install additive repository-repair provenance columns before ``create_all``.

    The repair tables are new on current workspaces, but local Seraph
    databases are upgraded in place.  Keep this migration additive and
    fail-closed: existing rows receive only bounded metadata defaults; no
    source or model content is synthesized during migration.
    """

    definitions = {
        "repo_repair_source_packets": {
            "owner_principal_id": "VARCHAR DEFAULT ''",
            "owner_session_id": "VARCHAR DEFAULT ''",
            "work_board_task_id": "VARCHAR DEFAULT ''",
            "work_board_attempt_id": "VARCHAR DEFAULT ''",
            "workflow_run_id": "VARCHAR DEFAULT ''",
            "goal_id": "VARCHAR DEFAULT ''",
            "goal_revision": "INTEGER DEFAULT 1",
            "input_digest": "VARCHAR DEFAULT ''",
            "repository_ref": "VARCHAR DEFAULT ''",
            "base_snapshot_digest": "VARCHAR DEFAULT ''",
            "source_manifest_digest": "VARCHAR DEFAULT ''",
            "artifact_id": "VARCHAR DEFAULT ''",
            "artifact_sha256": "VARCHAR DEFAULT ''",
            "manifest_json": "VARCHAR DEFAULT '{}'",
            "state": "VARCHAR DEFAULT 'inspected'",
            "revision": "INTEGER DEFAULT 1",
            "created_at": "DATETIME",
            "updated_at": "DATETIME",
        },
        "repo_repair_proposals": {
            "operation_key": "VARCHAR DEFAULT ''",
            "owner_principal_id": "VARCHAR DEFAULT ''",
            "owner_session_id": "VARCHAR DEFAULT ''",
            "work_board_task_id": "VARCHAR DEFAULT ''",
            "work_board_attempt_id": "VARCHAR DEFAULT ''",
            "workflow_run_id": "VARCHAR DEFAULT ''",
            "goal_id": "VARCHAR DEFAULT ''",
            "goal_revision": "INTEGER DEFAULT 1",
            "repository_ref": "VARCHAR DEFAULT ''",
            "base_snapshot_digest": "VARCHAR DEFAULT ''",
            "source_packet_id": "VARCHAR DEFAULT ''",
            "source_digest": "VARCHAR DEFAULT ''",
            "model_runtime_path": "VARCHAR DEFAULT 'strategist_agent'",
            "model_profile_id": "VARCHAR DEFAULT ''",
            "model_request_digest": "VARCHAR DEFAULT ''",
            "model_output_digest": "VARCHAR DEFAULT ''",
            "model_response_artifact_id": "VARCHAR",
            "model_response_artifact_sha256": "VARCHAR",
            "patch_artifact_id": "VARCHAR DEFAULT ''",
            "patch_sha256": "VARCHAR DEFAULT ''",
            "allowed_paths_json": "VARCHAR DEFAULT '[]'",
            "test_args_json": "VARCHAR DEFAULT '[]'",
            "request_digest": "VARCHAR DEFAULT ''",
            "authority_digest": "VARCHAR DEFAULT ''",
            "approval_id": "VARCHAR",
            "approval_fingerprint": "VARCHAR",
            "last_receipt_id": "VARCHAR",
            "status": "VARCHAR DEFAULT 'prepared'",
            "safe_metadata_json": "VARCHAR DEFAULT '{}'",
            "expires_at": "DATETIME",
            "revision": "INTEGER DEFAULT 1",
            "created_at": "DATETIME",
            "updated_at": "DATETIME",
        },
        "repo_repair_egress_consents": {
            "owner_principal_id": "VARCHAR DEFAULT ''",
            "owner_session_id": "VARCHAR DEFAULT ''",
            "work_board_task_id": "VARCHAR DEFAULT ''",
            "work_board_attempt_id": "VARCHAR DEFAULT ''",
            "workflow_run_id": "VARCHAR DEFAULT ''",
            "source_packet_id": "VARCHAR DEFAULT ''",
            "source_digest": "VARCHAR DEFAULT ''",
            "source_manifest_digest": "VARCHAR DEFAULT ''",
            "goal_id": "VARCHAR DEFAULT ''",
            "goal_revision": "INTEGER DEFAULT 1",
            "input_digest": "VARCHAR DEFAULT ''",
            "runtime_path": "VARCHAR DEFAULT 'strategist_agent'",
            "effective_profile_id": "VARCHAR DEFAULT ''",
            "effective_upstream": "VARCHAR DEFAULT ''",
            "maximum_input_bytes": "INTEGER DEFAULT 65536",
            "maximum_output_tokens": "INTEGER DEFAULT 4096",
            "iteration_id": "VARCHAR",
            "egress_envelope_schema": "VARCHAR",
            "egress_envelope_artifact_ref": "VARCHAR",
            "egress_envelope_sha256": "VARCHAR",
            "diagnostics_sha256": "VARCHAR",
            "redaction_version": "VARCHAR",
            "serialized_request_sha256": "VARCHAR",
            "request_route_digest": "VARCHAR",
            "combined_input_bytes": "INTEGER",
            "diagnostics_acknowledged": "BOOLEAN DEFAULT 0",
            "expires_at": "DATETIME",
            "state": "VARCHAR DEFAULT 'active'",
            "revision": "INTEGER DEFAULT 1",
            "consent_digest": "VARCHAR DEFAULT ''",
            "request_key": "VARCHAR DEFAULT ''",
            "request_digest": "VARCHAR DEFAULT ''",
            "created_at": "DATETIME",
            "updated_at": "DATETIME",
        },
    }
    for table_name, columns_to_add in definitions.items():
        result = await conn.exec_driver_sql(f"PRAGMA table_info({table_name})")
        existing = {row[1] for row in result.fetchall()}
        if not existing:
            continue
        for column, sql_type in columns_to_add.items():
            if column not in existing:
                await conn.exec_driver_sql(
                    f"ALTER TABLE {table_name} ADD COLUMN {column} {sql_type}"
                )


async def _ensure_repo_repair_indexes(conn) -> None:
    """Reassert repair provenance indexes on an upgraded SQLite workspace."""

    statements = (
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_repo_repair_source_packets_job_input "
        "ON repo_repair_source_packets (workflow_run_id, input_digest)",
        "CREATE INDEX IF NOT EXISTS ix_repo_repair_source_packets_owner_state "
        "ON repo_repair_source_packets (owner_principal_id, owner_session_id, state, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_repo_repair_proposals_owner_operation "
        "ON repo_repair_proposals (owner_principal_id, owner_session_id, workflow_run_id, operation_key)",
        "CREATE INDEX IF NOT EXISTS ix_repo_repair_proposals_owner_status "
        "ON repo_repair_proposals (owner_principal_id, owner_session_id, status, expires_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_repo_repair_egress_consents_owner_request "
        "ON repo_repair_egress_consents (owner_principal_id, owner_session_id, request_key)",
        "CREATE INDEX IF NOT EXISTS ix_repo_repair_egress_consents_job_state "
        "ON repo_repair_egress_consents (workflow_run_id, state, expires_at)",
    )
    for statement in statements:
        await conn.exec_driver_sql(statement)


async def _ensure_calendar_columns(conn) -> None:
    """Install calendar columns and fences before metadata indexes are created.

    Existing workspaces may predate the consent idempotency columns, and
    ``create_all`` would try to create the model's partial unique index before
    an additive migration could inspect legacy rows.  Add the columns and
    reject an already ambiguous nonempty key explicitly; preserving both
    authority rows is safer than silently choosing one.
    """

    consent_result = await conn.exec_driver_sql("PRAGMA table_info(calendar_read_consents)")
    consent_columns = {row[1] for row in consent_result.fetchall()}
    if consent_columns:
        if "creation_idempotency_key" not in consent_columns:
            await conn.exec_driver_sql(
                "ALTER TABLE calendar_read_consents ADD COLUMN creation_idempotency_key VARCHAR DEFAULT ''"
            )
        if "creation_request_digest" not in consent_columns:
            await conn.exec_driver_sql(
                "ALTER TABLE calendar_read_consents ADD COLUMN creation_request_digest VARCHAR DEFAULT ''"
            )
        duplicate = await conn.exec_driver_sql(
            "SELECT 1 FROM calendar_read_consents "
            "WHERE TRIM(COALESCE(creation_idempotency_key, '')) <> '' "
            "GROUP BY owner_principal_id, owner_session_id, creation_idempotency_key "
            "HAVING COUNT(*) > 1 LIMIT 1"
        )
        if duplicate.fetchone() is not None:
            raise RuntimeError(
                "calendar consent creation idempotency collision requires explicit "
                "owner/session reconciliation before startup"
            )
        await conn.exec_driver_sql(
            "DROP INDEX IF EXISTS ux_calendar_read_consents_creation_idempotency"
        )
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX ux_calendar_read_consents_creation_idempotency "
            "ON calendar_read_consents (owner_principal_id, owner_session_id, creation_idempotency_key) "
            "WHERE creation_idempotency_key <> ''"
        )

    connection_result = await conn.exec_driver_sql(
        "PRAGMA table_info(google_service_connections)"
    )
    connection_columns = {row[1] for row in connection_result.fetchall()}
    if connection_columns and "verified_setup_job_id" not in connection_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE google_service_connections ADD COLUMN verified_setup_job_id VARCHAR"
        )
        # Older development snapshots used a broader temporary index name;
        # remove it before materializing the SQLModel field's canonical index.
        await conn.exec_driver_sql(
            "DROP INDEX IF EXISTS ix_google_service_connections_verified_setup_job"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_google_service_connections_verified_setup_job_id "
            "ON google_service_connections (verified_setup_job_id)"
        )


async def _ensure_connection_sync_columns(conn) -> None:
    """Rerunnable additive metadata on existing connection and grant owners."""
    definitions = {
        "google_service_connections": {
            "sync_active_job_id": "VARCHAR",
            "sync_scope_digest": "VARCHAR NOT NULL DEFAULT ''",
            "sync_cursor_job_id": "VARCHAR",
            "sync_cursor_page": "INTEGER NOT NULL DEFAULT 0",
            "sync_cursor_revision": "INTEGER NOT NULL DEFAULT 0",
        },
        "mail_read_consents": {"sync_metadata_limit": "INTEGER NOT NULL DEFAULT 0"},
        "calendar_read_consents": {"sync_metadata_limit": "INTEGER NOT NULL DEFAULT 0"},
    }
    for table, definitions_for_table in definitions.items():
        result = await conn.exec_driver_sql(f"PRAGMA table_info({table})")
        columns = {row[1] for row in result.fetchall()}
        if not columns:
            continue
        for column, sql_type in definitions_for_table.items():
            if column not in columns:
                await conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")


async def _ensure_mail_columns(conn) -> None:
    """Install additive Mail columns independently from Calendar migrations.

    Mail and Calendar share the connection table, but their migration helpers
    must remain separately attributable so a legacy Calendar-only workspace
    cannot accidentally depend on the Mail source rollout (and vice versa).
    """

    connection_result = await conn.exec_driver_sql(
        "PRAGMA table_info(google_service_connections)"
    )
    connection_columns = {row[1] for row in connection_result.fetchall()}
    if connection_columns:
        for column_name, sql_type in {
            "declared_scopes_json": "VARCHAR DEFAULT '[]'",
            "provider_scopes_json": "VARCHAR DEFAULT '[]'",
            "scope_status": "VARCHAR DEFAULT 'scope_unverified'",
            "revoke_idempotency_key": "VARCHAR",
            "revoke_request_digest": "VARCHAR",
        }.items():
            if column_name not in connection_columns:
                await conn.exec_driver_sql(
                    f"ALTER TABLE google_service_connections ADD COLUMN {column_name} {sql_type}"
                )

    consent_result = await conn.exec_driver_sql("PRAGMA table_info(mail_read_consents)")
    consent_columns = {row[1] for row in consent_result.fetchall()}
    if consent_columns:
        for column_name, sql_type in {
            "revoke_idempotency_key": "VARCHAR",
            "revoke_request_digest": "VARCHAR",
        }.items():
            if column_name not in consent_columns:
                await conn.exec_driver_sql(
                    f"ALTER TABLE mail_read_consents ADD COLUMN {column_name} {sql_type}"
                )

    binding_result = await conn.exec_driver_sql("PRAGMA table_info(mail_message_bindings)")
    binding_columns = {row[1] for row in binding_result.fetchall()}
    if binding_columns:
        for column_name, sql_type in {
            "source_consent_id": "VARCHAR",
            "source_consent_revision": "INTEGER",
            "source_label_scope_digest": "VARCHAR",
        }.items():
            if column_name not in binding_columns:
                await conn.exec_driver_sql(
                    f"ALTER TABLE mail_message_bindings ADD COLUMN {column_name} {sql_type}"
                )

    # Indexes are intentionally additive and idempotent.  Existing rows may
    # have NULL source bindings; those remain fail-closed until a new scan
    # binds them to an explicit consent.  A legacy workspace can lack one or
    # more Mail tables entirely, so never create an index against a table that
    # ``create_all`` has not materialized yet.
    if connection_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_google_service_connections_revoke_idempotency_key "
            "ON google_service_connections (revoke_idempotency_key)"
        )
    if consent_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_mail_read_consents_revoke_idempotency_key "
            "ON mail_read_consents (revoke_idempotency_key)"
        )
    if binding_columns:
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_mail_message_bindings_source_consent_id "
            "ON mail_message_bindings (source_consent_id)"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_mail_message_bindings_source_consent_revision "
            "ON mail_message_bindings (source_consent_revision)"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_mail_message_bindings_source_label_scope_digest "
            "ON mail_message_bindings (source_label_scope_digest)"
        )


async def _ensure_guardian_inbox_columns(conn) -> None:
    """Additive columns for durable guardian inbox action history."""

    result = await conn.exec_driver_sql("PRAGMA table_info(guardian_inbox_actions)")
    existing = {row[1] for row in result.fetchall()}
    if existing and "safe_reason" not in existing:
        await conn.exec_driver_sql(
            "ALTER TABLE guardian_inbox_actions ADD COLUMN safe_reason VARCHAR"
        )


async def _ensure_fts5_table(
    conn,
    *,
    table_name: str,
    create_sql: str,
    expected_tokenizer_marker: str = "remove_diacritics 2",
    drop_triggers: tuple[str, ...] = (),
) -> None:
    """Create an FTS5 table or recreate it when upgrading its tokenizer."""
    row = (
        await conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (table_name,),
        )
    ).first()
    if row is not None and expected_tokenizer_marker not in str(row[0] or "").lower():
        for trigger_name in drop_triggers:
            await conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS {trigger_name}")
        await conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table_name}")
    await conn.exec_driver_sql(create_sql)


async def _ensure_search_indexes(conn) -> None:
    table_rows = (
        await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('memories', 'memory_facts', 'memory_entities', 'memory_episodes')"
        )
    ).all()
    existing_tables = {str(row[0]) for row in table_rows if row and row[0]}
    memories_exists = "memories" in existing_tables
    memory_facts_exists = "memory_facts" in existing_tables and "memory_entities" in existing_tables
    memory_episodes_exists = "memory_episodes" in existing_tables
    await conn.exec_driver_sql(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS session_recall_fts USING fts5(
            entry_key UNINDEXED,
            session_id UNINDEXED,
            entry_type UNINDEXED,
            source_label UNINDEXED,
            text,
            created_at UNINDEXED
        )
        """
    )

    if memories_exists:
        await _ensure_fts5_table(
            conn,
            table_name="memory_fts",
            create_sql="""
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    memory_id UNINDEXED,
                    summary,
                    content,
                    tokenize='unicode61 remove_diacritics 2'
                )
            """,
            drop_triggers=("memory_fts_ai", "memory_fts_au", "memory_fts_ad"),
        )
    if memory_facts_exists:
        await _ensure_fts5_table(
            conn,
            table_name="memory_facts_fts",
            create_sql="""
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_facts_fts USING fts5(
                    fact_id UNINDEXED,
                    owner_identity_id UNINDEXED,
                    entity_name,
                    predicate,
                    value_text,
                    tokenize='unicode61 remove_diacritics 2'
                )
            """,
            drop_triggers=(
                "memory_facts_fts_ai",
                "memory_facts_fts_au",
                "memory_facts_fts_ad",
                "memory_facts_fts_entity_au",
            ),
        )
    if memory_episodes_exists:
        await _ensure_fts5_table(
            conn,
            table_name="memory_episodes_fts",
            create_sql="""
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_episodes_fts USING fts5(
                    episode_id UNINDEXED,
                    summary,
                    content,
                    tokenize='unicode61 remove_diacritics 2'
                )
            """,
            drop_triggers=(
                "memory_episodes_fts_ai",
                "memory_episodes_fts_au",
                "memory_episodes_fts_ad",
            ),
        )

    trigger_statements: list[str] = []
    if memories_exists:
        trigger_statements.extend(
            (
                """
                CREATE TRIGGER IF NOT EXISTS memory_fts_ai
                AFTER INSERT ON memories
                WHEN NEW.status = 'active'
                BEGIN
                    INSERT INTO memory_fts (memory_id, summary, content)
                    VALUES (NEW.id, COALESCE(NEW.summary, ''), COALESCE(NEW.content, ''));
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memory_fts_au
                AFTER UPDATE OF summary, content, status ON memories
                BEGIN
                    DELETE FROM memory_fts WHERE memory_id = OLD.id;
                    INSERT INTO memory_fts (memory_id, summary, content)
                    SELECT NEW.id, COALESCE(NEW.summary, ''), COALESCE(NEW.content, '')
                    WHERE NEW.status = 'active';
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memory_fts_ad
                AFTER DELETE ON memories
                BEGIN
                    DELETE FROM memory_fts WHERE memory_id = OLD.id;
                END
                """,
            )
        )
    if memory_facts_exists:
        trigger_statements.extend(
            (
                """
                CREATE TRIGGER IF NOT EXISTS memory_facts_fts_ai
                AFTER INSERT ON memory_facts
                WHEN NEW.status = 'active'
                BEGIN
                    INSERT INTO memory_facts_fts (fact_id, owner_identity_id, entity_name, predicate, value_text)
                    VALUES (
                        NEW.fact_id,
                        NEW.owner_identity_id,
                        COALESCE((SELECT canonical_name FROM memory_entities WHERE id = NEW.entity_id), ''),
                        COALESCE(NEW.predicate, ''),
                        COALESCE(NEW.value_text, '')
                    );
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memory_facts_fts_au
                AFTER UPDATE OF owner_identity_id, entity_id, predicate, value_text, status ON memory_facts
                BEGIN
                    DELETE FROM memory_facts_fts WHERE fact_id = OLD.fact_id;
                    INSERT INTO memory_facts_fts (fact_id, owner_identity_id, entity_name, predicate, value_text)
                    SELECT
                        NEW.fact_id,
                        NEW.owner_identity_id,
                        COALESCE((SELECT canonical_name FROM memory_entities WHERE id = NEW.entity_id), ''),
                        COALESCE(NEW.predicate, ''),
                        COALESCE(NEW.value_text, '')
                    WHERE NEW.status = 'active';
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memory_facts_fts_ad
                AFTER DELETE ON memory_facts
                BEGIN
                    DELETE FROM memory_facts_fts WHERE fact_id = OLD.fact_id;
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memory_facts_fts_entity_au
                AFTER UPDATE OF canonical_name ON memory_entities
                BEGIN
                    DELETE FROM memory_facts_fts
                    WHERE fact_id IN (SELECT fact_id FROM memory_facts WHERE entity_id = OLD.id);
                    INSERT INTO memory_facts_fts (fact_id, owner_identity_id, entity_name, predicate, value_text)
                    SELECT
                        fact_id,
                        owner_identity_id,
                        COALESCE(NEW.canonical_name, ''),
                        COALESCE(predicate, ''),
                        COALESCE(value_text, '')
                    FROM memory_facts
                    WHERE entity_id = NEW.id
                      AND status = 'active';
                END
                """,
            )
        )
    if memory_episodes_exists:
        trigger_statements.extend(
            (
                """
                CREATE TRIGGER IF NOT EXISTS memory_episodes_fts_ai
                AFTER INSERT ON memory_episodes
                BEGIN
                    INSERT INTO memory_episodes_fts (episode_id, summary, content)
                    VALUES (NEW.id, COALESCE(NEW.summary, ''), COALESCE(NEW.content, ''));
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memory_episodes_fts_au
                AFTER UPDATE OF summary, content ON memory_episodes
                BEGIN
                    DELETE FROM memory_episodes_fts WHERE episode_id = OLD.id;
                    INSERT INTO memory_episodes_fts (episode_id, summary, content)
                    VALUES (NEW.id, COALESCE(NEW.summary, ''), COALESCE(NEW.content, ''));
                END
                """,
                """
                CREATE TRIGGER IF NOT EXISTS memory_episodes_fts_ad
                AFTER DELETE ON memory_episodes
                BEGIN
                    DELETE FROM memory_episodes_fts WHERE episode_id = OLD.id;
                END
                """,
            )
        )
    trigger_statements.extend((
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_sessions_ai
        AFTER INSERT ON sessions
        BEGIN
            INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
            VALUES ('session:' || NEW.id, NEW.id, 'title', 'title', COALESCE(NEW.title, ''), COALESCE(NEW.updated_at, NEW.created_at));
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_sessions_au
        AFTER UPDATE OF title, updated_at ON sessions
        BEGIN
            DELETE FROM session_recall_fts WHERE entry_key = 'session:' || OLD.id;
            INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
            VALUES ('session:' || NEW.id, NEW.id, 'title', 'title', COALESCE(NEW.title, ''), COALESCE(NEW.updated_at, NEW.created_at));
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_sessions_ad
        AFTER DELETE ON sessions
        BEGIN
            DELETE FROM session_recall_fts WHERE entry_key = 'session:' || OLD.id;
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_messages_ai
        AFTER INSERT ON messages
        WHEN NEW.role IN ('user', 'assistant')
        BEGIN
            INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
            VALUES ('message:' || NEW.id, NEW.session_id, 'message', NEW.role, COALESCE(NEW.content, ''), NEW.created_at);
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_messages_au
        AFTER UPDATE OF role, content, session_id, created_at ON messages
        BEGIN
            DELETE FROM session_recall_fts WHERE entry_key = 'message:' || OLD.id;
            INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
            SELECT 'message:' || NEW.id, NEW.session_id, 'message', NEW.role, COALESCE(NEW.content, ''), NEW.created_at
            WHERE NEW.role IN ('user', 'assistant');
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_messages_ad
        AFTER DELETE ON messages
        BEGIN
            DELETE FROM session_recall_fts WHERE entry_key = 'message:' || OLD.id;
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_episodes_ai
        AFTER INSERT ON memory_episodes
        WHEN NEW.session_id IS NOT NULL AND NEW.episode_type != 'conversation'
        BEGIN
            INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
            VALUES (
                'episode:' || NEW.id,
                NEW.session_id,
                'event',
                COALESCE(NEW.episode_type, 'event'),
                TRIM(COALESCE(NEW.summary, '') || CHAR(10) || COALESCE(NEW.content, '')),
                COALESCE(NEW.observed_at, NEW.created_at)
            );
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_episodes_au
        AFTER UPDATE OF session_id, episode_type, summary, content, observed_at, created_at ON memory_episodes
        BEGIN
            DELETE FROM session_recall_fts WHERE entry_key = 'episode:' || OLD.id;
            INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
            SELECT
                'episode:' || NEW.id,
                NEW.session_id,
                'event',
                COALESCE(NEW.episode_type, 'event'),
                TRIM(COALESCE(NEW.summary, '') || CHAR(10) || COALESCE(NEW.content, '')),
                COALESCE(NEW.observed_at, NEW.created_at)
            WHERE NEW.session_id IS NOT NULL AND NEW.episode_type != 'conversation';
        END
        """,
        """
        CREATE TRIGGER IF NOT EXISTS session_recall_episodes_ad
        AFTER DELETE ON memory_episodes
        BEGIN
            DELETE FROM session_recall_fts WHERE entry_key = 'episode:' || OLD.id;
        END
        """,
    ))
    for statement in trigger_statements:
        await conn.exec_driver_sql(statement)

    await conn.exec_driver_sql("DELETE FROM session_recall_fts")
    await conn.exec_driver_sql(
        """
        INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
        SELECT
            'session:' || id,
            id,
            'title',
            'title',
            COALESCE(title, ''),
            COALESCE(updated_at, created_at)
        FROM sessions
        """
    )
    await conn.exec_driver_sql(
        """
        INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
        SELECT
            'message:' || id,
            session_id,
            'message',
            role,
            COALESCE(content, ''),
            created_at
        FROM messages
        WHERE role IN ('user', 'assistant')
        """
    )
    await conn.exec_driver_sql(
        """
        INSERT INTO session_recall_fts (entry_key, session_id, entry_type, source_label, text, created_at)
        SELECT
            'episode:' || id,
            session_id,
            'event',
            COALESCE(episode_type, 'event'),
            TRIM(COALESCE(summary, '') || CHAR(10) || COALESCE(content, '')),
            COALESCE(observed_at, created_at)
        FROM memory_episodes
        WHERE session_id IS NOT NULL
          AND episode_type != 'conversation'
        """
    )
    if memories_exists:
        await conn.exec_driver_sql("DELETE FROM memory_fts")
        await conn.exec_driver_sql(
            """
            INSERT INTO memory_fts (memory_id, summary, content)
            SELECT
                id,
                COALESCE(summary, ''),
                COALESCE(content, '')
            FROM memories
            WHERE status = 'active'
            """
        )
    if memory_facts_exists:
        await conn.exec_driver_sql("DELETE FROM memory_facts_fts")
        await conn.exec_driver_sql(
            """
            INSERT INTO memory_facts_fts (fact_id, owner_identity_id, entity_name, predicate, value_text)
            SELECT
                f.fact_id,
                f.owner_identity_id,
                COALESCE(e.canonical_name, ''),
                COALESCE(f.predicate, ''),
                COALESCE(f.value_text, '')
            FROM memory_facts AS f
            LEFT JOIN memory_entities AS e ON e.id = f.entity_id
            WHERE f.status = 'active'
            """
        )
    if memory_episodes_exists:
        await conn.exec_driver_sql("DELETE FROM memory_episodes_fts")
        await conn.exec_driver_sql(
            """
            INSERT INTO memory_episodes_fts (episode_id, summary, content)
            SELECT
                id,
                COALESCE(summary, ''),
                COALESCE(content, '')
            FROM memory_episodes
            """
        )


async def _ensure_memory_indexes(conn) -> None:
    await conn.exec_driver_sql(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ix_memories_kind_scope_key_unique
        ON memories (kind, scope_key)
        WHERE scope_key IS NOT NULL
        """
    )


async def _ensure_work_board_indexes(conn) -> None:
    """Add the M2 attempt uniqueness fences to existing workspaces."""

    # SQLModel metadata does not retrofit ``index=True`` columns added by an
    # ALTER TABLE on an existing workspace.  Review expiry is a bounded
    # scheduler sweep, so keep the upgraded schema indexed explicitly.
    await conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_work_board_tasks_review_expires_at "
        "ON work_board_tasks (review_expires_at)"
    )
    await conn.exec_driver_sql(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_work_board_attempts_active_task
        ON work_board_attempts (task_id)
        WHERE ended_at IS NULL
        """
    )
    # Handoff rows are immutable versions.  Older WIP databases used a
    # parent/child-only uniqueness key, which would discard a later verified
    # attempt.  Remove that obsolete index before installing the versioned
    # identity; the canonical row data remains intact.
    await conn.exec_driver_sql(
        "DROP INDEX IF EXISTS ux_work_board_handoffs_parent_child"
    )
    # Proposal idempotency is scoped to the exact parent revision. Older M4
    # workspaces may have either the revision-scoped index or the stricter
    # task-lifetime index. Upgrade both to the issue contract while preserving
    # historical rows. If malformed legacy data already has duplicate rows
    # for the exact scoped key, leave the rows intact and let the proposal
    # kernel return its typed reconciliation conflict.
    proposal_index = await conn.exec_driver_sql(
        "PRAGMA index_info(ux_work_board_proposals_idempotency)"
    )
    proposal_index_columns = [row[2] for row in proposal_index.fetchall()]
    expected_proposal_index_columns = [
        "owner_principal_id",
        "owner_session_id",
        "parent_task_id",
        "parent_revision",
        "kind",
        "idempotency_key",
    ]
    if proposal_index_columns != expected_proposal_index_columns:
        duplicate_result = await conn.exec_driver_sql(
            "SELECT owner_principal_id, owner_session_id, parent_task_id, parent_revision, kind, idempotency_key "
            "FROM work_board_proposals "
            "GROUP BY owner_principal_id, owner_session_id, parent_task_id, parent_revision, kind, idempotency_key "
            "HAVING COUNT(*) > 1 LIMIT 1"
        )
        if not duplicate_result.fetchone():
            await conn.exec_driver_sql("DROP INDEX IF EXISTS ux_work_board_proposals_idempotency")
            await conn.exec_driver_sql(
                """
                CREATE UNIQUE INDEX ux_work_board_proposals_idempotency
                ON work_board_proposals (
                    owner_principal_id,
                    owner_session_id,
                    parent_task_id,
                    parent_revision,
                    kind,
                    idempotency_key
                )
                """
            )
    # A prior WIP created this name without link_id.  SQLite's IF NOT EXISTS
    # would preserve that weaker shape, so recreate it to match the canonical
    # WorkBoardHandoff metadata exactly.
    await conn.exec_driver_sql(
        "DROP INDEX IF EXISTS ux_work_board_handoffs_version"
    )
    await conn.exec_driver_sql(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_work_board_handoffs_version
        ON work_board_handoffs (
            owner_principal_id,
            owner_session_id,
            parent_task_id,
            child_task_id,
            link_id,
            source_attempt_id,
            source_task_revision
        )
        """
    )


async def _ensure_work_board_columns(conn) -> None:
    """Additive columns for existing canonical board workspaces."""

    proposal_result = await conn.exec_driver_sql('PRAGMA table_info(work_board_proposals)')
    proposal_columns = {row[1] for row in proposal_result.fetchall()}
    for column, sql_type in (("opportunity_id", "VARCHAR"), ("opportunity_revision", "INTEGER")):
        if proposal_columns and column not in proposal_columns:
            await conn.exec_driver_sql(f"ALTER TABLE work_board_proposals ADD COLUMN {column} {sql_type}")
    if proposal_columns:
        await conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS ux_work_board_proposals_opportunity ON work_board_proposals (opportunity_id)")
    if proposal_columns and 'evidence_use_snapshot_json' not in proposal_columns:
        await conn.exec_driver_sql('ALTER TABLE work_board_proposals ADD COLUMN evidence_use_snapshot_json VARCHAR')

    result = await conn.exec_driver_sql("PRAGMA table_info(work_board_events)")
    event_columns = {row[1] for row in result.fetchall()}
    for column in ("mutation_idempotency_key", "mutation_request_digest"):
        if event_columns and column not in event_columns:
            await conn.exec_driver_sql(
                f"ALTER TABLE work_board_events ADD COLUMN {column} VARCHAR"
            )
    if event_columns:
        # create_all does not add indexes to existing tables. NULL ordinary
        # events remain compatible; explicit owner-scoped keys are unique.
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_work_board_events_mutation_key "
            "ON work_board_events (owner_principal_id, owner_session_id, mutation_idempotency_key)"
        )

    result = await conn.exec_driver_sql("PRAGMA table_info(work_board_attempts)")
    columns = {row[1] for row in result.fetchall()}
    attempt_additions = {
        "admitted_method_json": "VARCHAR",
        "cancel_requested_at": "DATETIME",
        "parent_handoff_context_json": "VARCHAR DEFAULT '[]'",
        "parent_handoff_digest": "VARCHAR",
    }
    for column, sql_type in attempt_additions.items():
        if columns and column not in columns:
            await conn.exec_driver_sql(
                f"ALTER TABLE work_board_attempts ADD COLUMN {column} {sql_type}"
            )
    task_result = await conn.exec_driver_sql("PRAGMA table_info(work_board_tasks)")
    task_columns = {row[1] for row in task_result.fetchall()}
    task_additions = {
        "priority_explicit": "BOOLEAN NOT NULL DEFAULT 0",
        "admitted_method_json": "VARCHAR",
        "input_artifact_id": "VARCHAR",
        "channel_capture_origin_json": "VARCHAR",
        "pipeline_operation_id": "VARCHAR",
        "pipeline_slot": "VARCHAR",
        "review_expires_at": "DATETIME",
        "review_request_attempt_id": "VARCHAR",
        "review_request_fence": "INTEGER",
        "review_request_revision": "INTEGER",
        "review_request_digest": "VARCHAR",
        "review_request_evidence_json": "VARCHAR DEFAULT '[]'",
        "review_requested_at": "DATETIME",
    }
    for column, sql_type in task_additions.items():
        if task_columns and column not in task_columns:
            await conn.exec_driver_sql(
                f"ALTER TABLE work_board_tasks ADD COLUMN {column} {sql_type}"
            )
    if task_columns:
        # One-time legacy backfill: new review projections always persist an
        # expiry, so a NULL value identifies a row created before this
        # migration.  The predicate becomes false after this update and never
        # resets a later review window on startup.
        await conn.exec_driver_sql(
            "UPDATE work_board_tasks SET review_expires_at = "
            "datetime('now', '+7 days') "
            "WHERE status = 'review' AND review_expires_at IS NULL"
        )
    review_intent_result = await conn.exec_driver_sql(
        "PRAGMA table_info(work_board_review_intents)"
    )
    review_intent_columns = {row[1] for row in review_intent_result.fetchall()}
    if review_intent_columns and "workflow_run_id" not in review_intent_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE work_board_review_intents ADD COLUMN workflow_run_id VARCHAR DEFAULT ''"
        )
    if review_intent_columns:
        await conn.exec_driver_sql(
            "UPDATE work_board_review_intents SET workflow_run_id = ("
            "SELECT workflow_run_id FROM work_board_attempts a "
            "WHERE a.attempt_id = work_board_review_intents.attempt_id "
            "AND a.task_id = work_board_review_intents.task_id LIMIT 1) "
            "WHERE workflow_run_id IS NULL OR workflow_run_id = ''"
        )
    proposal_result = await conn.exec_driver_sql("PRAGMA table_info(work_board_proposals)")
    proposal_columns = {row[1] for row in proposal_result.fetchall()}
    proposal_additions = {
        "request_digest": "VARCHAR DEFAULT ''",
        "capability_id": "VARCHAR DEFAULT 'strategist_agent'",
        "capability_version": "VARCHAR DEFAULT ''",
        "authority_digest": "VARCHAR DEFAULT ''",
        "grant_revision": "INTEGER DEFAULT 1",
        "input_digest": "VARCHAR DEFAULT ''",
        "route_id": "VARCHAR DEFAULT 'strategist_agent'",
        "admission_job_id": "VARCHAR DEFAULT ''",
        "effect_id_digest": "VARCHAR DEFAULT ''",
        "provider_contact_started": "BOOLEAN DEFAULT 0",
        "provider_contact_state": "VARCHAR DEFAULT 'not_started'",
    }
    for column, sql_type in proposal_additions.items():
        if proposal_columns and column not in proposal_columns:
            await conn.exec_driver_sql(
                f"ALTER TABLE work_board_proposals ADD COLUMN {column} {sql_type}"
            )
    if proposal_columns:
        # Legacy proposal rows predate the durable operation binding.  Give
        # each one a stable private identity before SQLModel creates the
        # unique index; never reuse an empty value across rows.
        await conn.exec_driver_sql(
            "UPDATE work_board_proposals SET admission_job_id = "
            "'legacy:proposal:' || proposal_id "
            "WHERE admission_job_id IS NULL OR admission_job_id = ''"
        )
    handoff_result = await conn.exec_driver_sql("PRAGMA table_info(work_board_handoffs)")
    handoff_columns = {row[1] for row in handoff_result.fetchall()}
    handoff_additions = {
        "schema_version": "VARCHAR DEFAULT 'work_board_handoff.v1'",
        "link_id": "VARCHAR",
        # Older WIP rows only retained the workflow run, so add an explicit
        # empty sentinel first. The backfill binds only a unique exact
        # run/task match; unprovable history stays unverified.
        "source_attempt_id": "VARCHAR NOT NULL DEFAULT ''",
        "source_task_revision": "INTEGER DEFAULT 1",
        "risks_json": "VARCHAR DEFAULT '[]'",
    }
    added_source_attempt_id = bool(
        handoff_columns and "source_attempt_id" not in handoff_columns
    )
    for column, sql_type in handoff_additions.items():
        if handoff_columns and column not in handoff_columns:
            await conn.exec_driver_sql(
                f"ALTER TABLE work_board_handoffs ADD COLUMN {column} {sql_type}"
            )
    if added_source_attempt_id:
        attempt_result = await conn.exec_driver_sql(
            "PRAGMA table_info(work_board_attempts)"
        )
        attempt_columns = {row[1] for row in attempt_result.fetchall()}
        if {"attempt_id", "task_id", "workflow_run_id"}.issubset(attempt_columns):
            # A run ID identifies one source attempt only if it matches a
            # unique attempt for the parent. Ambiguous or missing history
            # retains the empty sentinel and fails normal proof validation.
            await conn.exec_driver_sql(
                "UPDATE work_board_handoffs SET source_attempt_id = ("
                "SELECT a.attempt_id FROM work_board_attempts a "
                "WHERE a.task_id = work_board_handoffs.parent_task_id "
                "AND a.workflow_run_id = work_board_handoffs.workflow_run_id "
                "LIMIT 1) WHERE source_attempt_id = '' AND ("
                "SELECT COUNT(*) FROM work_board_attempts a "
                "WHERE a.task_id = work_board_handoffs.parent_task_id "
                "AND a.workflow_run_id = work_board_handoffs.workflow_run_id"
                ") = 1"
            )
    if handoff_columns:
        await conn.exec_driver_sql(
            "UPDATE work_board_handoffs SET schema_version = 'work_board_handoff.v1' "
            "WHERE schema_version IS NULL OR schema_version = ''"
        )
    link_result = await conn.exec_driver_sql("PRAGMA table_info(work_board_links)")
    link_columns = {row[1] for row in link_result.fetchall()}
    if link_columns and "current_handoff_id" not in link_columns:
        await conn.exec_driver_sql(
            "ALTER TABLE work_board_links ADD COLUMN current_handoff_id VARCHAR"
        )
    if handoff_columns:
        # Existing handoffs were one-row-per-dependency.  Bind them to the
        # canonical link once; later attempts/revisions append new immutable
        # versions instead of overwriting this history.
        await conn.exec_driver_sql(
            "UPDATE work_board_handoffs SET link_id = ("
            "SELECT link_id FROM work_board_links l "
            "WHERE l.parent_task_id = work_board_handoffs.parent_task_id "
            "AND l.child_task_id = work_board_handoffs.child_task_id "
            "AND l.owner_principal_id = work_board_handoffs.owner_principal_id "
            "AND l.owner_session_id = work_board_handoffs.owner_session_id "
            "LIMIT 1) WHERE link_id IS NULL OR link_id = ''"
        )


async def _ensure_work_board_routine_binding(conn) -> None:
    """Keep the M6 preview/create binding additive on existing workspaces."""

    result = await conn.exec_driver_sql(
        "PRAGMA table_info(work_board_routine_bindings)"
    )
    existing = {row[1] for row in result.fetchall()}
    additions = {
        "routine_id": "VARCHAR",
        "install_job_id": "VARCHAR",
        "state": "VARCHAR DEFAULT 'pending'",
        "recovery_reason": "VARCHAR",
        "revision": "INTEGER DEFAULT 1",
        "updated_at": "DATETIME",
    }
    for column, sql_type in additions.items():
        if existing and column not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE work_board_routine_bindings ADD COLUMN {column} {sql_type}"
            )
    if existing:
        await conn.exec_driver_sql(
            "UPDATE work_board_routine_bindings SET state = 'pending' "
            "WHERE state IS NULL OR state = ''"
        )
        await conn.exec_driver_sql(
            "UPDATE work_board_routine_bindings SET revision = 1 "
            "WHERE revision IS NULL OR revision < 1"
        )
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "ux_work_board_routine_bindings_idempotency "
            "ON work_board_routine_bindings "
            "(owner_principal_id, owner_session_id, idempotency_key)"
        )
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "ux_work_board_routine_bindings_deterministic_routine "
            "ON work_board_routine_bindings (deterministic_routine_id)"
        )


async def _ensure_procedure_v2_binding(conn) -> None:
    """Keep the v2 preparation fence additive on existing workspaces."""

    result = await conn.exec_driver_sql("PRAGMA table_info(procedure_v2_bindings)")
    existing = {row[1] for row in result.fetchall()}
    additions = {
        "request_digest": "VARCHAR DEFAULT ''",
        "source_refs_json": "VARCHAR DEFAULT '{}'",
        "routine_name": "VARCHAR DEFAULT ''",
        "template_id": "VARCHAR DEFAULT ''",
        "version_id": "VARCHAR",
        "preview_digest": "VARCHAR DEFAULT ''",
        "preview_expires_at": "DATETIME",
        "state": "VARCHAR DEFAULT 'preparing'",
        "recovery_reason": "VARCHAR",
        "revision": "INTEGER DEFAULT 1",
        "updated_at": "DATETIME",
    }
    for column, sql_type in additions.items():
        if existing and column not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE procedure_v2_bindings ADD COLUMN {column} {sql_type}"
            )
    if existing:
        await conn.exec_driver_sql(
            "UPDATE procedure_v2_bindings SET state = 'preparing' "
            "WHERE state IS NULL OR state = ''"
        )
        await conn.exec_driver_sql(
            "UPDATE procedure_v2_bindings SET revision = 1 "
            "WHERE revision IS NULL OR revision < 1"
        )
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "ux_procedure_v2_bindings_idempotency ON procedure_v2_bindings "
            "(owner_principal_id, owner_session_id, idempotency_key)"
        )
        await conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "ux_procedure_v2_bindings_deterministic_routine "
            "ON procedure_v2_bindings (deterministic_routine_id)"
        )


async def _ensure_forgejo_form_profiles(conn) -> None:
    """Preserve existing title/consent rows; defaults confer no form authority."""
    result = await conn.exec_driver_sql("PRAGMA table_info(forgejo_connections)")
    existing = {row[1] for row in result.fetchall()}
    if not existing:
        return
    from src.browser.forgejo_forms import EMPTY_FORM_PROFILES
    additions = {
        "reviewed_form_profiles_json": "VARCHAR DEFAULT '" + EMPTY_FORM_PROFILES + "'",
        "form_profiles_revision": "INTEGER DEFAULT 0",
        "read_consent_granted_at": "DATETIME",
    }
    for column, sql_type in additions.items():
        if column not in existing:
            await conn.exec_driver_sql(f"ALTER TABLE forgejo_connections ADD COLUMN {column} {sql_type}")


_GITHUB_ACTIVITY_TABLES = ("github_activity_sources", "github_activity_runs", "github_activity_items")


async def _set_aside_pre_identity_github_activity(conn) -> None:
    """Set aside the unreleased principal-keyed #1264 slice-1 tables, keeping their rows.

    Before review the GitHub activity tables were keyed to a per-login
    principal; they are now keyed to the operator identity. A workspace that
    ran the branch build has the old shape. Its tables are renamed to
    ``<name>_pre_identity`` (rows kept for audit, their indexes dropped so the
    model's index names are free) and ``create_all`` builds the new ones. An
    old source is therefore off until the operator enables it again; nothing
    is deleted and no old row grants anything.
    """
    result = await conn.exec_driver_sql("PRAGMA table_info(github_activity_sources)")
    columns = {row[1] for row in result.fetchall()}
    if not columns or "owner_identity_id" in columns:
        return
    for table in _GITHUB_ACTIVITY_TABLES:
        exists = (await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (table,))).fetchone()
        if exists is None:
            continue
        aside = f"{table}_pre_identity"
        taken = (await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (aside,))).fetchone()
        if taken is not None:
            aside = f"{aside}_{uuid.uuid4().hex[:8]}"
        await conn.exec_driver_sql(f'ALTER TABLE "{table}" RENAME TO "{aside}"')
        indexes = (await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
            (aside,))).fetchall()
        for (name,) in indexes:
            await conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{name}"')


async def init_db() -> None:
    """Create all tables on startup."""
    # Keep SQLite bound to the same canonical workspace registry used by
    # artifact and vault persistence.  New board tables are additive SQLModel
    # metadata and therefore participate in the canonical SQLite backup and
    # restore inventory without introducing a second migration framework.
    canonical_workspace_registry(settings.workspace_dir).classify_path("seraph.db")
    # Ensure every SQLModel table class is registered before create_all runs.
    from src.db import models as _models  # noqa: F401
    from src.db.coach_models import ensure_coach_search

    os.makedirs(os.path.dirname(_db_path), exist_ok=True)
    async with engine.begin() as conn:
        if conn.dialect.name == "sqlite":
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
        # Migrate an existing workflow table before SQLModel creates its
        # conditional unique idempotency index.  ``create_all`` attempts to
        # create model indexes for existing tables too; running it first would
        # make duplicate legacy bindings abort startup before the migration can
        # preserve and block those rows for operator reconciliation.
        await _ensure_legacy_columns(conn)
        await _ensure_inference_group_lookup(conn)
        await _ensure_inference_ledger_v2_columns(conn)
        await _ensure_operator_session_columns(conn)
        await _ensure_vault_owner(conn)
        await _ensure_operator_principals(conn)
        await _ensure_telegram_transport_columns(conn)
        await _ensure_work_board_columns(conn)
        # Existing routine-binding tables need their additive columns before
        # metadata creates the conditional indexes declared by SQLModel.
        await _ensure_work_board_routine_binding(conn)
        await _ensure_procedure_v2_binding(conn)
        # Calendar additive columns and the consent partial unique index must
        # inspect legacy rows before ``create_all`` materializes model indexes.
        await _ensure_calendar_columns(conn)
        await _ensure_repo_repair_columns(conn)
        await _ensure_mail_columns(conn)
        await _ensure_connection_sync_columns(conn)
        await _ensure_forgejo_form_profiles(conn)
        await _set_aside_pre_identity_github_activity(conn)
        await conn.run_sync(SQLModel.metadata.create_all)
        await _ensure_operator_principals(conn)
        await _ensure_guardian_inbox_columns(conn)
        await _ensure_m5_columns(conn)
        await _ensure_work_board_indexes(conn)
        await _ensure_m5_indexes(conn)
        await _ensure_repo_repair_indexes(conn)
        await conn.exec_driver_sql(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_work_board_attempts_workflow_run
            ON work_board_attempts (workflow_run_id)
            WHERE workflow_run_id IS NOT NULL
            """
        )
        await _ensure_memory_indexes(conn)
        await _ensure_search_indexes(conn)
        await ensure_coach_search(conn)
        # Seed the fixed Cordis composition inventory only into an empty table
        # (fresh or pre-feature workspace). A partial inventory stays partial
        # so missing mandatory owners keep denying service invocations.
        from src.runtime_plugins.ownership import (ensure_provider_column_sync, introduce_optional_domains_sync,
                                                   introduce_dispatch_domain_sync,
                                                   introduce_domains_sync, introduce_interface_domains_sync,
                                                   introduce_state_domain_sync, introduce_vault_domain_sync,
                                                   seed_legacy_inventory_sync)
        # The additive ``provider`` column (#1208, D2) first: every existing row
        # gets its reviewed provider (python) and nothing else changes.
        await conn.run_sync(ensure_provider_column_sync)
        await conn.run_sync(seed_legacy_inventory_sync)
        # Domains introduced after an inventory existed (#1020) are added once
        # as their legacy owner; nothing else in a partial inventory changes.
        await conn.run_sync(introduce_domains_sync)
        # Then the Python-hosted state domain (#1024), only onto the exact
        # pre-#1024 inventory: a chained exact-prefix step, never insert-if-missing.
        await conn.run_sync(introduce_state_domain_sync)
        # Then the dispatcher lifecycle domain (#1025), only onto the exact
        # post-#1024 inventory: the next chained exact-prefix step.
        await conn.run_sync(introduce_dispatch_domain_sync)
        # Then the pinned credential vault domain (#1199, ADR-036 §3), only onto
        # the exact post-#1025 inventory; no secret or key file is touched.
        await conn.run_sync(introduce_vault_domain_sync)
        # Then the interface domains (#1208): the pinned Python provider host and
        # the settings, HTTP and WebSocket interfaces, only onto the exact
        # post-#1199 inventory, each audited.
        await conn.run_sync(introduce_interface_domains_sync)
        # Then the optional domains (#1327 capability seams, #1209 adapters), by one
        # additive order-independent rule onto the complete post-#1208 base.
        await conn.run_sync(introduce_optional_domains_sync)

    # Reconcile legacy Done-parent links once the additive board schema exists.
    # The helper only materializes proof-backed handoffs; rows without an
    # independently verified readback remain pointerless and therefore
    # ineligible for child dispatch.
    from src.work_board.review import backfill_verified_handoffs

    # Build this migration session from the current engine object.  Tests and
    # managed workspace lifecycle code may replace ``engine`` for an isolated
    # canonical workspace while leaving the module-level factory bound to the
    # default database.
    migration_factory = sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    async with migration_factory() as migration_session:
        await backfill_verified_handoffs(migration_session)
        await migration_session.commit()


async def close_db() -> None:
    """Dispose of the engine on shutdown."""
    await engine.dispose()


async def checkpoint_wal() -> bool:
    """Fold the SQLite WAL into the database file; only with the state gate closed.

    For the in-process maintenance handoff (#1024): the file a backup copies
    then holds every committed transaction. Returns False when another
    connection kept the checkpoint from completing (nothing is retried).
    """
    if _STATE_GATE[0] not in _CLOSED_GATES:
        raise RuntimeError("checkpoint requires a closed state gate")
    if engine.dialect.name != "sqlite":
        return True
    try:
        async with engine.connect() as connection:
            row = (await connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")).first()
    finally:
        await engine.dispose()
    return row is not None and row[0] == 0


@asynccontextmanager
async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async DB session.

    The default factory passes the state provider gate first; an explicit
    ``override_session_factory`` scope (isolated evaluation databases) is a
    named bypass.
    """
    factory = _session_factory_override.get()
    if factory is None:
        _OPEN_SESSIONS.admit()
        try:
            async with session_scope(async_session_factory) as session:
                yield session
        finally:
            _OPEN_SESSIONS.leave()
        return
    async with session_scope(factory) as session:
        yield session


@asynccontextmanager
async def session_scope(
    factory: Callable[[], AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    """One unit of work on ``factory``: commit on success, roll back on error.

    ``get_session`` runs every session through this after choosing the
    factory. Tests that hold their own database handle use it directly.
    """
    async with factory() as session:
        guard = _commit_guard.get()
        if guard is not None:
            session.info[_COMMIT_GUARD_KEY] = guard
        try:
            yield session
            await session.commit()
            pending_work_board_events = session.info.pop(
                "work_board_events_after_commit", []
            )
            if pending_work_board_events:
                # The durable row is authoritative.  Queue a safe live update
                # only after commit so sockets never observe rolled-back state.
                from src.work_board.events import publish_work_board_events

                await publish_work_board_events(pending_work_board_events)
        except Exception:
            await session.rollback()
            session.info.pop("work_board_events_after_commit", None)
            raise
        except BaseException as original:
            # Cancellation (and other BaseExceptions) must also discard the
            # unit of work explicitly instead of relying on the session close
            # (#1256). Drop the pending events first: that step cannot be
            # interrupted, so nothing rolled back is ever published.
            session.info.pop("work_board_events_after_commit", None)
            try:
                # Not shielded: a shielded rollback would keep running after a
                # second cancel while the session closes underneath it. A
                # second cancel interrupts the rollback instead, and the
                # session close below still discards the transaction.
                await session.rollback()
            except asyncio.CancelledError:
                # A second cancel only repeats a cancellation already under
                # way. During GeneratorExit, KeyboardInterrupt or SystemExit
                # it is new and propagates.
                if not isinstance(original, asyncio.CancelledError):
                    raise
                logger.warning("session rollback was interrupted", exc_info=True)
            except Exception:
                # The original exception is what the caller must see; a
                # failed rollback must not replace it.
                logger.warning("session rollback failed", exc_info=True)
            raise


async def check_required_tables(required_tables: Iterable[str]) -> dict[str, object]:
    """Return a small operator-readable table readiness receipt."""
    required = tuple(
        dict.fromkeys(
            str(table).strip()
            for table in required_tables
            if str(table).strip()
        )
    )
    existing: set[str] = set()
    async with get_session() as db:
        for table in required:
            result = await db.execute(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = :table_name"
                ),
                {"table_name": table},
            )
            if result.scalar_one_or_none():
                existing.add(table)
    missing = [table for table in required if table not in existing]
    return {
        "status": "ready" if not missing else "degraded",
        "required_tables": list(required),
        "missing_tables": missing,
    }

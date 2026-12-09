"""SQLite connections whose close releases the database at once (#1361).

A query cancelled while SQLite runs it makes SQLAlchemy close its connection.
With the stock driver that close does not end the transaction:

- ``sqlite3.Connection.close`` is ``sqlite3_close_v2``. While any cursor still
  has a started statement, SQLite keeps the connection, and every lock it
  holds, alive until that cursor is freed. The cancelled query's cursor is only
  reachable from the cancellation's traceback, so it is freed by the garbage
  collector at some later time. Until then a cancelled ``BEGIN IMMEDIATE`` unit
  of work blocks every writer ("database is locked").
- aiosqlite's ``close`` and ``stop`` race when a second cancel interrupts the
  first close: one clears the connection before the other closes it, and a
  close queued after the worker thread ended waits forever.

``open_connection`` gives both layers one owner for the close. Every engine in
``src`` opens its connections through it.

SQLAlchemy sets a new connection up (SQL functions, pragmas, and on an engine's
first use a wait for another task's setup) before its pool owns it. When that
fails or is cancelled, the stock pool drops the connection unclosed and its
worker thread lives until garbage collection. When a record whose connection was
invalidated reconnects, the stock pool waits for that close, and a second cancel
there loses the record's place in the pool for good. ``OwningQueuePool`` closes
without waiting in both cases (#1241). A second cancel during a pre-ping, or while
a record recycled after a pool-wide invalidation reconnects, can still lose the
place, as in the stock pool.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import sqlite3
import warnings
import weakref
from typing import Any

import aiosqlite
from aiosqlite.core import _STOP_RUNNING_SENTINEL
from sqlalchemy.pool import AsyncAdaptedQueuePool, ConnectionPoolEntry
from sqlalchemy.pool.base import _ConnectionRecord


class _ReleasingConnection(sqlite3.Connection):
    """Resets its cursors and rolls back before closing, so no lock outlives ``close``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._open_cursors: weakref.WeakSet[sqlite3.Cursor] | None = weakref.WeakSet()

    def cursor(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        cursor = super().cursor(*args, **kwargs)
        if self._open_cursors is not None:
            self._open_cursors.add(cursor)
        return cursor

    # The C shortcuts create their cursor without calling ``cursor``.
    def execute(self, *args: Any) -> sqlite3.Cursor:
        return self.cursor().execute(*args)

    def executemany(self, *args: Any) -> sqlite3.Cursor:
        return self.cursor().executemany(*args)

    def executescript(self, *args: Any) -> sqlite3.Cursor:
        return self.cursor().executescript(*args)

    def close(self) -> None:
        cursors, self._open_cursors = self._open_cursors, None
        if cursors is not None:
            try:
                for cursor in tuple(cursors):
                    cursor.close()
                if self.in_transaction:
                    self.rollback()
            finally:
                super().close()


class _OwnedConnection(aiosqlite.Connection):
    """One close, queued once behind the running query, that every closer waits for."""

    _closed: concurrent.futures.Future[None] | None = None

    def _request_close(self) -> concurrent.futures.Future[None]:
        if self._closed is None:
            closed: concurrent.futures.Future[None] = concurrent.futures.Future()
            # Running futures cannot be cancelled: a cancelled waiter never withdraws the close.
            closed.set_running_or_notify_cancel()
            if self._thread.ident is None:  # not connected: no worker, nothing to close yet
                closed.set_result(None)
                return closed
            connection, self._connection = self._connection, None
            self._running = False

            def close_and_stop() -> object:
                try:
                    if connection is not None:
                        connection.close()
                except BaseException as error:  # noqa: BLE001 - reported to whoever awaits the close
                    closed.set_exception(error)
                else:
                    closed.set_result(None)
                return _STOP_RUNNING_SENTINEL

            self._closed = closed
            self._tx.put_nowait((None, close_and_stop))
        return self._closed

    def __del__(self) -> None:
        if self._connection is None:
            return
        # Close first: a warning turned into an error must not keep the worker and its locks.
        self.stop()
        warnings.warn(f"{self!r} was deleted before being closed.", ResourceWarning, stacklevel=1)

    def stop(self) -> None:
        """Close without waiting (a cancelled close, or garbage collection)."""
        self._request_close()

    async def close(self) -> None:
        """Finish queued queries, then close; safe to repeat and to cancel."""
        await asyncio.wrap_future(self._request_close())


def open_connection(database: str, *, iter_chunk_size: int = 64, **kwargs: Any) -> aiosqlite.Connection:
    """``aiosqlite.connect`` with the owned close; SQLAlchemy's ``async_creator_fn``."""
    kwargs.setdefault("factory", _ReleasingConnection)
    connection = _OwnedConnection(lambda: sqlite3.connect(database, **kwargs), iter_chunk_size)
    # As SQLAlchemy does for its own aiosqlite connections: never block interpreter exit.
    connection._thread.daemon = True
    return connection


class OwningQueuePool(AsyncAdaptedQueuePool):
    """The async queue pool, but a connection whose setup does not finish is closed."""

    def _create_connection(self) -> ConnectionPoolEntry:
        record = _ConnectionRecord(self, connect=False)
        self._connect(record)
        return record

    def _do_get(self) -> ConnectionPoolEntry:
        record = super()._do_get()
        if record.dbapi_connection is None:  # its last connection was invalidated
            try:
                self._connect(record)
            except BaseException:
                self._do_return_conn(record)
                raise
        return record

    @staticmethod
    def _connect(record: _ConnectionRecord) -> None:
        try:
            record.get_connection()  # opens it and runs every setup step
        except BaseException:
            connection = record.driver_connection
            record.dbapi_connection = None
            if connection is not None:
                connection.stop()  # does not wait, so a second cancel cannot interrupt it
            raise

"""#1404: a unit of work cancelled mid-statement rolls back cleanly.

``/api/settings/artifact-storage`` bounds its screenshot pipeline summary with
``get_clock().wait_for`` (#670). When the bound fires while the summary's
query is in flight, SQLAlchemy invalidates the connection. The writer-lock
diagnostic listener on ``rollback`` used to read ``conn.info`` on that
invalidated connection, which raised ``PendingRollbackError`` inside the
rollback and logged ``session rollback failed``. The cancelled session must
instead roll back cleanly and leave the engine serving the next session.
"""
from __future__ import annotations

import asyncio
import logging
import threading

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.db.engine import create_database_engine, session_scope
from tests.support.sync import wait_until


@pytest.fixture
async def engine(tmp_path):
    database = create_database_engine(f"sqlite+aiosqlite:///{tmp_path / 'cancel.db'}")
    yield database
    await database.dispose()


def _no_failed_rollback(caplog) -> None:
    assert [record.getMessage() for record in caplog.records
            if record.name == "src.db.engine" and "rollback" in record.getMessage()
            # A writer-lock report names its call site, which may be this file.
            and "writer lock held" not in record.getMessage()] == []


@pytest.mark.asyncio
async def test_a_session_cancelled_mid_statement_rolls_back_cleanly(engine, caplog):
    entered, release = threading.Event(), threading.Event()

    def blocking_statement() -> int:
        entered.set()
        release.wait()
        return 1

    @event.listens_for(engine.sync_engine, "connect")
    def register(dbapi_connection, _record):
        dbapi_connection.create_function("blocking_statement", 0, blocking_statement)

    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def summary() -> None:
        async with session_scope(factory) as session:
            await session.execute(text("select blocking_statement()"))

    caplog.set_level(logging.WARNING, logger="src.db.engine")
    task = asyncio.ensure_future(summary())
    try:
        await wait_until(entered.is_set, what="the statement is running on the connection thread")
        task.cancel()
    finally:
        # The statement on the connection thread may finish now; the task was cancelled first.
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    _no_failed_rollback(caplog)
    async with session_scope(factory) as session:
        assert (await session.execute(text("select 2"))).scalar() == 2


@pytest.mark.asyncio
async def test_rolling_back_an_invalidated_connection_never_fails(engine, caplog):
    factory = async_sessionmaker(engine, expire_on_commit=False)
    caplog.set_level(logging.WARNING, logger="src.db.engine")
    with pytest.raises(asyncio.CancelledError):
        async with session_scope(factory) as session:
            await session.execute(text("select 1"))
            await (await session.connection()).invalidate()
            raise asyncio.CancelledError()
    _no_failed_rollback(caplog)
    async with session_scope(factory) as session:
        assert (await session.execute(text("select 3"))).scalar() == 3


async def _cancel_a_write_on_an_invalidated_connection(factory) -> None:
    with pytest.raises(asyncio.CancelledError):
        async with session_scope(factory) as session:
            await session.execute(text("create table if not exists held (id integer)"))
            await session.execute(text("insert into held values (1)"))
            await (await session.connection()).invalidate()
            raise asyncio.CancelledError()


def _hold_reports(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.name == "src.db.engine" and "writer lock held" in record.getMessage()]


@pytest.mark.asyncio
async def test_a_long_write_hold_ended_by_cancellation_is_reported_at_checkin(engine, caplog, monkeypatch):
    """#1408: the invalidated connection skips the rollback report; checkin reports it."""
    from src.db import engine as db_engine

    factory = async_sessionmaker(engine, expire_on_commit=False)
    caplog.set_level(logging.WARNING, logger="src.db.engine")
    # Every hold counts as long, so the report never depends on how long the write took.
    monkeypatch.setattr(db_engine, "_WRITE_HOLD_WARN_SECONDS", 0.0)
    await _cancel_a_write_on_an_invalidated_connection(factory)
    _no_failed_rollback(caplog)
    reports = _hold_reports(caplog)
    assert len(reports) == 1 and "_cancel_a_write_on_an_invalidated_connection" in reports[0], reports


@pytest.mark.asyncio
async def test_a_short_write_hold_ended_by_cancellation_is_not_reported(engine, caplog, monkeypatch):
    from src.db import engine as db_engine

    factory = async_sessionmaker(engine, expire_on_commit=False)
    caplog.set_level(logging.WARNING, logger="src.db.engine")
    monkeypatch.setattr(db_engine, "_WRITE_HOLD_WARN_SECONDS", float("inf"))
    await _cancel_a_write_on_an_invalidated_connection(factory)
    _no_failed_rollback(caplog)
    assert _hold_reports(caplog) == []
    async with session_scope(factory) as session:
        assert (await session.execute(text("select 4"))).scalar() == 4

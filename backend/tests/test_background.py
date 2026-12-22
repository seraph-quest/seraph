import asyncio
import threading

import pytest

from src.utils import background
from src.utils.background import (
    background_task_scope,
    drain_tracked_tasks,
    join_tracked_threads,
    run_in_tracked_thread,
    track_task,
)


@pytest.mark.asyncio
async def test_drain_tracked_tasks_waits_for_pending_work():
    completed = asyncio.Event()

    async def _worker():
        await asyncio.sleep(0)
        completed.set()

    track_task(_worker(), name="drain-pending")

    await drain_tracked_tasks(timeout_seconds=1.0)

    assert completed.is_set()


@pytest.mark.asyncio
async def test_drain_tracked_tasks_cancels_stalled_work():
    cancelled = asyncio.Event()

    async def _worker():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    track_task(_worker(), name="drain-stalled")

    await drain_tracked_tasks(timeout_seconds=0.0)

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_drain_tracked_tasks_raises_when_task_ignores_cancellation():
    release = asyncio.Event()
    finished = asyncio.Event()

    async def _worker():
        try:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    continue
        finally:
            finished.set()

    track_task(_worker(), name="drain-stubborn")

    with pytest.raises(RuntimeError, match="drain-stubborn"):
        await asyncio.wait_for(drain_tracked_tasks(timeout_seconds=0.0), timeout=0.5)

    release.set()
    await asyncio.wait_for(drain_tracked_tasks(timeout_seconds=1.0), timeout=0.5)

    assert finished.is_set()


@pytest.mark.asyncio
async def test_scoped_drain_ignores_unrelated_tasks_and_supports_nested_scopes():
    release_unrelated = asyncio.Event()
    release_outer = asyncio.Event()
    outer_finished = asyncio.Event()
    inner_finished = asyncio.Event()

    async def _unrelated_worker():
        await release_unrelated.wait()

    async def _scoped_worker(finished: asyncio.Event):
        await asyncio.sleep(0)
        finished.set()

    async def _outer_worker():
        await release_outer.wait()
        outer_finished.set()

    unrelated = track_task(_unrelated_worker(), name="unrelated-background")
    await asyncio.sleep(0)

    with background_task_scope():
        outer = track_task(_outer_worker(), name="outer-background")
        with background_task_scope():
            inner = track_task(
                _scoped_worker(inner_finished), name="inner-background"
            )
            await drain_tracked_tasks(timeout_seconds=1.0)

            assert inner_finished.is_set()
            assert not outer.done()
            assert not unrelated.done()

        release_outer.set()
        await drain_tracked_tasks(timeout_seconds=1.0)

    release_unrelated.set()
    await drain_tracked_tasks(timeout_seconds=1.0)

    assert outer_finished.is_set()
    assert unrelated.done()


@pytest.mark.asyncio
async def test_run_in_tracked_thread_returns_and_raises_like_to_thread():
    assert await run_in_tracked_thread(lambda a, b: a + b, 2, 3, name="tracked-sum") == 5

    def fail():
        raise ValueError("fixture failure")

    with pytest.raises(ValueError, match="fixture failure"):
        await run_in_tracked_thread(fail, name="tracked-failure")

    # The caller returns only once its thread has ended, on success and on failure.
    assert not {"tracked-sum", "tracked-failure"} & {
        thread.name for thread in background._threads if thread.is_alive()
    }


@pytest.mark.asyncio
async def test_cancelled_caller_leaves_its_thread_owned_until_the_join(monkeypatch):
    """#1345: the effect outlives a cancelled caller; the join, not luck, waits for it."""
    entered, gate, finished = threading.Event(), threading.Event(), threading.Event()

    def effect():
        entered.set()
        gate.wait()
        finished.set()
        return "late"

    caller = asyncio.create_task(run_in_tracked_thread(effect, name="tracked-cancelled-effect"))
    await asyncio.to_thread(entered.wait)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert not finished.is_set()
    assert "tracked-cancelled-effect" in {thread.name for thread in background._threads if thread.is_alive()}
    gate.set()
    # The ordering the cancelled caller cannot control: the join waits for the effect.
    assert await asyncio.to_thread(join_tracked_threads) == []
    assert finished.is_set()


@pytest.mark.asyncio
async def test_exception_after_the_caller_was_cancelled_is_logged(caplog):
    entered, gate = threading.Event(), threading.Event()

    def effect():
        entered.set()
        gate.wait()
        raise ValueError("late fixture failure")

    caller = asyncio.create_task(run_in_tracked_thread(effect, name="tracked-late-failure"))
    await asyncio.to_thread(entered.wait)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    with caplog.at_level("ERROR", logger="src.utils.background"):
        gate.set()
        assert await asyncio.to_thread(join_tracked_threads) == []
        # The thread handed its exception to the loop; one loop turn delivers it.
        delivered = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(delivered.set_result, None)
        await delivered
    failures = [record for record in caplog.records if "tracked-late-failure" in record.getMessage()]
    assert len(failures) == 1 and failures[0].exc_info[0] is ValueError

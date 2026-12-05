"""Fire-and-forget background task and thread tracking with error logging."""

import asyncio
import contextvars
import logging
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Coroutine

logger = logging.getLogger(__name__)

_tasks: set[asyncio.Task] = set()
_threads: set[threading.Thread] = set()
_threads_lock = threading.Lock()
_task_scope: ContextVar[set[asyncio.Task] | None] = ContextVar(
    "seraph_background_task_scope", default=None
)


@contextmanager
def background_task_scope():
    """Track and drain only the background tasks created in this context."""
    scoped_tasks: set[asyncio.Task] = set()
    token: Token[set[asyncio.Task] | None] = _task_scope.set(scoped_tasks)
    try:
        yield
    finally:
        _task_scope.reset(token)


def track_task(coro: Coroutine, name: str = "background") -> asyncio.Task:
    """Create a tracked background task with automatic cleanup and error logging."""
    task = asyncio.create_task(coro, name=name)
    _tasks.add(task)
    scoped_tasks = _task_scope.get()
    if scoped_tasks is not None:
        scoped_tasks.add(task)

    def _done(t: asyncio.Task):
        _tasks.discard(t)
        if scoped_tasks is not None:
            scoped_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc:
            logger.error("Background task %r failed: %s", t.get_name(), exc, exc_info=exc)

    task.add_done_callback(_done)
    return task


async def drain_tracked_tasks(*, timeout_seconds: float | None = None) -> None:
    """Wait for tracked tasks on the current loop before tearing shared state down."""
    loop = asyncio.get_running_loop()
    scoped_tasks = _task_scope.get()
    tasks = _tasks if scoped_tasks is None else scoped_tasks

    while True:
        pending = [
            task for task in tuple(tasks)
            if task.get_loop() is loop and not task.done()
        ]
        if not pending:
            return

        done, still_pending = await asyncio.wait(pending, timeout=timeout_seconds)
        if not still_pending:
            continue

        logger.warning(
            "Cancelling %d tracked background task(s) after timeout during shutdown",
            len(still_pending),
        )
        for task in still_pending:
            task.cancel()
        _, stubborn = await asyncio.wait(still_pending, timeout=timeout_seconds)
        if stubborn:
            task_names = ", ".join(sorted(task.get_name() for task in stubborn))
            logger.error(
                "Tracked background task shutdown failed for: %s",
                task_names,
            )
            raise RuntimeError(
                "Tracked background tasks refused to stop during shutdown: "
                f"{task_names}"
            )
        return


def start_tracked_thread(target, *, name: str) -> threading.Thread:
    """Start a daemon thread that shutdown (and each test) can join.

    For background work that has to run on its own thread, such as a sync
    caller's audit write on a dedicated event loop. ``join_tracked_threads``
    waits for it, so it does not outlive the engine it writes to.
    """
    # Run in a copy of the caller's context, as asyncio.to_thread does: a new
    # thread otherwise starts with empty context variables and loses scoped
    # state such as the session-factory override.
    thread = threading.Thread(target=contextvars.copy_context().run, args=(target,), name=name, daemon=True)
    with _threads_lock:
        # Started under the lock, so a concurrent join or prune never sees
        # it registered but not yet alive.
        _threads.difference_update([item for item in _threads if not item.is_alive()])
        _threads.add(thread)
        thread.start()
    return thread


async def run_in_tracked_thread(function, *args, name: str):
    """``asyncio.to_thread`` whose thread stays owned when the caller is cancelled (#1345).

    A thread cannot be cancelled: a cancelled ``to_thread`` caller abandons a
    worker that keeps running its effect in the loop's default executor, which
    no shutdown or test teardown waits for. This runs ``function`` on a
    ``start_tracked_thread`` thread instead, so ``join_tracked_threads`` waits
    for it (and for any tracked thread it starts) however its caller ended.

    Shutdown is unchanged: the thread is a daemon and the shutdown join keeps
    its liveness bound. An effect still running when the interpreter exits is
    cut off exactly like a crash; the owner's durable intent and its
    unknown-effect ledger, not this thread, are what recover it. A result or
    exception that arrives after the caller was cancelled has no awaiter; an
    exception is logged rather than dropped.
    """
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(outcome) -> None:
        kind, value = outcome
        if future.done():
            if kind == "error":
                logger.error("Tracked thread %s failed after its caller was cancelled", name,
                             exc_info=(type(value), value, value.__traceback__))
            return
        future.set_exception(value) if kind == "error" else future.set_result(value)

    def run() -> None:
        try:
            outcome = ("result", function(*args))
        except BaseException as exc:  # noqa: BLE001 - handed to the awaiting caller
            outcome = ("error", exc)
        try:
            loop.call_soon_threadsafe(deliver, outcome)
        except RuntimeError:
            # The caller's loop already closed; the join still owns this thread.
            if outcome[0] == "error":
                exc = outcome[1]
                logger.error("Tracked thread %s failed after its caller's loop closed", name,
                             exc_info=(type(exc), exc, exc.__traceback__))

    thread = start_tracked_thread(run, name=name)
    try:
        result = await future
    except asyncio.CancelledError:
        # The caller abandoned the thread; join_tracked_threads still owns it.
        raise
    except BaseException:
        # The outcome is delivered before ``run`` returns, so the thread may
        # still be finishing its hand-off; wait for it to end.
        await asyncio.to_thread(thread.join)
        raise
    await asyncio.to_thread(thread.join)
    return result


def join_tracked_threads(*, timeout_seconds: float | None = None) -> list[str]:
    """Join the threads started by ``start_tracked_thread``.

    Returns the names of any still running after ``timeout_seconds`` (a
    shutdown liveness bound; ``None`` waits for all). A thread cannot be
    cancelled, so those are only reported.
    """
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    while True:
        with _threads_lock:
            alive = [thread for thread in _threads if thread.is_alive()]
            _threads.intersection_update(alive)
        if not alive:
            return []
        for thread in alive:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)
        if deadline is not None and time.monotonic() >= deadline:
            with _threads_lock:
                stuck = sorted(thread.name for thread in _threads if thread.is_alive())
            if stuck:
                logger.warning("Tracked background thread(s) still running at shutdown: %s", ", ".join(stuck))
            return stuck

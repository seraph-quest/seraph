"""The workflow manager's sync-to-async bridge runs on a tracked thread (#1026).

Started untracked, a bridge whose caller gave up (its existing bound) kept its
own event loop running past the composition's shutdown; a tracked thread is
joined by that shutdown (``join_tracked_threads``) and by every test teardown.
"""
from __future__ import annotations

import contextvars
import threading

import pytest

from src.utils import background
from src.workflows import manager

_CALLER = contextvars.ContextVar("caller", default=None)


@pytest.mark.asyncio
async def test_the_workflow_async_bridge_runs_on_a_tracked_thread_in_the_callers_context(monkeypatch):
    started: list[threading.Thread] = []
    real = background.start_tracked_thread

    def spy(target, *, name):
        thread = real(target, name=name)
        started.append(thread)
        return thread
    monkeypatch.setattr(background, "start_tracked_thread", spy)

    async def probe():
        return threading.current_thread().name, _CALLER.get()

    token = _CALLER.set("operator-request")
    try:
        # A running loop here, so the bridge takes its thread path.
        assert manager._run_async(probe()) == ("workflow-async-bridge", "operator-request")
    finally:
        _CALLER.reset(token)
    assert [thread.name for thread in started] == ["workflow-async-bridge"]
    started[0].join()


@pytest.mark.asyncio
async def test_the_bridge_still_raises_the_coroutines_error(monkeypatch):
    async def failing():
        raise LookupError("workflow row missing")

    with pytest.raises(LookupError, match="workflow row missing"):
        manager._run_async(failing())

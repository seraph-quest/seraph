"""Run a daemon loop for a fixed number of polls instead of a stretch of real time."""
import asyncio
from unittest.mock import patch

import pytest


async def run_polls(loop, polls: int) -> None:
    """Run ``loop`` until it has finished ``polls`` iterations, each ending in its own sleep."""
    finished = 0

    async def next_poll(_seconds):
        nonlocal finished
        finished += 1
        if finished == polls:
            raise asyncio.CancelledError

    with patch("seraph_daemon.asyncio.sleep", next_poll), pytest.raises(asyncio.CancelledError):
        await loop
    assert finished == polls

"""#1424: the host's Node version probe never blocks the event loop and never times out support.

A real child stands in for ``node``: a shell script that reports its pid on one
FIFO and waits on another before it prints a version. Every step is ordered by
those FIFOs and the fake clock, never by elapsed time.
"""
from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path

import pytest

from src.runtime_plugins import composition
from src.runtime_plugins.composition import CompositionBlocked, reviewed_node_async
from tests.support.clock import fake_clock, timers_pending  # noqa: F401 - fixture
from tests.support.sync import wait_until


class SlowNode:
    """A fake ``node`` that announces itself, then answers only when released."""

    def __init__(self, directory: Path, version: str = "v24.13.1"):
        self.started_path, self.release_path = directory / "started", directory / "release"
        os.mkfifo(self.started_path)
        os.mkfifo(self.release_path)
        self.path = directory / "node"
        self.path.write_text(f"#!/bin/sh\necho $$ > '{self.started_path}'\nread line < '{self.release_path}'\n"
                             f"echo {version}\n")
        self.path.chmod(0o700)
        # Opened before the child starts, so its write never blocks on a missing reader.
        self._started_fd = os.open(self.started_path, os.O_RDONLY | os.O_NONBLOCK)
        self._seen = b""

    def _poll_started(self) -> int | None:
        try:
            self._seen += os.read(self._started_fd, 64)
        except BlockingIOError:
            pass
        return int(self._seen) if self._seen.endswith(b"\n") else None

    async def started(self) -> int:
        return await wait_until(self._poll_started, what="the probe child is running")

    def _try_release(self) -> bool:
        try:
            fd = os.open(self.release_path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno == errno.ENXIO:  # the child has not opened its end yet
                return False
            raise
        try:
            os.write(fd, b"go\n")
        finally:
            os.close(fd)
        return True

    async def release(self) -> None:
        await wait_until(self._try_release, what="the probe child waits for its release")

    def close(self) -> None:
        os.close(self._started_fd)


@pytest.fixture
def slow_node(tmp_path):
    node = SlowNode(tmp_path)
    yield node
    node.close()


def _reaped(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.asyncio
async def test_the_loop_keeps_serving_while_a_slow_first_run_probes_and_support_is_decided_by_version(
        slow_node, fake_clock):  # noqa: F811
    probe = asyncio.ensure_future(reviewed_node_async(slow_node.path))
    await slow_node.started()
    # While the child is still running, other work on the loop completes.
    served = asyncio.Event()
    asyncio.get_running_loop().call_soon(served.set)
    await served.wait()
    assert not probe.done()
    # No fake time passed: however long the first run takes, only its answer decides support.
    await slow_node.release()
    assert await probe == (slow_node.path.resolve(), "v24.13.1")


@pytest.mark.asyncio
async def test_a_hung_probe_is_killed_and_reported_as_unresponsive_never_unsupported(
        slow_node, fake_clock):  # noqa: F811
    probe = asyncio.ensure_future(reviewed_node_async(slow_node.path))
    pid = await slow_node.started()
    assert await timers_pending(fake_clock) == [composition.NODE_PROBE_LIVENESS_SECONDS]
    fake_clock.advance(composition.NODE_PROBE_LIVENESS_SECONDS)
    with pytest.raises(CompositionBlocked) as blocked:
        await probe
    assert blocked.value.reason == "node_probe_unresponsive"
    assert _reaped(pid)


@pytest.mark.asyncio
async def test_cancelling_the_probe_kills_and_reaps_its_child(slow_node, fake_clock):  # noqa: F811
    probe = asyncio.ensure_future(reviewed_node_async(slow_node.path))
    pid = await slow_node.started()
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert _reaped(pid)


@pytest.mark.asyncio
async def test_a_probe_cancelled_while_its_child_is_spawning_still_reaps_the_child(slow_node, fake_clock):  # noqa: F811
    """The spawn is shielded: cancelling before the handle is returned never loses the child or its pipe."""
    from unittest.mock import patch
    original = asyncio.create_subprocess_exec
    created, release = asyncio.Event(), asyncio.Event()
    spawned = []

    async def delayed_return(*args, **kwargs):
        process = await original(*args, **kwargs)
        spawned.append(process)
        created.set()
        await release.wait()
        return process

    with patch("asyncio.create_subprocess_exec", side_effect=delayed_return):
        probe = asyncio.ensure_future(reviewed_node_async(slow_node.path))
        await created.wait()
        probe.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await probe
    [process] = spawned
    assert process.returncode is not None  # killed and reaped
    assert _reaped(process.pid)

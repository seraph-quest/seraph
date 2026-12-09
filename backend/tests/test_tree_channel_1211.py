"""#1211 PR B: the plugin tree runs in the managed supervisor and CordisHost only opens sessions on its channel.

The live tests run the real tree code (``serveTree`` from the built ``bootstrap.js``) in a Node process that serves
successive sessions on two pipes, as the supervisor does, and attach a host to those pipes with ``InheritedChannel``.
SERAPH_CORDIS_TEST_NODE selects the Node binary, as in ``test_cordis_runtime``.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import signal
import subprocess

import pytest

from tests.support.processes import spawned  # noqa: F401 - fixture

from src.runtime_plugins.bridge import CordisHost, HostBlocked
from src.runtime_plugins.composition import CHILD_ENV, PACKAGE_ROOT, CompositionBlocked, reviewed_composition
from src.runtime_plugins.tree_channel import InheritedChannel, tree_descriptors_valid

# The supervisor's tree, outside the supervisor: every session the channel carries, on stdin and stdout.
_SERVE = ("import { serveTree } from %r;\n"
          "await serveTree(process.stdin, process.stdout);\n")


def _node() -> Path:
    selected = os.environ.get("SERAPH_CORDIS_TEST_NODE") or shutil.which("node")
    if not selected:
        pytest.skip("compatible Node not installed")
    node = Path(selected).resolve()
    try:
        reviewed_composition(node_path=node)
    except CompositionBlocked as exc:
        pytest.skip(f"host prerequisite: {exc.reason}")
    return node


class Tree:
    """A Node process serving the tree on two pipes, and the worker's ends of them."""

    def __init__(self, node: Path, spawned):
        to_tree_read, self.to_tree = os.pipe()
        self.from_tree, from_tree_write = os.pipe()
        try:
            self.process = spawned.popen(
                [str(node), "--input-type=module", "-e", _SERVE % str(PACKAGE_ROOT / "dist/src/bootstrap.js")],
                cwd=str(PACKAGE_ROOT), env=dict(CHILD_ENV), stdin=to_tree_read, stdout=from_tree_write,
                stderr=subprocess.DEVNULL, close_fds=True)
        finally:
            os.close(to_tree_read)
            os.close(from_tree_write)

    def channel(self) -> InheritedChannel:
        return InheritedChannel(self.from_tree, self.to_tree)



@pytest.fixture
def tree(spawned):  # noqa: F811 - the helper kills and reaps the tree at teardown
    return Tree(_node(), spawned)


async def _stop(host: CordisHost) -> None:
    await host.stop(preserve_blocked=host.state == "blocked")
    if host._cleanup_task is not None:
        await host._cleanup_task
    # The supervisor's channel lives as long as the worker; this test's ends with the test.
    host.channel.close()


async def test_a_restart_is_a_new_session_on_the_same_tree(tree):
    host = CordisHost(node_path=_node(), channel=tree.channel())
    try:
        nonces = set()
        for _ in range(3):
            assert await host.start(), host.snapshot()
            assert host.boot_nonce not in nonces
            nonces.add(host.boot_nonce)
            assert (await host.request())["state"] == "ready"
            await host.stop()
            assert host.snapshot()["cleanup"] == {"state": "clean", "process_reaped": True, "resources_remaining": 0,
                                                  "cordis_disposal": "confirmed"}
            # The session ended; the tree did not.
            assert tree.process.poll() is None
    finally:
        await _stop(host)


async def test_losing_the_tree_fences_effects_and_readback(tree):
    host = CordisHost(node_path=_node(), channel=tree.channel())
    try:
        assert await host.start(), host.snapshot()
        assert (await host.request())["state"] == "ready"
        reader = host._tasks["stdout"]
        tree.process.send_signal(signal.SIGKILL)
        tree.process.wait(timeout=60)  # a hang guard, never the synchronisation
        # The end of the channel is seen by the frame reader, which fences the boot.
        await reader
        assert not host.admitting
        if host._cleanup_task is not None:
            await host._cleanup_task
        # No call and no readback is admitted, and nobody can prove what the lost tree disposed.
        with pytest.raises(HostBlocked):
            await host.request()
        with pytest.raises(HostBlocked):
            await host.request("invocation.cancel", invocation_ref="after-loss")
        snapshot = host.snapshot()
        assert (snapshot["state"], snapshot["cleanup"]["state"]) == ("cleanup_unknown", "unknown")
        # Only a restart of the whole tree brings Cordis back: this host never starts another one.
        assert not await host.start()
        assert host.state == "cleanup_unknown"
    finally:
        await _stop(host)


async def test_a_blocked_boot_still_ends_its_session_in_order(tree, monkeypatch):
    """A boot that stays blocked (here: its provider reports fail) must end its session with the orderly
    shutdown: on the supervisor's channel nothing else can prove the cleanup, and #1344's deferred restart
    needs that cleanup to be clean."""
    host = CordisHost(node_path=_node(), channel=tree.channel())

    async def failing_reports(_host):
        raise RuntimeError("reports unavailable")

    host.provider_reports_source = failing_reports
    try:
        assert not await host.start()
        assert (host.state, host.reason) == ("blocked", "provider_reports_unavailable")
        assert host.snapshot()["cleanup"]["state"] == "clean"
        assert host.snapshot()["cleanup"]["cordis_disposal"] == "confirmed"
        host.provider_reports_source = None
        assert await host.start(), host.snapshot()
    finally:
        await _stop(host)


@pytest.mark.supervisor_channel
async def test_outside_the_supervisor_there_is_no_tree_and_none_is_started():
    host = CordisHost()
    assert not await host.start()
    assert (host.state, host.reason, host.process) == ("blocked", "cordis_channel_unavailable", None)


def test_only_pipes_or_socket_pairs_are_a_channel(tmp_path):
    read_end, write_end = os.pipe()
    try:
        assert tree_descriptors_valid(read_end, write_end)
        with (tmp_path / "file").open("wb") as regular:
            assert not tree_descriptors_valid(read_end, regular.fileno())
    finally:
        os.close(read_end)
        os.close(write_end)
    assert not tree_descriptors_valid(read_end, write_end)


def test_the_tree_is_composed_by_the_supervisor_not_a_child():
    """The supervisor serves the tree itself; the worker host names the two channel descriptors."""
    root = PACKAGE_ROOT / "src"
    managed = (root / "managed.ts").read_text()
    host = (root / "worker_host.ts").read_text()
    assert "serveTree" in managed
    assert "TREE_FDS = Object.freeze({ toWorker: 4, fromWorker: 5 })" in host
    assert asyncio.iscoroutinefunction(InheritedChannel.open_session)

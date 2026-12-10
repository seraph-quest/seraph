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

from src.runtime_plugins.bridge import (PROVIDER_HANDSHAKE_DEFERRED, CordisHost, HostBlocked,
                                        ProviderHandshakeDeferred)
from src.runtime_plugins.composition import CHILD_ENV, PACKAGE_ROOT, CompositionBlocked, reviewed_composition
from src.runtime_plugins.tree_channel import InheritedChannel, tree_descriptors_valid

# The supervisor's tree, outside the supervisor: every session the channel carries, on stdin and stdout.
_SERVE = ("import { serveTree } from %r;\n"
          "await serveTree(process.stdin, process.stdout);\n")
# A required plugin that does not start: every composition starts its plugins and then fails.
_START_FAILS = ("import { Composition } from %r;\n"
                "const start = Composition.prototype.start;\n"
                "Composition.prototype.start = async function () {\n"
                "  await start.call(this);\n"
                "  throw new Error('required plugin failed to start');\n"
                "};\n")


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

    def __init__(self, node: Path, spawned, preamble: str = ""):
        to_tree_read, self.to_tree = os.pipe()
        self.from_tree, from_tree_write = os.pipe()
        try:
            self.process = spawned.popen(
                [str(node), "--input-type=module", "-e",
                 preamble + _SERVE % str(PACKAGE_ROOT / "dist/src/bootstrap.js")],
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
    lost = []
    host.on_session_lost = lost.append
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
        # No effect either: a service call is refused before any frame or native dispatch.
        host.service_dispatch = object()
        with pytest.raises(HostBlocked, match="native_services_unavailable"):
            await host.request_service("audit.append", {"event_ref": "candidate:after-loss"}, original_scope=None)
        snapshot = host.snapshot()
        assert (snapshot["state"], snapshot["cleanup"]["state"]) == ("cleanup_unknown", "unknown")
        # Only a restart of the whole tree brings Cordis back: this host never starts another one, and the
        # worker is told once, so it stops in order and the tree restarts with it.
        assert not await host.start()
        assert host.state == "cleanup_unknown"
        # The fence comes first; closing the channel afterwards repeats it (the worker keeps the first reason).
        assert lost[0] == "protocol_rejected_or_pipe_lost"
        assert set(lost[1:]) <= {"plugin_tree_channel_closed"}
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


async def test_a_required_plugin_that_does_not_start_blocks_cordis_and_keeps_the_worker(spawned):  # noqa: F811
    """Fifth review of #1211 PR B: a plugin failing to start is a blocked boot, not a broken channel. The tree
    answers the hello with ``blocked``, the session ends in order, and the worker is never told to stop, so it
    keeps serving management, settings and repair instead of restarting in a loop."""
    tree = Tree(_node(), spawned, _START_FAILS % str(PACKAGE_ROOT / "dist/src/composition.js"))
    host = CordisHost(node_path=_node(), channel=tree.channel())
    lost = []
    host.on_session_lost = lost.append
    try:
        for _ in range(2):
            assert not await host.start()
            assert (host.state, host.reason) == ("blocked", "required_plugin_start_failed")
            assert not host.admitting
            # Ended in order: the plugins that did start were disposed, provably.
            assert host.snapshot()["cleanup"] == {"state": "clean", "process_reaped": True, "resources_remaining": 0,
                                                  "cordis_disposal": "confirmed"}
            # Nothing tells the worker to stop, and the tree serves the next boot on the same channel.
            assert lost == [] and tree.process.poll() is None
            with pytest.raises(HostBlocked):
                await host.request()
    finally:
        await _stop(host)


async def test_a_fenced_session_stops_the_worker_even_when_its_cleanup_is_clean(tree):
    """Review of #1211 PR B: a session fenced while the tree lives (a status call past its deadline) must not
    leave a running worker whose Cordis-owned interfaces stay blocked; the worker is told to stop."""
    host = CordisHost(node_path=_node(), channel=tree.channel())
    lost = []
    host.on_session_lost = lost.append
    try:
        assert await host.start(), host.snapshot()
        host._fence("rpc_failed_or_deadline_expired")
        await host._cleanup_task
        assert lost == ["rpc_failed_or_deadline_expired"]
        assert not host.admitting and host.snapshot()["cleanup"]["state"] == "clean"
        # A stop the host asks for itself is not a lost session.
        assert await host.start(), host.snapshot()
        await host.stop()
        assert lost == ["rpc_failed_or_deadline_expired"] and tree.process.poll() is None
    finally:
        await _stop(host)


async def test_a_boot_that_loses_its_tree_before_admission_stops_the_worker(tree):
    """Second review of #1211 PR B: a session lost before it was admitted (here the tree dies while the boot
    waits for its provider reports) closes the channel for good. The worker must be told, or it would keep
    serving with Cordis-owned interfaces blocked and nothing left to restart them."""
    host = CordisHost(node_path=_node(), channel=tree.channel())
    lost = []
    host.on_session_lost = lost.append

    async def tree_dies(_host):
        tree.process.send_signal(signal.SIGKILL)
        tree.process.wait(timeout=60)  # a hang guard, never the synchronisation
        raise RuntimeError("reports unavailable")

    host.provider_reports_source = tree_dies
    try:
        assert not await host.start()
        if host._cleanup_task is not None:
            await host._cleanup_task
        assert lost and set(lost) <= {"plugin_tree_channel_closed", "protocol_rejected_or_pipe_lost"}
        assert host.snapshot()["cleanup"]["state"] == "unknown"
        assert not await host.start()
    finally:
        await _stop(host)


async def test_a_channel_that_cannot_attach_stops_the_worker(tree):
    """Second review of #1211 PR B: a channel closed for good (here before it ever attached) blocks every
    later boot, so the worker is told to stop instead of serving without a tree."""
    channel = tree.channel()
    channel.close()
    host = CordisHost(node_path=_node(), channel=channel)
    lost = []
    host.on_session_lost = lost.append
    try:
        assert not await host.start()
        assert (host.state, host.reason) == ("blocked", "cordis_channel_unavailable")
        assert lost == ["plugin_tree_channel_closed"]
        # Closing a channel that never attached gives its descriptors up too.
        for descriptor in (tree.from_tree, tree.to_tree):
            with pytest.raises(OSError):
                os.fstat(descriptor)
    finally:
        await _stop(host)


async def test_a_failed_attach_closes_the_channel_and_stops_the_worker(tree, monkeypatch):
    """Third review of #1211 PR B: an attach that fails after the descriptors were checked gives both of them
    up, never attaches again, and tells the worker to stop."""
    loop = asyncio.get_running_loop()

    async def refused(*_args, **_kwargs):
        raise OSError("write pipe refused")

    monkeypatch.setattr(loop, "connect_write_pipe", refused)
    channel = tree.channel()
    host = CordisHost(node_path=_node(), channel=channel)
    lost = []
    host.on_session_lost = lost.append
    assert not await host.start()
    assert (host.state, host.reason) == ("blocked", "cordis_channel_unavailable")
    assert lost == ["plugin_tree_channel_closed"] and channel.closed
    for descriptor in (tree.from_tree, tree.to_tree):
        with pytest.raises(OSError):
            os.fstat(descriptor)


async def test_a_deferred_boot_restarts_on_the_same_channel(tree):
    """#1344 on the supervisor's channel: the deferred boot ends its session in order, and the restart is a
    new hello on the same tree."""
    host = CordisHost(node_path=_node(), channel=tree.channel())

    async def deferring(_host):
        raise ProviderHandshakeDeferred()

    async def reporting(_host):
        return []

    host.provider_reports_source = deferring
    try:
        assert not await host.start()
        assert (host.state, host.reason, host.snapshot()["cleanup"]["state"]) == (
            "blocked", PROVIDER_HANDSHAKE_DEFERRED, "clean")
        deferred = host.boot_nonce
        host.provider_reports_source = reporting
        assert await host.restart_deferred(deferred), host.snapshot()
        assert host.boot_nonce != deferred and tree.process.poll() is None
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
    """The supervisor serves the tree itself, in a thread and never a process; the worker host names the two
    channel descriptors."""
    root = PACKAGE_ROOT / "src"
    managed = (root / "managed.ts").read_text()
    host = (root / "worker_host.ts").read_text()
    assert "TREE_THREAD" in managed and "new Worker(entry" in host
    assert "serveTree(input, output)" in (root / "tree_thread.ts").read_text()
    assert "TREE_FDS = Object.freeze({ toWorker: 4, fromWorker: 5 })" in host
    assert asyncio.iscoroutinefunction(InheritedChannel.open_session)


# ------------------------------------------------------------------ the tree thread

# The supervisor's own worker host, with a stand-in worker and a stand-in tree thread: what the supervisor does
# when its worker exits while a plugin blocks the tree thread. The production supervisor's argv and environment are
# closed, so the stand-ins come in here, never through it.
_SUPERVISE = ("import { WorkerHost } from %r;\n"
              "const host = new WorkerHost({ interpreter: process.env.T_PY, backendRoot: process.env.T_ROOT },\n"
              "  worker => { process.stdout.write(JSON.stringify({ worker }) + '\\n'); }, new URL(process.env.T_THREAD));\n"
              "const outcome = await host.run();\n"
              "process.exit(outcome.code);\n")
# The worker answers its hello, exits with 3 when told to (SIGTERM) and with 71 on parent loss (its stdin closes).
_WORKER = ("import json, os, signal, struct, sys\n"
           "signal.signal(signal.SIGTERM, lambda *_: os._exit(3))\n"
           "length = struct.unpack('>I', sys.stdin.buffer.read(4))[0]\n"
           "hello = json.loads(sys.stdin.buffer.read(length))\n"
           "body = json.dumps({'protocol': 1, 'boot_nonce': hello['boot_nonce'], 'request_id': hello['request_id'],\n"
           "                   'seq': 1, 'kind': 'response', 'method': 'worker.hello', 'payload': {'state': 'ready',\n"
           "                   'workspace_lock': 'held', 'mandatory_ready': True, 'pid': os.getpid()}}).encode()\n"
           "sys.stdout.buffer.write(struct.pack('>I', len(body)) + body)\n"
           "sys.stdout.buffer.flush()\n"
           "sys.stdin.buffer.read()\n"
           "os._exit(71)  # parent loss: the supervisor closed its stdin\n")
# A plugin that never yields: once it has said so on the readiness pipe, a JS busy loop, or a blocking read on a
# pipe that never gets data.
_BLOCKING_PLUGINS = {
    "busy_loop": "import { writeSync } from 'node:fs';\nwriteSync(Number(process.env.T_READY), 'x');\nfor (;;) {}\n",
    "native_call": ("import { readSync, writeSync } from 'node:fs';\nwriteSync(Number(process.env.T_READY), 'x');\n"
                    "readSync(Number(process.env.T_BLOCK), Buffer.alloc(1));\n"),
}


def _supervise(spawned, tmp_path, plugin: str, block_read: int) -> tuple[subprocess.Popen, int]:  # noqa: F811
    """Start the stand-in supervisor; return it and its worker's pid once the plugin has said it is running."""
    import json
    import select
    import sys

    root = tmp_path / "backend"
    (root / "src" / "runtime_plugins").mkdir(parents=True)
    (root / "src" / "runtime_plugins" / "worker.py").write_text(_WORKER)
    thread = tmp_path / "plugin.mjs"
    thread.write_text(plugin)
    ready = spawned.ready_pipe()
    launch_read, launch_write = os.pipe()
    try:
        supervisor = spawned.popen(
            ["/bin/sh", "-c", f'exec "$0" "$@" 3<&{launch_read}', str(_node()), "--input-type=module", "-e",
             _SUPERVISE % str(PACKAGE_ROOT / "dist/src/worker_host.js")],
            ready=ready, pass_fds=(launch_read, block_read), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={**CHILD_ENV, "T_PY": sys.executable, "T_ROOT": str(root), "T_THREAD": thread.as_uri(),
                 "T_READY": str(ready.child_fd), "T_BLOCK": str(block_read)})
    finally:
        os.close(launch_read)
        os.close(launch_write)
    assert ready.wait() == b"x"
    readable, _, _ = select.select([supervisor.stdout], [], [], 60)  # a hang guard, never the synchronisation
    assert readable, "the worker never became ready"
    return supervisor, json.loads(supervisor.stdout.readline())["worker"]


@pytest.mark.parametrize("plugin", sorted(_BLOCKING_PLUGINS))
def test_a_blocked_tree_never_keeps_the_supervisor_after_its_worker_exits(spawned, tmp_path, plugin):  # noqa: F811
    """Fifth review of #1211 PR B: the tree runs in a thread, so a plugin that blocks (a busy loop or a native
    call that never returns) cannot stop the supervisor seeing its worker exit. It exits at once with the
    worker's code, so Compose and systemd restart it as usual."""
    block_read, block_write = os.pipe()  # never written: a read on it never returns
    try:
        supervisor, worker = _supervise(spawned, tmp_path, _BLOCKING_PLUGINS[plugin], block_read)
        # The plugin now blocks the tree thread.
        os.kill(worker, signal.SIGTERM)
        assert supervisor.wait(timeout=60) == 3  # a hang guard: without the thread this never returns
    finally:
        os.close(block_read)
        os.close(block_write)


def test_a_plugin_that_crashes_the_tree_thread_stops_the_worker_in_order(spawned, tmp_path):  # noqa: F811
    """A plugin that throws outside any call ends the tree thread: the worker is told by parent loss, stops in
    order, and the supervisor then ends with plugin_tree_crashed (76)."""
    block_read, block_write = os.pipe()
    try:
        # The plugin throws when the test says so, once the worker is ready.
        supervisor, _worker = _supervise(spawned, tmp_path, (
            "import { createReadStream, writeSync } from 'node:fs';\n"
            "createReadStream('', { fd: Number(process.env.T_BLOCK) })"
            ".on('data', () => { throw new Error('plugin crashed'); });\n"
            "writeSync(Number(process.env.T_READY), 'x');\n"), block_read)
        os.write(block_write, b"x")
        assert supervisor.wait(timeout=60) == 76  # a hang guard, never the synchronisation
    finally:
        os.close(block_read)
        os.close(block_write)


def test_a_serving_worker_without_the_tree_channel_is_refused(tmp_path):
    """A worker given a launch record but not the supervisor's two channel descriptors was not started by the
    supervisor: it refuses before any setting loads (exit 64)."""
    from src.runtime_plugins.worker_entry import LAUNCH_FD_ENV
    from tests.support import worker_entry_1207 as harness

    env = {"SERAPH_WORKER_PARENT_PID": str(os.getpid()), "SERAPH_SETTINGS_ENV_FILE": "", LAUNCH_FD_ENV: "3",
           "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "UTC"}
    code, record = harness.run_refused(tmp_path, env=env)
    assert (code, record["exit"], record["reason_code"]) == (64, "invocation_refused", "worker_tree_channel_missing")
    assert record["workspace_lock"] == "never_held"


def _as_tree_descriptors(monkeypatch, read_fd: int, write_fd: int) -> None:
    from src.runtime_plugins import tree_channel
    valid = tree_channel.tree_descriptors_valid
    monkeypatch.setattr(tree_channel, "TREE_READ_FD", read_fd)
    monkeypatch.setattr(tree_channel, "TREE_WRITE_FD", write_fd)
    monkeypatch.setattr(tree_channel, "tree_descriptors_valid", lambda *args: valid(read_fd, write_fd))
    monkeypatch.setattr(tree_channel, "_inherited", None)


def _is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def test_detaching_moves_the_channel_to_private_copies(monkeypatch):
    from src.runtime_plugins import tree_channel
    read_end, write_end = os.pipe()
    os.set_inheritable(read_end, True)
    os.set_inheritable(write_end, True)
    _as_tree_descriptors(monkeypatch, read_end, write_end)
    assert tree_channel.detach_tree_descriptors()
    channel = tree_channel.inherited_channel()
    try:
        # The originals are gone; the copies are the channel, and no later child inherits them.
        assert not _is_open(read_end) and not _is_open(write_end)
        assert tree_descriptors_valid(channel.read_fd, channel.write_fd)
        assert not os.get_inheritable(channel.read_fd) and not os.get_inheritable(channel.write_fd)
    finally:
        channel.close()


def test_detaching_anything_but_a_channel_is_no_channel(monkeypatch, tmp_path):
    from src.runtime_plugins import tree_channel
    with open(tmp_path / "file", "w") as file:
        _as_tree_descriptors(monkeypatch, file.fileno(), file.fileno())
        assert not tree_channel.detach_tree_descriptors()
        assert tree_channel.inherited_channel() is None and _is_open(file.fileno())


def test_a_channel_that_cannot_be_copied_leaves_nothing_open(monkeypatch):
    from src.runtime_plugins import tree_channel
    read_end, write_end = os.pipe()
    _as_tree_descriptors(monkeypatch, read_end, write_end)
    copies = []
    real_dup = os.dup

    def dup(fd):
        if copies:
            raise OSError("descriptor table full")
        copies.append(real_dup(fd))
        return copies[-1]

    monkeypatch.setattr(tree_channel.os, "dup", dup)
    with pytest.raises(OSError):
        tree_channel.detach_tree_descriptors()
    assert tree_channel.inherited_channel() is None
    assert not any(_is_open(fd) for fd in (read_end, write_end, *copies))

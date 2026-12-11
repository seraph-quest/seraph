"""#1211 PR B: the plugin tree runs in the managed supervisor and CordisHost only opens sessions on its channel.

The live tests run the built tree program (``tree_process.js``) as the supervisor starts it, with the channel on its
descriptors 3 and 4, serving successive sessions, and attach a host to the other ends with ``InheritedChannel``.
SERAPH_CORDIS_TEST_NODE selects the Node binary, as in ``test_cordis_runtime``.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

import pytest

from tests.support.processes import spawned  # noqa: F401 - fixture
from tests.support.sync import wait_until_blocking

from src.runtime_plugins.bridge import (PLUGIN_TREE_NOT_STARTED, PROVIDER_HANDSHAKE_DEFERRED, CordisHost, HostBlocked,
                                        ProviderHandshakeDeferred)
from src.runtime_plugins.composition import CHILD_ENV, PACKAGE_ROOT, CompositionBlocked, reviewed_composition
from src.runtime_plugins.tree_channel import InheritedChannel, tree_descriptors_valid

# A required plugin that does not start: Cordis reports an error while the plugins start (as it does for a
# plugin whose apply throws), so the composition is not ready and its start fails.
_START_FAILS = ("import { Composition } from %r;\n"
                "const start = Composition.prototype.start;\n"
                "Composition.prototype.start = async function () {\n"
                "  this.context.logger('plugin').error('apply failed');\n"
                "  return start.call(this);\n"
                "};\n")

# A plugin that prints while the plugins start and stop: by `console`, `process.stdout` and a raw write to
# descriptor 1. Bytes on the channel would be a malformed frame and fence the tree.
_PRINTS = ("import { writeSync } from 'node:fs';\n"
           "import { Composition } from %r;\n"
           "const print = () => {\n"
           "  console.log('plugin log line');\n"
           "  process.stdout.write('\\x00\\x00\\x00\\x02{}');\n"
           "  writeSync(1, Buffer.from([0xff, 0xff, 0xff, 0xff]));\n"
           "};\n"
           "const start = Composition.prototype.start, dispose = Composition.prototype.dispose;\n"
           "Composition.prototype.start = async function () { print(); return start.call(this); };\n"
           "Composition.prototype.dispose = async function () { print(); return dispose.call(this); };\n")
_COMPOSITION_URL = Path(os.path.realpath(PACKAGE_ROOT / "dist/src/composition.js")).as_uri()
# A plugin that tries to start a process and a thread, and to replace its own process (`process.execve`, where Node
# has it), while the plugins start. The permission model refuses all three,
# so the channel (descriptors 3 and 4, which Node cannot mark close-on-exec) can never be handed on; anything else
# blocks the boot, which the test would see.
_SPAWNS = ("import { spawn } from 'node:child_process';\n"
           "import { Worker } from 'node:worker_threads';\n"
           "import { Composition } from %r;\n"
           "const refused = attempt => {\n"
           "  try { attempt(); } catch (error) { return error.code === 'ERR_ACCESS_DENIED'; }\n"
           "  return false;\n"
           "};\n"
           "const start = Composition.prototype.start;\n"
           "Composition.prototype.start = async function () {\n"
           "  if (!refused(() => spawn('/bin/sh', ['-c', 'exit 0'], { stdio: 'inherit' }))\n"
           "      || !refused(() => new Worker('process.exit(0)', { eval: true }))\n"
           "      || (typeof process.execve === 'function' && !refused(() => process.execve('/bin/sh', ['sh'], {}))))\n"
           "    this.context.logger('plugin').error('a process or thread was started');\n"
           "  return start.call(this);\n"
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


# Starts a program with given descriptors moved to fixed numbers: `src:dst ... -- program args`. Not a shell: dash,
# Debian's /bin/sh, refuses two-digit descriptors in a redirection ("Bad fd number").
_ON_FDS = ("import fcntl, os, sys\n"
           "end = sys.argv.index('--')\n"
           "moves = [tuple(int(part) for part in pair.split(':')) for pair in sys.argv[1:end]]\n"
           "# Copies first, above every target, so no move overwrites another's source; each target is then a fresh\n"
           "# duplicate that the program inherits.\n"
           "above = max(target for _source, target in moves) + 1\n"
           "copies = [(fcntl.fcntl(source, fcntl.F_DUPFD_CLOEXEC, above), target) for source, target in moves]\n"
           "for copy, target in copies:\n"
           "    os.dup2(copy, target)\n"
           "    os.set_inheritable(target, True)\n"
           "os.execv(sys.argv[end + 1], sys.argv[end + 1:])\n")


def _on_fds(moves: dict[int, int], argv: list[str]) -> list[str]:
    return [sys.executable, "-I", "-c", _ON_FDS, *(f"{source}:{target}" for source, target in moves.items()), "--",
            *argv]


# Every tree a test started, so its stderr (where Node and the tree say why they failed) is shown with a failure.
_TREES: list["Tree"] = []


@pytest.fixture(autouse=True)
def _show_tree_stderr():
    _TREES.clear()
    yield
    for tree in _TREES:
        try:
            tree.errors.seek(0)
            text = tree.errors.read().decode(errors="replace")
            if text:
                print(f"--- stderr of tree {tree.process.args[-1]} (exit {tree.process.poll()}):\n{text[-6000:]}")
        finally:
            tree.errors.close()
    _TREES.clear()


class Tree:
    """The supervisor's tree program (`tree_process.js`) outside the supervisor, as the supervisor starts it: the
    channel on its descriptors 3 and 4, stdin on /dev/null and stdout apart from the channel. A ``preamble`` module
    is loaded first (``--import``), to stand in for a plugin."""

    def __init__(self, node: Path, spawned, preamble: str = "", *, directory: Path | None = None):
        to_tree_read, self.to_tree = os.pipe()
        self.from_tree, from_tree_write = os.pipe()
        imports = []
        # The supervisor's permissions (worker_host.ts treeArgv): read the package and, on Linux, the tree's own
        # descriptor table; nothing else. A stand-in plugin's module is readable too.
        major, minor = (int(part) for part in reviewed_composition(node_path=node).node_version[1:].split(".")[:2])
        readable = [os.path.realpath(PACKAGE_ROOT)]
        if sys.platform == "linux":
            readable.append("/proc/self/fdinfo")
        if preamble:
            assert directory is not None
            module = directory / "preamble.mjs"
            module.write_text(preamble)
            imports = ["--import", module.as_uri()]
            readable.append(os.path.realpath(directory))
        flags = (["--permission"] if major > 22 or minor >= 13
                 else ["--experimental-permission", "--disable-warning=ExperimentalWarning"])
        flags += [f"--allow-fs-read={path}" for path in readable]
        program = os.path.realpath(PACKAGE_ROOT / "dist/src/tree_process.js")
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = spawned.popen(
                _on_fds({to_tree_read: 3, from_tree_write: 4}, [str(node), *flags, *imports, program]),
                cwd="/", env=dict(CHILD_ENV), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=self.errors, pass_fds=(to_tree_read, from_tree_write))
        except BaseException:
            self.errors.close()
            raise
        else:
            _TREES.append(self)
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
        # The frame reader's fence and the channel's own report of the tree's end both tell the worker, in
        # either order; it keeps the first reason and stops as plugin_tree_lost either way.
        assert lost and set(lost) <= {"plugin_tree_channel_closed", "protocol_rejected_or_pipe_lost"}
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


async def test_a_required_plugin_that_does_not_start_blocks_cordis_and_keeps_the_worker(spawned, tmp_path):  # noqa: F811
    """Fifth review of #1211 PR B: a plugin failing to start is a blocked boot, not a broken channel. The tree
    answers the hello with ``blocked``, the session ends in order, and the worker is never told to stop, so it
    keeps serving management, settings and repair instead of restarting in a loop."""
    tree = Tree(_node(), spawned, _START_FAILS % _COMPOSITION_URL, directory=tmp_path)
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


async def test_a_plugin_that_prints_never_touches_the_channel(spawned, tmp_path):  # noqa: F811
    """The tree's stdout is not the channel: a plugin printing anything, any way, leaves every session working and
    the tree serving, with nothing fenced."""
    tree = Tree(_node(), spawned, _PRINTS % _COMPOSITION_URL, directory=tmp_path)
    host = CordisHost(node_path=_node(), channel=tree.channel())
    lost = []
    host.on_session_lost = lost.append
    try:
        for _ in range(2):
            assert await host.start(), host.snapshot()
            assert (await host.request())["state"] == "ready"
            await host.stop()
            assert host.snapshot()["cleanup"]["state"] == "clean"
        assert lost == [] and tree.process.poll() is None
    finally:
        await _stop(host)


async def test_a_plugin_can_start_no_process_and_no_thread(spawned, tmp_path):  # noqa: F811
    """The tree runs under Node's permission model: a plugin's `child_process.spawn` and `new Worker` are refused
    (`ERR_ACCESS_DENIED`), so the channel cannot be handed on, and the refusal is the plugin's alone: every session
    still starts and stops in order, and nothing is fenced."""
    tree = Tree(_node(), spawned, _SPAWNS % _COMPOSITION_URL, directory=tmp_path)
    host = CordisHost(node_path=_node(), channel=tree.channel())
    lost = []
    host.on_session_lost = lost.append
    try:
        for _ in range(2):
            assert await host.start(), host.snapshot()
            assert (await host.request())["state"] == "ready"
            await host.stop()
            assert host.snapshot()["cleanup"]["state"] == "clean"
        assert lost == [] and tree.process.poll() is None
    finally:
        await _stop(host)


async def test_a_tree_that_never_answers_a_hello_did_not_start_and_keeps_the_worker(spawned, tmp_path):  # noqa: F811
    """A tree that ends before it ever answered a hello (here a plugin module that throws as it loads) did not
    start. Like a plugin that does not start, it blocks Cordis (plugin_tree_not_started) and the worker is never
    told to stop, so management, settings and repair keep serving instead of restarting in a loop."""
    tree = Tree(_node(), spawned, "throw new Error('plugin failed to load');\n", directory=tmp_path)
    host = CordisHost(node_path=_node(), channel=tree.channel())
    lost = []
    host.on_session_lost = lost.append
    try:
        assert not await host.start()
        if host._cleanup_task is not None:
            await host._cleanup_task
        assert (host.state, host.reason) == ("blocked", PLUGIN_TREE_NOT_STARTED)
        assert lost == [] and tree.process.wait(timeout=60) == 1  # a hang guard, never the synchronisation
        assert not await host.start()
        assert (host.state, host.reason) == ("blocked", PLUGIN_TREE_NOT_STARTED) and lost == []
    finally:
        await _stop(host)


async def test_a_tree_lost_between_sessions_stops_the_worker_at_once(tree):
    """#1211: the channel is read between sessions too. A tree that served and then dies while no session is
    open (here after a clean stop) tells the worker at once, without any later call or start."""
    host = CordisHost(node_path=_node(), channel=tree.channel())
    lost: list[str] = []
    told = asyncio.Event()

    def session_lost(reason: str) -> None:
        lost.append(reason)
        told.set()

    host.on_session_lost = session_lost
    try:
        assert await host.start(), host.snapshot()
        await host.stop()
        assert host.state == "stopped" and lost == []
        tree.process.send_signal(signal.SIGKILL)
        tree.process.wait(timeout=60)  # a hang guard, never the synchronisation
        await asyncio.wait_for(told.wait(), 60)  # a hang guard, never the synchronisation
        assert lost == ["plugin_tree_channel_closed"]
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


def test_the_supervisor_starts_the_tree_and_the_worker_starts_none():
    """The supervisor starts the tree as its only other child, with this Node and one fixed program; the worker
    host names the two channel descriptors."""
    root = PACKAGE_ROOT / "src"
    managed = (root / "managed.ts").read_text()
    host = (root / "worker_host.ts").read_text()
    assert "TREE_PROGRAM" in managed and "spawn(process.execPath, treeArgv(program)" in host
    tree = (root / "tree_process.ts").read_text()
    assert "serveTree(input, output, undefined, false, fenced)" in tree and "process.exit(TREE_FENCED)" in tree
    assert "fromWorker: 3, toWorker: 4" in tree
    # Under the permission model: no process, no thread, no addon, no write; it reads its own package only.
    assert "spawn(process.execPath, treeArgv(program)" in host and "['--permission']" in host
    # The tree's fenced exit is mirrored in the supervisor, which cannot import it without loading the plugins.
    assert "export const TREE_FENCED = 2;" in tree and "const TREE_FENCED = 2;" in host
    assert "TREE_FDS = Object.freeze({ toWorker: 4, fromWorker: 5 })" in host
    assert asyncio.iscoroutinefunction(InheritedChannel.open_session)


# ------------------------------------------------------------------ the tree's process

# The supervisor's own worker host, with a stand-in worker and a stand-in tree program, and the supervisor's own
# stop handling: what it does when its worker exits, or it is told to stop, while a plugin blocks the tree. The
# production supervisor's argv and environment are closed, so the stand-ins come in here, never through it.
_SUPERVISE = ("import { WorkerHost } from %r;\n"
              "const host = new WorkerHost({ interpreter: process.env.T_PY, backendRoot: process.env.T_ROOT },\n"
              "  worker => { process.stdout.write(JSON.stringify({ worker }) + '\\n'); }, process.env.T_TREE);\n"
              "process.on('SIGTERM', () => host.stop());\n"
              "const outcome = await host.run();\n"
              "process.exit(outcome.code);\n")
# The worker answers its hello and its shutdown (then exits 0), exits 3 on SIGTERM and 71 on parent loss. With
# `{session}` it has a session on the tree, so the end of its channel (descriptor 4) is a lost session: it stops,
# 77. Without, it is a worker whose tree never started: it keeps serving.
_WORKER = ("import json, os, signal, struct, sys, threading\n"
           "signal.signal(signal.SIGTERM, lambda *_: os._exit(3))\n"
           "def lost():\n"
           "    while os.read(4, 4096):\n"
           "        pass\n"
           "    os._exit(77)\n"
           "if {session}:\n"
           "    threading.Thread(target=lost, daemon=True).start()\n"
           "def read():\n"
           "    header = sys.stdin.buffer.read(4)\n"
           "    if len(header) < 4:\n"
           "        os._exit(71)  # parent loss: the supervisor closed its stdin\n"
           "    return json.loads(sys.stdin.buffer.read(struct.unpack('>I', header)[0]))\n"
           "def answer(frame, payload):\n"
           "    body = json.dumps({'protocol': 1, 'boot_nonce': frame['boot_nonce'], 'request_id': frame['request_id'],\n"
           "                       'seq': frame['seq'], 'kind': 'response', 'method': frame['method'],\n"
           "                       'payload': payload}).encode()\n"
           "    sys.stdout.buffer.write(struct.pack('>I', len(body)) + body)\n"
           "    sys.stdout.buffer.flush()\n"
           "answer(read(), {'state': 'ready', 'workspace_lock': 'held', 'mandatory_ready': True, 'pid': os.getpid()})\n"
           "answer(read(), {'state': 'stopped', 'workspace_lock': 'released'})\n"
           "os._exit(0)\n")
# A plugin that never yields, once it has said so (with its pid) on stderr: a JS busy loop, or a native call that
# never returns: opening, for reading, a FIFO that nobody opens for writing (`{fifo}` is the test's FIFO).
_SAYS_SO = "process.stderr.write(JSON.stringify({ tree: process.pid }) + '\\n');\n"
_BLOCKING_PLUGINS = {
    "busy_loop": _SAYS_SO + "for (;;) {}\n",
    "native_call": "import { openSync } from 'node:fs';\n" + _SAYS_SO + "openSync({fifo!r}, 'r');\n",
}


def _line(stream, what: str, supervisor: subprocess.Popen) -> dict:
    import json
    import select
    readable, _, _ = select.select([stream], [], [], 60)  # a hang guard, never the synchronisation
    assert readable, what
    line = stream.readline()
    if not line.strip():
        # The supervisor ended first: its stderr (and the tree's, which is the same) says why.
        # What it wrote so far, without waiting for the end of the pipe: a tree it left may still hold it open.
        supervisor.kill()
        supervisor.wait(timeout=60)  # a hang guard, never the synchronisation
        os.set_blocking(supervisor.stderr.fileno(), False)
        errors = supervisor.stderr.read() or b""
        pytest.fail(f"{what} (exit {supervisor.returncode}): {errors.decode(errors='replace')[-6000:]}")
    return json.loads(line)


def _supervise(spawned, tmp_path, plugin: str, *, session: bool = True) -> tuple[subprocess.Popen, int, int]:  # noqa: F811
    """Start the stand-in supervisor; return it, its worker's pid and its tree's pid once both are running."""
    import json

    root = tmp_path / "backend"
    (root / "src" / "runtime_plugins").mkdir(parents=True)
    (root / "src" / "runtime_plugins" / "worker.py").write_text(_WORKER.replace("{session}", str(session)))
    # Laid out as the package is: the permission model lets the tree read only `<package>` (two levels above it).
    package = tmp_path / "package"
    (package / "dist" / "src").mkdir(parents=True)
    fifo = package / "never-written"
    os.mkfifo(fifo)
    tree = package / "dist" / "src" / "tree.mjs"
    tree.write_text(plugin.replace("{fifo!r}", json.dumps(str(fifo))))
    launch_read, launch_write = os.pipe()
    try:
        supervisor = spawned.popen(
            _on_fds({launch_read: 3}, [str(_node()), "--input-type=module", "-e",
                                       _SUPERVISE % str(PACKAGE_ROOT / "dist/src/worker_host.js")]),
            pass_fds=(launch_read,), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**CHILD_ENV, "T_PY": sys.executable, "T_ROOT": str(root), "T_TREE": str(tree)})
    finally:
        os.close(launch_read)
        os.close(launch_write)
    worker = _line(supervisor.stdout, "the worker never became ready", supervisor)["worker"]
    tree_pid = _line(supervisor.stderr, "the tree never started", supervisor)["tree"]
    return supervisor, worker, tree_pid


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.parametrize("plugin", sorted(_BLOCKING_PLUGINS))
def test_a_blocked_tree_never_keeps_the_supervisor_after_its_worker_exits(spawned, tmp_path, plugin):  # noqa: F811
    """Fifth review of #1211 PR B: a plugin that blocks (a busy loop, or a native call that never returns) cannot
    keep the supervisor: when the worker exits it kills the tree's process group, reaps it and exits with the
    worker's code, so Compose and systemd restart it as usual. No tree process is left."""
    supervisor, worker, tree = _supervise(spawned, tmp_path, _BLOCKING_PLUGINS[plugin])
    os.kill(worker, signal.SIGTERM)
    assert supervisor.wait(timeout=60) == 3  # a hang guard, never the synchronisation
    assert _gone(tree)


def test_a_stopped_supervisor_stops_in_order_and_leaves_no_tree(spawned, tmp_path):  # noqa: F811
    """SIGTERM to the supervisor: the worker stops in order, then the tree's group is killed and reaped, even with a
    plugin blocking the tree, and the supervisor exits with the worker's clean stop."""
    supervisor, _worker, tree = _supervise(spawned, tmp_path, _BLOCKING_PLUGINS["busy_loop"])
    supervisor.send_signal(signal.SIGTERM)
    assert supervisor.wait(timeout=60) == 0  # a hang guard, never the synchronisation
    assert _gone(tree)


def test_a_plugin_that_crashes_the_tree_stops_the_worker_in_order(spawned, tmp_path):  # noqa: F811
    """A plugin that throws outside any call ends the tree's process: the worker sees its session's channel end
    and stops in order (77), and the supervisor then ends with why the tree ended: plugin_tree_crashed (76)."""
    supervisor, worker, tree = _supervise(spawned, tmp_path, (
        "setInterval(() => {}, 1 << 30);  // keeps it running\n"
        "process.on('SIGUSR2', () => { throw new Error('plugin crashed'); });\n" + _SAYS_SO))
    os.kill(tree, signal.SIGUSR2)
    assert supervisor.wait(timeout=60) == 76  # a hang guard, never the synchronisation
    assert _gone(tree) and _gone(worker)


def test_a_tree_that_does_not_start_leaves_the_worker_serving(spawned, tmp_path):  # noqa: F811
    """A tree that ends before it ever answered a hello did not start: the supervisor does not stop the worker,
    which keeps Cordis blocked and serves management, settings and repair (here: it simply keeps running). No
    restart loop; an ordinary stop still ends both."""
    supervisor, worker, tree = _supervise(spawned, tmp_path, _SAYS_SO + "process.exit(1);\n", session=False)
    wait_until_blocking(lambda: _gone(tree), what="the tree that did not start to be reaped")
    assert supervisor.poll() is None and not _gone(worker)
    supervisor.send_signal(signal.SIGTERM)
    assert supervisor.wait(timeout=60) == 0  # a hang guard, never the synchronisation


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

"""Where ``CordisHost`` finds the plugin tree (#1211).

The managed supervisor (``runtime/cordis/src/managed.ts``) starts the plugin tree as a process of its own and
joins it to its worker by one channel: two inherited descriptors, frames to the worker on ``TREE_READ_FD`` and from it on
``TREE_WRITE_FD`` (``worker_host.ts`` ``TREE_FDS``). ``CordisHost`` never starts a process. Each boot is one
session on that channel: ``bootstrap.hello`` starts it and ``runtime.shutdown`` ends it, so the #1344 maintenance
restart is a new hello on the same channel.

A session looks to ``CordisHost`` like the child it used to own (``stdin``, ``stdout``, ``returncode``, ``wait``,
``terminate``), so the frame handling, fencing and digests are unchanged. What differs is what cleanup can prove:

* A confirmed ``runtime.shutdown`` ends the session; the tree disposed its composition and the channel stays.
* Nothing else can end a session in a way the worker can check. ``terminate`` closes the worker's end, so the
  tree sees the end of its input and disposes, but the worker cannot see that happen: ``wait`` then raises, the
  host reports ``cleanup_unknown``, and only a restart of the whole tree gets Cordis back.
* The channel is read at all times, between sessions too, so the worker learns at once that the tree ended:
  ``on_lost`` is called when the tree's end closes (never for a close of the worker's own). ``CordisHost`` then
  stops the worker (``plugin_tree_lost``, 77) if the tree had ever answered a hello, and otherwise reports a tree
  that did not start. The supervisor only records why the tree ended and reports it once the worker has gone.

``SpawnedTree`` runs ``bootstrap.js`` as a separate program for one session. Only the ``cli.py probe`` diagnostic
and the tests use it; the application never does.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import stat
from typing import Any, Callable, Protocol

TREE_READ_FD = 4
TREE_WRITE_FD = 5
# asyncio's subprocess reader limit, as CordisHost used for its child.
READ_LIMIT = 1_048_580


class TreeChannelUnavailable(OSError):
    """No plugin tree to attach to: this process was not started by the managed supervisor."""


class TreeSession(Protocol):
    stdin: Any
    stdout: asyncio.StreamReader
    stderr: asyncio.StreamReader | None
    returncode: int | None

    async def wait(self) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


class TreeChannel(Protocol):
    async def open_session(self, argv: tuple[str, ...], *, cwd: str, env: dict[str, str]) -> TreeSession: ...


def tree_descriptors_valid(read_fd: int = TREE_READ_FD, write_fd: int = TREE_WRITE_FD) -> bool:
    """Both descriptors are open pipes or socket pairs, readable and writable the right way round: nothing
    else is the supervisor's channel."""
    try:
        if not all(stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) for mode in (os.fstat(read_fd).st_mode,
                                                                           os.fstat(write_fd).st_mode)):
            return False
        read_mode = fcntl.fcntl(read_fd, fcntl.F_GETFL) & os.O_ACCMODE
        write_mode = fcntl.fcntl(write_fd, fcntl.F_GETFL) & os.O_ACCMODE
        return read_mode in (os.O_RDONLY, os.O_RDWR) and write_mode in (os.O_WRONLY, os.O_RDWR)
    except OSError:
        return False


class _ReadProtocol(asyncio.StreamReaderProtocol):
    def __init__(self, reader: asyncio.StreamReader, channel: InheritedChannel):
        super().__init__(reader)
        self._tree_channel = channel

    def eof_received(self) -> bool:
        # uvloop keeps a transport whose protocol asks to stay open and never reports it lost: the end of the
        # tree's output is reported here.
        keep_open = bool(super().eof_received())
        self._tree_channel._peer_lost()
        return keep_open

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(exc)
        self._tree_channel._peer_lost()


class _WriteProtocol(asyncio.streams.FlowControlMixin):
    def __init__(self, channel: InheritedChannel):
        super().__init__()
        self._tree_channel = channel

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(exc)
        self._tree_channel._peer_lost()


class _SessionWriter:
    """The session's view of the channel's writer: closing it ends the session, not the channel."""

    def __init__(self, channel: InheritedChannel, session: _InheritedSession):
        self._channel, self._session = channel, session

    def write(self, data: bytes) -> None:
        writer = self._channel.writer
        if self._session.returncode is not None or writer is None or writer.is_closing():
            raise BrokenPipeError("the session ended")
        try:
            writer.write(data)
        except RuntimeError as exc:  # uvloop: the transport closed under us (the tree ended)
            raise BrokenPipeError("the channel closed") from exc

    async def drain(self) -> None:
        if self._channel.writer is None:
            raise BrokenPipeError("the channel closed")
        await self._channel.writer.drain()

    def close(self) -> None:
        """Nothing to close: the channel outlives the session."""

    async def wait_closed(self) -> None:
        return None


class _InheritedSession:
    stderr = None
    # Only a confirmed runtime.shutdown can end this session provably (CordisHost._stop_owned).
    orderly_only = True

    def __init__(self, channel: InheritedChannel):
        assert channel.reader is not None
        self._channel = channel
        self.stdin = _SessionWriter(channel, self)
        self.stdout = channel.reader
        self.returncode: int | None = None
        self._aborted = False

    @property
    def channel_ended(self) -> bool:
        """The tree's end of the channel is gone (it ended), as opposed to a session that only went quiet."""
        return self._channel.peer_closed

    async def wait(self) -> int:
        """The session is over. Only a confirmed shutdown (checked by the host) ends one cleanly."""
        if self._aborted or self._channel.writer is None:
            raise TreeChannelUnavailable("the tree's disposal cannot be observed after the channel closed")
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        """Close the worker's end. The tree disposes when its input ends, which this process cannot observe."""
        self._aborted = True
        self.returncode = -1
        self._channel.close()

    kill = terminate


class InheritedChannel:
    """The supervisor's channel, attached once on the owner loop and kept for every session.

    ``read_fd`` and ``write_fd`` are the worker's private copies (``detach_tree_descriptors``)."""

    def __init__(self, read_fd: int, write_fd: int):
        self.read_fd, self.write_fd = read_fd, write_fd
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._read_transport: asyncio.BaseTransport | None = None
        self.closed = False
        self._session: _InheritedSession | None = None
        # Called once, with no argument, when the tree's end of the channel closes; never after the worker closed it.
        self.on_lost: Callable[[], None] | None = None
        self._lost = False

    @property
    def peer_closed(self) -> bool:
        if self.closed:
            return self._lost
        return (self._lost or (self.reader is not None and self.reader.at_eof())
                or (self.writer is not None and self.writer.is_closing()))

    def _peer_lost(self) -> None:
        # A transport the worker closed itself reports connection_lost too: that is not the tree ending.
        if self.closed or self._lost:
            return
        self._lost = True
        if self.on_lost is not None:
            self.on_lost()

    async def _attach(self) -> None:
        if self.closed:
            raise TreeChannelUnavailable("cordis_channel_unavailable")
        if not tree_descriptors_valid(self.read_fd, self.write_fd):
            # Never used again, like any channel that failed to attach: the host sees it closed and the worker stops.
            # The numbers are not closed: they no longer name this channel's descriptors.
            self.closed = True
            raise TreeChannelUnavailable("cordis_channel_unavailable")
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader(limit=READ_LIMIT)
        read_file = write_file = transport = None
        try:
            read_file = os.fdopen(self.read_fd, "rb", 0)
            write_file = os.fdopen(self.write_fd, "wb", 0)
            # Read at all times, between sessions too: the end of the tree's output is noticed when it happens.
            self._read_transport, _ = await loop.connect_read_pipe(lambda: _ReadProtocol(reader, self), read_file)
            transport, protocol = await loop.connect_write_pipe(lambda: _WriteProtocol(self), write_file)
        except Exception as exc:
            # Never attach again: a descriptor number given up here may be reused by something else. The host
            # treats this like any closed channel, so the worker stops (#1211).
            self.closed = True
            if self._read_transport is not None:
                self._read_transport.close()
                self._read_transport = None
            for file in (read_file, write_file):
                if file is not None and not file.closed:
                    file.close()
            for fd, file in ((self.read_fd, read_file), (self.write_fd, write_file)):
                if file is None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass  # already gone
            raise TreeChannelUnavailable("cordis_channel_unavailable") from exc
        self.reader, self.writer = reader, asyncio.StreamWriter(transport, protocol, reader, loop)

    async def open_session(self, argv: tuple[str, ...], *, cwd: str, env: dict[str, str]) -> TreeSession:
        """A new session. The tree composes from the reviewed package it loaded; ``argv``, ``cwd`` and ``env``
        describe a separate program and are not used here."""
        del argv, cwd, env
        if self._session is not None and self._session.returncode is None:
            raise TreeChannelUnavailable("cordis_session_still_open")
        if self.reader is None:
            await self._attach()
        elif self.closed:
            raise TreeChannelUnavailable("cordis_channel_unavailable")
        self._session = _InheritedSession(self)
        return self._session

    def close(self) -> None:
        """Both directions. The tree sees the end of its input and disposes; nothing can use the channel again."""
        if not self.closed and self.reader is None and self._read_transport is None:
            # Never attached: the descriptors are still this channel's own.
            for fd in (self.read_fd, self.write_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass  # already gone
        self.closed = True
        if self.writer is not None:
            self.writer.close()
            self.writer = None
        if self._read_transport is not None:
            self._read_transport.close()
            self._read_transport = None


_inherited: InheritedChannel | None = None


def detach_tree_descriptors() -> bool:
    """The worker entry's step for the channel, before any setting loads: move descriptors 4 and 5 to private
    copies that no later child inherits (PEP 446) and close the originals. False when they are not a channel."""
    global _inherited
    if not tree_descriptors_valid():
        return False
    read_fd = None
    try:
        read_fd = os.dup(TREE_READ_FD)
        write_fd = os.dup(TREE_WRITE_FD)
    except OSError:
        # No channel then, and nothing of it stays open for a later child to inherit.
        for fd in (read_fd, TREE_READ_FD, TREE_WRITE_FD):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass  # already gone
        raise
    for fd in (TREE_READ_FD, TREE_WRITE_FD):
        os.close(fd)
    _inherited = InheritedChannel(read_fd, write_fd)
    return True


def inherited_channel() -> InheritedChannel | None:
    """The supervisor's channel, or None when this process was not started by it."""
    return _inherited


class SpawnedTree:
    """``bootstrap.js`` as its own program, for one session. Diagnostics and tests only."""

    async def open_session(self, argv: tuple[str, ...], *, cwd: str, env: dict[str, str]) -> TreeSession:
        return await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=dict(env), close_fds=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=READ_LIMIT,
        )


__all__ = ["InheritedChannel", "SpawnedTree", "TREE_READ_FD", "TREE_WRITE_FD", "TreeChannel",
           "TreeChannelUnavailable", "TreeSession", "detach_tree_descriptors", "inherited_channel",
           "tree_descriptors_valid"]

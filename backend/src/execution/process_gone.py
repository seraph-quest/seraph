"""Kernel proofs that a repository producer process is gone (#1063, ADR-043).

A backend restart loses every in-memory witness of the original producer it
launched. This module answers one question from durable facts plus the
kernel: is that producer provably gone, provably alive, or unproven?

Only kernel facts count:

* ``boot_changed``: the current boot session differs from the recorded one.
* ``lane_released``: this process acquires ``LOCK_EX|LOCK_NB`` on the lane
  lock file whose ``(st_dev, st_ino)`` equals the recorded guard identity.
  flock follows the open file description. The only holders of the
  producer's description are the old backend (gone after a restart) and the
  producer itself, which keeps its guard descriptor until the kernel closes
  it at process exit; repository commands never inherit it. So a free lane
  means the producer has exited, even when no pid can be observed (a backend
  restarted in another pid namespace). As a defence, a recorded pid that is
  still provably running wins: the lane is given back and the result is
  ``Alive``. Otherwise the acquired lane is returned and kept.
* ``pid_absent``: in the same pid namespace, ``pidfd_open(pid)`` fails with
  ``ESRCH``.
* ``pid_start_mismatch``: in the same pid namespace, the start identity read
  after ``pidfd_open`` differs from the recorded one (the pid was reused).
  It counts only when ``/proc/self/fdinfo/<pidfd>`` confirms the pidfd names
  that pid, so a ``/proc`` from another pid namespace cannot fake it.
* ``pid_exited``: the pidfd opened on that pid is readable, so the process
  it names has exited (a zombie counts: exit already closed its descriptors).

``Alive`` needs all of: same pid namespace, an open pidfd, a matching start
identity and the pidfd not readable. Everything else is
``Unproven`` with a plain reason. Elapsed time, deadlines, a bare pid,
``kill(pid, 0)`` and a pid absent in another namespace are never evidence:
there is no clock input anywhere in this module, and it is listed in
``CLOCK_SEAM_MODULES`` so the ratchet keeps it that way.

``watch_exit`` turns a live producer's pidfd into an event (the pidfd becomes
readable when the process exits), so a caller waits on the exit itself, with
no timer, poll or back-off.

Off Linux there is no producer and no pidfd: ``observe`` returns
``Unproven("platform")``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
import fcntl
import os
from pathlib import Path
import select
import stat
import sys
from typing import Any, Callable, Literal, Mapping

from src.execution.repo_supervisor import pidfd_open, start_identity
from src.workflows.repair_capacity import (
    REPO_REPAIR_EXECUTION_LANE_LOCK_NAME,
    RepoRepairCapacityBusy,
    RepoRepairCapacityError,
    RepoRepairCapacityLane,
)

GoneKind = Literal["boot_changed", "lane_released", "pid_absent", "pid_start_mismatch", "pid_exited"]
UnprovenReason = Literal[
    "platform",
    "guard_replaced",
    "guard_unrecognised",
    "lane_busy_unexplained",
    "lane_unavailable",
    "lane_not_checked",
    "no_process_facts",
]
LaneMode = Literal["retain", "probe", "skip"]

BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
PID_NAMESPACE_PATH = "/proc/self/ns/pid"
MAX_BOOT_ID = 128


def _host_platform() -> str:
    return sys.platform


def current_boot_id() -> str | None:
    """The current Linux boot session, read as the producer records it."""
    try:
        with open(BOOT_ID_PATH, encoding="ascii") as source:
            value = source.read(MAX_BOOT_ID + 1).strip()
    except (OSError, UnicodeError):
        return None
    return value if 0 < len(value) <= MAX_BOOT_ID else None


def _current_pid_namespace() -> tuple[int, int] | None:
    try:
        metadata = os.stat(PID_NAMESPACE_PATH)
    except OSError:
        return None
    return (metadata.st_dev, metadata.st_ino)


def _pair(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(item) is not int or item < 0 for item in value)):
        raise ValueError("process_gone_identity_malformed")
    return (value[0], value[1])


@dataclass(frozen=True, slots=True)
class ProducerFacts:
    """Durable facts about one original producer; never a liveness claim.

    ``guard_identity`` is the lane lock file's ``(st_dev, st_ino)`` recorded at
    registration. Without a registration only the lane file is known
    (``lane_only``): the lane proof then covers the lock file as it is now,
    which Seraph creates once per workspace and never unlinks or replaces.
    """

    pid: int | None
    start_identity: str | None
    boot_id: str | None
    pid_namespace: tuple[int, int] | None
    guard_path: str | None
    guard_identity: tuple[int, int] | None

    def __post_init__(self) -> None:
        if self.pid is not None and (type(self.pid) is not int or self.pid <= 0):
            raise ValueError("process_gone_pid_malformed")
        for name in ("start_identity", "boot_id", "guard_path"):
            value = getattr(self, name)
            if value is not None and (type(value) is not str or not value):
                raise ValueError("process_gone_fact_malformed")
        for name in ("pid_namespace", "guard_identity"):
            object.__setattr__(self, name, _pair(getattr(self, name)))

    @classmethod
    def from_registration(cls, registration: Mapping[str, Any]) -> "ProducerFacts":
        """Facts from a committed ``repository:producer:<i>`` registration."""
        try:
            ready = registration["ready"]
            host = registration["native_host_binding"]
            return cls(pid=ready["pid"], start_identity=ready["start_identity"], boot_id=ready["boot_id"],
                pid_namespace=host["pid_namespace"], guard_path=registration["guard_path"],
                guard_identity=ready["guard_identity"])
        except (KeyError, TypeError) as exc:
            raise ValueError("process_gone_registration_malformed") from exc

    @classmethod
    def lane_only(cls, workspace_root: str | os.PathLike[str]) -> "ProducerFacts":
        """No registration exists: only the workspace's lane file is known."""
        lane = RepoRepairCapacityLane(workspace_root)
        return cls(pid=None, start_identity=None, boot_id=None, pid_namespace=None,
            guard_path=str(lane.lock_path), guard_identity=None)


@dataclass(frozen=True, slots=True)
class Gone:
    """The producer is provably gone. ``lane`` is held only for ``lane_released``."""

    kind: GoneKind
    lane: RepoRepairCapacityLane | None = field(default=None, compare=False)


@dataclass(eq=False, slots=True)
class Alive:
    """The recorded producer is running and holds the lane.

    The caller owns ``pidfd``: pass it to ``watch_exit`` and ``close()`` it
    once the exit event has fired or the caller stops caring.
    """

    pid: int
    pidfd: int

    def close(self) -> None:
        descriptor, self.pidfd = self.pidfd, -1
        if descriptor >= 0:
            os.close(descriptor)


@dataclass(frozen=True, slots=True)
class Unproven:
    """Neither gone nor alive is proven; the caller holds everything."""

    reason: UnprovenReason


Observation = Gone | Alive | Unproven


class KernelProofVerdict(str, Enum):
    """Typed classification of a kernel producer-liveness observation."""

    GONE = "gone"
    ALIVE = "alive"
    UNPROVEN = "unproven"


def classify_observation(observation: Observation) -> tuple[KernelProofVerdict, str]:
    """Return ``(verdict, proof_code)`` from a kernel ``Observation`` without using any clock."""
    if isinstance(observation, Gone):
        return KernelProofVerdict.GONE, observation.kind
    if isinstance(observation, Alive):
        return KernelProofVerdict.ALIVE, "alive"
    if isinstance(observation, Unproven):
        return KernelProofVerdict.UNPROVEN, observation.reason
    raise TypeError("process_gone_observation_required")


def _acquire_recorded_lane(facts: ProducerFacts) -> tuple[str, RepoRepairCapacityLane | None]:
    """Try the lane once; return its state and the lane when it is the recorded one."""
    if facts.guard_path is None:
        return "absent", None
    path = Path(facts.guard_path)
    if path.name != REPO_REPAIR_EXECUTION_LANE_LOCK_NAME or not path.is_absolute():
        return "unrecognised", None
    try:
        lane = RepoRepairCapacityLane(path.parent)
    except (OSError, ValueError):
        return "unavailable", None
    if lane.lock_path != path:
        return "unrecognised", None
    try:
        lane.acquire()
    except RepoRepairCapacityBusy:
        return "busy", None
    except (RepoRepairCapacityError, OSError, ValueError):
        return "unavailable", None
    if facts.guard_identity is None or lane.lock_identity == facts.guard_identity:
        return "released", lane
    # A different inode is not the producer's lock; nothing is proven by it.
    lane.release()
    return "replaced", None


def _probe_recorded_lane(facts: ProducerFacts) -> str:
    """Read-only lane check: take and drop the flock once; write nothing.

    Used where the caller must not keep the lane (a read-only classification).
    The lock file is opened read-only, so its owner marker is left untouched.
    """
    if facts.guard_path is None:
        return "absent"
    path = Path(facts.guard_path)
    if path.name != REPO_REPAIR_EXECUTION_LANE_LOCK_NAME or not path.is_absolute():
        return "unrecognised"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return "replaced"
    except OSError:
        return "unavailable"
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            return "unavailable"
        if facts.guard_identity is not None and (metadata.st_dev, metadata.st_ino) != facts.guard_identity:
            return "replaced"
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        except OSError:
            return "unavailable"
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return "released"
    finally:
        os.close(descriptor)


def _pidfd_target(pidfd: int) -> int | None:
    """The pid this pidfd names, from ``/proc/self/fdinfo`` (-1 once reaped)."""
    try:
        with open(f"/proc/self/fdinfo/{pidfd}", encoding="ascii") as source:
            lines = source.read(4096).splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        name, _, value = line.partition(":")
        if name == "Pid":
            try:
                return int(value.strip())
            except ValueError:
                return None
    return None


def _pidfd_exited(pidfd: int) -> bool:
    probe = select.poll()
    probe.register(pidfd, select.POLLIN)
    return any(events & select.POLLIN for _, events in probe.poll(0))


def _observe_pid(facts: ProducerFacts) -> Gone | Alive | None:
    """Pid proofs, only inside the recorded pid namespace."""
    if facts.pid is None or facts.start_identity is None or facts.pid_namespace is None:
        return None
    if _current_pid_namespace() != facts.pid_namespace:
        return None
    try:
        pidfd = pidfd_open(facts.pid)
    except ProcessLookupError:
        return Gone("pid_absent")
    except (OSError, ValueError):
        return None
    try:
        # The kernel's own view of which process the pidfd names. A /proc
        # mounted from another pid namespace would show a different number (or
        # 0); then /proc identities describe someone else and prove nothing.
        target = _pidfd_target(pidfd)
        if target == -1:
            return Gone("pid_exited")
        if target is not None and target != facts.pid:
            return None
        # Read after the open: the pidfd pins the process this identity names.
        current = start_identity(facts.pid)
        if current is not None and current != facts.start_identity:
            # Without the fdinfo confirmation a mismatch is not trusted.
            return Gone("pid_start_mismatch") if target == facts.pid else None
        if _pidfd_exited(pidfd):
            return Gone("pid_exited")
        if current is None:
            return None
        alive = Alive(facts.pid, pidfd)
        pidfd = -1
        return alive
    finally:
        if pidfd >= 0:
            os.close(pidfd)


def _lane_reason(lane_state: str) -> UnprovenReason:
    if lane_state == "busy":
        return "lane_busy_unexplained"
    if lane_state == "replaced":
        return "guard_replaced"
    if lane_state == "unrecognised":
        return "guard_unrecognised"
    if lane_state == "absent":
        return "no_process_facts"
    return "lane_unavailable"


def observe(facts: ProducerFacts, *, boot_reader: Callable[[], str | None] = current_boot_id,
            lane: LaneMode = "retain") -> Observation:
    """Classify the recorded producer as ``Gone``, ``Alive`` or ``Unproven``.

    ``lane`` says what may be done with the recorded lane:

    * ``"retain"`` (the default): ``Gone("lane_released")`` carries the
      acquired lane for the caller to keep.
    * ``"probe"``: the lock file is opened read-only and the flock taken and
      dropped at once; nothing is written and ``Gone.lane`` is None.
    * ``"skip"``: the lane is not touched. Only the boot and pid proofs
      apply; a pid that is provably running is ``Alive`` on the pid proof
      alone, and anything else unproven is ``Unproven("lane_not_checked")``.
      For read-only displays that must not contend for the lane.

    On ``Alive`` the caller owns the pidfd and no lane is held.
    """
    if type(facts) is not ProducerFacts:
        raise TypeError("process_gone_facts_required")
    if lane not in ("retain", "probe", "skip"):
        raise ValueError("process_gone_lane_mode")
    if _host_platform() != "linux":
        return Unproven("platform")
    if facts.boot_id is not None:
        current = boot_reader()
        if current is not None and current != facts.boot_id:
            return Gone("boot_changed")
    if lane == "skip":
        process = _observe_pid(facts)
        if process is not None:
            return process
        return Unproven("lane_not_checked")
    if lane == "retain":
        lane_state, held = _acquire_recorded_lane(facts)
    else:
        lane_state, held = _probe_recorded_lane(facts), None
    process = _observe_pid(facts)
    if lane_state == "released":
        if isinstance(process, Alive):
            # Defensive: the producer keeps its guard until it exits, so a free
            # lane with the recorded process still running is not expected.
            # Give the lane back and let the caller wait for the exit event.
            if held is not None:
                held.release()
            return process
        return Gone("lane_released", held)
    if isinstance(process, Gone):
        return process
    if isinstance(process, Alive):
        if lane_state == "busy":
            return process
        # Running with the recorded identity but not holding the recorded
        # lane: that is not the producer state this proof understands.
        process.close()
    return Unproven(_lane_reason(lane_state))


def watch_exit(pidfd: int, loop: asyncio.AbstractEventLoop) -> asyncio.Future[None]:
    """A future that resolves when the process behind ``pidfd`` exits.

    The pidfd becomes readable on exit (Linux 5.3 or later), so this is an
    event, not a timer. Cancelling the future removes the reader. The caller
    keeps ``pidfd`` open until the future is done.
    """
    future: asyncio.Future[None] = loop.create_future()

    def exited() -> None:
        loop.remove_reader(pidfd)
        if not future.done():
            future.set_result(None)

    def finished(_done: asyncio.Future[None]) -> None:
        # However the future completed (exit, cancel, or set from outside).
        loop.remove_reader(pidfd)

    loop.add_reader(pidfd, exited)
    future.add_done_callback(finished)
    return future


__all__ = [
    "Alive",
    "Gone",
    "GoneKind",
    "KernelProofVerdict",
    "LaneMode",
    "Observation",
    "ProducerFacts",
    "Unproven",
    "UnprovenReason",
    "classify_observation",
    "current_boot_id",
    "observe",
    "watch_exit",
]

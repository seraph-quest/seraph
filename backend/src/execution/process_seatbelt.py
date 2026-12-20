"""macOS Seatbelt adapter for the agent command sandbox (#1129).

``run_command`` runs every command under ``sandbox-exec`` with a profile built per launch from the same #1102
registry view as the Linux bubblewrap sandbox (#1103), behind the same
posture contract (``process_isolation``):

- DENIED registry paths fail every read and write with EACCES;
- READ_ONLY paths fail every write with EROFS;
- the workspace top level, ``artifacts/`` and ``artifacts/mail/`` (the
  synthetic levels) refuse creating, renaming and deleting entries, with
  EROFS;
- every path outside the workspace, the command runtime and the worker folder
  answers ENOENT, as if absent (``(deny file* (with errno ENOENT))``). The
  folders above allowed paths answer ``stat``, and because Seatbelt checks
  where a lookup ends, a name beneath them can be tested for existence
  (``<name>/..``) but never read;
- other processes are not visible (``process-info`` only for itself, a
  closed sysctl allow-list, signals only within the sandbox);
- no IP network at all: every bind, listen and connect on an IP address
  (loopback included, so Seraph's API too) fails with EPERM. Seatbelt cannot
  limit a bind to 127.0.0.1 (a rule for ``localhost:P`` also admits
  ``0.0.0.0:P``), so commands cannot run servers; only Unix sockets inside
  the workspace or the worker folder work. ``start_process`` is refused on
  macOS (``macos_listeners_not_supported``) until a backend-owned loopback
  forwarder exists.

Seatbelt matches rules on paths when the access happens, so the view is
evaluated live: nothing is bound by inode, and a protected name the runtime
creates during a run is still protected. A per-launch guard inside the
sandbox re-checks the view and the network before ``exec``. There is no
unprotected mode: a host or launch that cannot give this answers
``process_isolation_unavailable:<reason>``.

Teardown: see ``seatbelt_supervisor`` (the launch token and its scan).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import errno
import fcntl
import json
import os
from pathlib import Path
import posixpath
import secrets
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from typing import Callable, Iterable, Mapping, Sequence

from src.execution import seatbelt_supervisor as members_api
from src.execution.repo_isolation import _digest, _file_sha256, runtime_root_problem

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
MECHANISM = "seatbelt"
CLAIM = "seatbelt_workspace_view"

# Host reasons this adapter adds to ``process_isolation.HOST_REASONS``.
HOST_REASONS = frozenset({"sandbox_exec_missing", "seatbelt_api_unavailable"})

REMEDIES = {
    "sandbox_exec_missing": "macOS agent commands need /usr/bin/sandbox-exec, which this system does not have",
    "seatbelt_api_unavailable": ("this macOS lacks the process or sandbox functions Seraph uses to find and stop "
                                 "a command's processes"),
    "macos_listeners_not_supported": ("background processes (start_process) are not available on macOS yet: the "
                                      "macOS sandbox cannot keep a server's port on this computer only; run_command "
                                      "works"),
}

# A command may read these system trees; everything else outside the
# workspace, the runtime and its worker folder is hidden.
# /usr by its system children: /usr/local is user-installed (on Intel Macs
# the Homebrew prefix, with service config and data), never granted whole.
SYSTEM_READ_SUBPATHS = ("/usr/bin", "/usr/lib", "/usr/libexec", "/usr/sbin", "/usr/share", "/usr/standalone",
                        "/System", "/bin", "/sbin", "/private/etc", "/private/var/db/timezone",
                        "/Library/Apple/System/Library/Frameworks")
SYSTEM_READ_LITERALS = ("/private/var/select/sh", "/private/var/select/developer_dir",
                        "/private/var/db/xcode_select_link")
# Top-level links into /private (metadata only: following them is a lookup).
SYSTEM_LINKS = ("/etc", "/var", "/tmp")
DEVICE_READ_WRITE = ("/dev/null", "/dev/zero")
DEVICE_READ = ("/dev/random", "/dev/urandom")
DEVICE_STDIO = ("/dev/stdin", "/dev/stdout", "/dev/stderr")
# A closed sysctl allow-list: hardware and OS identity only. Never
# ``kern.proc*`` (other processes and their arguments and environment).
SYSCTL_NAMES = ("kern.ostype", "kern.osrelease", "kern.osversion", "kern.osproductversion", "kern.version",
                "kern.hostname", "kern.argmax", "kern.maxfilesperproc", "kern.maxfiles", "kern.maxproc",
                "kern.usrstack64", "kern.secure_kernel", "kern.boottime", "kern.clockrate", "kern.ngroups",
                "kern.osvariant_status", "kern.hv_vmm_present", "sysctl.proc_cputype", "sysctl.proc_native",
                "sysctl.proc_translated", "vm.loadavg", "vm.pagesize", "vm.swapusage")
SYSCTL_PREFIXES = ("hw.", "machdep.cpu.")
_FORBIDDEN_VIEW_ROOTS = ("/usr", "/System", "/bin", "/sbin", "/dev", "/etc", "/private/etc", "/Library",
                         "/Applications")
_FORBIDDEN_KEGS = ("/", "/usr", "/usr/local", "/opt", "/opt/homebrew", "/opt/local", "/private", "/Library",
                   "/Applications", "/System")
# SBPL string and regex literals: refuse anything that would need escaping
# in a string literal, so a path can never change the profile's structure.
_UNREPRESENTABLE = frozenset('"\\') | frozenset(chr(code) for code in range(32)) | {chr(127)}
_REGEX_SPECIALS = frozenset(".^$|?*+()[]{}")


class SeatbeltUnrepresentable(ValueError):
    """A path the profile cannot name exactly."""


def _sbpl_string(path: str) -> str:
    if any(character in _UNREPRESENTABLE for character in path):
        raise SeatbeltUnrepresentable(path)
    return f'"{path}"'


def _sbpl_regex(path: str) -> str:
    if any(character in _UNREPRESENTABLE for character in path):
        raise SeatbeltUnrepresentable(path)
    return "".join("\\" + character if character in _REGEX_SPECIALS else character for character in path)


def on_disk_path(fd: int) -> str:
    """The kernel's path for an open fd (``F_GETPATH``): the spelling Seatbelt matches rules against."""
    raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
    return os.fsdecode(raw.split(b"\0", 1)[0])


# ----------------------------------------------------------------- view

@dataclass
class SeatbeltView:
    """The classified workspace view for one launch: paths for the profile and the guard."""
    root: Path
    denied: tuple[str, ...]
    read_only: tuple[tuple[str, bool], ...]
    absent: tuple[str, ...]
    levels: tuple[str, ...]
    digest: str
    entries: int
    fds: list[int] = field(default_factory=list)

    def close(self) -> None:
        """Nothing is held: Seatbelt rules are paths (kept for the launch contract)."""

    @property
    def level_paths(self) -> tuple[str, ...]:
        return tuple(str(self.root) if level == "." else str(self.root / level) for level in self.levels)

    def summary(self) -> dict:
        return {"workspace_view": "os_enforced", "workspace_view_sha256": self.digest,
                "workspace_view_denied_paths": len(self.denied),
                "workspace_view_read_only_paths": len(self.read_only),
                "workspace_view_read_only_levels": list(self.levels)}


def _open_dir_beneath(root_fd: int, logical: str) -> int:
    """A directory fd for ``logical`` below ``root_fd``, refusing a symlink in any component."""
    current = root_fd
    try:
        for part in logical.split("/"):
            if part in ("", ".", ".."):
                raise OSError(errno.EINVAL, "invalid component", logical)
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
            if current != root_fd:
                os.close(current)
            current = next_fd
    except BaseException:
        if current != root_fd:
            os.close(current)
        raise
    return current


def _lstat_beneath(root_fd: int, logical: str) -> os.stat_result:
    parent, name = posixpath.split(logical)
    parent_fd = root_fd if not parent else _open_dir_beneath(root_fd, parent)
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    finally:
        if parent_fd != root_fd:
            os.close(parent_fd)


class _SeatbeltViewBuilder:
    def __init__(self, protected: Sequence[tuple[str, str]], access_for: Callable[[str], str], *,
                 max_children: int, max_denied_walk: int):
        from src.execution import process_isolation as base

        self.base = base
        self.protected = {logical: access for logical, access in protected}
        self.access_for = access_for
        self.max_children = max_children
        self.max_denied_walk = max_denied_walk
        self.levels = base.synthetic_levels(self.protected)
        self.denied: list[str] = []
        self.read_only: list[tuple[str, bool]] = []
        self.absent: list[str] = []
        self.record: list[list] = []
        self.walked = 0

    def fail(self, reason: str):
        raise self.base.blocked(f"workspace_view_unsafe:{reason}")

    def build(self, root: Path) -> SeatbeltView:
        requested = str(root)
        if requested == "/" or any(requested == item or requested.startswith(item + "/")
                                   for item in _FORBIDDEN_VIEW_ROOTS):
            self.fail("root_unbindable")
        try:
            root_fd = os.open(requested, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            self.fail("root_unbindable")
        try:
            metadata = os.fstat(root_fd)
            try:
                current = os.stat(requested)
            except OSError:
                self.fail("root_unbindable")
            if (metadata.st_dev, metadata.st_ino) != (current.st_dev, current.st_ino):
                self.fail("root_unbindable")
            real = Path(on_disk_path(root_fd))
            if str(real) == "/" or any(str(real) == item or str(real).startswith(item + "/")
                                       for item in _FORBIDDEN_VIEW_ROOTS):
                self.fail("root_unbindable")
            self.real = real
            identities = self._identity_map(root_fd)
            for level in sorted(self.levels, key=lambda item: (item.count("/"), item)):
                self._level(root_fd, level, identities)
        finally:
            os.close(root_fd)
        try:
            for path in (*self.denied, *(item for item, _ in self.read_only), str(real)):
                _sbpl_string(path)
        except SeatbeltUnrepresentable:
            self.fail("path_unrepresentable")
        levels = tuple(sorted(self.levels, key=lambda item: (item.count("/"), item)))
        digest = _digest({"root": str(real), "entries": self.record, "levels": list(levels),
                          "mechanism": MECHANISM})
        return SeatbeltView(real, tuple(self.denied), tuple(self.read_only), tuple(self.absent), levels, digest,
                            len(self.record))

    def dest(self, logical: str) -> str:
        return str(self.real) if logical == "." else str(self.real / logical)

    def _identity_map(self, root_fd: int) -> dict[tuple[int, int], str]:
        identities: dict[tuple[int, int], str] = {}
        for logical, access in self.protected.items():
            try:
                metadata = _lstat_beneath(root_fd, logical)
            except OSError:
                continue
            key = (metadata.st_dev, metadata.st_ino)
            identities[key] = self.base._strictest(identities.get(key, self.base.READ_WRITE), access)
        return identities

    def _level(self, root_fd: int, level: str, identities) -> None:
        base = self.base
        level_fd: int | None
        try:
            level_fd = root_fd if level == "." else _open_dir_beneath(root_fd, level)
        except FileNotFoundError:
            level_fd = None
        except OSError:
            self.fail(f"synthetic_level_not_directory:{level}")
        present: set[str] = set()
        try:
            if level_fd is not None:
                names = sorted(os.listdir(level_fd))
                if len(names) > self.max_children:
                    self.fail("too_many_entries")
                for name in names:
                    logical = base._logical(level, name)
                    present.add(logical)
                    if logical in self.levels:
                        continue
                    self._child(level_fd, name, logical, identities)
        finally:
            if level_fd is not None and level_fd != root_fd:
                os.close(level_fd)
        for logical, access in sorted(self.protected.items()):
            if (posixpath.dirname(logical) or ".") != level or logical in present or logical in self.levels:
                continue
            self.absent.append(self.dest(logical))
            if access == base.DENIED:
                # A rule for the absent name too: if the runtime creates it
                # during the run, it is denied at once.
                self.denied.append(self.dest(logical))
            elif access == base.READ_ONLY:
                # Likewise read-only at once (Linux hides a name created after
                # the launch; here the name is live, so it needs its rule).
                self.read_only.append((self.dest(logical), False))
            self.record.append([logical, "absent", access])

    def _child(self, level_fd: int, name: str, logical: str, identities) -> None:
        base = self.base
        try:
            metadata = os.stat(name, dir_fd=level_fd, follow_symlinks=False)
        except OSError:
            self.fail(f"entry_unreadable:{logical}")
        access = base._strictest(self.access_for(logical),
                                 identities.get((metadata.st_dev, metadata.st_ino), base.READ_WRITE))
        kind = ("symlink" if stat.S_ISLNK(metadata.st_mode) else "dir" if stat.S_ISDIR(metadata.st_mode)
                else "file")
        self.record.append([logical, kind, access, metadata.st_dev, metadata.st_ino])
        if kind == "symlink":
            if access != base.READ_WRITE:
                # Seatbelt follows a link and matches its target, so a
                # protected name that is a link cannot be denied by name.
                self.fail(f"protected_symlink:{logical}")
            # As on Linux: a level link must stay inside the workspace. Seatbelt
            # would apply its rules to the target anyway; refusing keeps the two
            # platforms' views the same.
            level = posixpath.dirname(logical) or "."
            if not self._symlink_within_view(level, os.readlink(name, dir_fd=level_fd)):
                self.fail(f"symlink_escapes_view:{logical}")
            return
        if access == base.DENIED:
            if kind == "file" and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
                self.fail(f"hard_link_alias:{logical}")
            if kind == "dir":
                self._walk_denied(level_fd, name, logical)
            self.denied.append(self.dest(logical))
        elif access == base.READ_ONLY:
            self.read_only.append((self.dest(logical), kind == "dir"))

    def _symlink_within_view(self, level: str, target: str) -> bool:
        """The link's target, lexically and resolved, stays beneath the workspace root."""
        if not target:
            return False
        root = str(self.real)
        if target.startswith("/"):
            joined = target
        else:
            relative = posixpath.normpath(posixpath.join("" if level == "." else level, target))
            if relative == ".." or relative.startswith(("../", "/")):
                return False
            joined = posixpath.join(root, relative)
        real = os.path.realpath(joined)
        return real == root or real.startswith(root + "/")

    def _walk_denied(self, parent_fd: int, name: str, logical: str) -> None:
        """Refuse a DENIED tree holding a regular file reachable by another name."""
        try:
            top = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
        except OSError:
            return
        pending = [(top, logical)]
        try:
            while pending:
                directory_fd, directory = pending.pop()
                try:
                    for entry in sorted(os.listdir(directory_fd)):
                        self.walked += 1
                        if self.walked > self.max_denied_walk:
                            self.fail(f"denied_tree_too_large:{logical}")
                        child = f"{directory}/{entry}"
                        try:
                            metadata = os.stat(entry, dir_fd=directory_fd, follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
                            self.fail(f"hard_link_alias:{child}")
                        if stat.S_ISDIR(metadata.st_mode):
                            try:
                                pending.append((os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                                                        | os.O_CLOEXEC, dir_fd=directory_fd), child))
                            except OSError:
                                continue
                finally:
                    os.close(directory_fd)
        finally:
            for directory_fd, _ in pending:
                os.close(directory_fd)


def build_seatbelt_view(root: str | os.PathLike, protected: Sequence[tuple[str, str]],
                        access_for: Callable[[str], str], *, max_children: int | None = None,
                        max_denied_walk: int | None = None) -> SeatbeltView:
    """Classify ``root``'s synthetic levels into the profile's path rules.

    Raises ``ProcessIsolationBlocked`` (``workspace_view_unsafe:*``) for
    anything the profile cannot represent exactly.
    """
    from src.execution import process_isolation as base

    builder = _SeatbeltViewBuilder(protected, access_for,
                                   max_children=base.MAX_LEVEL_CHILDREN if max_children is None else max_children,
                                   max_denied_walk=(base.MAX_DENIED_WALK_ENTRIES if max_denied_walk is None
                                                    else max_denied_walk))
    return builder.build(Path(os.path.normpath(Path(root).absolute())))


# -------------------------------------------------------------- runtime

_MACHO_MAGICS_64 = (0xFEEDFACF, 0xCFFAEDFE)
_MACHO_MAGICS_32 = (0xFEEDFACE, 0xCEFAEDFE)
_FAT_MAGICS = (0xCAFEBABE, 0xBEBAFECA, 0xCAFEBABF, 0xBFBAFECA)
_LC_REQ_DYLD = 0x80000000
_LOAD_COMMANDS = {0xC, 0x18 | _LC_REQ_DYLD, 0x1F | _LC_REQ_DYLD, 0x23 | _LC_REQ_DYLD}  # LOAD, WEAK, REEXPORT, UPWARD
_LC_RPATH = 0x1C | _LC_REQ_DYLD
_MAX_MACHO_BYTES = 1 << 30
_MAX_DEPENDENCIES = 512


def _macho_headers(data: bytes) -> list[tuple[int, str]]:
    """(offset, endianness) of every Mach-O slice in a thin or universal file."""
    if len(data) < 8:
        return []
    magic_big = struct.unpack_from(">I", data, 0)[0]
    if magic_big in _FAT_MAGICS:
        wide = magic_big in (0xCAFEBABF, 0xBFBAFECA)
        endian = ">" if magic_big in (0xCAFEBABE, 0xCAFEBABF) else "<"
        count = struct.unpack_from(endian + "I", data, 4)[0]
        headers = []
        entry = 32 if wide else 20
        for index in range(min(count, 16)):
            position = 8 + index * entry
            offset = struct.unpack_from(endian + ("Q" if wide else "I"), data, position + 8)[0]
            if offset + 4 > len(data):
                continue
            slice_magic = struct.unpack_from("<I", data, offset)[0]
            if slice_magic in (0xFEEDFACF, 0xFEEDFACE):
                headers.append((offset, "<"))
            elif slice_magic in (0xCEFAEDFE, 0xCFFAEDFE):
                headers.append((offset, ">"))
        return headers
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic in (0xFEEDFACF, 0xFEEDFACE):
        return [(0, "<")]
    if magic in (0xCEFAEDFE, 0xCFFAEDFE):
        return [(0, ">")]
    return []


def _macho_links(path: Path) -> tuple[list[str], list[str]]:
    """(dylib install names, rpaths) of a Mach-O file; empty for anything else."""
    try:
        with open(path, "rb") as handle:
            head = handle.read(8)
            if len(head) < 8:
                return [], []
            if struct.unpack_from(">I", head, 0)[0] not in (*_FAT_MAGICS, *_MACHO_MAGICS_64, *_MACHO_MAGICS_32):
                return [], []
            size = os.fstat(handle.fileno()).st_size
            if size > _MAX_MACHO_BYTES:
                return [], []
            handle.seek(0)
            data = handle.read()
    except OSError:
        return [], []
    names: list[str] = []
    rpaths: list[str] = []
    for offset, endian in _macho_headers(data):
        magic = struct.unpack_from(endian + "I", data, offset)[0]
        header = 32 if magic in (0xFEEDFACF, 0xCFFAEDFE) else 28
        try:
            ncmds = struct.unpack_from(endian + "I", data, offset + 16)[0]
            position = offset + header
            for _ in range(min(ncmds, 4096)):
                command, size = struct.unpack_from(endian + "II", data, position)
                if size < 8:
                    break
                if command in _LOAD_COMMANDS or command == _LC_RPATH:
                    name_offset = struct.unpack_from(endian + "I", data, position + 8)[0]
                    raw = data[position + name_offset:position + size].split(b"\0", 1)[0]
                    (rpaths if command == _LC_RPATH else names).append(os.fsdecode(raw))
                position += size
        except struct.error:
            continue
    return names, rpaths


def _system_library(path: str) -> bool:
    return path.startswith(("/usr/lib/", "/System/"))


def _resolve_install_name(name: str, *, loader: Path, executable: Path, rpaths: Sequence[str]) -> list[Path]:
    def expand(value: str) -> str:
        return value.replace("@loader_path", str(loader.parent)).replace("@executable_path", str(executable.parent))

    if name.startswith("@rpath/"):
        return [Path(os.path.normpath(expand(rpath) + "/" + name[len("@rpath/"):])) for rpath in rpaths]
    return [Path(os.path.normpath(expand(name)))]


def _home() -> Path:
    """This account's home folder from the user database (not ``$HOME``, which the environment can change)."""
    import pwd

    try:
        return Path(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))
    except KeyError:
        return Path(os.path.realpath(Path.home()))


def _keg(path: Path) -> Path | None:
    """The install directory of a ``.../bin/<tool>`` or ``.../lib/<library>`` file (a Homebrew keg,
    an asdf install, a Python prefix), or None when that would be a shared prefix."""
    real = Path(os.path.realpath(path))
    if real.parent.name not in ("bin", "lib", "sbin", "libexec"):
        return None
    keg = real.parent.parent
    home = _home()
    if str(keg) in _FORBIDDEN_KEGS or keg == home or home in keg.parents:
        # Never a whole install folder under $HOME (~/.cargo holds a
        # registry token, ~/.local everything): such a tool gets its own
        # files, its dylibs and the paths the Linux runtime rules name.
        return None
    return keg


def _link_hops(path: Path) -> set[Path]:
    """Every symlink hop of ``path`` and the resolved file."""
    paths: set[Path] = set()
    current = Path(os.path.normpath(Path(path).absolute()))
    for _ in range(40):
        paths.add(current)
        if not current.is_symlink():
            break
        current = Path(os.path.normpath(current.parent / os.readlink(current)))
    paths.add(Path(os.path.realpath(path)))
    return paths


def runtime_paths(executables: Mapping[str, Path], interpreter: str | os.PathLike) -> set[Path]:
    """Read-only paths a command runtime needs on macOS, beyond the Linux set.

    Homebrew, asdf and uv put a tool's helpers and libraries in its install
    directory and its dylibs in other kegs (``/opt/homebrew/opt/<name>/lib``).
    This adds each executable's install directory and, for every Mach-O file
    reached, the directories of the dylibs it loads (``/usr/lib`` and
    ``/System`` come from the shared cache and are system paths anyway).
    """
    paths: set[Path] = set()
    roots = [Path(interpreter), *map(Path, executables.values())]
    pending: list[tuple[Path, Path]] = []
    for executable in roots:
        hops = _link_hops(executable)
        paths |= hops
        real = Path(os.path.realpath(executable))
        keg = _keg(real)
        if keg is not None:
            paths.add(keg)
        pending.append((real, real))
    seen: set[Path] = set()
    while pending and len(seen) < _MAX_DEPENDENCIES:
        binary, executable = pending.pop()
        if binary in seen:
            continue
        seen.add(binary)
        names, rpaths = _macho_links(binary)
        for name in names:
            if _system_library(name):
                continue
            for candidate in _resolve_install_name(name, loader=binary, executable=executable, rpaths=rpaths):
                if _system_library(str(candidate)) or not candidate.exists():
                    continue
                paths |= _link_hops(candidate)
                real = Path(os.path.realpath(candidate))
                keg = _keg(real)
                if keg is not None:
                    paths.add(keg)
                pending.append((real, executable))
                break
    return {path for path in paths if not _system_library(str(path) + "/")}


# ------------------------------------------------------------- profile

def _ancestors(path: Path) -> list[str]:
    parts = Path(path).parts
    return ["/" + "/".join(parts[1:index]) for index in range(2, len(parts))]


@dataclass(frozen=True)
class LaunchToken:
    """One launch's (or session's) membership token: ``path`` may be stat'ed by its sandbox, ``canary`` not."""
    path: str
    canary: str

    def members(self) -> list[int]:
        return members_api.members(self.path, self.canary)

    def kill_members(self) -> int:
        return members_api.kill_members(self.path, self.canary)

    def remove(self) -> None:
        for item in (self.path, self.canary):
            try:
                os.unlink(item)
            except FileNotFoundError:
                pass


def _token_directory() -> Path:
    """A private directory of this user for tokens; refused when another user or a link holds the name."""
    directory = Path(tempfile.gettempdir()).resolve() / f"seraph-seatbelt-{os.getuid()}"
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    metadata = os.lstat(directory)
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise OSError(errno.EPERM, "the Seatbelt token directory is not private to this user", str(directory))
    return directory


def new_token(kind: str = "launch") -> LaunchToken:
    directory = _token_directory()
    # The creating backend's pid is in the name, so a later sweep can tell a
    # crashed backend's tokens from a running one's.
    name = f"{kind}-{os.getpid()}-{secrets.token_hex(16)}"
    token, canary = directory / name, directory / f"{name}.canary"
    for path in (token, canary):
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600))
    real = Path(on_disk_path_of(token))
    return LaunchToken(str(real), str(real.parent / canary.name))


def sweep_stale_tokens() -> int:
    """Remove token files whose creating backend is gone, killing their processes first.

    A backend that crashed leaves its tokens (and, if its supervisors died
    too, their processes). Run at the first probe of a backend and at
    cleanup. A token of a live backend (another Seraph, a test run) is kept.
    A token whose processes cannot all be ended is kept for the next sweep.
    Returns the number of tokens removed.
    """
    try:
        directory = _token_directory()
        names = os.listdir(directory)
    except OSError:
        return 0
    removed = 0
    for name in names:
        parts = name.split("-")
        if name.endswith(".canary") or len(parts) != 3 or not parts[1].isdigit():
            continue
        creator = int(parts[1])
        if creator == os.getpid():
            continue
        try:
            os.kill(creator, 0)
            continue  # its backend still runs (or the pid was reused: kept, never wrongly removed)
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        token = LaunchToken(str(directory / name), str(directory / f"{name}.canary"))
        try:
            if token.kill_members():
                continue
        except OSError:
            continue
        token.remove()
        removed += 1
    return removed


def on_disk_path_of(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        return on_disk_path(fd)
    finally:
        os.close(fd)


def _path_is_equal_or_beneath(candidate: str, ancestor: str) -> bool:
    clean_candidate = os.path.normpath(candidate)
    clean_ancestor = os.path.normpath(ancestor)
    return clean_candidate == clean_ancestor or clean_candidate.startswith(clean_ancestor + "/")


def _resolved_forwarded_socket(forwarded_socket: Path, *, view: SeatbeltView | None = None) -> str:
    """Resolve ``forwarded_socket``'s parent dir to its kernel realpath and validate SBPL safety."""
    name = forwarded_socket.name
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise SeatbeltUnrepresentable(str(forwarded_socket))
    real_dir = os.path.realpath(forwarded_socket.parent)
    real_path = os.path.join(real_dir, name)
    _sbpl_string(real_path)
    if view is not None:
        protected_roots = [
            str(view.root),
            *view.denied,
            *(item for item, _ in view.read_only),
            *view.level_paths,
        ]
        for protected in protected_roots:
            if _path_is_equal_or_beneath(real_path, protected):
                raise SeatbeltUnrepresentable(
                    f"forwarded socket cannot reside inside protected view path: {real_path}"
                )
    return real_path


def profile(*, view: SeatbeltView, runtime: Iterable[Path], worker_root: Path | None,
            tokens: Sequence[LaunchToken], forwarded_socket: Path | None = None) -> str:
    """The SBPL profile of one launch. Rules later in the text win."""
    read_dirs: set[str] = set(SYSTEM_READ_SUBPATHS)
    read_files: set[str] = set(SYSTEM_READ_LITERALS)
    metadata: set[str] = set(SYSTEM_LINKS)
    forwarded_real_socket: str | None = (
        _resolved_forwarded_socket(forwarded_socket, view=view) if forwarded_socket is not None else None
    )
    for item in runtime:
        path = Path(item)
        if path.is_dir() and not path.is_symlink():
            read_dirs.add(str(path))
            read_dirs.add(os.path.realpath(path))
        else:
            read_files.add(str(path))
            read_files.add(os.path.realpath(path))
    # Seatbelt matches the real path: a worker root under /var/folders is
    # /private/var/folders to it.
    writable = [str(view.root)] + ([os.path.realpath(worker_root)] if worker_root is not None else [])
    for path in [*read_dirs, *read_files, *writable, *(token.path for token in tokens)]:
        metadata.update(_ancestors(Path(path)))
    if forwarded_real_socket is not None:
        metadata.update(_ancestors(Path(forwarded_real_socket)))
    metadata -= read_dirs | read_files

    def literals(paths: Iterable[str]) -> str:
        return " ".join(f"(literal {_sbpl_string(path)})" for path in sorted(paths))

    def subpaths(paths: Iterable[str]) -> str:
        return " ".join(f"(subpath {_sbpl_string(path)})" for path in sorted(paths))

    lines = [
        "(version 1)",
        "(deny default)",
        # Hidden: every file operation not allowed below fails as if absent.
        "(deny file* (with errno ENOENT))",
        "(allow process-fork)",
        f"(allow process-exec {subpaths([*read_dirs, *writable])} {literals(read_files)})",
        "(allow signal (target same-sandbox))",
        "(deny process-info*)",
        "(allow process-info* (target self))",
        # fsgetpath turns any inode number into its host path, openbyid_np
        # opens by id, and getattrlist(at) asked for ATTR_CMN_FULLPATH alone is
        # not checked against the path rules (through /.vol it names any
        # inode): all would bypass the path rules. fgetattrlist and
        # getattrlistbulk stay: they need an open descriptor, already checked.
        # gethostuuid returns the hardware UUID.
        "(deny syscall-unix (syscall-number SYS_fsgetpath SYS_fsgetpath_ext SYS_openbyid_np SYS_gethostuuid))",
        # ENOTSUP, not EPERM: libc realpath(3) then walks the path itself
        # (with EPERM it fails for every path, the workspace included).
        "(deny syscall-unix (syscall-number SYS_getattrlist SYS_getattrlistat) (with errno ENOTSUP))",
        # The IORegistry holds the serial number, hardware UUID and device tree.
        "(deny iokit-get-properties)",
        "(allow sysctl-read " + " ".join([*(f'(sysctl-name "{name}")' for name in SYSCTL_NAMES),
                                          *(f'(sysctl-name-prefix "{prefix}")' for prefix in SYSCTL_PREFIXES)]) + ")",
        # dyld reads the root directory itself; its entries are system names.
        '(allow file-read-data file-read-metadata (literal "/"))',
        f"(allow file-read-metadata {literals(metadata)})",
        f"(allow file-read* {subpaths(read_dirs)} {literals(read_files)})",
        f"(allow file-read* {literals([*DEVICE_READ, *DEVICE_READ_WRITE, *DEVICE_STDIO])} (subpath \"/dev/fd\"))",
        # /dev/fd/N, /dev/stdout and /dev/stderr reach only descriptors the
        # process already holds.
        f"(allow file-write-data {literals([*DEVICE_READ_WRITE, *DEVICE_STDIO])} (subpath \"/dev/fd\"))",
        f"(allow file-read* file-write* {subpaths(writable)})",
        "(allow file-read-metadata " + " ".join(f"(literal {_sbpl_string(token.path)})" for token in tokens) + ")",
    ]
    # Synthetic levels: no entry may be created, renamed or deleted there, and
    # the level directory itself cannot be changed (mode, flags, owner, removal).
    level_rules = " ".join(f"(literal {_sbpl_string(path)}) (regex #\"^{_sbpl_regex(path)}/[^/]+$\")"
                           for path in view.level_paths)
    # (file-write-flags: no chflags on a level's entries, which Linux needs a
    # capability for; uchg would make an entry immutable to the runtime.)
    lines.append(f"(deny file-write-create file-write-unlink file-write-flags {level_rules} (with errno EROFS))")
    lines.append(f"(deny file-write* {literals(view.level_paths)} (with errno EROFS))")
    if view.read_only:
        lines.append(f"(deny file-write* {subpaths(path for path, _ in view.read_only)} (with errno EROFS))")
    if view.denied:
        lines.append(f"(deny file-read* file-write* {subpaths(view.denied)} (with errno EACCES))")
    # The only network: Unix sockets whose path is in the workspace or the
    # worker folder (no IP bind, listen or connect at all; #1129).
    # One rule per folder: a unix-socket filter honours only its first path.
    for path in writable:
        lines.append(f"(allow network-bind network-inbound (local unix-socket (subpath {_sbpl_string(path)})))")
        lines.append(f"(allow network-outbound (remote unix-socket (subpath {_sbpl_string(path)})))")
    if forwarded_real_socket is not None:
        # #1129/#1684: governed loopback forwarding admits ONLY binding/listening on
        # this single private Unix socket literal — never generic TCP bind/listen,
        # never file-read-data/file-write-data, and never outbound connects.
        socket_literal = _sbpl_string(forwarded_real_socket)
        lines.append(
            f"(allow file-read-metadata file-write-create file-write-unlink file-write-mode (literal {socket_literal}))"
        )
        lines.append(f"(allow network-bind network-inbound (local unix-socket (literal {socket_literal})))")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- guard

GUARD_SOURCE = r"""
import errno, json, os, signal, socket, sys
spec = json.loads(sys.argv[1])
status = spec["status_fd"]
def fail(reason):
    try:
        os.write(status, ("mismatch:" + reason + "\n").encode())
    finally:
        os._exit(125)
def refused(path, flags):
    try:
        fd = os.open(path, flags | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    except OSError:
        return True
    os.close(fd)
    if flags & os.O_CREAT:
        try:
            os.unlink(path)
        except OSError:
            pass
    return False
probe = ".seraph-view-probe-%d" % os.getpid()
for path in spec["denied"]:
    if not refused(path, os.O_RDONLY):
        fail("denied_readable:" + path)
for path, directory in spec["read_only"]:
    target, flags = (os.path.join(path, probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL) if directory else (path, os.O_WRONLY)
    if not refused(target, flags):
        fail("read_only_writable:" + path)
for path in spec["levels"]:
    if not refused(os.path.join(path, probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL):
        fail("level_writable:" + path)
for path in spec["absent"]:
    if not refused(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL):
        fail("absent_creatable:" + path)
# Host files are hidden: an existing file outside the view reads as absent.
try:
    os.stat(spec["hidden"])
    fail("host_visible")
except FileNotFoundError:
    pass
except OSError:
    fail("host_visible")
def connect_errno(family, address):
    client = socket.socket(family, socket.SOCK_STREAM)
    client.setblocking(False)
    try:
        client.connect(address)
        return 0
    except OSError as exc:
        return exc.errno
    finally:
        client.close()
for host, port in spec["refused"]:
    if connect_errno(socket.AF_INET, (host, port)) != errno.EPERM:
        fail("network:reachable:%s:%d" % (host, port))
# No IP listener at all (#1129): Seatbelt cannot limit a bind to loopback.
for family, address in ((socket.AF_INET, ("127.0.0.1", 0)), (socket.AF_INET, ("0.0.0.0", 0)),
                        (socket.AF_INET6, ("::", 0))):
    listener = socket.socket(family, socket.SOCK_STREAM)
    try:
        listener.bind(address)
        fail("network:bindable:%s" % address[0])
    except PermissionError:
        pass
    finally:
        listener.close()
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ", "SIGTERM"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
if spec.get("forwarded_socket"):
    os.umask(0o077)
os.write(status, b"ok\n")
for fd in sorted(int(name) for name in os.listdir("/dev/fd")):
    if fd > 2:
        try:
            os.close(fd)
        except OSError:
            pass
argv = sys.argv[2:]
try:
    os.execvpe(argv[0], argv, os.environ)
except OSError:
    print("process_target_exec_unavailable", file=sys.stderr)
    os._exit(127)
"""

# Connections the guard requires to fail with EPERM: a host loopback port
# (the discard port) and a TEST-NET-1 address. Neither sends a packet when
# refused.
GUARD_REFUSED = (("127.0.0.1", 9), ("192.0.2.1", 9))
SUPERVISOR = Path(__file__).resolve().with_name("seatbelt_supervisor.py")


@dataclass
class SeatbeltLaunch:
    """argv (``[supervisor ...]``) and fds for one launch; ``token`` finds every process of it."""
    argv: list[str]
    pass_fds: list[int]
    status_read_fd: int
    view: SeatbeltView
    token: LaunchToken
    _owned: list[int] = field(default_factory=list)
    # Stands where the agent network is on Linux; macOS commands have none.
    network: Callable[[], None] | None = None
    forwarded_socket: Path | None = None

    def close_child_fds(self) -> None:
        for fd in self._owned:
            try:
                os.close(fd)
            except OSError:
                pass
        self._owned.clear()

    def close(self) -> None:
        self.close_child_fds()
        try:
            os.close(self.status_read_fd)
        except OSError:
            pass


def launch(target: Sequence[str], *, interpreter: str | os.PathLike, runtime: Iterable[Path], view: SeatbeltView,
           worker_root: Path | None, parent: int | None = None,
           forwarded_socket: Path | None = None) -> SeatbeltLaunch:
    """``supervisor -> sandbox-exec -> guard -> target`` for one launch (the caller adds the bootstrap)."""
    if not target or any(type(item) is not str or "\x00" in item for item in target):
        raise ValueError("argv must be non-empty strings")
    token = new_token("launch")
    try:
        text = profile(view=view, runtime=runtime, worker_root=worker_root, tokens=[token],
                       forwarded_socket=forwarded_socket)
    except BaseException:
        token.remove()
        raise
    status_read, status_write = os.pipe()
    os.set_inheritable(status_read, False)
    spec = {"status_fd": status_write, "denied": list(view.denied), "read_only": [list(item) for item in view.read_only],
            "levels": list(view.level_paths), "absent": list(view.absent), "hidden": token.canary,
            "refused": [list(item) for item in GUARD_REFUSED],
            "forwarded_socket": forwarded_socket is not None}
    supervisor_spec: dict[str, object] = {
        "token": token.path,
        "canary": token.canary,
        "parent": os.getpid() if parent is None else parent,
        "pass_fds": [status_write],
    }
    if forwarded_socket is not None:
        supervisor_spec["forwarded_socket"] = _resolved_forwarded_socket(forwarded_socket, view=view)
    argv = [sys.executable, "-I", "-S", "-B", str(SUPERVISOR), json.dumps(supervisor_spec), "--",
            SANDBOX_EXEC, "-p", text, str(interpreter), "-I", "-S", "-B", "-c", GUARD_SOURCE, json.dumps(spec),
            *target]
    return SeatbeltLaunch(argv, [status_write], status_read, view, token, [status_write], lambda: None,
                          forwarded_socket=forwarded_socket)


# --------------------------------------------------------------- probe

PROBE_SOURCE = r"""
import ctypes, errno, json, os, socket, subprocess, sys
checks = json.loads(sys.argv[1])
def attempt(path, flags):
    try:
        os.close(os.open(path, flags, 0o600))
        return "ok"
    except OSError as exc:
        return exc.errno
def visible(path):
    try:
        os.stat(path, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
def connect_errno(address):
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.setblocking(False)
    try:
        client.connect(address)
        return 0
    except OSError as exc:
        return exc.errno
    finally:
        client.close()
libc = ctypes.CDLL(None, use_errno=True)
pids = libc.proc_listallpids(None, 0)
mib = (ctypes.c_int * 3)(1, 49, os.getppid())  # CTL_KERN, KERN_PROCARGS2
size = ctypes.c_size_t(4096)
buffer = ctypes.create_string_buffer(4096)
procargs = libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0)
nested = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
                        capture_output=True).returncode
def bind_errno(family, address):
    server = socket.socket(family, socket.SOCK_STREAM)
    try:
        server.bind(address)
        return 0
    except OSError as exc:
        return exc.errno
    finally:
        server.close()
result = {
    "rw": attempt(checks["rw"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC),
    "ro": attempt(checks["ro"], os.O_WRONLY),
    "denied": attempt(checks["denied"], os.O_RDONLY),
    "level": attempt(checks["level"], os.O_WRONLY | os.O_CREAT | os.O_EXCL),
    "visible": [path for path in checks["hidden"] if visible(path)],
    "process_list": "allowed" if pids > 0 else "denied",
    "process_arguments": "allowed" if procargs == 0 else "denied",
    "nested_sandbox": "allowed" if nested == 0 else "denied",
    "host_loopback": errno.errorcode.get(connect_errno(("127.0.0.1", checks["host_port"])), "connected"),
    "external": errno.errorcode.get(connect_errno(("192.0.2.1", 9)), "connected"),
    "bind_loopback": errno.errorcode.get(bind_errno(socket.AF_INET, ("127.0.0.1", 0)), "bound"),
    "bind_wildcard": errno.errorcode.get(bind_errno(socket.AF_INET, ("0.0.0.0", 0)), "bound"),
    "bind_wildcard6": errno.errorcode.get(bind_errno(socket.AF_INET6, ("::", 0)), "bound"),
}
print("ready", flush=True)
sys.stdin.readline()
print(json.dumps(result), flush=True)
"""

_probe_cache: dict[tuple, object] = {}
_probe_lock = threading.Lock()


def clear_probe_cache() -> None:
    with _probe_lock:
        _probe_cache.clear()


def probe(runtime, *, hidden_paths: Sequence[str] = (), forbidden_ancestors: Sequence[str] = (),
          forbidden_trees: Sequence[str] = (), use_cache: bool = True):
    """The macOS posture: verified inside a real Seatbelt launch built exactly as product launches are.

    The probe launch must find: READ_WRITE writable, READ_ONLY EROFS, DENIED
    EACCES, a level EROFS; no hidden host path visible (not even as EPERM);
    process listing and another process's arguments denied; no nested
    sandbox; a host loopback listener and an external address refused with
    EPERM; no IP bind (loopback or wildcard). Seraph must find the probe's
    process by its token. Token files a crashed backend left are swept first.
    """
    from src.execution import process_isolation as base

    if sys.platform != "darwin":
        return base._unavailable("platform_unsupported")
    if runtime_root_problem(runtime.read_only_paths, forbidden_ancestors=forbidden_ancestors,
                            forbidden_trees=forbidden_trees):
        return base._unavailable("runtime_root_unsafe")
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return base._unavailable("sandbox_exec_missing")
    if not members_api.api_available():
        return base._unavailable("seatbelt_api_unavailable")
    hidden = sorted(str(Path(os.path.normpath(path))) for path in hidden_paths)
    sandbox_sha = _file_sha256(Path(SANDBOX_EXEC))
    key = (sandbox_sha, runtime.identity, str(runtime.interpreter), tuple(hidden))
    if use_cache:
        with _probe_lock:
            if key in _probe_cache:
                return _probe_cache[key]
    sweep_stale_tokens()
    observed = _run_probe(runtime, hidden)
    if isinstance(observed, str):
        return base._unavailable(observed)
    posture = base.ProcessIsolationPosture(
        "isolated", runtime_roots=runtime.roots_text, mechanism=MECHANISM, sandbox_exec_path=SANDBOX_EXEC,
        sandbox_exec_sha256=sandbox_sha,
        probe_sha256=_digest({"source": PROBE_SOURCE, "guard": GUARD_SOURCE, "observed": observed,
                              "sysctl": SYSCTL_NAMES, "sysctl_prefixes": SYSCTL_PREFIXES,
                              "system": SYSTEM_READ_SUBPATHS}))
    if use_cache:
        with _probe_lock:
            _probe_cache[key] = posture
    return posture


_EXPECTED = {"rw": "ok", "ro": errno.EROFS, "denied": errno.EACCES, "level": errno.EROFS, "visible": [],
             "process_list": "denied", "process_arguments": "denied", "nested_sandbox": "denied",
             "host_loopback": "EPERM", "external": "EPERM", "bind_loopback": "EPERM", "bind_wildcard": "EPERM",
             "bind_wildcard6": "EPERM"}


def _run_probe(runtime, hidden: Sequence[str]) -> dict | str:
    from src.execution import process_isolation as base

    host = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    host.bind(("127.0.0.1", 0))
    host.listen(1)
    try:
        with tempfile.TemporaryDirectory(prefix="seraph-seatbelt-probe-") as scratch:
            root = Path(scratch).resolve() / "view"
            (root / "rw").mkdir(parents=True)
            (root / "ro.txt").write_text("ro\n")
            (root / "denied.txt").write_text("denied\n")
            protected = [("ro.txt", base.READ_ONLY), ("denied.txt", base.DENIED), ("absent.json", base.DENIED)]
            accesses = dict(protected)
            try:
                view = build_seatbelt_view(root, protected, lambda logical: accesses.get(logical, base.READ_WRITE))
            except base.ProcessIsolationBlocked:
                return "probe_failed"
            worker = Path(scratch).resolve() / "worker"
            worker.mkdir()
            checks = {"hidden": list(hidden), "rw": str(view.root / "rw" / "probe.txt"),
                      "ro": str(view.root / "ro.txt"), "denied": str(view.root / "denied.txt"),
                      "level": str(view.root / "created.txt"), "host_port": host.getsockname()[1]}
            try:
                prepared = launch([str(runtime.interpreter), "-I", "-S", "-c", PROBE_SOURCE, json.dumps(checks)],
                                  interpreter=runtime.interpreter, runtime=runtime.read_only_paths, view=view,
                                  worker_root=worker)
            except (OSError, ValueError):
                return "probe_failed"
            try:
                return _probe_launch(prepared, view.root, worker)
            finally:
                prepared.close()
                prepared.token.kill_members()
                prepared.token.remove()
    finally:
        host.close()


def _probe_launch(prepared: SeatbeltLaunch, cwd: Path, worker: Path) -> dict | str:
    from src.execution import process_isolation as base

    try:
        process = subprocess.Popen(prepared.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, pass_fds=prepared.pass_fds, close_fds=True, cwd=cwd,
                                   env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(worker),
                                        "TMPDIR": str(worker)}, start_new_session=True)
    except OSError:
        return "probe_failed"
    prepared.close_child_fds()
    try:
        started = base.await_startup(process, prepared.status_read_fd)
        if started is not None:
            process.kill()
            process.communicate()
            return "probe_mismatch" if started.startswith(("workspace_view_mismatch", "agent_network_mismatch")) \
                else "probe_failed"
        ready = process.stdout.readline()
        if ready.strip() != b"ready":
            process.kill()
            process.communicate()
            return "probe_failed"
        found = prepared.token.members()
        stdout, _stderr = process.communicate(b"\n")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    if process.returncode != 0:
        return "probe_failed"
    try:
        result = json.loads(stdout.decode().strip().splitlines()[-1])
    except (UnicodeDecodeError, ValueError, IndexError):
        return "probe_failed"
    result["members_found"] = bool(found) and process.pid not in found
    expected = {**_EXPECTED, "members_found": True}
    if any(result.get(name) != value for name, value in expected.items()):
        return "probe_mismatch"
    return result

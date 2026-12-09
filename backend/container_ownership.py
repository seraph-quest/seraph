"""Give the backend container's writable mounts to its non-root user (#1135).

The backend image runs as uid/gid 10001. An install written by the earlier
image, which ran as root, holds root-owned files in its data, lifecycle and log
mounts, and the backend would fail on its first write there. Compose runs this
once before every backend start, as root with only ``CAP_CHOWN`` and
``CAP_DAC_READ_SEARCH``, in the one-shot ``backend-<env>-ownership`` service:

    python -I -B container_ownership.py /app/data /app/workspace-lifecycle /app/logs

Every entry under each path that is not already ``10001:10001`` is changed with
``lchown`` (directories through their opened, checked fd): symlinks are never
followed, and any entry on another filesystem (a different ``st_dev``) is
neither changed nor entered; a bind mount from the same filesystem is walked
like any directory. A directory met twice (a nested bind mount of one already
walked) or one that changed while being opened is a failure, not a guess. Modes, contents and inodes
stay as they are, so the production bind identity does not change. It prints
one JSON receipt and exits 1 when any path is a symlink, is missing, or an
entry could not be checked or changed, so the backend does not start into write failures.
Standard library only: it runs before anything else in the image.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

RUNTIME_UID = RUNTIME_GID = 10001
SCHEMA = "seraph.container-ownership.v1"


def migrate(root: Path, *, uid: int = RUNTIME_UID, gid: int = RUNTIME_GID, dry_run: bool = False
            ) -> dict[str, object]:
    """Change every foreign-owned entry under ``root`` to ``uid:gid``; a receipt, never an exception.

    ``dry_run`` only counts them (``changed`` is then the number that would change).
    """
    receipt: dict[str, object] = {"changed": 0, "entries": 0, "failed": [], "other_filesystems": [],
                                  "changed_sample": []}
    sample: list[str] = receipt["changed_sample"]  # type: ignore[assignment]
    failed: list[str] = receipt["failed"]  # type: ignore[assignment]
    other: list[str] = receipt["other_filesystems"]  # type: ignore[assignment]
    # Only these two early refusals carry "detail" (and no walk counts).
    try:
        top = root.lstat()
    except OSError as exc:
        return {**receipt, "status": "invalid", "detail": f"unreadable: {type(exc).__name__}"}
    if not os.path.isdir(root) or root.is_symlink():
        return {**receipt, "status": "invalid", "detail": "not a directory (symlinks are refused)"}

    def visit(relative: str, target: str | int, dir_fd: int | None, metadata: os.stat_result) -> None:
        receipt["entries"] = int(receipt["entries"]) + 1
        if (metadata.st_uid, metadata.st_gid) == (uid, gid):
            return
        if len(sample) < 20:
            sample.append(f"{relative} ({metadata.st_uid}:{metadata.st_gid})")
        if dry_run:
            receipt["changed"] = int(receipt["changed"]) + 1
            return
        try:
            if isinstance(target, int):
                os.chown(target, uid, gid)  # an open, checked directory: what was checked is what changes
            else:
                # Relative to the open parent, never following a link: a directory
                # swapped for a symlink mid-walk cannot redirect the change.
                os.chown(target, uid, gid, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as exc:
            failed.append(f"{relative}: {type(exc).__name__}")
            return
        receipt["changed"] = int(receipt["changed"]) + 1

    def close(fd: int) -> None:
        try:
            os.close(fd)
        except OSError:
            pass  # Linux frees the descriptor even when close reports an error

    def open_checked(relative: str, name: str | Path, dir_fd: int | None, expected: os.stat_result):
        """An O_NOFOLLOW directory fd and its sorted names, or None (recorded) when it moved or is unreadable."""
        try:
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except OSError as exc:
            failed.append(f"{relative}: {type(exc).__name__}")
            return None
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino):
                problem = "changed during walk"
            else:
                return fd, iter(sorted(entry.name for entry in os.scandir(fd)))
        except OSError as exc:
            problem = type(exc).__name__
        except BaseException:
            close(fd)
            raise
        close(fd)
        failed.append(f"{relative}: {problem}")
        return None

    # Depth-first by open directory fds: one fd per level of the current path
    # (a wide directory costs one fd, not one per child), each directory
    # entered once, and every error names its path.
    opened_root = open_checked(".", root, None, top)
    stack = [] if opened_root is None else [(".", *opened_root)]
    seen = {(top.st_dev, top.st_ino)}
    try:
        if opened_root is not None:
            visit(".", opened_root[0], None, top)
        while stack:
            relative, directory_fd, names = stack[-1]
            name = next(names, None)
            if name is None:
                stack.pop()
                close(directory_fd)
                continue
            path = name if relative == "." else f"{relative}/{name}"
            try:
                metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                failed.append(f"{path}: {type(exc).__name__}")
                continue
            if metadata.st_dev != top.st_dev:
                other.append(path)  # another filesystem: neither changed nor entered
                continue
            if not stat.S_ISDIR(metadata.st_mode):
                visit(path, name, directory_fd, metadata)
                continue
            if (metadata.st_dev, metadata.st_ino) in seen:
                failed.append(f"{path}: already walked")
                continue
            # Opened and checked first, then changed through that fd: the
            # directory changed is the one that was checked.
            child = open_checked(path, name, directory_fd, metadata)
            if child is not None:
                seen.add((metadata.st_dev, metadata.st_ino))
                stack.append((path, *child))
                visit(path, child[0], None, metadata)
    finally:
        for _relative, directory_fd, _names in stack:
            close(directory_fd)
    receipt["failed"] = failed[:50]
    receipt["failed_count"] = len(failed)
    receipt["status"] = "invalid" if failed else "ready"
    return receipt


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: container_ownership.py PATH [PATH ...]", file=sys.stderr)
        return 64
    paths = {path: migrate(Path(path)) for path in argv}
    ok = all(entry["status"] == "ready" for entry in paths.values())
    print(json.dumps({"schema": SCHEMA, "uid": RUNTIME_UID, "gid": RUNTIME_GID,
                      "status": "ready" if ok else "invalid", "paths": paths}, sort_keys=True))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

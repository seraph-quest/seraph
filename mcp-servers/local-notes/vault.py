"""Containment-enforced local Markdown/Obsidian notes vault adapter."""

from __future__ import annotations

import codecs
import os
import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

MAX_READ_BYTES = 256 * 1024
MAX_APPEND_BYTES = 16 * 1024
MAX_LIST_LIMIT = 50
ALLOWED_EXTENSIONS = frozenset({".md", ".markdown", ".txt"})

_TAG_RE = re.compile(r"(?:^|\s)#([A-Za-z][A-Za-z0-9_/-]{0,63})")
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]+)?\]\]")


class LocalNotesError(RuntimeError):
    """Fail-closed domain error for local notes operations."""


@dataclass(frozen=True)
class NoteEntry:
    path: str
    title: str
    size_bytes: int
    tags: list[str]
    wikilinks: list[str]


@dataclass(frozen=True)
class NoteContent:
    path: str
    title: str
    content: str
    truncated: bool
    tags: list[str]
    wikilinks: list[str]


def _extract_tags(text: str) -> list[str]:
    seen: list[str] = []
    for match in _TAG_RE.finditer(text):
        tag = match.group(1)
        if tag not in seen:
            seen.append(tag)
        if len(seen) >= 32:
            break
    return seen


def _extract_wikilinks(text: str) -> list[str]:
    seen: list[str] = []
    for match in _WIKILINK_RE.finditer(text):
        target = match.group(1).strip()
        if target and target not in seen:
            seen.append(target)
        if len(seen) >= 32:
            break
    return seen


def _validate_limit(raw: Any, *, default: int = 20) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise LocalNotesError("limit must be an integer.")
    if raw < 1 or raw > MAX_LIST_LIMIT:
        raise LocalNotesError(f"limit must be between 1 and {MAX_LIST_LIMIT}.")
    return raw


def _validate_rel_path(raw: Any) -> PurePosixPath:
    if not isinstance(raw, str) or not raw.strip():
        raise LocalNotesError("path is required.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise LocalNotesError("path must not contain control characters.")
    if "\\" in raw:
        raise LocalNotesError("path must use forward slashes only.")
    if raw.startswith("/"):
        raise LocalNotesError("path must be relative to the notes root.")
    rel = PurePosixPath(raw)
    if (
        rel.is_absolute()
        or not rel.parts
        or any(part in ("..", ".", "") or part.startswith(".") for part in rel.parts)
    ):
        raise LocalNotesError("path must not contain traversal or hidden segments.")
    if rel.suffix.lower() not in ALLOWED_EXTENSIONS:
        raise LocalNotesError(f"Only {', '.join(sorted(ALLOWED_EXTENSIONS))} files are allowed.")
    return rel


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write while appending to note")
        view = view[written:]


class LocalNotesVault:
    """Strictly contained reader/appender for an operator-selected notes directory."""

    def __init__(self, root: Path | str | None = None) -> None:
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise LocalNotesError("Platform lacks required O_NOFOLLOW/O_DIRECTORY support.")
        raw_root = root if root is not None else os.environ.get("SERAPH_NOTES_ROOT", "")
        raw_text = str(raw_root)
        if not raw_text.strip():
            raise LocalNotesError("SERAPH_NOTES_ROOT is not configured.")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_text):
            raise LocalNotesError("SERAPH_NOTES_ROOT must not contain control characters.")
        candidate = Path(raw_text).expanduser()
        if candidate.is_symlink():
            raise LocalNotesError("Notes root must not be a symlink.")
        if not candidate.exists() or not candidate.is_dir():
            raise LocalNotesError("Notes root must be an existing directory.")
        self.root: Path = candidate.resolve(strict=True)

    def _open_rel_fd(self, rel_path: str, *, flags: int) -> tuple[int, str, str, int]:
        """Traverse components via dir_fd + O_NOFOLLOW and verify regular single-link file."""
        rel = _validate_rel_path(rel_path)
        o_dir = os.O_DIRECTORY
        o_nofollow = os.O_NOFOLLOW
        o_nonblock = getattr(os, "O_NONBLOCK", 0)

        try:
            cur_fd = os.open(self.root, os.O_RDONLY | o_dir | o_nofollow)
        except OSError as exc:
            raise LocalNotesError("Failed opening notes root.") from exc

        try:
            for part in rel.parts[:-1]:
                try:
                    next_fd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=cur_fd)
                except OSError as exc:
                    raise LocalNotesError("Note path not found or contains disallowed entry.") from exc
                os.close(cur_fd)
                cur_fd = next_fd

            leaf = rel.parts[-1]
            try:
                fd = os.open(leaf, flags | o_nofollow | o_nonblock, dir_fd=cur_fd)
            except OSError as exc:
                raise LocalNotesError("Note file not found or refused (symlink/special file).") from exc
        finally:
            os.close(cur_fd)

        try:
            st = os.fstat(fd)
        except OSError as exc:
            os.close(fd)
            raise LocalNotesError("Failed inspecting note file.") from exc

        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise LocalNotesError("Note path must refer to a regular file.")
        if st.st_nlink != 1:
            os.close(fd)
            raise LocalNotesError("Hardlinked files are refused inside the notes vault.")

        return fd, rel.as_posix(), rel.stem, st.st_size

    def _iter_note_files(self) -> list[str]:
        files: list[str] = []
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            # Skip hidden directories (.obsidian, .git, etc.) and symlinks.
            dirnames[:] = sorted(
                d for d in dirnames if not d.startswith(".") and not (Path(dirpath) / d).is_symlink()
            )
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                full = Path(dirpath) / fname
                if full.is_symlink() or not full.is_file() or full.suffix.lower() not in ALLOWED_EXTENSIONS:
                    continue
                try:
                    rel = full.resolve(strict=True).relative_to(self.root).as_posix()
                except (OSError, ValueError):
                    continue
                files.append(rel)
        return files

    def _read_bounded_rel(self, rel_path: str) -> tuple[str, str, str, bool, int]:
        fd, rel_posix, stem, size_bytes = self._open_rel_fd(rel_path, flags=os.O_RDONLY)
        try:
            raw = os.read(fd, MAX_READ_BYTES + 1)
        except OSError as exc:
            raise LocalNotesError(f"Failed reading note: {exc}") from exc
        finally:
            os.close(fd)
        truncated = len(raw) > MAX_READ_BYTES
        chunk = raw[:MAX_READ_BYTES]
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        text = decoder.decode(chunk, final=not truncated)
        return rel_posix, stem, text, truncated, size_bytes

    def list_notes(self, *, prefix: str | None = None, limit: int = 20) -> list[NoteEntry]:
        bounded = _validate_limit(limit, default=20)
        safe_prefix = ""
        if prefix is not None:
            if not isinstance(prefix, str) or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in prefix):
                raise LocalNotesError("Invalid prefix.")
            safe_prefix = prefix.strip().lstrip("/")
        entries: list[NoteEntry] = []
        for rel in self._iter_note_files():
            if safe_prefix and not rel.startswith(safe_prefix):
                continue
            try:
                rel_posix, stem, text, _trunc, size = self._read_bounded_rel(rel)
            except LocalNotesError:
                continue
            entries.append(
                NoteEntry(
                    path=rel_posix,
                    title=stem,
                    size_bytes=size,
                    tags=_extract_tags(text),
                    wikilinks=_extract_wikilinks(text),
                )
            )
            if len(entries) >= bounded:
                break
        return entries

    def read_note(self, rel_path: str) -> NoteContent:
        rel_posix, stem, text, truncated, _size = self._read_bounded_rel(rel_path)
        return NoteContent(
            path=rel_posix,
            title=stem,
            content=text,
            truncated=truncated,
            tags=_extract_tags(text),
            wikilinks=_extract_wikilinks(text),
        )

    def search_notes(self, *, query: str, limit: int = 10) -> list[NoteEntry]:
        if not isinstance(query, str) or not query.strip():
            raise LocalNotesError("query is required.")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in query):
            raise LocalNotesError("query must not contain control characters.")
        bounded = _validate_limit(limit, default=10)
        needle = query.strip().lower()
        tag_needle = needle.lstrip("#")
        matches: list[NoteEntry] = []
        for rel in self._iter_note_files():
            try:
                rel_posix, stem, text, _trunc, size = self._read_bounded_rel(rel)
            except LocalNotesError:
                continue
            tags = _extract_tags(text)
            wikilinks = _extract_wikilinks(text)
            if (
                needle in rel_posix.lower()
                or needle in text.lower()
                or any(tag_needle == tag.lower() for tag in tags)
                or any(needle in link.lower() for link in wikilinks)
            ):
                matches.append(
                    NoteEntry(
                        path=rel_posix,
                        title=stem,
                        size_bytes=size,
                        tags=tags,
                        wikilinks=wikilinks,
                    )
                )
                if len(matches) >= bounded:
                    break
        return matches

    def append_note(self, rel_path: str, content: str) -> dict[str, Any]:
        if not isinstance(content, str) or not content:
            raise LocalNotesError("content must be a non-empty string.")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_APPEND_BYTES:
            raise LocalNotesError(f"content exceeds {MAX_APPEND_BYTES} byte append limit.")
        fd, rel_posix, _stem, _size = self._open_rel_fd(
            rel_path,
            flags=os.O_WRONLY | os.O_APPEND,
        )
        try:
            _write_all(fd, encoded)
        except OSError as exc:
            raise LocalNotesError(f"Failed appending to note: {exc}") from exc
        finally:
            os.close(fd)
        return {
            "path": rel_posix,
            "appended_bytes": len(encoded),
        }


def serialize(value: Any) -> Any:
    if hasattr(value, "__dataclass_fields__"):
        return asdict(value)
    if isinstance(value, list):
        return [serialize(v) for v in value]
    return value

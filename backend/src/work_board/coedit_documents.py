"""Iterative co-edited Markdown documents with CAS revisions and Seraph proposals (#1319).

Documents are stored strictly under the canonical workspace at:
``artifacts/coedit-documents/<sha256(principal_id)>/<doc_id>.json``

Every filesystem step uses ``dir_fd`` + ``O_NOFOLLOW`` + ``O_CLOEXEC`` and
writes go through a ``0600`` temporary file + ``fsync`` + ``os.replace`` so
reads never observe partial content and symlink swaps fail closed.

Ownership is keyed by ``principal_id`` (NOT ``session_id``), so co-edited
documents survive login rotation. Seraph patch proposals never overwrite
operator text directly: they remain ``PENDING`` until the operator accepts
them under compare-and-swap (CAS) revision matching.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timezone
from enum import StrEnum
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Iterator
import uuid

from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.utils.clock import get_clock
from src.work_board.contracts import WorkBoardOwner
from src.work_board.repository import BoardError
from src.workspace import canonical_workspace_root

COEDIT_ROOT_PARTS = ("artifacts", "coedit-documents")
LOCK_FILENAME = ".coedit.lock"
MAX_TITLE_LENGTH = 200
MAX_MARKDOWN_BYTES = 512 * 1024
MAX_PROPOSED_BODY_BYTES = 128 * 1024
MAX_NOTE_LENGTH = 500
MAX_RATIONALE_LENGTH = 2000
MAX_SOURCE_REF_LENGTH = 500
MAX_ID_LENGTH = 64
MAX_REVISIONS = 500
MAX_PROPOSALS = 200
MAX_DOCUMENTS_PER_PRINCIPAL = 200
MAX_DOC_JSON_BYTES = 16 * 1024 * 1024

_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{3,63}$")
_HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_FENCE_PATTERN = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


class DocumentAuthorKind(StrEnum):
    """Attribution for every immutable document revision and proposal."""

    OPERATOR = "operator"
    SERAPH = "seraph"


class DocumentProposalStatus(StrEnum):
    """Lifecycle state for a Seraph-proposed section patch."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class DocumentSection(BaseModel):
    """Parsed Markdown section keyed by heading (empty string for preamble)."""

    model_config = ConfigDict(extra="forbid")

    heading: str
    body: str


class DocumentRevision(BaseModel):
    """Immutable revision snapshot preserving full edit and revert audit history."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    author: DocumentAuthorKind
    created_at: str
    markdown_body: str
    note: str = Field(default="", max_length=MAX_NOTE_LENGTH)
    reverted_from_revision: int | None = None
    proposal_id: str | None = None
    content_sha256: str


class DocumentSectionPatchProposal(BaseModel):
    """Pending or decided Seraph patch targeting a single Markdown section."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    section_heading: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    base_revision: int = Field(ge=1)
    base_section_body: str
    proposed_body: str
    rationale: str = Field(min_length=1, max_length=MAX_RATIONALE_LENGTH)
    source_ref: str = Field(default="", max_length=MAX_SOURCE_REF_LENGTH)
    author: DocumentAuthorKind = DocumentAuthorKind.SERAPH
    status: DocumentProposalStatus = DocumentProposalStatus.PENDING
    created_at: str
    decided_at: str | None = None
    applied_revision: int | None = None


class CoEditedDocument(BaseModel):
    """Full durable state of one operator-owned iterative co-edited document."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    doc_id: str
    owner_principal_id: str
    title: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    goal_id: str | None = None
    task_id: str | None = None
    current_revision: int = Field(ge=1)
    markdown_body: str
    sections: list[DocumentSection]
    revisions: list[DocumentRevision]
    proposals: list[DocumentSectionPatchProposal]
    created_at: str
    updated_at: str


class CoEditedDocumentSummary(BaseModel):
    """Lightweight summary projection for listing documents."""

    model_config = ConfigDict(extra="forbid")

    doc_id: str
    title: str
    goal_id: str | None = None
    task_id: str | None = None
    current_revision: int = Field(ge=1)
    pending_proposal_count: int = Field(ge=0)
    created_at: str
    updated_at: str


class CoEditDocumentCreate(BaseModel):
    """Request body for creating a new co-edited document."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    initial_markdown: str = Field(default="", max_length=MAX_MARKDOWN_BYTES)
    goal_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)
    task_id: str | None = Field(default=None, max_length=MAX_ID_LENGTH)


class CoEditOperatorEditRequest(BaseModel):
    """Request body for an operator Markdown edit with CAS revision guard."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    markdown_body: str = Field(max_length=MAX_MARKDOWN_BYTES)
    note: str = Field(default="", max_length=MAX_NOTE_LENGTH)


class CoEditProposalCreateRequest(BaseModel):
    """Request body for creating a pending Seraph section patch proposal."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    section_heading: str = Field(min_length=1, max_length=MAX_TITLE_LENGTH)
    proposed_body: str = Field(max_length=MAX_PROPOSED_BODY_BYTES)
    rationale: str = Field(min_length=1, max_length=MAX_RATIONALE_LENGTH)
    source_ref: str = Field(default="", max_length=MAX_SOURCE_REF_LENGTH)


class CoEditProposalDecisionRequest(BaseModel):
    """Request body for accepting or rejecting a pending Seraph patch proposal."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    accept: bool


class CoEditRevertRequest(BaseModel):
    """Request body for reverting a document to an earlier revision."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    target_revision: int = Field(ge=1, strict=True)


def _now_iso() -> str:
    now = get_clock().now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).isoformat()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _require_principal_id(owner: WorkBoardOwner) -> str:
    principal_id = str(owner.principal_id or "").strip()
    if not principal_id:
        raise BoardError(
            "coedit_owner_required",
            "Authenticated principal required for co-edited documents",
            status_code=401,
        )
    return principal_id


def _principal_digest(owner: WorkBoardOwner) -> str:
    principal_id = _require_principal_id(owner)
    return hashlib.sha256(principal_id.encode("utf-8")).hexdigest()


def _validate_identifier(value: str, *, field_name: str) -> str:
    clean = str(value or "").strip()
    if not _ID_PATTERN.fullmatch(clean):
        raise BoardError(
            "coedit_identifier_invalid",
            f"Invalid {field_name} format",
            status_code=422,
        )
    return clean


def _validate_title(title: str) -> str:
    clean = str(title or "").strip()
    if not clean or len(clean) > MAX_TITLE_LENGTH or "\x00" in clean or "\n" in clean or "\r" in clean:
        raise BoardError(
            "coedit_title_invalid",
            "Document title must be a single non-empty line within length limits",
            status_code=422,
        )
    return clean


def _validate_markdown(markdown_body: str, *, max_bytes: int = MAX_MARKDOWN_BYTES, field_name: str = "markdown_body") -> str:
    if not isinstance(markdown_body, str) or "\x00" in markdown_body:
        raise BoardError(
            "coedit_content_invalid",
            f"{field_name} must be UTF-8 text without NUL bytes",
            status_code=422,
        )
    if len(markdown_body.encode("utf-8")) > max_bytes:
        raise BoardError(
            "coedit_content_too_large",
            f"{field_name} exceeds the {max_bytes}-byte limit",
            status_code=422,
        )
    return markdown_body


def _clean_optional_ref(value: str | None) -> str | None:
    if value is None:
        return None
    clean = value.strip()
    if not clean:
        return None
    if len(clean) > MAX_ID_LENGTH or "\x00" in clean:
        raise BoardError("coedit_ref_invalid", "Optional reference is invalid", status_code=422)
    return clean


def _validate_single_line_or_text(value: str, *, field_name: str, max_length: int, allow_empty: bool = True) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise BoardError(
            "coedit_content_invalid",
            f"{field_name} must not contain NUL bytes",
            status_code=422,
        )
    clean = value.strip()
    if (not allow_empty and not clean) or len(clean) > max_length:
        raise BoardError(
            "coedit_content_invalid",
            f"{field_name} must be within {max_length} characters",
            status_code=422,
        )
    return clean


def _update_fence_state(line: str, active_fence: tuple[str, int] | None) -> tuple[str, int] | None:
    """Track Markdown triple-backtick / tilde fenced code blocks."""
    match = _FENCE_PATTERN.match(line)
    if not match:
        return active_fence
    marker = match.group(1)
    fence_char, fence_len = marker[0], len(marker)
    if active_fence is None:
        return (fence_char, fence_len)
    open_char, open_len = active_fence
    if fence_char == open_char and fence_len >= open_len and line.strip() == marker:
        return None
    return active_fence


def parse_markdown_sections(markdown_body: str) -> list[DocumentSection]:
    """Split Markdown into ordered sections by ATX headings outside fenced code blocks."""
    if not markdown_body:
        return []
    sections: list[DocumentSection] = []
    current_heading = ""
    current_lines: list[str] = []
    active_fence: tuple[str, int] | None = None
    for line in markdown_body.splitlines():
        next_fence = _update_fence_state(line, active_fence)
        if active_fence is not None or next_fence is not None:
            active_fence = next_fence
            current_lines.append(line)
            continue
        match = _HEADING_PATTERN.match(line)
        if match:
            if current_heading or any(item.strip() for item in current_lines):
                sections.append(
                    DocumentSection(
                        heading=current_heading,
                        body="\n".join(current_lines).strip(),
                    )
                )
            current_heading = match.group(2).strip()
            current_lines = []
        else:
            current_lines.append(line)
    if current_heading or any(item.strip() for item in current_lines):
        sections.append(
            DocumentSection(
                heading=current_heading,
                body="\n".join(current_lines).strip(),
            )
        )
    return sections


def _heading_spans(markdown_body: str, section_heading: str) -> list[tuple[int, int]]:
    """Return ``(start_line_idx, end_line_idx)`` for every exact heading match outside fences."""
    target = section_heading.strip()
    lines = markdown_body.splitlines()
    headings: list[tuple[int, str]] = []
    active_fence: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        next_fence = _update_fence_state(line, active_fence)
        if active_fence is not None or next_fence is not None:
            active_fence = next_fence
            continue
        match = _HEADING_PATTERN.match(line)
        if match:
            headings.append((index, match.group(2).strip()))
    spans: list[tuple[int, int]] = []
    for pos, (start_idx, heading_text) in enumerate(headings):
        if heading_text == target:
            end_idx = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
            spans.append((start_idx, end_idx))
    return spans


def _find_section_body(markdown_body: str, section_heading: str) -> str:
    spans = _heading_spans(markdown_body, section_heading)
    if len(spans) > 1:
        raise BoardError(
            "coedit_duplicate_heading",
            f"Section heading '{section_heading.strip()}' appears multiple times and cannot be patched unambiguously",
            status_code=409,
        )
    if not spans:
        return ""
    start_idx, end_idx = spans[0]
    lines = markdown_body.splitlines()
    return "\n".join(lines[start_idx + 1 : end_idx]).strip()


def apply_section_patch(markdown_body: str, section_heading: str, proposed_body: str) -> str:
    """Replace the body of ``section_heading`` (exact unique match outside fences) or append ``##``."""
    target = section_heading.strip()
    if not target or "\n" in target or "\r" in target or "\x00" in target:
        raise BoardError("coedit_heading_invalid", "Section heading must be a single non-empty line", status_code=422)
    spans = _heading_spans(markdown_body, target)
    if len(spans) > 1:
        raise BoardError(
            "coedit_duplicate_heading",
            f"Section heading '{target}' appears multiple times and cannot be patched unambiguously",
            status_code=409,
        )
    replacement = proposed_body.strip()
    if not spans:
        prefix = markdown_body.rstrip()
        block = f"## {target}\n\n{replacement}\n" if replacement else f"## {target}\n"
        return f"{prefix}\n\n{block}" if prefix else block
    lines = markdown_body.splitlines()
    start_idx, tail_idx = spans[0]
    before = lines[: start_idx + 1]
    after = lines[tail_idx:]
    middle = ["", replacement, ""] if replacement else [""]
    rebuilt = before + middle + after
    return "\n".join(rebuilt).rstrip() + "\n"


def _summary(doc: CoEditedDocument) -> CoEditedDocumentSummary:
    pending = sum(1 for item in doc.proposals if item.status == DocumentProposalStatus.PENDING)
    return CoEditedDocumentSummary(
        doc_id=doc.doc_id,
        title=doc.title,
        goal_id=doc.goal_id,
        task_id=doc.task_id,
        current_revision=doc.current_revision,
        pending_proposal_count=pending,
        created_at=doc.created_at,
        updated_at=doc.updated_at,
    )


def _ensure_safe_dir_fd(parent_fd: int, name: str, *, mode: int = 0o700, require_private: bool = False) -> int:
    try:
        os.mkdir(name, mode, dir_fd=parent_fd)
    except FileExistsError:
        pass
    except OSError as exc:
        raise BoardError(
            "coedit_storage_unavailable",
            "Co-edited document storage directory could not be created",
            status_code=503,
        ) from exc
    try:
        child_fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise BoardError(
                "coedit_storage_unsafe",
                "Co-edited document storage path cannot be a symlink",
                status_code=409,
            ) from exc
        raise BoardError(
            "coedit_storage_unavailable",
            "Co-edited document storage directory could not be opened",
            status_code=503,
        ) from exc
    metadata = os.fstat(child_fd)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or (require_private and stat.S_IMODE(metadata.st_mode) & 0o077)
    ):
        os.close(child_fd)
        raise BoardError(
            "coedit_storage_unsafe",
            "Co-edited document storage directory ownership, type, or permissions are unsafe",
            status_code=409,
        )
    return child_fd


def _open_principal_dir_fd(owner: WorkBoardOwner, *, create: bool = True) -> int | None:
    root = canonical_workspace_root(settings.workspace_dir)
    if create:
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BoardError(
                "coedit_storage_unavailable",
                "Co-edited document workspace root could not be created",
                status_code=503,
            ) from exc
    try:
        current_fd = os.open(os.fspath(root), _DIR_FLAGS)
    except FileNotFoundError:
        if not create:
            return None
        raise BoardError(
            "coedit_storage_unavailable",
            "Co-edited document workspace root is unavailable",
            status_code=503,
        ) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise BoardError(
                "coedit_storage_unsafe",
                "Co-edited document workspace root cannot be a symlink",
                status_code=409,
            ) from exc
        raise BoardError(
            "coedit_storage_unavailable",
            "Co-edited document workspace root could not be opened",
            status_code=503,
        ) from exc
    segments = (*COEDIT_ROOT_PARTS, _principal_digest(owner))
    try:
        for index, segment in enumerate(segments):
            # Enforce 0o700-only (no group/other bits) on coedit-documents and <principal_digest>.
            require_private = index >= 1
            if create:
                next_fd = _ensure_safe_dir_fd(current_fd, segment, mode=0o700, require_private=require_private)
            else:
                try:
                    next_fd = os.open(segment, _DIR_FLAGS, dir_fd=current_fd)
                except FileNotFoundError:
                    os.close(current_fd)
                    return None
                except OSError as exc:
                    os.close(current_fd)
                    if exc.errno == errno.ELOOP:
                        raise BoardError(
                            "coedit_storage_unsafe",
                            "Co-edited document storage path cannot be a symlink",
                            status_code=409,
                        ) from exc
                    raise BoardError(
                        "coedit_storage_unavailable",
                        "Co-edited document storage directory could not be opened",
                        status_code=503,
                    ) from exc
                metadata = os.fstat(next_fd)
                if (
                    not stat.S_ISDIR(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                    or (require_private and stat.S_IMODE(metadata.st_mode) & 0o077)
                ):
                    os.close(next_fd)
                    os.close(current_fd)
                    raise BoardError(
                        "coedit_storage_unsafe",
                        "Co-edited document storage directory ownership, type, or permissions are unsafe",
                        status_code=409,
                    )
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        try:
            os.close(current_fd)
        except OSError:
            pass
        raise


@contextmanager
def _principal_lock(dir_fd: int) -> Iterator[None]:
    flags = os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_CLOEXEC
    try:
        lock_fd = os.open(LOCK_FILENAME, flags, 0o600, dir_fd=dir_fd)
    except OSError as exc:
        raise BoardError(
            "coedit_storage_unsafe",
            "Co-edited document lock file could not be safely opened",
            status_code=409,
        ) from exc
    try:
        meta = os.fstat(lock_fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid():
            raise BoardError(
                "coedit_storage_unsafe",
                "Co-edited document lock file is not a safe regular file",
                status_code=409,
            )
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def _read_doc_from_dir(dir_fd: int, doc_id: str, owner: WorkBoardOwner) -> CoEditedDocument:
    leaf = f"{doc_id}.json"
    try:
        fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError as exc:
        raise BoardError("coedit_document_not_found", "Co-edited document not found", status_code=404) from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise BoardError(
                "coedit_storage_unsafe",
                "Co-edited document file cannot be a symlink",
                status_code=409,
            ) from exc
        raise BoardError("coedit_document_unreadable", "Co-edited document could not be read", status_code=409) from exc
    try:
        meta = os.fstat(fd)
        if (
            not stat.S_ISREG(meta.st_mode)
            or meta.st_nlink != 1
            or meta.st_uid != os.getuid()
            or stat.S_IMODE(meta.st_mode) & 0o077
        ):
            raise BoardError(
                "coedit_storage_unsafe",
                "Co-edited document file permissions or link count are unsafe",
                status_code=409,
            )
        if meta.st_size > MAX_DOC_JSON_BYTES:
            raise BoardError(
                "coedit_document_corrupt",
                "Co-edited document exceeds maximum storage bound",
                status_code=409,
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DOC_JSON_BYTES:
                raise BoardError(
                    "coedit_document_corrupt",
                    "Co-edited document exceeds maximum storage bound",
                    status_code=409,
                )
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        doc = CoEditedDocument.model_validate_json(b"".join(chunks))
    except Exception as exc:
        raise BoardError("coedit_document_corrupt", "Co-edited document data is invalid", status_code=409) from exc
    expected_owner = _require_principal_id(owner)
    if doc.doc_id != doc_id or doc.owner_principal_id != expected_owner:
        raise BoardError("coedit_document_not_found", "Co-edited document not found", status_code=404)
    return doc


def _write_doc_to_dir(dir_fd: int, doc: CoEditedDocument) -> None:
    encoded = json.dumps(doc.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_DOC_JSON_BYTES:
        raise BoardError(
            "coedit_content_too_large",
            "Serialized document history exceeds storage bound",
            status_code=422,
        )
    leaf = f"{doc.doc_id}.json"
    tmp_name = f".{doc.doc_id}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
    fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    try:
        os.replace(tmp_name, leaf, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _check_cas(doc: CoEditedDocument, expected_revision: int) -> None:
    if doc.current_revision != expected_revision:
        raise BoardError(
            "coedit_revision_conflict",
            f"Document is at revision {doc.current_revision}, expected {expected_revision}",
            status_code=409,
            current_revision=doc.current_revision,
            expected_revision=expected_revision,
        )


def create_document(
    owner: WorkBoardOwner,
    title: str,
    initial_markdown: str,
    *,
    goal_id: str | None = None,
    task_id: str | None = None,
) -> CoEditedDocument:
    """Create a new owner-scoped co-edited document at revision 1."""
    principal_id = _require_principal_id(owner)
    clean_title = _validate_title(title)
    clean_markdown = _validate_markdown(initial_markdown, field_name="initial_markdown")
    clean_goal_id = _clean_optional_ref(goal_id)
    clean_task_id = _clean_optional_ref(task_id)
    now = _now_iso()
    doc_id = f"doc-{uuid.uuid4().hex[:16]}"
    initial_rev = DocumentRevision(
        revision=1,
        author=DocumentAuthorKind.OPERATOR,
        created_at=now,
        markdown_body=clean_markdown,
        note="Initial draft",
        content_sha256=_sha256_text(clean_markdown),
    )
    doc = CoEditedDocument(
        doc_id=doc_id,
        owner_principal_id=principal_id,
        title=clean_title,
        goal_id=clean_goal_id,
        task_id=clean_task_id,
        current_revision=1,
        markdown_body=clean_markdown,
        sections=parse_markdown_sections(clean_markdown),
        revisions=[initial_rev],
        proposals=[],
        created_at=now,
        updated_at=now,
    )
    dir_fd = _open_principal_dir_fd(owner, create=True)
    assert dir_fd is not None
    try:
        with _principal_lock(dir_fd):
            existing_count = sum(
                1 for entry in os.listdir(dir_fd)
                if entry.endswith(".json") and not entry.startswith(".")
            )
            if existing_count >= MAX_DOCUMENTS_PER_PRINCIPAL:
                raise BoardError(
                    "coedit_document_limit_reached",
                    f"Reached the maximum of {MAX_DOCUMENTS_PER_PRINCIPAL} co-edited documents",
                    status_code=409,
                )
            _write_doc_to_dir(dir_fd, doc)
    finally:
        os.close(dir_fd)
    return doc


def list_documents(owner: WorkBoardOwner) -> list[CoEditedDocumentSummary]:
    """List summaries for all co-edited documents owned by ``owner.principal_id``."""
    _require_principal_id(owner)
    dir_fd = _open_principal_dir_fd(owner, create=False)
    if dir_fd is None:
        return []
    summaries: list[CoEditedDocumentSummary] = []
    try:
        with _principal_lock(dir_fd):
            for entry in sorted(os.listdir(dir_fd)):
                if not entry.endswith(".json") or entry.startswith("."):
                    continue
                doc_id = entry[:-5]
                if not _ID_PATTERN.fullmatch(doc_id):
                    continue
                doc = _read_doc_from_dir(dir_fd, doc_id, owner)
                summaries.append(_summary(doc))
    finally:
        os.close(dir_fd)
    summaries.sort(key=lambda item: (item.updated_at, item.doc_id), reverse=True)
    return summaries


def get_document(owner: WorkBoardOwner, doc_id: str) -> CoEditedDocument:
    """Fetch a single owner-scoped co-edited document."""
    clean_id = _validate_identifier(doc_id, field_name="doc_id")
    dir_fd = _open_principal_dir_fd(owner, create=False)
    if dir_fd is None:
        raise BoardError("coedit_document_not_found", "Co-edited document not found", status_code=404)
    try:
        with _principal_lock(dir_fd):
            return _read_doc_from_dir(dir_fd, clean_id, owner)
    finally:
        os.close(dir_fd)


def apply_operator_edit(
    owner: WorkBoardOwner,
    doc_id: str,
    expected_revision: int,
    markdown_body: str,
    note: str = "",
) -> CoEditedDocument:
    """Commit an operator edit under CAS revision matching."""
    clean_id = _validate_identifier(doc_id, field_name="doc_id")
    clean_markdown = _validate_markdown(markdown_body)
    clean_note = _validate_single_line_or_text(note, field_name="note", max_length=MAX_NOTE_LENGTH)
    dir_fd = _open_principal_dir_fd(owner, create=False)
    if dir_fd is None:
        raise BoardError("coedit_document_not_found", "Co-edited document not found", status_code=404)
    try:
        with _principal_lock(dir_fd):
            doc = _read_doc_from_dir(dir_fd, clean_id, owner)
            _check_cas(doc, expected_revision)
            if len(doc.revisions) >= MAX_REVISIONS:
                raise BoardError(
                    "coedit_revision_limit_reached",
                    f"Document reached the maximum of {MAX_REVISIONS} revisions",
                    status_code=409,
                )
            now = _now_iso()
            next_rev_num = doc.current_revision + 1
            revision = DocumentRevision(
                revision=next_rev_num,
                author=DocumentAuthorKind.OPERATOR,
                created_at=now,
                markdown_body=clean_markdown,
                note=clean_note,
                content_sha256=_sha256_text(clean_markdown),
            )
            updated = doc.model_copy(
                update={
                    "current_revision": next_rev_num,
                    "markdown_body": clean_markdown,
                    "sections": parse_markdown_sections(clean_markdown),
                    "revisions": [*doc.revisions, revision],
                    "updated_at": now,
                }
            )
            _write_doc_to_dir(dir_fd, updated)
            return updated
    finally:
        os.close(dir_fd)


def propose_seraph_patch(
    owner: WorkBoardOwner,
    doc_id: str,
    expected_revision: int,
    section_heading: str,
    proposed_body: str,
    rationale: str,
    source_ref: str = "",
) -> CoEditedDocument:
    """Record a ``PENDING`` Seraph section patch without overwriting operator text."""
    clean_id = _validate_identifier(doc_id, field_name="doc_id")
    clean_heading = str(section_heading or "").strip()
    if not clean_heading or len(clean_heading) > MAX_TITLE_LENGTH or "\n" in clean_heading or "\r" in clean_heading or "\x00" in clean_heading:
        raise BoardError("coedit_heading_invalid", "Section heading must be a single non-empty line", status_code=422)
    clean_body = _validate_markdown(proposed_body, max_bytes=MAX_PROPOSED_BODY_BYTES, field_name="proposed_body")
    clean_rationale = _validate_single_line_or_text(
        rationale, field_name="rationale", max_length=MAX_RATIONALE_LENGTH, allow_empty=False
    )
    clean_source_ref = _validate_single_line_or_text(
        source_ref, field_name="source_ref", max_length=MAX_SOURCE_REF_LENGTH
    )
    dir_fd = _open_principal_dir_fd(owner, create=False)
    if dir_fd is None:
        raise BoardError("coedit_document_not_found", "Co-edited document not found", status_code=404)
    try:
        with _principal_lock(dir_fd):
            doc = _read_doc_from_dir(dir_fd, clean_id, owner)
            _check_cas(doc, expected_revision)
            if len(doc.proposals) >= MAX_PROPOSALS:
                raise BoardError(
                    "coedit_proposal_limit_reached",
                    f"Document reached the maximum of {MAX_PROPOSALS} proposals",
                    status_code=409,
                )
            now = _now_iso()
            proposal = DocumentSectionPatchProposal(
                proposal_id=f"prop-{uuid.uuid4().hex[:16]}",
                section_heading=clean_heading,
                base_revision=doc.current_revision,
                base_section_body=_find_section_body(doc.markdown_body, clean_heading),
                proposed_body=clean_body,
                rationale=clean_rationale,
                source_ref=clean_source_ref,
                author=DocumentAuthorKind.SERAPH,
                status=DocumentProposalStatus.PENDING,
                created_at=now,
            )
            updated = doc.model_copy(
                update={
                    "proposals": [*doc.proposals, proposal],
                    "updated_at": now,
                }
            )
            _write_doc_to_dir(dir_fd, updated)
            return updated
    finally:
        os.close(dir_fd)


def decide_seraph_patch(
    owner: WorkBoardOwner,
    doc_id: str,
    proposal_id: str,
    expected_revision: int,
    accept: bool,
) -> CoEditedDocument:
    """Accept or reject a pending Seraph patch proposal under CAS revision check."""
    clean_doc_id = _validate_identifier(doc_id, field_name="doc_id")
    clean_prop_id = _validate_identifier(proposal_id, field_name="proposal_id")
    dir_fd = _open_principal_dir_fd(owner, create=False)
    if dir_fd is None:
        raise BoardError("coedit_document_not_found", "Co-edited document not found", status_code=404)
    try:
        with _principal_lock(dir_fd):
            doc = _read_doc_from_dir(dir_fd, clean_doc_id, owner)
            _check_cas(doc, expected_revision)
            target_index = next(
                (idx for idx, item in enumerate(doc.proposals) if item.proposal_id == clean_prop_id),
                None,
            )
            if target_index is None:
                raise BoardError("coedit_proposal_not_found", "Patch proposal not found", status_code=404)
            proposal = doc.proposals[target_index]
            if proposal.status != DocumentProposalStatus.PENDING:
                raise BoardError(
                    "coedit_proposal_already_decided",
                    f"Patch proposal is already {proposal.status.value}",
                    status_code=409,
                )
            now = _now_iso()
            proposals = list(doc.proposals)
            if not accept:
                proposals[target_index] = proposal.model_copy(
                    update={
                        "status": DocumentProposalStatus.REJECTED,
                        "decided_at": now,
                    }
                )
                updated = doc.model_copy(update={"proposals": proposals, "updated_at": now})
                _write_doc_to_dir(dir_fd, updated)
                return updated
            if len(doc.revisions) >= MAX_REVISIONS:
                raise BoardError(
                    "coedit_revision_limit_reached",
                    f"Document reached the maximum of {MAX_REVISIONS} revisions",
                    status_code=409,
                )
            current_section_body = _find_section_body(doc.markdown_body, proposal.section_heading)
            if current_section_body != proposal.base_section_body:
                raise BoardError(
                    "coedit_proposal_stale",
                    f"Section '{proposal.section_heading}' changed since proposal was created at revision {proposal.base_revision}",
                    status_code=409,
                    proposal_id=proposal.proposal_id,
                    base_revision=proposal.base_revision,
                    current_revision=doc.current_revision,
                )
            next_markdown = _validate_markdown(
                apply_section_patch(doc.markdown_body, proposal.section_heading, proposal.proposed_body)
            )
            next_rev_num = doc.current_revision + 1
            revision = DocumentRevision(
                revision=next_rev_num,
                author=DocumentAuthorKind.SERAPH,
                created_at=now,
                markdown_body=next_markdown,
                note=f"Accepted patch for section '{proposal.section_heading}'",
                proposal_id=proposal.proposal_id,
                content_sha256=_sha256_text(next_markdown),
            )
            proposals[target_index] = proposal.model_copy(
                update={
                    "status": DocumentProposalStatus.ACCEPTED,
                    "decided_at": now,
                    "applied_revision": next_rev_num,
                }
            )
            updated = doc.model_copy(
                update={
                    "current_revision": next_rev_num,
                    "markdown_body": next_markdown,
                    "sections": parse_markdown_sections(next_markdown),
                    "revisions": [*doc.revisions, revision],
                    "proposals": proposals,
                    "updated_at": now,
                }
            )
            _write_doc_to_dir(dir_fd, updated)
            return updated
    finally:
        os.close(dir_fd)


def revert_to_revision(
    owner: WorkBoardOwner,
    doc_id: str,
    expected_revision: int,
    target_revision: int,
) -> CoEditedDocument:
    """Append a new revision restoring content from ``target_revision`` (immutable history)."""
    clean_id = _validate_identifier(doc_id, field_name="doc_id")
    dir_fd = _open_principal_dir_fd(owner, create=False)
    if dir_fd is None:
        raise BoardError("coedit_document_not_found", "Co-edited document not found", status_code=404)
    try:
        with _principal_lock(dir_fd):
            doc = _read_doc_from_dir(dir_fd, clean_id, owner)
            _check_cas(doc, expected_revision)
            target = next((rev for rev in doc.revisions if rev.revision == target_revision), None)
            if target is None:
                raise BoardError(
                    "coedit_revision_not_found",
                    f"Revision {target_revision} does not exist",
                    status_code=404,
                )
            if len(doc.revisions) >= MAX_REVISIONS:
                raise BoardError(
                    "coedit_revision_limit_reached",
                    f"Document reached the maximum of {MAX_REVISIONS} revisions",
                    status_code=409,
                )
            now = _now_iso()
            next_rev_num = doc.current_revision + 1
            revision = DocumentRevision(
                revision=next_rev_num,
                author=DocumentAuthorKind.OPERATOR,
                created_at=now,
                markdown_body=target.markdown_body,
                note=f"Reverted to revision {target_revision}",
                reverted_from_revision=target_revision,
                content_sha256=_sha256_text(target.markdown_body),
            )
            updated = doc.model_copy(
                update={
                    "current_revision": next_rev_num,
                    "markdown_body": target.markdown_body,
                    "sections": parse_markdown_sections(target.markdown_body),
                    "revisions": [*doc.revisions, revision],
                    "updated_at": now,
                }
            )
            _write_doc_to_dir(dir_fd, updated)
            return updated
    finally:
        os.close(dir_fd)


def export_document_markdown(owner: WorkBoardOwner, doc_id: str) -> tuple[bytes, str]:
    """Export the document as safe Markdown bytes plus a sanitized filename."""
    doc = get_document(owner, doc_id)
    body = doc.markdown_body.rstrip()
    rendered = f"# {doc.title}\n\n{body}\n" if body else f"# {doc.title}\n"
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", doc.title).strip("-._")[:64] or doc.doc_id
    return rendered.encode("utf-8"), f"{slug}.md"


__all__ = [
    "COEDIT_ROOT_PARTS",
    "CoEditDocumentCreate",
    "CoEditOperatorEditRequest",
    "CoEditProposalCreateRequest",
    "CoEditProposalDecisionRequest",
    "CoEditRevertRequest",
    "CoEditedDocument",
    "CoEditedDocumentSummary",
    "DocumentAuthorKind",
    "DocumentProposalStatus",
    "DocumentRevision",
    "DocumentSection",
    "DocumentSectionPatchProposal",
    "apply_section_patch",
    "create_document",
    "decide_seraph_patch",
    "export_document_markdown",
    "get_document",
    "list_documents",
    "parse_markdown_sections",
    "propose_seraph_patch",
    "revert_to_revision",
]

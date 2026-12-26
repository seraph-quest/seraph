"""Reviewed SHA-256 and version-pinned local skill-package installer.

Hard invariants:
- Local bundles only: remote URLs and auto-update flags are rejected.
- Zero ambient authority: installing writes pinned files inertly under
  ``<workspace_capability_package_root>/skills/packages/<package_id>/<version>``
  and pins skill SHA-256 digests in ``skill_manager`` without registering
  manifests, tools, permissions, or runtime authority.
- Atomic ``O_NOFOLLOW`` + ``0o600`` writes with step-by-step directory walks
  from ``workspace_dir``, held ``base_fd``, and full rollback on failure.
- Fail-closed: no self-approval bypass on install for critical findings or
  frozen updates; immutable per ``package_id@version``.
"""
from __future__ import annotations

from enum import Enum
import errno
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from typing import Annotated, Any, Literal, Mapping, Sequence
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator

from config.settings import settings
from src.extensions.pack_scanner import (
    TrustFinding,
    TrustSeverity,
    scan_pack_trust_diff,
)
from src.extensions.registry import default_manifest_roots_for_workspace
from src.extensions.workspace_package import WORKSPACE_CAPABILITY_PACKAGE_DIRNAME
from src.skills.loader import parse_skill_content
from src.skills.manager import skill_manager

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "skill-package-bundle.v1"
MAX_PACKAGE_FILES = 32
MAX_SINGLE_FILE_BYTES = 262_144
MAX_PACKAGE_TOTAL_BYTES = 512 * 1024
MAX_PACKAGE_JSON_BYTES = 1024 * 1024
PIN_RECEIPT_FILENAME = ".pin.json"

_PACKAGE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_REMOTE_URL_KEYS: frozenset[str] = frozenset({
    "source_url",
    "remote_url",
    "url",
    "download_url",
    "registry_url",
    "git_url",
})
_SCANNABLE_SUFFIXES: frozenset[str] = frozenset({
    ".md",
    ".markdown",
    ".txt",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".py",
    ".sh",
})
_SEVERITY_ORDER: dict[TrustSeverity, int] = {
    TrustSeverity.INFO: 0,
    TrustSeverity.WARN: 1,
    TrustSeverity.HIGH: 2,
    TrustSeverity.CRITICAL: 3,
}

AllowedHost = Annotated[str, Field(min_length=1, max_length=253)]


class SkillPackageInstallPhase(str, Enum):
    """Lifecycle phase reported by the skill-package installer."""

    INSPECTED = "inspected"
    INSTALLED = "installed"


class SkillPackageInstallError(ValueError):
    """Structured fail-closed error emitted during inspection or install."""

    def __init__(
        self,
        code: str,
        status_code: int = 422,
        detail: str | None = None,
        *,
        report: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.detail = detail or code
        self.report = report
        super().__init__(self.detail)


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _encode_utf8_strict(text: str, *, error_code: str) -> bytes:
    try:
        return text.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise SkillPackageInstallError(
            error_code,
            422,
            "Package file content must be valid UTF-8 without lone surrogates.",
        ) from exc


def _normalize_relative_path(raw_path: str) -> str:
    candidate = raw_path.strip()
    if not candidate or raw_path != candidate:
        raise SkillPackageInstallError(
            "skill_package_path_invalid",
            422,
            "Package file paths must be non-empty relative paths without surrounding whitespace.",
        )
    if _CONTROL_CHAR_RE.search(candidate):
        raise SkillPackageInstallError(
            "skill_package_path_invalid",
            422,
            "Package file paths must not contain control characters.",
        )
    if "\\" in candidate or candidate.startswith("/") or os.path.isabs(candidate):
        raise SkillPackageInstallError(
            "skill_package_path_invalid",
            422,
            f"Absolute or backslash path rejected: '{candidate}'.",
        )
    win_path = PureWindowsPath(candidate)
    if win_path.is_absolute() or bool(win_path.drive):
        raise SkillPackageInstallError(
            "skill_package_path_invalid",
            422,
            f"Absolute or drive-qualified path rejected: '{candidate}'.",
        )
    parts = candidate.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise SkillPackageInstallError(
            "skill_package_path_traversal",
            422,
            f"Path traversal or empty/dot segment rejected: '{candidate}'.",
        )
    normalized = str(PurePosixPath(*parts))
    if normalized != candidate:
        raise SkillPackageInstallError(
            "skill_package_path_invalid",
            422,
            f"Non-canonical package path rejected: '{candidate}'.",
        )
    if normalized.casefold().endswith(PIN_RECEIPT_FILENAME):
        raise SkillPackageInstallError(
            "skill_package_path_reserved",
            422,
            "Path '.pin.json' is reserved for installer provenance receipts.",
        )
    return normalized


class SkillPackageFileEntry(BaseModel):
    """One validated UTF-8 regular file inside a local skill-package bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1, max_length=240)
    content: str
    is_symlink: Literal[False] = False

    @model_validator(mode="before")
    @classmethod
    def _reject_symlink_and_remote_fields(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            if value.get("is_symlink") is True:
                raise ValueError("skill_package_symlink_forbidden")
            for key in _REMOTE_URL_KEYS:
                if key in value:
                    raise ValueError("skill_package_remote_source_forbidden")
        return value

    @model_validator(mode="after")
    def _validate_entry(self) -> "SkillPackageFileEntry":
        _normalize_relative_path(self.path)
        encoded = _encode_utf8_strict(self.content, error_code="skill_package_invalid_utf8")
        if len(encoded) > MAX_SINGLE_FILE_BYTES:
            raise SkillPackageInstallError(
                "skill_package_file_too_large",
                422,
                f"Package file '{self.path}' exceeds {MAX_SINGLE_FILE_BYTES} bytes.",
            )
        return self


class SkillPackageBundle(BaseModel):
    """Closed, local-only, version-pinned skill-package bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    package_id: str = Field(min_length=1, max_length=64)
    version: str = Field(min_length=5, max_length=64)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    files: list[SkillPackageFileEntry] = Field(min_length=1, max_length=MAX_PACKAGE_FILES)
    auto_update: Literal[False] = False
    grants_authority: Literal[False] = False

    @model_validator(mode="before")
    @classmethod
    def _reject_disallowed_flags_and_remote_sources(cls, value: Any) -> Any:
        if isinstance(value, Mapping):
            for key in _REMOTE_URL_KEYS:
                if key in value:
                    raise ValueError("skill_package_remote_source_forbidden")
            if value.get("auto_update") is True:
                raise ValueError("skill_package_auto_update_forbidden")
            if value.get("grants_authority") is True:
                raise ValueError("skill_package_authority_grant_forbidden")
        return value

    @model_validator(mode="after")
    def _validate_bundle(self) -> "SkillPackageBundle":
        if not _PACKAGE_ID_RE.fullmatch(self.package_id) or ".." in self.package_id:
            raise SkillPackageInstallError(
                "skill_package_id_invalid",
                422,
                "package_id must match ^[a-z0-9][a-z0-9._-]{0,63}$ without '..'.",
            )
        if not _SEMVER_RE.fullmatch(self.version):
            raise SkillPackageInstallError(
                "skill_package_version_invalid",
                422,
                "version must be a valid semantic version (e.g. 1.0.0).",
            )
        if len(self.files) > MAX_PACKAGE_FILES:
            raise SkillPackageInstallError(
                "skill_package_too_many_files",
                422,
                f"Package exceeds maximum file count of {MAX_PACKAGE_FILES}.",
            )

        seen_paths: set[str] = set()
        seen_fold: set[str] = set()
        total_bytes = 0
        for entry in self.files:
            norm = _normalize_relative_path(entry.path)
            folded = norm.casefold()
            if norm in seen_paths or folded in seen_fold:
                raise SkillPackageInstallError(
                    "skill_package_duplicate_path",
                    422,
                    f"Duplicate or case-colliding package path: '{norm}'.",
                )
            seen_paths.add(norm)
            seen_fold.add(folded)
            total_bytes += len(_encode_utf8_strict(entry.content, error_code="skill_package_invalid_utf8"))
            if total_bytes > MAX_PACKAGE_TOTAL_BYTES:
                raise SkillPackageInstallError(
                    "skill_package_too_large",
                    422,
                    f"Package total size exceeds {MAX_PACKAGE_TOTAL_BYTES} bytes.",
                )
        return self


class SkillPackageFileScanResult(BaseModel):
    """Per-file digest and static trust-diff summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    size_bytes: int = Field(ge=0)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scanned: bool
    highest_severity: TrustSeverity = TrustSeverity.INFO
    finding_count: int = Field(ge=0)


class SkillPackageParsedSkill(BaseModel):
    """Skill metadata parsed statically from a markdown file in the bundle."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    path: str
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    requires_tools: list[str] = Field(default_factory=list)
    existing_pinned_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class SkillPackageInspectionReport(BaseModel):
    """Read-only inspection receipt returned before installation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: SkillPackageInstallPhase = SkillPackageInstallPhase.INSPECTED
    package_id: str
    version: str
    package_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    review_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_sha256_verified: bool
    file_count: int = Field(ge=1, le=MAX_PACKAGE_FILES)
    total_bytes: int = Field(ge=0, le=MAX_PACKAGE_TOTAL_BYTES)
    highest_severity: TrustSeverity
    has_critical_findings: bool
    update_frozen: bool
    freeze_reason: str | None = None
    can_install: bool
    findings: list[TrustFinding] = Field(default_factory=list)
    file_scans: list[SkillPackageFileScanResult] = Field(default_factory=list)
    parsed_skills: list[SkillPackageParsedSkill] = Field(default_factory=list)
    auto_update: Literal[False] = False
    grants_authority: Literal[False] = False
    runtime_authority_granted: list[str] = Field(default_factory=list)


class SkillPackageInspectRequest(BaseModel):
    """API request payload for zero-write package inspection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bundle: SkillPackageBundle
    previous_content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    allowed_hosts: list[AllowedHost] = Field(default_factory=list, max_length=64)


class SkillPackageInstallRequest(BaseModel):
    """API request payload requiring exact reviewed SHA-256 and review digest (no self-approval bypass)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bundle: SkillPackageBundle
    expected_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    review_digest: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    previous_content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    allowed_hosts: list[AllowedHost] = Field(default_factory=list, max_length=64)


class SkillPackageInstallResult(BaseModel):
    """Durable receipt emitted after atomic pinned installation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    phase: SkillPackageInstallPhase = SkillPackageInstallPhase.INSTALLED
    package_id: str
    version: str
    package_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    review_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    install_dir: str
    pin_receipt_path: str
    files_written: list[str]
    pinned_skills: dict[str, str]
    highest_severity: TrustSeverity = TrustSeverity.INFO
    has_critical_findings: bool = False
    finding_count: int = Field(default=0, ge=0)
    audit_logged: bool = True
    auto_update: Literal[False] = False
    grants_authority: Literal[False] = False
    runtime_authority_granted: list[str] = Field(default_factory=list)


def _file_sha256(content: str) -> tuple[str, int]:
    encoded = _encode_utf8_strict(content, error_code="skill_package_invalid_utf8")
    return hashlib.sha256(encoded).hexdigest(), len(encoded)


def compute_package_sha256(bundle: SkillPackageBundle) -> str:
    """Compute canonical deterministic SHA-256 over the normalized package bundle."""
    file_records: list[dict[str, Any]] = []
    for entry in sorted(bundle.files, key=lambda item: item.path):
        digest, size_bytes = _file_sha256(entry.content)
        file_records.append({
            "path": entry.path,
            "size_bytes": size_bytes,
            "content_sha256": digest,
        })
    payload = {
        "schema_version": SCHEMA_VERSION,
        "package_id": bundle.package_id,
        "version": bundle.version,
        "files": file_records,
        "auto_update": False,
        "grants_authority": False,
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _compute_review_digest(
    *,
    package_id: str,
    version: str,
    package_sha256: str,
    highest_severity: TrustSeverity,
    finding_codes: Sequence[str],
    parsed_skills: Sequence[SkillPackageParsedSkill],
) -> str:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "package_id": package_id,
        "version": version,
        "package_sha256": package_sha256,
        "highest_severity": highest_severity.value,
        "finding_codes": sorted(finding_codes),
        "parsed_skills": sorted(
            [
                {
                    "name": item.name,
                    "path": item.path,
                    "content_sha256": item.content_sha256,
                }
                for item in parsed_skills
            ],
            key=lambda row: (row["name"], row["path"]),
        ),
        "auto_update": False,
        "grants_authority": False,
    }
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


def _is_scannable_file(path: str) -> bool:
    name = PurePosixPath(path).name.casefold()
    suffix = PurePosixPath(path).suffix.casefold()
    return name == "skill.md" or suffix in _SCANNABLE_SUFFIXES


def _is_skill_markdown(path: str) -> bool:
    posix = PurePosixPath(path)
    return posix.name.casefold() == "skill.md" or posix.suffix.casefold() == ".md"


def _package_prefix_segments() -> tuple[str, ...]:
    return ("extensions", WORKSPACE_CAPABILITY_PACKAGE_DIRNAME, "skills", "packages")


def _open_workspace_root_nofollow(workspace_dir: str) -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    odir = getattr(os, "O_DIRECTORY", 0)
    root = Path(workspace_dir)
    try:
        st = os.lstat(root)
    except FileNotFoundError as exc:
        raise SkillPackageInstallError(
            "skill_package_workspace_missing",
            409,
            "Workspace directory does not exist.",
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SkillPackageInstallError(
            "skill_package_symlink_forbidden",
            409,
            "Workspace root must be a real directory (not a symlink).",
        )
    try:
        return os.open(root, os.O_RDONLY | odir | nofollow)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkillPackageInstallError(
                "skill_package_symlink_forbidden",
                409,
                "Workspace root cannot be a symlink.",
            ) from exc
        raise


def _open_rel_dir_nofollow(parent_fd: int, segments: Sequence[str], *, create: bool) -> int:
    """Walk/create relative directory segments starting strictly from an open ``parent_fd``."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    odir = getattr(os, "O_DIRECTORY", 0)
    current_fd = os.dup(parent_fd)
    try:
        for segment in segments:
            try:
                st = os.lstat(segment, dir_fd=current_fd)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    raise SkillPackageInstallError(
                        "skill_package_symlink_forbidden",
                        409,
                        f"Unsafe directory entry encountered: '{segment}'.",
                    )
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(segment, mode=0o700, dir_fd=current_fd)
            try:
                next_fd = os.open(segment, os.O_RDONLY | odir | nofollow, dir_fd=current_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise SkillPackageInstallError(
                        "skill_package_symlink_forbidden",
                        409,
                        f"Symlink directory entry encountered: '{segment}'.",
                    ) from exc
                raise
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def _read_regular_file_bounded_fd(dir_fd: int, file_name: str, *, max_bytes: int) -> bytes:
    """Read a regular file relative to ``dir_fd`` with O_NOFOLLOW, O_NONBLOCK, fstat, and byte cap."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    try:
        st = os.lstat(file_name, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SkillPackageInstallError(
            "skill_package_symlink_forbidden",
            409,
            f"Entry '{file_name}' must be a regular file (not a symlink or special file).",
        )
    try:
        fd = os.open(file_name, os.O_RDONLY | nofollow | nonblock, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SkillPackageInstallError(
                "skill_package_symlink_forbidden",
                409,
                f"Symlink detected at '{file_name}'.",
            ) from exc
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise SkillPackageInstallError(
                "skill_package_symlink_forbidden",
                409,
                f"Opened entry '{file_name}' is not a regular file.",
            )
        if fst.st_size > max_bytes:
            raise SkillPackageInstallError(
                "skill_package_file_too_large",
                409,
                f"Existing file '{file_name}' exceeds {max_bytes} byte limit.",
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise SkillPackageInstallError(
                "skill_package_file_too_large",
                409,
                f"Existing file '{file_name}' grew past {max_bytes} byte limit.",
            )
        return raw
    finally:
        if fd >= 0:
            os.close(fd)


def _walk_existing_files_fd(root_fd: int, prefix: str = "") -> set[str]:
    """Collect relative file paths under ``root_fd`` while rejecting symlinks/special entries."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    odir = getattr(os, "O_DIRECTORY", 0)
    found: set[str] = set()
    for name in sorted(os.listdir(root_fd)):
        if name in {".", ".."}:
            continue
        rel = f"{prefix}/{name}" if prefix else name
        st = os.lstat(name, dir_fd=root_fd)
        if stat.S_ISLNK(st.st_mode):
            raise SkillPackageInstallError(
                "skill_package_symlink_forbidden",
                409,
                f"Symlink detected in package directory: '{rel}'.",
            )
        if stat.S_ISDIR(st.st_mode):
            child_fd = os.open(name, os.O_RDONLY | odir | nofollow, dir_fd=root_fd)
            try:
                found.update(_walk_existing_files_fd(child_fd, rel))
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(st.st_mode):
            found.add(rel)
        else:
            raise SkillPackageInstallError(
                "skill_package_symlink_forbidden",
                409,
                f"Non-regular file detected in package directory: '{rel}'.",
            )
    return found


def _read_pin_receipt_fd(dir_fd: int) -> dict[str, Any] | None:
    try:
        raw = _read_regular_file_bounded_fd(
            dir_fd, PIN_RECEIPT_FILENAME, max_bytes=MAX_SINGLE_FILE_BYTES
        )
    except FileNotFoundError:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SkillPackageInstallError(
            "skill_package_version_immutable",
            409,
            "Existing .pin.json receipt is unreadable or corrupted.",
        ) from exc
    if not isinstance(parsed, dict):
        raise SkillPackageInstallError(
            "skill_package_version_immutable",
            409,
            "Existing .pin.json receipt must be a JSON object.",
        )
    return parsed


def _discover_disk_prior_version_sha(
    workspace_dir: str | None,
    package_id: str,
    version: str,
) -> tuple[str | None, str | None]:
    """Read prior on-disk ``.pin.json`` SHA-256s without creating directories.

    Returns ``(same_version_sha256, sibling_version_sha256)``.
    """
    if not workspace_dir:
        return None, None
    try:
        ws_fd = _open_workspace_root_nofollow(workspace_dir)
    except SkillPackageInstallError:
        return None, None
    try:
        try:
            pkg_parent_fd = _open_rel_dir_nofollow(
                ws_fd, (*_package_prefix_segments(), package_id), create=False
            )
        except FileNotFoundError:
            return None, None
        same_sha: str | None = None
        sibling_sha: str | None = None
        try:
            for entry_name in sorted(os.listdir(pkg_parent_fd)):
                if entry_name in {".", ".."}:
                    continue
                st = os.lstat(entry_name, dir_fd=pkg_parent_fd)
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    continue
                ver_fd = _open_rel_dir_nofollow(pkg_parent_fd, (entry_name,), create=False)
                try:
                    receipt = _read_pin_receipt_fd(ver_fd)
                finally:
                    os.close(ver_fd)
                if receipt is None:
                    continue
                sha = str(receipt.get("package_sha256") or "").strip().lower()
                if not _SHA256_RE.fullmatch(sha):
                    continue
                if entry_name == version:
                    same_sha = sha
                elif sibling_sha is None:
                    sibling_sha = sha
        finally:
            os.close(pkg_parent_fd)
        return same_sha, sibling_sha
    finally:
        os.close(ws_fd)


def inspect_skill_package(
    bundle: SkillPackageBundle,
    *,
    previous_content_sha256: str | None = None,
    allowed_hosts: Sequence[str] = (),
    workspace_dir: str | None = None,
) -> SkillPackageInspectionReport:
    """Inspect and trust-diff a skill-package bundle with zero disk writes."""
    package_sha256 = compute_package_sha256(bundle)
    expected_verified = False
    if bundle.expected_sha256 is not None:
        normalized_expected = bundle.expected_sha256.strip().lower()
        if not hmac.compare_digest(package_sha256, normalized_expected):
            raise SkillPackageInstallError(
                "skill_package_sha256_mismatch",
                409,
                "Bundle content SHA-256 does not match bundle.expected_sha256.",
            )
        expected_verified = True

    findings: list[TrustFinding] = []
    file_scans: list[SkillPackageFileScanResult] = []
    parsed_skills: list[SkillPackageParsedSkill] = []
    seen_skill_names: dict[str, str] = {}
    highest = TrustSeverity.INFO
    total_bytes = 0
    update_frozen = False
    freeze_reason: str | None = None

    for entry in sorted(bundle.files, key=lambda item: item.path):
        file_sha, size_bytes = _file_sha256(entry.content)
        total_bytes += size_bytes
        scanned = _is_scannable_file(entry.path)
        file_findings: list[TrustFinding] = []
        file_highest = TrustSeverity.INFO

        if scanned:
            report = scan_pack_trust_diff(
                content=entry.content,
                allowed_hosts=allowed_hosts,
            )
            file_highest = report.highest_severity
            for finding in report.findings:
                scoped_finding = finding.model_copy(
                    update={"message": f"[{entry.path}] {finding.message}"[:512]}
                )
                file_findings.append(scoped_finding)
            if report.update_frozen and not update_frozen:
                update_frozen = True
                freeze_reason = report.freeze_reason
            if _SEVERITY_ORDER[file_highest] > _SEVERITY_ORDER[highest]:
                highest = file_highest

        findings.extend(file_findings)
        file_scans.append(
            SkillPackageFileScanResult(
                path=entry.path,
                size_bytes=size_bytes,
                content_sha256=file_sha,
                scanned=scanned,
                highest_severity=file_highest,
                finding_count=len(file_findings),
            )
        )

        if _is_skill_markdown(entry.path):
            parse_errors: list[dict[str, str]] = []
            skill = parse_skill_content(entry.content, path=entry.path, errors=parse_errors)
            if skill is not None:
                clean_name = skill.name.strip()
                if not clean_name or skill.name != clean_name:
                    raise SkillPackageInstallError(
                        "skill_package_skill_name_invalid",
                        422,
                        f"Skill name in '{entry.path}' must not have leading or trailing whitespace.",
                    )
                prior_path = seen_skill_names.get(clean_name)
                if prior_path is not None:
                    raise SkillPackageInstallError(
                        "skill_package_duplicate_skill_name",
                        422,
                        f"Duplicate skill name '{clean_name}' found in '{prior_path}' and '{entry.path}'.",
                    )
                seen_skill_names[clean_name] = entry.path
                existing_pin = skill_manager.get_pinned_digest(clean_name)
                parsed_skills.append(
                    SkillPackageParsedSkill(
                        name=clean_name,
                        path=entry.path,
                        content_sha256=file_sha,
                        requires_tools=list(skill.requires_tools),
                        existing_pinned_digest=existing_pin,
                    )
                )

    same_ver_sha, sibling_ver_sha = _discover_disk_prior_version_sha(
        workspace_dir, bundle.package_id, bundle.version
    )
    if same_ver_sha is not None and not hmac.compare_digest(same_ver_sha, package_sha256):
        update_frozen = True
        freeze_reason = (
            f"Package version {bundle.package_id}@{bundle.version} is immutable and already "
            "pinned to a different package_sha256."
        )
    elif sibling_ver_sha is not None and not hmac.compare_digest(sibling_ver_sha, package_sha256):
        update_frozen = True
        freeze_reason = (
            f"Package update frozen: a prior installed version of '{bundle.package_id}' "
            "has a different package_sha256."
        )
    elif previous_content_sha256 is not None:
        normalized_prev = previous_content_sha256.strip().lower()
        if not hmac.compare_digest(normalized_prev, package_sha256):
            update_frozen = True
            freeze_reason = (
                "Package update frozen: package_sha256 changed from previous_content_sha256."
            )

    has_critical = any(f.severity == TrustSeverity.CRITICAL for f in findings)
    review_digest = _compute_review_digest(
        package_id=bundle.package_id,
        version=bundle.version,
        package_sha256=package_sha256,
        highest_severity=highest,
        finding_codes=[f"{f.category.value}:{f.code}" for f in findings],
        parsed_skills=parsed_skills,
    )
    can_install = not update_frozen and not has_critical

    return SkillPackageInspectionReport(
        phase=SkillPackageInstallPhase.INSPECTED,
        package_id=bundle.package_id,
        version=bundle.version,
        package_sha256=package_sha256,
        review_digest=review_digest,
        expected_sha256_verified=expected_verified,
        file_count=len(bundle.files),
        total_bytes=total_bytes,
        highest_severity=highest,
        has_critical_findings=has_critical,
        update_frozen=update_frozen,
        freeze_reason=freeze_reason,
        can_install=can_install,
        findings=findings,
        file_scans=file_scans,
        parsed_skills=parsed_skills,
        auto_update=False,
        grants_authority=False,
        runtime_authority_granted=[],
    )


def _atomic_write_in_dir_fd(dir_fd: int, file_name: str, data: bytes) -> None:
    """Atomically write ``data`` to ``file_name`` inside ``dir_fd`` (0o600, O_NOFOLLOW, fsync)."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        existing = os.lstat(file_name, dir_fd=dir_fd)
        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
            raise SkillPackageInstallError(
                "skill_package_symlink_forbidden",
                409,
                f"Existing destination entry is not a regular file: '{file_name}'.",
            )
    except FileNotFoundError:
        pass

    tmp_name = f".pkg-{uuid.uuid4().hex}.tmp"
    descriptor = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
        0o600,
        dir_fd=dir_fd,
    )
    tmp_created = True
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            pre_replace = os.lstat(file_name, dir_fd=dir_fd)
            if stat.S_ISLNK(pre_replace.st_mode):
                raise SkillPackageInstallError(
                    "skill_package_symlink_forbidden",
                    409,
                    f"Symlink detected at destination '{file_name}'.",
                )
        except FileNotFoundError:
            pass
        os.replace(tmp_name, file_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_created = False
        os.fsync(dir_fd)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


def _ensure_skill_manager_initialized(workspace_dir: str) -> None:
    expected_ws = Path(workspace_dir).resolve()
    if skill_manager._config_path:
        active_ws = Path(skill_manager._config_path).resolve().parent
        if active_ws != expected_ws:
            raise SkillPackageInstallError(
                "skill_package_workspace_mismatch",
                409,
                "Active skill manager is bound to a different workspace directory.",
            )
        return
    skill_manager.init(
        os.path.join(workspace_dir, "skills"),
        manifest_roots=default_manifest_roots_for_workspace(workspace_dir),
    )


def _rollback_written_files(
    base_fd: int,
    prior_snapshots: Mapping[str, bytes | None],
) -> None:
    for rel_path, prior in prior_snapshots.items():
        parts = PurePosixPath(rel_path).parts
        try:
            dir_fd = _open_rel_dir_nofollow(base_fd, parts[:-1], create=False)
        except (OSError, SkillPackageInstallError) as exc:
            logger.warning("Rollback skipped directory for %s: %s", rel_path, exc)
            continue
        try:
            if prior is None:
                try:
                    os.unlink(parts[-1], dir_fd=dir_fd)
                except OSError as exc:
                    logger.warning("Rollback unlink failed for %s: %s", rel_path, exc)
            else:
                _atomic_write_in_dir_fd(dir_fd, parts[-1], prior)
        except (OSError, SkillPackageInstallError) as exc:
            logger.warning("Rollback restore failed for %s: %s", rel_path, exc)
        finally:
            os.close(dir_fd)


def _verify_existing_target_dir(
    base_fd: int,
    *,
    expected_files: set[str],
    expected_package_sha256: str,
    package_id: str,
    version: str,
) -> None:
    """Verify existing files and `.pin.json` inside held `base_fd` before any write."""
    existing_files = _walk_existing_files_fd(base_fd)
    receipt = _read_pin_receipt_fd(base_fd)
    if receipt is not None:
        recorded_sha = str(receipt.get("package_sha256") or "").strip().lower()
        if not _SHA256_RE.fullmatch(recorded_sha) or not hmac.compare_digest(
            recorded_sha, expected_package_sha256
        ):
            raise SkillPackageInstallError(
                "skill_package_version_immutable",
                409,
                f"Package {package_id}@{version} already exists with a different package_sha256.",
            )
        allowed = expected_files | {PIN_RECEIPT_FILENAME}
        unexpected = sorted(existing_files - allowed)
        if unexpected:
            raise SkillPackageInstallError(
                "skill_package_unexpected_existing_file",
                409,
                f"Unexpected existing file(s) in {package_id}@{version}: {', '.join(unexpected[:5])}.",
            )
    elif existing_files:
        raise SkillPackageInstallError(
            "skill_package_unexpected_existing_file",
            409,
            f"Destination {package_id}@{version} already contains unpinned files.",
        )


def install_skill_package(
    request: SkillPackageInstallRequest,
    *,
    workspace_dir: str | None = None,
    allowed_hosts: Sequence[str] | None = None,
) -> SkillPackageInstallResult:
    """Install a reviewed, SHA-256/version-pinned skill package with zero authority."""
    effective_ws = workspace_dir or settings.workspace_dir
    effective_hosts = tuple(request.allowed_hosts if allowed_hosts is None else allowed_hosts)

    _ensure_skill_manager_initialized(effective_ws)
    if skill_manager._config_load_error is not None:
        raise SkillPackageInstallError(
            "skills_config_unreadable",
            503,
            "Skills configuration is unreadable or tampered; resolve skills-config.json before installing.",
        )

    report = inspect_skill_package(
        request.bundle,
        previous_content_sha256=request.previous_content_sha256,
        allowed_hosts=effective_hosts,
        workspace_dir=effective_ws,
    )

    normalized_expected = request.expected_sha256.strip().lower()
    if not hmac.compare_digest(report.package_sha256, normalized_expected):
        raise SkillPackageInstallError(
            "skill_package_sha256_mismatch",
            409,
            "Package SHA-256 does not match expected_sha256.",
            report=report.model_dump(mode="json"),
        )
    normalized_review = request.review_digest.strip().lower()
    if not hmac.compare_digest(report.review_digest, normalized_review):
        raise SkillPackageInstallError(
            "skill_package_review_digest_mismatch",
            409,
            "Package review_digest does not match the current inspection result.",
            report=report.model_dump(mode="json"),
        )
    if report.update_frozen:
        raise SkillPackageInstallError(
            "skill_package_update_frozen",
            409,
            report.freeze_reason or "Skill package update is frozen pending re-approval.",
            report=report.model_dump(mode="json"),
        )
    if report.has_critical_findings or not report.can_install:
        raise SkillPackageInstallError(
            "skill_package_critical_findings_blocked",
            409,
            "Skill package has critical findings and cannot be installed.",
            report=report.model_dump(mode="json"),
        )

    install_segments = (*_package_prefix_segments(), request.bundle.package_id, request.bundle.version)
    resolved_target_root = (Path(effective_ws) / Path(*install_segments)).resolve()

    for parsed in report.parsed_skills:
        clean_name = parsed.name.strip()
        if clean_name in skill_manager._quarantined_skills:
            raise SkillPackageInstallError(
                "skill_package_skill_quarantined",
                409,
                f"Skill '{clean_name}' is quarantined and cannot be pinned by package install.",
            )
        existing_pin = skill_manager.get_pinned_digest(clean_name)
        if existing_pin is not None and not hmac.compare_digest(existing_pin.lower(), parsed.content_sha256):
            raise SkillPackageInstallError(
                "skill_package_skill_collision",
                409,
                f"Skill '{clean_name}' is already pinned to a different SHA-256 digest.",
            )
        loaded_skill = skill_manager.get_skill(clean_name)
        if loaded_skill is not None:
            loaded_sha = str(loaded_skill.content_sha256 or "").strip().lower()
            expected_path = (resolved_target_root / parsed.path).resolve()
            loaded_path = Path(loaded_skill.file_path).resolve() if loaded_skill.file_path else None
            if (
                not loaded_sha
                or not hmac.compare_digest(loaded_sha, parsed.content_sha256)
                or loaded_path != expected_path
            ):
                raise SkillPackageInstallError(
                    "skill_package_skill_collision",
                    409,
                    f"Active skill '{clean_name}' already exists outside this package or with different content.",
                )

    ws_fd = _open_workspace_root_nofollow(effective_ws)
    base_fd = -1
    prior_snapshots: dict[str, bytes | None] = {}
    written_files: list[str] = []
    prior_pins: dict[str, str | None] = {}
    pinned_skills: dict[str, str] = {}

    try:
        base_fd = _open_rel_dir_nofollow(ws_fd, install_segments, create=True)
        expected_file_set = {entry.path for entry in request.bundle.files}
        _verify_existing_target_dir(
            base_fd,
            expected_files=expected_file_set,
            expected_package_sha256=report.package_sha256,
            package_id=request.bundle.package_id,
            version=request.bundle.version,
        )

        for entry in sorted(request.bundle.files, key=lambda item: item.path):
            parts = PurePosixPath(entry.path).parts
            dir_fd = _open_rel_dir_nofollow(base_fd, parts[:-1], create=True)
            try:
                try:
                    prior_snapshots[entry.path] = _read_regular_file_bounded_fd(
                        dir_fd, parts[-1], max_bytes=MAX_SINGLE_FILE_BYTES
                    )
                except FileNotFoundError:
                    prior_snapshots[entry.path] = None
                encoded = _encode_utf8_strict(entry.content, error_code="skill_package_invalid_utf8")
                _atomic_write_in_dir_fd(dir_fd, parts[-1], encoded)
                written_files.append(entry.path)
            finally:
                os.close(dir_fd)

        pin_map = {
            parsed.name.strip(): parsed.content_sha256
            for parsed in sorted(report.parsed_skills, key=lambda item: item.name.strip())
        }
        receipt_payload = {
            "schema_version": SCHEMA_VERSION,
            "package_id": request.bundle.package_id,
            "version": request.bundle.version,
            "package_sha256": report.package_sha256,
            "review_digest": report.review_digest,
            "files": [scan.model_dump(mode="json") for scan in report.file_scans],
            "pinned_skills": pin_map,
            "auto_update": False,
            "grants_authority": False,
            "runtime_authority_granted": [],
        }
        receipt_bytes = _canonical_json_bytes(receipt_payload) + b"\n"
        try:
            prior_snapshots[PIN_RECEIPT_FILENAME] = _read_regular_file_bounded_fd(
                base_fd, PIN_RECEIPT_FILENAME, max_bytes=MAX_SINGLE_FILE_BYTES
            )
        except FileNotFoundError:
            prior_snapshots[PIN_RECEIPT_FILENAME] = None
        _atomic_write_in_dir_fd(base_fd, PIN_RECEIPT_FILENAME, receipt_bytes)

        for skill_name, digest in pin_map.items():
            prior_pins[skill_name] = skill_manager.get_pinned_digest(skill_name)
            skill_manager.pin_skill_digest(skill_name, digest)
            pinned_skills[skill_name] = digest
    except Exception:
        for skill_name, prior_digest in prior_pins.items():
            try:
                if prior_digest is not None:
                    skill_manager.pin_skill_digest(skill_name, prior_digest)
                else:
                    skill_manager.unpin_skill_digest(skill_name)
            except (OSError, ValueError) as exc:
                logger.warning("Pin rollback failed for %s: %s", skill_name, exc)
        if base_fd >= 0 and prior_snapshots:
            _rollback_written_files(base_fd, prior_snapshots)
        raise
    finally:
        if base_fd >= 0:
            os.close(base_fd)
        os.close(ws_fd)

    rel_install_dir = str(PurePosixPath(*install_segments))
    return SkillPackageInstallResult(
        phase=SkillPackageInstallPhase.INSTALLED,
        package_id=request.bundle.package_id,
        version=request.bundle.version,
        package_sha256=report.package_sha256,
        review_digest=report.review_digest,
        install_dir=rel_install_dir,
        pin_receipt_path=f"{rel_install_dir}/{PIN_RECEIPT_FILENAME}",
        files_written=written_files,
        pinned_skills=pinned_skills,
        highest_severity=report.highest_severity,
        has_critical_findings=report.has_critical_findings,
        finding_count=len(report.findings),
        audit_logged=True,
        auto_update=False,
        grants_authority=False,
        runtime_authority_granted=[],
    )


__all__ = [
    "AllowedHost",
    "MAX_PACKAGE_FILES",
    "MAX_PACKAGE_JSON_BYTES",
    "MAX_PACKAGE_TOTAL_BYTES",
    "MAX_SINGLE_FILE_BYTES",
    "PIN_RECEIPT_FILENAME",
    "SCHEMA_VERSION",
    "SkillPackageBundle",
    "SkillPackageFileEntry",
    "SkillPackageFileScanResult",
    "SkillPackageInspectRequest",
    "SkillPackageInspectionReport",
    "SkillPackageInstallError",
    "SkillPackageInstallPhase",
    "SkillPackageInstallRequest",
    "SkillPackageInstallResult",
    "SkillPackageParsedSkill",
    "compute_package_sha256",
    "inspect_skill_package",
    "install_skill_package",
]

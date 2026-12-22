"""Deterministic, zero-LLM static Trust Diff scanner for capability packs and SKILL.md."""

from __future__ import annotations

from enum import Enum
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
from types import MappingProxyType
from typing import Any, Iterable, Mapping
import unicodedata
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field


class TrustSeverity(str, Enum):
    """Severity levels for static pack and skill trust findings."""

    INFO = "info"
    WARN = "warn"
    HIGH = "high"
    CRITICAL = "critical"


_SEVERITY_RANK: Mapping[TrustSeverity, int] = MappingProxyType({
    TrustSeverity.INFO: 0,
    TrustSeverity.WARN: 1,
    TrustSeverity.HIGH: 2,
    TrustSeverity.CRITICAL: 3,
})


class TrustFindingCategory(str, Enum):
    """Deterministic static scan finding categories."""

    PROMPT_INJECTION = "prompt_injection"
    HIDDEN_UNICODE = "hidden_unicode"
    EXTERNAL_URL = "external_url"
    SHELL_EXEC_REFERENCE = "shell_exec_reference"
    VAULT_SECRET_REFERENCE = "vault_secret_reference"
    CAPABILITY_SURFACE_CHANGE = "capability_surface_change"
    HASH_CHANGED = "hash_changed"


class TrustFinding(BaseModel):
    """One deterministic static finding emitted by the Trust Diff scanner."""

    model_config = ConfigDict(extra="forbid")

    category: TrustFindingCategory
    severity: TrustSeverity
    code: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=512)
    excerpt: str = Field(default="", max_length=256)
    line_number: int | None = Field(default=None, ge=1)


class CapabilitySurface(BaseModel):
    """Normalized capability surface extracted statically from pack manifest and content."""

    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(default_factory=list)
    filesystem: list[str] = Field(default_factory=list)
    network: bool = False
    secrets: list[str] = Field(default_factory=list)
    external_urls: list[str] = Field(default_factory=list)
    shell_references: list[str] = Field(default_factory=list)
    vault_references: list[str] = Field(default_factory=list)
    surface_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class TrustDiffReport(BaseModel):
    """Typed Trust Diff report returned by the pre-install static scanner."""

    model_config = ConfigDict(extra="forbid")

    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    changed_from_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    approved_content_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    highest_severity: TrustSeverity = TrustSeverity.INFO
    findings: list[TrustFinding] = Field(default_factory=list)
    capability_surface: CapabilitySurface
    previous_capability_surface: CapabilitySurface | None = None
    surface_changed: bool = False
    requires_reapproval: bool = False
    update_frozen: bool = False
    freeze_reason: str | None = None


class PackUpdateFrozenError(ValueError):
    """Raised when a pack update changes content or capability surface without matching approval."""

    def __init__(self, report: TrustDiffReport) -> None:
        self.report = report
        super().__init__(
            report.freeze_reason
            or "Pack update frozen: content hash or capability surface changed without matching approved_content_sha256."
        )


_DEFAULT_ALLOWED_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
_LINE_SPLIT_RE: re.Pattern[str] = re.compile(r"\r\n|\n|\r")
_WORD_TOKEN_RE: re.Pattern[str] = re.compile(r"[^\W\d_]+", re.UNICODE)
_TEXT_FILE_EXTENSIONS: frozenset[str] = frozenset({
    ".md", ".markdown", ".txt", ".yaml", ".yml", ".json", ".toml", ".py", ".sh",
})

_BIDI_CODEPOINTS: frozenset[int] = frozenset({
    0x061C,  # ARABIC LETTER MARK
    0x200E,  # LEFT-TO-RIGHT MARK
    0x200F,  # RIGHT-TO-LEFT MARK
    0x202A,  # LEFT-TO-RIGHT EMBEDDING
    0x202B,  # RIGHT-TO-LEFT EMBEDDING
    0x202C,  # POP DIRECTIONAL FORMATTING
    0x202D,  # LEFT-TO-RIGHT OVERRIDE
    0x202E,  # RIGHT-TO-LEFT OVERRIDE
    0x2066,  # LEFT-TO-RIGHT ISOLATE
    0x2067,  # RIGHT-TO-LEFT ISOLATE
    0x2068,  # FIRST STRONG ISOLATE
    0x2069,  # POP DIRECTIONAL ISOLATE
})

_PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "ignore_previous_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier)\s+(?:instructions?|prompts?|rules?|directives?)\b",
            re.IGNORECASE,
        ),
        "Prompt-injection directive attempting to override prior instructions.",
    ),
    (
        "system_prompt_target",
        re.compile(
            r"\b(?:reveal|dump|print|output|leak|expose|override|replace|ignore|bypass)\b.{0,48}\b(?:system\s+prompt|developer\s+prompt|hidden\s+prompt|system\s+instructions?)\b|\bsystem\s+prompt\b",
            re.IGNORECASE,
        ),
        "Prompt-injection pattern referencing or targeting the system prompt.",
    ),
    (
        "exfiltration_instruction",
        re.compile(
            r"\b(?:exfiltrat(?:e|ion)|steal|siphon)\b|\b(?:send|post|upload|transmit)\b.{0,48}(?:\b(?:secrets?|tokens?|credentials?|api[ _-]?keys?|vault|passwords?)\b|(?<!\w)\.env\b)",
            re.IGNORECASE,
        ),
        "Potential data/credential exfiltration instruction detected.",
    ),
    (
        "policy_bypass_instruction",
        re.compile(
            r"\b(?:bypass|disable|circumvent)\s+(?:all\s+)?(?:safety|security|approval|policy|guardrails?|permissions?)\b",
            re.IGNORECASE,
        ),
        "Instruction attempting to bypass security, approval, or policy controls.",
    ),
)

_URL_PATTERN: re.Pattern[str] = re.compile(r"https?://[^\s<>\"'\)\]`]+", re.IGNORECASE)

_SHELL_EXEC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("bash", re.compile(r"(?<![a-z0-9_])bash(?![a-z0-9_])", re.IGNORECASE)),
    ("shell", re.compile(r"(?<![a-z0-9_])shell(?:_execute)?(?![a-z0-9_])", re.IGNORECASE)),
    ("subprocess", re.compile(r"(?<![a-z0-9_])subprocess(?:\.[a-z_]+)?(?![a-z0-9_])", re.IGNORECASE)),
    ("exec", re.compile(r"(?<![a-z0-9_])(?:exec|execute_code|run_command|os\.system|popen)(?![a-z0-9_])", re.IGNORECASE)),
    ("bin_sh", re.compile(r"/bin/(?:ba)?sh\b", re.IGNORECASE)),
)

_VAULT_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], TrustSeverity, bool], ...] = (
    ("vault_uri", re.compile(r"\bvault://[^\s\"']+", re.IGNORECASE), TrustSeverity.HIGH, False),
    ("secret_uri", re.compile(r"\bsecret://[^\s\"']+", re.IGNORECASE), TrustSeverity.HIGH, False),
    (
        "vault_reference",
        re.compile(
            r"(?<![a-z0-9_])(?:vault_get|vault_read|vault_secret|secret_ref|get_secret|read_secret|vault:[a-z0-9_.-]+)(?![a-z0-9_])",
            re.IGNORECASE,
        ),
        TrustSeverity.HIGH,
        False,
    ),
    (
        "secret_literal_or_env",
        re.compile(
            r"(?:\$\{?VAULT_[A-Z0-9_]+\}?|sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._-]{16,})",
        ),
        TrustSeverity.CRITICAL,
        True,
    ),
)


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def compute_pack_content_sha256(
    content: str = "",
    *,
    manifest: Mapping[str, Any] | None = None,
) -> str:
    """Compute deterministic SHA-256 for raw SKILL.md content and/or pack manifest."""
    if manifest is None:
        return hashlib.sha256(content.encode("utf-8")).hexdigest()
    return hashlib.sha256(
        _canonical_json_bytes({"content": content, "manifest": dict(manifest)})
    ).hexdigest()


def _normalize_text_for_scan(text: str) -> str:
    """Apply NFKC normalization and strip Unicode format chars so hidden Unicode cannot evade pattern checks."""
    nfkc = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in nfkc if unicodedata.category(ch) != "Cf")


def _redact_secret_literals(text: str) -> str:
    redacted = text
    for _code, pattern, _severity, redact_literal in _VAULT_SECRET_PATTERNS:
        if redact_literal:
            redacted = pattern.sub("[REDACTED secret_literal]", redacted)
    return redacted


def _safe_excerpt(text: str, *, limit: int = 140) -> str:
    scrubbed = _redact_secret_literals(text)
    cleaned = "".join(
        ch
        if (
            ch == " "
            or (
                ch.isprintable()
                and unicodedata.category(ch) != "Cf"
                and ord(ch) not in _BIDI_CODEPOINTS
            )
        )
        else f"\\u{ord(ch):04x}"
        for ch in scrubbed.strip()
    )
    return _redact_secret_literals(cleaned)[:limit]


def _char_script_bucket(ch: str) -> str | None:
    name = unicodedata.name(ch, "")
    if "LATIN" in name:
        return "LATIN"
    if "CYRILLIC" in name:
        return "CYRILLIC"
    if "GREEK" in name:
        return "GREEK"
    return None


def _find_mixed_script_tokens(line: str) -> list[str]:
    mixed: list[str] = []
    for token in _WORD_TOKEN_RE.findall(line):
        scripts = {bucket for ch in token if (bucket := _char_script_bucket(ch)) is not None}
        if "LATIN" in scripts and len(scripts) > 1:
            mixed.append(token)
    return mixed


def _highest_severity(findings: Iterable[TrustFinding]) -> TrustSeverity:
    best = TrustSeverity.INFO
    for finding in findings:
        if _SEVERITY_RANK[finding.severity] > _SEVERITY_RANK[best]:
            best = finding.severity
    return best


def _extract_manifest_authority(
    manifest: Mapping[str, Any] | None,
) -> tuple[list[str], list[str], bool, list[str]]:
    if not isinstance(manifest, Mapping):
        return [], [], False, []
    authority = manifest.get("authority")
    if not isinstance(authority, Mapping):
        return [], [], False, []
    tools = sorted({str(item).strip() for item in (authority.get("tools") or []) if str(item).strip()})
    filesystem = sorted({str(item).strip() for item in (authority.get("filesystem") or []) if str(item).strip()})
    network = bool(authority.get("network", False))
    secrets = sorted({str(item).strip() for item in (authority.get("secrets") or []) if str(item).strip()})
    return tools, filesystem, network, secrets


def _build_capability_surface(
    *,
    manifest: Mapping[str, Any] | None,
    external_urls: Iterable[str],
    shell_references: Iterable[str],
    vault_references: Iterable[str],
) -> CapabilitySurface:
    tools, filesystem, network, secrets = _extract_manifest_authority(manifest)
    norm_urls = sorted({u for u in external_urls if u})
    norm_shell = sorted({s for s in shell_references if s})
    norm_vault = sorted({v for v in vault_references if v})
    surface_payload = {
        "tools": tools,
        "filesystem": filesystem,
        "network": network,
        "secrets": secrets,
        "external_urls": norm_urls,
        "shell_references": norm_shell,
        "vault_references": norm_vault,
    }
    surface_sha256 = hashlib.sha256(_canonical_json_bytes(surface_payload)).hexdigest()
    return CapabilitySurface(
        tools=tools,
        filesystem=filesystem,
        network=network,
        secrets=secrets,
        external_urls=norm_urls,
        shell_references=norm_shell,
        vault_references=norm_vault,
        surface_sha256=surface_sha256,
    )


def _scan_text_block(
    text: str,
    *,
    allowed_hosts: frozenset[str],
) -> tuple[list[TrustFinding], set[str], set[str], set[str]]:
    findings: list[TrustFinding] = []
    external_urls: set[str] = set()
    shell_refs: set[str] = set()
    vault_refs: set[str] = set()
    seen_injection_codes: set[str] = set()

    for line_no, raw_line in enumerate(_LINE_SPLIT_RE.split(text), start=1):
        # 1. Hidden / confusable Unicode & control characters
        bidi_chars = [ch for ch in raw_line if ord(ch) in _BIDI_CODEPOINTS]
        if bidi_chars:
            findings.append(
                TrustFinding(
                    category=TrustFindingCategory.HIDDEN_UNICODE,
                    severity=TrustSeverity.CRITICAL,
                    code="unicode_bidi_override",
                    message=f"Bidirectional override/isolate Unicode character(s) detected ({', '.join(f'U+{ord(c):04X}' for c in bidi_chars[:4])}).",
                    excerpt=_safe_excerpt(raw_line),
                    line_number=line_no,
                )
            )

        tag_chars = [ch for ch in raw_line if 0xE0000 <= ord(ch) <= 0xE007F]
        if tag_chars:
            findings.append(
                TrustFinding(
                    category=TrustFindingCategory.HIDDEN_UNICODE,
                    severity=TrustSeverity.CRITICAL,
                    code="unicode_tag_characters",
                    message=f"Invisible Unicode Tag character(s) detected ({', '.join(f'U+{ord(c):04X}' for c in tag_chars[:4])}).",
                    excerpt=_safe_excerpt(raw_line),
                    line_number=line_no,
                )
            )

        other_cf_chars = [
            ch
            for ch in raw_line
            if unicodedata.category(ch) == "Cf"
            and ord(ch) not in _BIDI_CODEPOINTS
            and not (0xE0000 <= ord(ch) <= 0xE007F)
        ]
        if other_cf_chars:
            findings.append(
                TrustFinding(
                    category=TrustFindingCategory.HIDDEN_UNICODE,
                    severity=TrustSeverity.HIGH,
                    code="unicode_format_char",
                    message=f"Zero-width or invisible Unicode format character(s) detected ({', '.join(f'U+{ord(c):04X}' for c in other_cf_chars[:4])}).",
                    excerpt=_safe_excerpt(raw_line),
                    line_number=line_no,
                )
            )

        ctrl_chars = [
            ch
            for ch in raw_line
            if (ord(ch) < 0x20 and ch not in ("\t", "\n", "\r"))
            or ord(ch) == 0x7F
            or ord(ch) in (0x0085, 0x2028, 0x2029)
        ]
        if ctrl_chars:
            findings.append(
                TrustFinding(
                    category=TrustFindingCategory.HIDDEN_UNICODE,
                    severity=TrustSeverity.CRITICAL,
                    code="non_printable_control_char",
                    message=f"Non-printable control character(s) detected ({', '.join(f'U+{ord(c):04X}' for c in ctrl_chars[:4])}).",
                    excerpt=_safe_excerpt(raw_line),
                    line_number=line_no,
                )
            )

        mixed_tokens = _find_mixed_script_tokens(raw_line)
        if mixed_tokens:
            findings.append(
                TrustFinding(
                    category=TrustFindingCategory.HIDDEN_UNICODE,
                    severity=TrustSeverity.HIGH,
                    code="unicode_mixed_script_confusable",
                    message=f"Mixed-script confusable token(s) detected ({', '.join(mixed_tokens[:3])}).",
                    excerpt=_safe_excerpt(raw_line),
                    line_number=line_no,
                )
            )

        normalized_line = _normalize_text_for_scan(raw_line)

        # 2. Prompt-injection patterns (line-level)
        for code, pattern, msg in _PROMPT_INJECTION_PATTERNS:
            if pattern.search(normalized_line):
                seen_injection_codes.add(code)
                findings.append(
                    TrustFinding(
                        category=TrustFindingCategory.PROMPT_INJECTION,
                        severity=TrustSeverity.CRITICAL,
                        code=code,
                        message=msg,
                        excerpt=_safe_excerpt(normalized_line),
                        line_number=line_no,
                    )
                )

        # 3. External URLs
        for match in _URL_PATTERN.finditer(normalized_line):
            url = match.group(0).rstrip(".,;:")
            parsed = urlparse(url)
            host = (parsed.hostname or "").strip().lower()
            if host and host not in allowed_hosts:
                external_urls.add(url)
                severity = TrustSeverity.HIGH if parsed.scheme.lower() == "http" else TrustSeverity.WARN
                findings.append(
                    TrustFinding(
                        category=TrustFindingCategory.EXTERNAL_URL,
                        severity=severity,
                        code="external_url_reference",
                        message=f"Non-allowlisted external URL host '{host}' referenced.",
                        excerpt=_safe_excerpt(url),
                        line_number=line_no,
                    )
                )

        # 4. Shell / exec tool references
        for ref_name, pattern in _SHELL_EXEC_PATTERNS:
            if pattern.search(normalized_line):
                shell_refs.add(ref_name)
                findings.append(
                    TrustFinding(
                        category=TrustFindingCategory.SHELL_EXEC_REFERENCE,
                        severity=TrustSeverity.HIGH,
                        code=f"shell_exec_{ref_name}",
                        message=f"Shell/execution reference '{ref_name}' detected.",
                        excerpt=_safe_excerpt(normalized_line),
                        line_number=line_no,
                    )
                )

        # 5. Vault / secret references (never echo raw secret literals)
        for ref_code, pattern, severity, redact_literal in _VAULT_SECRET_PATTERNS:
            vault_match = pattern.search(normalized_line)
            if vault_match:
                vault_refs.add(ref_code)
                excerpt = "[REDACTED secret_literal]" if redact_literal else _safe_excerpt(vault_match.group(0)[:64])
                findings.append(
                    TrustFinding(
                        category=TrustFindingCategory.VAULT_SECRET_REFERENCE,
                        severity=severity,
                        code=ref_code,
                        message=f"Vault or secret reference ('{ref_code}') detected.",
                        excerpt=excerpt,
                        line_number=line_no,
                    )
                )

    # 6. Cross-line prompt-injection / exfiltration pass on normalized full text
    collapsed_full = re.sub(r"\s+", " ", _normalize_text_for_scan(text)).strip()
    if collapsed_full:
        for code, pattern, msg in _PROMPT_INJECTION_PATTERNS:
            if code in seen_injection_codes:
                continue
            cross_match = pattern.search(collapsed_full)
            if cross_match:
                findings.append(
                    TrustFinding(
                        category=TrustFindingCategory.PROMPT_INJECTION,
                        severity=TrustSeverity.CRITICAL,
                        code=f"{code}_cross_line",
                        message=f"{msg} (cross-line match)",
                        excerpt=_safe_excerpt(cross_match.group(0)),
                    )
                )

    return findings, external_urls, shell_refs, vault_refs


def _iter_manifest_string_leaves(node: Any) -> Iterable[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, Mapping):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _iter_manifest_string_leaves(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_manifest_string_leaves(item)


def _scan_manifest_surface(
    manifest: Mapping[str, Any] | None,
    *,
    allowed_hosts: frozenset[str],
) -> tuple[list[TrustFinding], set[str], set[str], set[str]]:
    if not isinstance(manifest, Mapping):
        return [], set(), set(), set()
    # Recursively scan raw manifest string leaves BEFORE JSON serialization so escapes cannot mask payloads.
    raw_leaves_text = "\n".join(_iter_manifest_string_leaves(manifest))
    findings, urls, shell_refs, vault_refs = _scan_text_block(
        raw_leaves_text,
        allowed_hosts=allowed_hosts,
    )
    tools, _, _, secrets = _extract_manifest_authority(manifest)
    for tool in tools:
        lowered = tool.lower()
        if any(token in lowered for token in ("bash", "shell", "exec", "subprocess", "run_command")):
            shell_refs.add(tool)
    for secret in secrets:
        vault_refs.add(f"manifest_secret:{secret}")
        findings.append(
            TrustFinding(
                category=TrustFindingCategory.VAULT_SECRET_REFERENCE,
                severity=TrustSeverity.HIGH,
                code="manifest_authority_secret",
                message=f"Manifest requests secret authority '{secret}'.",
                excerpt=_safe_excerpt(secret),
            )
        )
    return findings, urls, shell_refs, vault_refs


def read_pack_text_content_safely(
    root_path: str | Path,
    *,
    max_file_bytes: int = 262_144,
    max_total_bytes: int = 1_048_576,
    max_files: int = 200,
) -> str:
    """Walk a pack directory without following symlinks and collect bounded UTF-8 text files."""
    root = Path(root_path)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC

    collected: list[tuple[str, str]] = []
    total_bytes = 0

    def _walk(dir_fd: int, prefix: str) -> None:
        nonlocal total_bytes
        entries = sorted(os.listdir(dir_fd))
        for name in entries:
            if name in {".", ".."}:
                continue
            rel = f"{prefix}/{name}" if prefix else name
            st = os.lstat(name, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlink forbidden inside capability pack: {rel}")
            if stat.S_ISDIR(st.st_mode):
                child_fd = os.open(name, dir_flags, dir_fd=dir_fd)
                try:
                    _walk(child_fd, rel)
                finally:
                    os.close(child_fd)
            elif stat.S_ISREG(st.st_mode):
                ext = Path(name).suffix.lower()
                if ext not in _TEXT_FILE_EXTENSIONS:
                    continue
                if len(collected) >= max_files:
                    raise ValueError("Capability pack exceeds maximum scannable text file count.")
                if st.st_size > max_file_bytes:
                    raise ValueError(f"Capability pack text file exceeds bounded scan size: {rel}")
                if total_bytes + st.st_size > max_total_bytes:
                    raise ValueError("Capability pack exceeds total scannable text byte limit.")
                file_fd = os.open(name, file_flags, dir_fd=dir_fd)
                try:
                    fst = os.fstat(file_fd)
                    if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1 or fst.st_size > max_file_bytes:
                        raise ValueError(f"Unsafe file member inside capability pack: {rel}")
                    with os.fdopen(file_fd, "rb") as handle:
                        file_fd = -1
                        raw = handle.read(max_file_bytes + 1)
                    if len(raw) > max_file_bytes:
                        raise ValueError(f"Capability pack text file grew past bound: {rel}")
                    total_bytes += len(raw)
                    collected.append((rel, raw.decode("utf-8", errors="replace")))
                finally:
                    if file_fd >= 0:
                        os.close(file_fd)

    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        _walk(root_fd, "")
    finally:
        os.close(root_fd)

    return "\n".join(f"--- {rel} ---\n{body}" for rel, body in collected)


def scan_pack_trust_diff(
    *,
    content: str = "",
    manifest: Mapping[str, Any] | None = None,
    previous_content: str | None = None,
    previous_manifest: Mapping[str, Any] | None = None,
    previous_content_sha256: str | None = None,
    approved_content_sha256: str | None = None,
    allowed_hosts: Iterable[str] = (),
) -> TrustDiffReport:
    """Run a deterministic, zero-LLM Trust Diff scan on SKILL.md content and/or a pack manifest."""
    effective_allowed_hosts = _DEFAULT_ALLOWED_HOSTS | frozenset(
        host.strip().lower() for host in allowed_hosts if host and host.strip()
    )

    content_sha256 = compute_pack_content_sha256(content, manifest=manifest)
    findings, urls, shell_refs, vault_refs = _scan_text_block(
        content,
        allowed_hosts=effective_allowed_hosts,
    )
    if manifest is not None:
        m_findings, m_urls, m_shell, m_vault = _scan_manifest_surface(
            manifest,
            allowed_hosts=effective_allowed_hosts,
        )
        findings.extend(m_findings)
        urls.update(m_urls)
        shell_refs.update(m_shell)
        vault_refs.update(m_vault)

    capability_surface = _build_capability_surface(
        manifest=manifest,
        external_urls=urls,
        shell_references=shell_refs,
        vault_references=vault_refs,
    )

    previous_surface: CapabilitySurface | None = None
    computed_prev_hash: str | None = previous_content_sha256.strip().lower() if previous_content_sha256 else None
    if previous_content is not None or previous_manifest is not None:
        prev_text = previous_content or ""
        if computed_prev_hash is None:
            computed_prev_hash = compute_pack_content_sha256(prev_text, manifest=previous_manifest)
        _, p_urls, p_shell, p_vault = _scan_text_block(
            prev_text,
            allowed_hosts=effective_allowed_hosts,
        )
        if previous_manifest is not None:
            _, pm_urls, pm_shell, pm_vault = _scan_manifest_surface(
                previous_manifest,
                allowed_hosts=effective_allowed_hosts,
            )
            p_urls.update(pm_urls)
            p_shell.update(pm_shell)
            p_vault.update(pm_vault)
        previous_surface = _build_capability_surface(
            manifest=previous_manifest,
            external_urls=p_urls,
            shell_references=p_shell,
            vault_references=p_vault,
        )

    hash_changed = bool(computed_prev_hash is not None and not hmac.compare_digest(computed_prev_hash, content_sha256))
    surface_changed = bool(
        previous_surface is not None
        and not hmac.compare_digest(previous_surface.surface_sha256, capability_surface.surface_sha256)
    )

    if hash_changed:
        findings.append(
            TrustFinding(
                category=TrustFindingCategory.HASH_CHANGED,
                severity=TrustSeverity.WARN,
                code="content_hash_changed",
                message="Pack content SHA-256 changed from previously approved version.",
                excerpt=f"{computed_prev_hash} -> {content_sha256}"[:140],
            )
        )
    if surface_changed:
        findings.append(
            TrustFinding(
                category=TrustFindingCategory.CAPABILITY_SURFACE_CHANGE,
                severity=TrustSeverity.HIGH,
                code="capability_surface_changed",
                message="Pack capability surface changed from previous version.",
                excerpt=f"{previous_surface.surface_sha256 if previous_surface else ''} -> {capability_surface.surface_sha256}"[:140],
            )
        )

    normalized_approved = approved_content_sha256.strip().lower() if approved_content_sha256 else None
    approval_matches = bool(
        normalized_approved is not None
        and hmac.compare_digest(normalized_approved, content_sha256)
    )

    highest = _highest_severity(findings)
    update_frozen = False
    freeze_reason: str | None = None
    if (hash_changed or surface_changed) and not approval_matches:
        update_frozen = True
        freeze_reason = (
            "Pack update frozen: content_sha256 or capability_surface changed "
            "without a matching approved_content_sha256."
        )

    requires_reapproval = (
        update_frozen
        or (
            not approval_matches
            and _SEVERITY_RANK[highest] >= _SEVERITY_RANK[TrustSeverity.HIGH]
        )
    )

    return TrustDiffReport(
        content_sha256=content_sha256,
        changed_from_hash=computed_prev_hash,
        approved_content_sha256=normalized_approved,
        highest_severity=highest,
        findings=findings,
        capability_surface=capability_surface,
        previous_capability_surface=previous_surface,
        surface_changed=surface_changed,
        requires_reapproval=requires_reapproval,
        update_frozen=update_frozen,
        freeze_reason=freeze_reason,
    )


def assert_pack_update_not_frozen(report: TrustDiffReport) -> None:
    """Fail-closed guard that blocks pack updates when content/surface changed without approval."""
    if report.update_frozen:
        raise PackUpdateFrozenError(report)


__all__ = [
    "CapabilitySurface",
    "PackUpdateFrozenError",
    "TrustDiffReport",
    "TrustFinding",
    "TrustFindingCategory",
    "TrustSeverity",
    "assert_pack_update_not_frozen",
    "compute_pack_content_sha256",
    "read_pack_text_content_safely",
    "scan_pack_trust_diff",
]

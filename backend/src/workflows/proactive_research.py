"""Proactive Research Blueprints, unified Inbox Capture store, and Daily Dossier persistence.

Zero live LLM calls and zero ambient credentials. Blueprint evaluation uses
Slice 3's deterministic SignalAdapter + ChangePredicate engine; dossier synthesis
is deterministic by default and invokes an optional injected synthesizer callback
strictly when changed signals exist.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import date, datetime, timezone
from enum import Enum
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from types import MappingProxyType
import uuid
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fails closed at runtime.
    fcntl = None  # type: ignore[assignment]

from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.settings import settings
from src.artifacts.registry import build_artifact_record
from src.audit.formatting import sanitize_inline_secrets
from src.extensions.capability_pack import InferencePriority
from src.workflows.blueprint_engine import (
    BlueprintEngine,
    BlueprintEngineError,
    BlueprintInputSlot,
    BlueprintInputType,
    BlueprintInstance,
    BlueprintRunReceipt,
    BlueprintTemplate,
    ChangePredicateKind,
    DeliveryPolicyKind,
    PredicateConfig,
    SignalAdapterKind,
)
from src.workflows.research_source_collectors import (
    ResearchSourceCollector,
    ResearchSourceStatus,
    SourceCollectionReceipt,
)


WORK_AND_PAPER_RADAR_TEMPLATE_ID = "blueprint.research.work_and_paper_radar.v1"
MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID = "blueprint.research.mcp_knowledge_digest.v1"
INBOX_CAPTURE_DIGEST_TEMPLATE_ID = "blueprint.research.inbox_capture_digest.v1"

_MAX_CAPTURED_ITEMS = 500
_MAX_CAPTURE_STORE_BYTES = 8 * 1024 * 1024
_MAX_DOSSIER_BYTES = 2 * 1024 * 1024
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DOSSIER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_EXTRA_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted-aws-key]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|client[_-]?secret|secret[_-]?key|auth[_-]?token|secret|token|password|passwd)\s*[:=]\s*['\"]?([^\s'\",;&]+)['\"]?"
        ),
        r"\1=[redacted]",
    ),
)
_DELIVERY_POLICY_RANK: Mapping[DeliveryPolicyKind, int] = MappingProxyType(
    {
        DeliveryPolicyKind.ARTIFACT_ONLY: 0,
        DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT: 1,
        DeliveryPolicyKind.EXACT_DIGEST_APPROVAL: 2,
    }
)


class ProactiveResearchError(ValueError):
    """Typed domain error raised by proactive research storage or dossier operations."""

    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message)


class InboxCaptureSource(str, Enum):
    """Supported ingestion sources for unified `inbox_capture` signals."""

    MANUAL = "manual"
    TELEGRAM_FORWARD = "telegram_forward"
    SELECTED_TEXT = "selected_text"
    BROWSER_CLIP = "browser_clip"


class ActionCardRiskTier(str, Enum):
    """Governance risk tier for dossier action cards."""

    SESSION_LOW_RISK = "session_low_risk"
    EXACT_DIGEST_APPROVAL = "exact_digest_approval"


class ActionCardKind(str, Enum):
    """Typed operator action card kinds emitted alongside daily dossiers."""

    LOCAL_UNSENT_DRAFT = "local_unsent_draft"
    BOUNDED_NOTE_APPEND = "bounded_note_append"
    EXTERNAL_WRITE_APPROVAL = "external_write_approval"


def _validate_iso_date(value: str) -> str:
    cleaned = value.strip()
    if not _DATE_RE.match(cleaned):
        raise ProactiveResearchError(
            "invalid_dossier_date",
            "dossier_date must use YYYY-MM-DD format.",
            status_code=422,
        )
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ProactiveResearchError(
            "invalid_dossier_date",
            f"Invalid calendar date '{cleaned}'.",
            status_code=422,
        ) from exc
    return cleaned


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def redact_capture_text(text: str) -> tuple[str, bool]:
    """Deterministically scrub inline credentials and secret tokens from captured text."""
    cleaned = sanitize_inline_secrets(text)
    for pattern, replacement in _EXTRA_SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned, cleaned != text


def _validate_credential_free_http_url(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("URL must not contain whitespace or control characters.")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("URL scheme must be http or https.")
    if not parsed.hostname:
        raise ValueError("URL must include a valid hostname.")
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise ValueError("URL must not contain embedded credentials.")
    return cleaned


class InboxCaptureRequest(BaseModel):
    """Validated request payload for `POST /api/signals/capture`."""

    model_config = ConfigDict(extra="forbid")

    source: InboxCaptureSource
    title: str = Field(min_length=1, max_length=240)
    content: str = Field(min_length=1, max_length=16_000)
    url: str | None = Field(default=None, max_length=2048)
    tags: list[str] = Field(default_factory=list, max_length=24)
    no_learning: bool = False

    @field_validator("title", "content")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field must not be blank.")
        return stripped

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str | None) -> str | None:
        return _validate_credential_free_http_url(value)

    @field_validator("tags")
    @classmethod
    def _validate_tags(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw_tag in value:
            tag = raw_tag.strip()
            if not tag:
                continue
            if len(tag) > 64:
                raise ValueError("Each tag must be at most 64 characters.")
            key = tag.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(tag)
        return normalized


class InboxCaptureItem(BaseModel):
    """Persisted, redacted `inbox_capture` signal item."""

    model_config = ConfigDict(extra="forbid")

    capture_id: str = Field(min_length=1, max_length=128)
    source: InboxCaptureSource
    title: str = Field(min_length=1, max_length=240)
    content: str = Field(min_length=1, max_length=16_000)
    url: str | None = None
    tags: list[str] = Field(default_factory=list)
    no_learning: bool = False
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_at: str
    redacted: bool = False
    owner_principal_id: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)


class DossierActionCard(BaseModel):
    """Typed action card paired with a daily dossier under Seraph governance boundaries."""

    model_config = ConfigDict(extra="forbid")

    card_id: str = Field(min_length=1, max_length=128)
    kind: ActionCardKind
    risk_tier: ActionCardRiskTier
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=500)
    delivery_policy: DeliveryPolicyKind
    requires_exact_digest_approval: bool
    source_ref: str = Field(min_length=1, max_length=200)


class DossierSection(BaseModel):
    """Structured section inside a Daily Work + Research dossier."""

    model_config = ConfigDict(extra="forbid")

    section_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    source_kind: str = Field(min_length=1, max_length=64)
    items: list[dict[str, Any]] = Field(default_factory=list)
    synthesis: str | None = None


class DossierArtifactBundle(BaseModel):
    """Artifact registry records for the persisted `.md` and `.json` dossier files."""

    model_config = ConfigDict(extra="forbid")

    markdown_record: dict[str, Any]
    json_record: dict[str, Any]


class DailyResearchDossier(BaseModel):
    """Deterministic daily Work + Research dossier with push summary and governed action cards."""

    model_config = ConfigDict(extra="forbid")

    dossier_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    dossier_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    owner_principal_id: str | None = None
    title: str = Field(min_length=1, max_length=240)
    generated_at: str
    push_summary: str = Field(min_length=1, max_length=500)
    sections: list[DossierSection] = Field(default_factory=list)
    action_cards: list[DossierActionCard] = Field(default_factory=list)
    blueprint_receipt_count: int = Field(ge=0)
    inbox_capture_count: int = Field(ge=0)
    changed_signal_count: int = Field(ge=0)
    synthesizer_invoked: bool = False
    artifacts: DossierArtifactBundle | None = None


DossierSynthesizer = Callable[[Sequence[DossierSection]], str]


def _ensure_safe_dir(root: Path, relative_parts: Sequence[str]) -> Path:
    """Create and traverse subdirectories beneath `root`, rejecting any symlink component."""
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        root.mkdir(parents=True, exist_ok=True)
        root_stat = root.lstat()
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ProactiveResearchError(
            "workspace_symlink_forbidden",
            "Workspace root must be a real directory, not a symlink.",
            status_code=403,
        )

    current = root
    for part in relative_parts:
        if not part or part in {".", ".."} or "/" in part or "\\" in part or "\x00" in part:
            raise ProactiveResearchError(
                "invalid_storage_path",
                f"Invalid path segment '{part}'.",
                status_code=422,
            )
        candidate = current / part
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            candidate.mkdir(mode=0o700, exist_ok=True)
            st = candidate.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ProactiveResearchError(
                "workspace_symlink_forbidden",
                f"Storage directory '{part}' cannot be a symlink or non-directory.",
                status_code=403,
            )
        current = candidate
    return current


def _read_bounded_regular_file(path: Path, *, max_bytes: int) -> bytes:
    """Open a regular file with O_NOFOLLOW, verify fstat + size bound, and read bytes once."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ProactiveResearchError(
                "workspace_symlink_forbidden",
                f"Refusing to read symlink '{path.name}'.",
                status_code=403,
            ) from exc
        raise ProactiveResearchError(
            "workspace_file_unreadable",
            f"Failed to open file '{path.name}': {exc}",
            status_code=500,
        ) from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ProactiveResearchError(
                "workspace_symlink_forbidden",
                f"File '{path.name}' must be a regular file.",
                status_code=403,
            )
        if st.st_size > max_bytes:
            raise ProactiveResearchError(
                "workspace_file_too_large",
                f"File '{path.name}' exceeds bounded read limit.",
                status_code=422,
            )
        buf = bytearray()
        while len(buf) <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ProactiveResearchError(
                "workspace_file_too_large",
                f"File '{path.name}' exceeds bounded read limit.",
                status_code=422,
            )
        return bytes(buf)
    finally:
        os.close(fd)


def _atomic_write_text_0600(target: Path, content: str, *, prefix: str) -> None:
    """Atomically write UTF-8 text with 0o600 permissions, refusing symlink targets."""
    try:
        existing_stat = target.lstat()
    except FileNotFoundError:
        existing_stat = None
    if existing_stat is not None and (stat.S_ISLNK(existing_stat.st_mode) or not stat.S_ISREG(existing_stat.st_mode)):
        raise ProactiveResearchError(
            "workspace_symlink_forbidden",
            f"Refusing to overwrite symlink or non-regular file '{target.name}'.",
            status_code=403,
        )

    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=str(target.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def proactive_research_blueprint_templates() -> tuple[BlueprintTemplate, ...]:
    """Return the three typed proactive research BlueprintTemplates for Slice 4."""
    return (
        BlueprintTemplate(
            template_id=WORK_AND_PAPER_RADAR_TEMPLATE_ID,
            version="1.0.0",
            name="Work Context & Academic Paper Radar",
            description=(
                "Correlates multi-repo Git work context with pinned HTTPS academic feeds "
                "(arXiv, OpenAlex, Semantic Scholar Atom/RSS/JSON) and synthesizes only on change."
            ),
            signal_adapter=SignalAdapterKind.HTTPS_PINNED,
            predicate=PredicateConfig(kind=ChangePredicateKind.KEYWORD_FILTER, keywords=[]),
            delivery_policy=DeliveryPolicyKind.ARTIFACT_ONLY,
            input_slots=[
                BlueprintInputSlot(
                    name="repos",
                    input_type=BlueprintInputType.STRING_LIST,
                    description="Local repository identifiers or slugs for Git work-context correlation.",
                    required=False,
                    default=[],
                ),
                BlueprintInputSlot(
                    name="feed_urls",
                    input_type=BlueprintInputType.STRING_LIST,
                    description="Pinned HTTPS Atom/RSS/JSON academic feed URLs.",
                    required=False,
                    default=[
                        "https://export.arxiv.org/api/query",
                        "https://api.openalex.org/works",
                        "https://api.semanticscholar.org/graph/v1/paper/search",
                    ],
                ),
                BlueprintInputSlot(
                    name="keywords",
                    input_type=BlueprintInputType.STRING_LIST,
                    description="Topic keywords used to filter radar items.",
                    required=False,
                    default=[],
                ),
                BlueprintInputSlot(
                    name="cadence",
                    input_type=BlueprintInputType.STRING,
                    description="Evaluation cadence label (e.g. hourly, daily, weekly).",
                    required=False,
                    default="daily",
                ),
                BlueprintInputSlot(
                    name="delivery_policy",
                    input_type=BlueprintInputType.STRING,
                    description="Delivery policy: artifact_only, session_low_risk_draft, or exact_digest_approval.",
                    required=False,
                    default=DeliveryPolicyKind.ARTIFACT_ONLY.value,
                ),
            ],
            prompt_template=(
                "Synthesize work context (!input repos) and academic feeds (!input feed_urls) "
                "for keywords (!input keywords) on !input cadence cadence under !input delivery_policy."
            ),
            inference_priority=InferencePriority.REPORTS_RESEARCH_MEMORY,
            max_synthesis_items=25,
        ),
        BlueprintTemplate(
            template_id=MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID,
            version="1.0.0",
            name="Read-Only MCP Knowledge Digest",
            description=(
                "Digests operator-pinned read-only MCP snapshots (e.g. Leitro MCP, Gleanly) "
                "using deterministic hash diffing."
            ),
            signal_adapter=SignalAdapterKind.MCP_READ_SNAPSHOT,
            predicate=PredicateConfig(kind=ChangePredicateKind.HASH_DIFF),
            delivery_policy=DeliveryPolicyKind.ARTIFACT_ONLY,
            input_slots=[
                BlueprintInputSlot(
                    name="mcp_server",
                    input_type=BlueprintInputType.STRING,
                    description="Pinned read-only MCP server name (e.g. leitro-research or gleanly-research).",
                    required=True,
                ),
                BlueprintInputSlot(
                    name="read_tool",
                    input_type=BlueprintInputType.STRING,
                    description="Pinned read-only MCP tool name to collect snapshots from.",
                    required=True,
                ),
                BlueprintInputSlot(
                    name="keywords",
                    input_type=BlueprintInputType.STRING_LIST,
                    description="Focus keywords for digesting MCP knowledge records.",
                    required=False,
                    default=[],
                ),
                BlueprintInputSlot(
                    name="cadence",
                    input_type=BlueprintInputType.STRING,
                    description="Evaluation cadence label (e.g. daily, weekly).",
                    required=False,
                    default="daily",
                ),
                BlueprintInputSlot(
                    name="delivery_policy",
                    input_type=BlueprintInputType.STRING,
                    description="Delivery policy: artifact_only, session_low_risk_draft, or exact_digest_approval.",
                    required=False,
                    default=DeliveryPolicyKind.ARTIFACT_ONLY.value,
                ),
            ],
            prompt_template=(
                "Digest read-only MCP snapshot from !input mcp_server via !input read_tool "
                "for keywords (!input keywords) on !input cadence cadence under !input delivery_policy."
            ),
            inference_priority=InferencePriority.REPORTS_RESEARCH_MEMORY,
            max_synthesis_items=25,
        ),
        BlueprintTemplate(
            template_id=INBOX_CAPTURE_DIGEST_TEMPLATE_ID,
            version="1.0.0",
            name="Inbox Capture Daily Digest",
            description=(
                "Deduplicates unified inbox_capture items (manual, Telegram forwards, selected text, "
                "browser clips) into daily dossier entries."
            ),
            signal_adapter=SignalAdapterKind.INBOX_CAPTURE,
            predicate=PredicateConfig(kind=ChangePredicateKind.DEDUPE, dedupe_key="capture_id"),
            delivery_policy=DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT,
            input_slots=[
                BlueprintInputSlot(
                    name="tags",
                    input_type=BlueprintInputType.STRING_LIST,
                    description="Optional tag filter for captured inbox items.",
                    required=False,
                    default=[],
                ),
                BlueprintInputSlot(
                    name="cadence",
                    input_type=BlueprintInputType.STRING,
                    description="Evaluation cadence label (e.g. daily).",
                    required=False,
                    default="daily",
                ),
                BlueprintInputSlot(
                    name="delivery_policy",
                    input_type=BlueprintInputType.STRING,
                    description="Delivery policy: artifact_only, session_low_risk_draft, or exact_digest_approval.",
                    required=False,
                    default=DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT.value,
                ),
            ],
            prompt_template=(
                "Compile daily dossier entries from captured inbox items (tags: !input tags) "
                "on !input cadence cadence under !input delivery_policy."
            ),
            inference_priority=InferencePriority.REPORTS_RESEARCH_MEMORY,
            max_synthesis_items=50,
        ),
    )


def register_proactive_research_blueprints(engine: BlueprintEngine) -> tuple[BlueprintTemplate, ...]:
    """Register all proactive research BlueprintTemplates on a Slice 3 BlueprintEngine."""
    templates = proactive_research_blueprint_templates()
    for template in templates:
        engine.register_template(template)
    return templates


class InboxCaptureStore:
    """Atomic, 0o600 workspace JSON store for unified `inbox_capture` signals."""

    def __init__(self, workspace_dir: str | Path | None = None) -> None:
        self._workspace_dir = Path(workspace_dir or settings.workspace_dir)
        self._signals_dir = self._workspace_dir / "artifacts" / "signals"
        self._store_file = self._signals_dir / "inbox_capture.json"
        self._lock_file = self._signals_dir / ".inbox_capture.lock"
        self._thread_lock = threading.RLock()

    @property
    def store_file(self) -> Path:
        return self._store_file

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        _ensure_safe_dir(self._workspace_dir, ("artifacts", "signals"))
        with self._thread_lock:
            try:
                fd = os.open(self._lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ProactiveResearchError(
                        "workspace_symlink_forbidden",
                        "Inbox capture lock file cannot be a symlink.",
                        status_code=403,
                    ) from exc
                raise ProactiveResearchError(
                    "inbox_capture_lock_failed",
                    f"Failed to open inbox capture lock file: {exc}",
                    status_code=500,
                ) from exc
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _load_unlocked(self) -> list[dict[str, Any]]:
        try:
            raw_bytes = _read_bounded_regular_file(self._store_file, max_bytes=_MAX_CAPTURE_STORE_BYTES)
        except FileNotFoundError:
            return []
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProactiveResearchError(
                "inbox_capture_store_corrupt",
                f"Failed to read inbox capture store: {exc}",
                status_code=500,
            ) from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
            raise ProactiveResearchError(
                "inbox_capture_store_corrupt",
                "Inbox capture store payload is malformed.",
                status_code=500,
            )
        return [entry for entry in raw["items"] if isinstance(entry, dict)]

    def _save_unlocked(self, items: list[dict[str, Any]]) -> None:
        trimmed = list(items[-_MAX_CAPTURED_ITEMS:])
        payload = json.dumps({"schema_version": 1, "items": trimmed}, indent=2, ensure_ascii=False)
        while len(trimmed) > 1 and len(payload.encode("utf-8")) > _MAX_CAPTURE_STORE_BYTES:
            trimmed.pop(0)
            payload = json.dumps({"schema_version": 1, "items": trimmed}, indent=2, ensure_ascii=False)
        if len(payload.encode("utf-8")) > _MAX_CAPTURE_STORE_BYTES:
            raise ProactiveResearchError(
                "inbox_capture_entry_too_large",
                "Single inbox capture entry exceeds the capture store byte limit.",
                status_code=422,
            )
        _atomic_write_text_0600(self._store_file, payload, prefix=".inbox-capture-")

    def append(
        self,
        req: InboxCaptureRequest,
        *,
        owner_principal_id: str | None = None,
        metadata: Mapping[str, str] | None = None,
    ) -> InboxCaptureItem:
        """Redact secrets and atomically append a captured signal item."""
        safe_title, title_redacted = redact_capture_text(req.title)
        safe_content, content_redacted = redact_capture_text(req.content)
        safe_url: str | None = None
        url_redacted = False
        if req.url is not None:
            safe_url, url_redacted = redact_capture_text(req.url)
        safe_tags: list[str] = []
        tags_redacted = False
        for tag in req.tags:
            cleaned_tag, changed = redact_capture_text(tag)
            tags_redacted = tags_redacted or changed
            safe_tags.append(cleaned_tag)

        safe_metadata: dict[str, str] = {}
        meta_redacted = False
        if metadata:
            for key, value in list(metadata.items())[:16]:
                cleaned_key = str(key).strip()[:64]
                if not cleaned_key:
                    continue
                cleaned_val, changed = redact_capture_text(str(value).strip()[:256])
                meta_redacted = meta_redacted or changed
                safe_metadata[cleaned_key] = cleaned_val

        clean_owner = (
            owner_principal_id.strip()
            if isinstance(owner_principal_id, str) and owner_principal_id.strip()
            else None
        )
        content_sha256 = _canonical_sha256(
            {
                "source": req.source.value,
                "title": safe_title,
                "content": safe_content,
                "url": safe_url,
                "tags": safe_tags,
                "no_learning": req.no_learning,
                **({"owner_principal_id": clean_owner} if clean_owner is not None else {}),
            }
        )
        item = InboxCaptureItem(
            capture_id=f"cap_{uuid.uuid4().hex[:16]}",
            source=req.source,
            title=safe_title[:240],
            content=safe_content[:16_000],
            url=safe_url,
            tags=safe_tags,
            no_learning=req.no_learning,
            content_sha256=content_sha256,
            captured_at=_utc_now_iso(),
            redacted=title_redacted or content_redacted or url_redacted or tags_redacted or meta_redacted,
            owner_principal_id=clean_owner,
            metadata=safe_metadata,
        )
        with self._file_lock():
            existing = self._load_unlocked()
            existing.append(item.model_dump(mode="json"))
            self._save_unlocked(existing)
        return item

    def list_captures(
        self,
        *,
        limit: int = 50,
        owner_principal_id: str | None = None,
    ) -> tuple[list[InboxCaptureItem], int]:
        """Return bounded recent captures (newest first) and total matching count.

        When ``owner_principal_id`` is supplied, only captures strictly owned by
        that principal are returned (untagged and foreign entries are omitted).
        """
        bounded_limit = max(1, min(limit, 200))
        with self._file_lock():
            raw_items = self._load_unlocked()
        if owner_principal_id is not None:
            clean_owner = owner_principal_id.strip()
            if not clean_owner:
                return [], 0
            filtered: list[dict[str, Any]] = []
            for entry in raw_items:
                entry_owner = entry.get("owner_principal_id")
                if isinstance(entry_owner, str) and entry_owner.strip() == clean_owner:
                    filtered.append(entry)
            raw_items = filtered
        total = len(raw_items)
        recent = list(reversed(raw_items[-bounded_limit:]))
        return [InboxCaptureItem.model_validate(entry) for entry in recent], total


def _resolve_delivery_policy(receipt: BlueprintRunReceipt) -> DeliveryPolicyKind:
    """Resolve effective delivery policy; overrides may only tighten, never downgrade."""
    base = receipt.delivery_policy
    raw_override = receipt.resolved_inputs.get("delivery_policy")
    if raw_override is None:
        return base
    if not isinstance(raw_override, str) or not raw_override.strip():
        raise ProactiveResearchError(
            "invalid_delivery_policy",
            "delivery_policy override must be a non-empty string.",
            status_code=422,
        )
    normalized = raw_override.strip().lower()
    try:
        override = DeliveryPolicyKind(normalized)
    except ValueError as exc:
        raise ProactiveResearchError(
            "invalid_delivery_policy",
            f"Unknown delivery_policy override '{raw_override}'.",
            status_code=422,
        ) from exc
    if _DELIVERY_POLICY_RANK[override] < _DELIVERY_POLICY_RANK[base]:
        return base
    return override


def _bounded_section_id(instance_id: str) -> str:
    raw = f"sec_{instance_id}"
    if len(raw) <= 128:
        return raw
    suffix = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:12]
    return f"{raw[:115]}_{suffix}"


def _build_action_cards(
    receipts: Sequence[BlueprintRunReceipt],
    captures: Sequence[InboxCaptureItem],
) -> list[DossierActionCard]:
    cards: list[DossierActionCard] = []
    for receipt in receipts:
        if not receipt.predicate_result.changed:
            continue
        policy = _resolve_delivery_policy(receipt)
        if policy is DeliveryPolicyKind.ARTIFACT_ONLY:
            continue
        item_count = len(receipt.predicate_result.matched_items)
        if policy is DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT:
            cards.append(
                DossierActionCard(
                    card_id=f"card_{hashlib.sha256(f'{receipt.instance_id}:{receipt.predicate_result.content_hash}'.encode('utf-8')).hexdigest()[:16]}",
                    kind=ActionCardKind.LOCAL_UNSENT_DRAFT,
                    risk_tier=ActionCardRiskTier.SESSION_LOW_RISK,
                    title=f"Draft local follow-up for {receipt.instance_id}"[:200],
                    summary=(
                        f"{item_count} changed item(s) from {receipt.template_id}; "
                        "eligible for SESSION_LOW_RISK local unsent draft or bounded note append."
                    )[:500],
                    delivery_policy=policy,
                    requires_exact_digest_approval=False,
                    source_ref=receipt.instance_id[:200],
                )
            )
        elif policy is DeliveryPolicyKind.EXACT_DIGEST_APPROVAL:
            cards.append(
                DossierActionCard(
                    card_id=f"card_{hashlib.sha256(f'{receipt.instance_id}:{receipt.predicate_result.content_hash}'.encode('utf-8')).hexdigest()[:16]}",
                    kind=ActionCardKind.EXTERNAL_WRITE_APPROVAL,
                    risk_tier=ActionCardRiskTier.EXACT_DIGEST_APPROVAL,
                    title=f"Approve external write for {receipt.instance_id}"[:200],
                    summary=(
                        f"{item_count} changed item(s) from {receipt.template_id}; "
                        "requires exact-digest operator approval before any external write."
                    )[:500],
                    delivery_policy=policy,
                    requires_exact_digest_approval=True,
                    source_ref=receipt.instance_id[:200],
                )
            )

    if captures:
        seed = "|".join(item.capture_id for item in captures)
        cards.append(
            DossierActionCard(
                card_id=f"card_{hashlib.sha256(f'inbox:{seed}'.encode('utf-8')).hexdigest()[:16]}",
                kind=ActionCardKind.BOUNDED_NOTE_APPEND,
                risk_tier=ActionCardRiskTier.SESSION_LOW_RISK,
                title=f"Append {len(captures)} inbox capture(s) to daily notes",
                summary=(
                    f"{len(captures)} captured item(s) ready for bounded local note append "
                    "under SESSION_LOW_RISK."
                ),
                delivery_policy=DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT,
                requires_exact_digest_approval=False,
                source_ref="inbox_capture",
            )
        )
    return cards


def _render_dossier_markdown(dossier: DailyResearchDossier) -> str:
    lines: list[str] = [
        f"# {dossier.title}",
        "",
        f"- **Dossier ID**: `{dossier.dossier_id}`",
        f"- **Date**: `{dossier.dossier_date}`",
        f"- **Generated At**: `{dossier.generated_at}`",
        f"- **Changed Signals**: {dossier.changed_signal_count}",
        f"- **Blueprint Receipts**: {dossier.blueprint_receipt_count}",
        f"- **Inbox Captures**: {dossier.inbox_capture_count}",
        "",
        "## Push Summary",
        "",
        dossier.push_summary,
        "",
    ]

    if dossier.sections:
        lines.append("## Sections")
        lines.append("")
        for section in dossier.sections:
            lines.append(f"### {section.title} (`{section.source_kind}`)")
            lines.append("")
            if section.synthesis:
                lines.append(section.synthesis)
                lines.append("")
            for item in section.items:
                item_title = str(item.get("title") or item.get("id") or item.get("capture_id") or "Item")
                item_url = item.get("url")
                if isinstance(item_url, str) and item_url.strip():
                    lines.append(f"- **{item_title}** — {item_url.strip()}")
                else:
                    lines.append(f"- **{item_title}**")
            lines.append("")

    if dossier.action_cards:
        lines.append("## Action Cards")
        lines.append("")
        for card in dossier.action_cards:
            approval_label = "exact-digest approval required" if card.requires_exact_digest_approval else "SESSION_LOW_RISK"
            lines.append(f"- **[{card.risk_tier.value}] {card.title}** ({approval_label}): {card.summary}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def build_and_persist_daily_dossier(
    *,
    workspace_dir: str | Path | None = None,
    dossier_date: str | None = None,
    blueprint_receipts: Sequence[BlueprintRunReceipt] = (),
    inbox_captures: Sequence[InboxCaptureItem] = (),
    title: str | None = None,
    synthesizer: DossierSynthesizer | None = None,
    owner_principal_id: str | None = None,
) -> DailyResearchDossier:
    """Build deterministic Markdown + JSON daily Work + Research dossiers and register artifacts."""
    root = Path(workspace_dir or settings.workspace_dir)
    effective_date = _validate_iso_date(dossier_date or _utc_now().strftime("%Y-%m-%d"))
    clean_owner = (
        owner_principal_id.strip()
        if isinstance(owner_principal_id, str) and owner_principal_id.strip()
        else None
    )

    sections: list[DossierSection] = []
    changed_receipt_items = 0
    for receipt in blueprint_receipts:
        if not receipt.predicate_result.changed:
            continue
        matched = list(receipt.predicate_result.matched_items)
        changed_receipt_items += len(matched)
        synth_text = str(receipt.synthesis_output) if receipt.synthesis_output is not None else None
        sections.append(
            DossierSection(
                section_id=_bounded_section_id(receipt.instance_id),
                title=f"{receipt.template_id} ({receipt.instance_id})"[:200],
                source_kind=receipt.adapter_kind.value,
                items=matched,
                synthesis=synth_text,
            )
        )

    if inbox_captures:
        sections.append(
            DossierSection(
                section_id="sec_inbox_capture",
                title="Inbox Captures",
                source_kind=SignalAdapterKind.INBOX_CAPTURE.value,
                items=[
                    {
                        "capture_id": item.capture_id,
                        "source": item.source.value,
                        "title": item.title,
                        "url": item.url,
                        "tags": list(item.tags),
                        "no_learning": item.no_learning,
                        "captured_at": item.captured_at,
                    }
                    for item in inbox_captures
                ],
                synthesis=None,
            )
        )

    changed_signal_count = changed_receipt_items + len(inbox_captures)
    synthesizer_invoked = False
    synthesized_summary: str | None = None
    if changed_signal_count > 0 and synthesizer is not None:
        synthesized_summary = str(synthesizer(sections)).strip()
        synthesizer_invoked = True

    action_cards = _build_action_cards(blueprint_receipts, inbox_captures)
    effective_title = (title or f"Daily Work & Research Dossier ({effective_date})").strip()[:240]
    if synthesized_summary:
        push_summary = synthesized_summary[:500]
    elif changed_signal_count == 0:
        push_summary = f"{effective_date}: No changed research signals or new inbox captures."
    else:
        push_summary = (
            f"{effective_date}: {changed_signal_count} new signal(s) across "
            f"{len(sections)} section(s) and {len(action_cards)} action card(s)."
        )[:500]

    digest_seed = {
        "date": effective_date,
        "title": effective_title,
        "sections": [sec.model_dump(mode="json") for sec in sections],
        "action_cards": [card.model_dump(mode="json") for card in action_cards],
        **({"owner_principal_id": clean_owner} if clean_owner is not None else {}),
    }
    dossier_id = f"dossier-{effective_date}-{_canonical_sha256(digest_seed)[:12]}"
    generated_at = _utc_now_iso()

    base_dossier = DailyResearchDossier(
        dossier_id=dossier_id,
        dossier_date=effective_date,
        owner_principal_id=clean_owner,
        title=effective_title,
        generated_at=generated_at,
        push_summary=push_summary,
        sections=sections,
        action_cards=action_cards,
        blueprint_receipt_count=len(blueprint_receipts),
        inbox_capture_count=len(inbox_captures),
        changed_signal_count=changed_signal_count,
        synthesizer_invoked=synthesizer_invoked,
        artifacts=None,
    )

    md_text = _render_dossier_markdown(base_dossier)
    json_text = json.dumps(base_dossier.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if len(md_text.encode("utf-8")) > _MAX_DOSSIER_BYTES or len(json_text.encode("utf-8")) > _MAX_DOSSIER_BYTES:
        raise ProactiveResearchError(
            "dossier_too_large",
            "Rendered dossier exceeds bounded artifact size limit.",
            status_code=422,
        )

    target_dir = _ensure_safe_dir(root, ("artifacts", "research-dossiers", effective_date))
    md_path = target_dir / f"{dossier_id}.md"
    json_path = target_dir / f"{dossier_id}.json"

    _atomic_write_text_0600(md_path, md_text, prefix=".dossier-md-")
    _atomic_write_text_0600(json_path, json_text, prefix=".dossier-json-")

    md_rel = f"artifacts/research-dossiers/{effective_date}/{dossier_id}.md"
    json_rel = f"artifacts/research-dossiers/{effective_date}/{dossier_id}.json"

    md_record = build_artifact_record(
        file_path=md_rel,
        artifact_type="research_dossier_markdown",
        producer="proactive_research",
        run_id=dossier_id,
        content=md_text.encode("utf-8"),
    )
    json_record = build_artifact_record(
        file_path=json_rel,
        artifact_type="research_dossier_json",
        producer="proactive_research",
        run_id=dossier_id,
        content=json_text.encode("utf-8"),
    )

    return base_dossier.model_copy(
        update={
            "artifacts": DossierArtifactBundle(
                markdown_record=md_record,
                json_record=json_record,
            )
        }
    )


def _check_safe_existing_dir(path: Path, *, label: str) -> Path | None:
    """Verify `path` is a real directory via lstat (no symlinks); return None if absent."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ProactiveResearchError(
            "workspace_symlink_forbidden",
            f"Directory '{label}' must be a real directory, not a symlink.",
            status_code=403,
        )
    return path


def list_persisted_dossiers(
    *,
    workspace_dir: str | Path | None = None,
    dossier_date: str | None = None,
    limit: int = 20,
    owner_principal_id: str | None = None,
) -> list[DailyResearchDossier]:
    """List persisted daily research dossiers safely without following symlinks.

    When ``owner_principal_id`` is provided, strictly omit untagged and foreign dossiers.
    """
    if owner_principal_id is not None and not owner_principal_id.strip():
        return []
    clean_owner = owner_principal_id.strip() if owner_principal_id is not None else None
    root = Path(workspace_dir or settings.workspace_dir)
    if _check_safe_existing_dir(root, label="workspace_root") is None:
        return []
    artifacts_dir = _check_safe_existing_dir(root / "artifacts", label="artifacts")
    if artifacts_dir is None:
        return []
    base_dir = _check_safe_existing_dir(artifacts_dir / "research-dossiers", label="research-dossiers")
    if base_dir is None:
        return []

    if dossier_date is not None:
        cleaned_date = _validate_iso_date(dossier_date)
        target_date_dir = _check_safe_existing_dir(base_dir / cleaned_date, label=cleaned_date)
        date_dirs = [target_date_dir] if target_date_dir is not None else []
    else:
        date_dirs = sorted(
            (entry for entry in base_dir.iterdir() if _DATE_RE.match(entry.name)),
            key=lambda p: p.name,
            reverse=True,
        )

    bounded_limit = max(1, min(limit, 100))
    dossiers: list[DailyResearchDossier] = []
    for date_dir in date_dirs:
        if len(dossiers) >= bounded_limit:
            break
        dir_stat = date_dir.lstat()
        if stat.S_ISLNK(dir_stat.st_mode):
            raise ProactiveResearchError(
                "workspace_symlink_forbidden",
                f"Research dossier date directory '{date_dir.name}' cannot be a symlink.",
                status_code=403,
            )
        if not stat.S_ISDIR(dir_stat.st_mode):
            continue
        json_files = sorted(
            (p for p in date_dir.iterdir() if p.suffix == ".json" and _DOSSIER_ID_RE.match(p.stem)),
            key=lambda p: p.name,
            reverse=True,
        )
        for json_file in json_files:
            if len(dossiers) >= bounded_limit:
                break
            json_bytes = _read_bounded_regular_file(json_file, max_bytes=_MAX_DOSSIER_BYTES)
            try:
                raw = json.loads(json_bytes.decode("utf-8"))
                parsed = DailyResearchDossier.model_validate(raw)
            except Exception:
                continue
            if parsed.dossier_date != date_dir.name or parsed.dossier_id != json_file.stem:
                continue
            if clean_owner is not None and parsed.owner_principal_id != clean_owner:
                continue
            md_rel = f"artifacts/research-dossiers/{date_dir.name}/{json_file.stem}.md"
            json_rel = f"artifacts/research-dossiers/{date_dir.name}/{json_file.stem}.json"
            md_file = date_dir / f"{json_file.stem}.md"
            try:
                md_bytes = _read_bounded_regular_file(md_file, max_bytes=_MAX_DOSSIER_BYTES)
            except FileNotFoundError:
                md_bytes = b""
            md_record = build_artifact_record(
                file_path=md_rel,
                artifact_type="research_dossier_markdown",
                producer="proactive_research",
                run_id=json_file.stem,
                content=md_bytes,
            )
            json_record = build_artifact_record(
                file_path=json_rel,
                artifact_type="research_dossier_json",
                producer="proactive_research",
                run_id=json_file.stem,
                content=json_bytes,
            )
            dossiers.append(
                parsed.model_copy(
                    update={
                        "artifacts": DossierArtifactBundle(
                            markdown_record=md_record,
                            json_record=json_record,
                        )
                    }
                )
            )
    return dossiers


class TelegramDossierDeliveryStatus(str, Enum):
    """Outcome state for idempotent daily dossier Telegram summary notifications."""

    SENT = "sent"
    SKIPPED_ALREADY_SENT = "skipped_already_sent"
    SKIPPED_NOT_PAIRED = "skipped_not_paired"
    SKIPPED_DISABLED = "skipped_disabled"
    FAILED = "failed"


class TelegramDossierNotificationReceipt(BaseModel):
    """Typed receipt for an idempotent daily dossier Telegram summary attempt."""

    model_config = ConfigDict(extra="forbid")

    status: TelegramDossierDeliveryStatus
    dossier_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    dossier_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=256)
    reason: str | None = None
    external_message_id: str | None = None


class FailedBlueprintInstance(BaseModel):
    """Structured failure record for a blueprint instance skipped during daily dossier evaluation."""

    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(min_length=1, max_length=128)
    error: str = Field(min_length=1, max_length=500)


class DailyDossierRunResult(BaseModel):
    """Structured result of evaluating enabled research blueprints and persisting a daily dossier."""

    model_config = ConfigDict(extra="forbid")

    dossier: DailyResearchDossier
    markdown: str
    evaluated_instance_count: int = Field(ge=0)
    skipped_instance_count: int = Field(ge=0)
    failed_instances: list[FailedBlueprintInstance] = Field(default_factory=list)
    blueprint_receipts: list[BlueprintRunReceipt] = Field(default_factory=list)
    source_receipts: list[SourceCollectionReceipt] = Field(default_factory=list)


_TELEGRAM_DELIVERY_STATE_KEY_RE = re.compile(r"\A(?:[0-9a-f]{16}:)?\d{4}-\d{2}-\d{2}\Z")
_TELEGRAM_DELIVERY_STATE_FILENAME = "telegram_delivery_state.json"
_TELEGRAM_DELIVERY_LOCK_FILENAME = ".telegram_delivery.lock"
_MAX_TELEGRAM_DELIVERY_STATE_BYTES = 256 * 1024
_MAX_TELEGRAM_DELIVERY_DATES = 365
_TELEGRAM_DELIVERY_LOCKS: dict[str, asyncio.Lock] = {}
_TELEGRAM_UNPAIRED_CODES = frozenset(
    {
        "telegram_pairing_not_active",
        "telegram_pairing_expired",
        "consent_missing",
        "telegram_unconfigured",
        "telegram_token_unavailable",
        "telegram_transport_unavailable",
    }
)


def build_research_blueprint_engine(workspace_dir: str | Path | None = None) -> BlueprintEngine:
    """Return a BlueprintEngine with all proactive research templates registered."""
    engine = BlueprintEngine(workspace_dir=workspace_dir)
    existing_ids = {tpl.template_id for tpl in engine.list_templates()}
    for template in proactive_research_blueprint_templates():
        if template.template_id not in existing_ids:
            engine.register_template(template)
    return engine


def _default_signal_payload_for_instance(
    instance: BlueprintInstance,
    template: BlueprintTemplate,
    captures: Sequence[InboxCaptureItem],
) -> Mapping[str, Any] | None:
    """Build deterministic zero-network signal payloads for scheduled/API blueprint evaluation."""
    if template.signal_adapter is SignalAdapterKind.WORKSPACE_TEXT:
        return None
    if template.signal_adapter is SignalAdapterKind.INBOX_CAPTURE:
        raw_tags = instance.input_values.get("tags")
        filter_tags = (
            {str(tag).strip().lower() for tag in raw_tags if isinstance(tag, str) and tag.strip()}
            if isinstance(raw_tags, list)
            else set()
        )
        matched_items: list[dict[str, Any]] = []
        for item in captures:
            if filter_tags:
                item_tags = {t.lower() for t in item.tags}
                if not (item_tags & filter_tags):
                    continue
            matched_items.append(item.model_dump(mode="json"))
        return {"items": matched_items}
    return {"items": []}


_COLLECTED_ADAPTER_KINDS = frozenset(
    {
        SignalAdapterKind.MCP_READ_SNAPSHOT,
        SignalAdapterKind.HTTPS_PINNED,
        SignalAdapterKind.CONNECTOR_READ,
    }
)
_SKIP_EVALUATION_SOURCE_STATUSES = frozenset(
    {
        ResearchSourceStatus.DEGRADED,
        ResearchSourceStatus.BLOCKED,
        ResearchSourceStatus.UNCONFIGURED,
    }
)


def _finalize_daily_dossier_run(
    *,
    root: Path,
    dossier_date: str | None,
    title: str | None,
    receipts: list[BlueprintRunReceipt],
    source_receipts: list[SourceCollectionReceipt],
    captures: list[InboxCaptureItem],
    evaluated_count: int,
    skipped_count: int,
    failed_instances: list[FailedBlueprintInstance],
    owner_principal_id: str | None = None,
) -> DailyDossierRunResult:
    dossier = build_and_persist_daily_dossier(
        workspace_dir=root,
        dossier_date=dossier_date,
        blueprint_receipts=receipts,
        inbox_captures=captures,
        title=title,
        synthesizer=None,
        owner_principal_id=owner_principal_id,
    )
    markdown = _render_dossier_markdown(dossier)
    return DailyDossierRunResult(
        dossier=dossier,
        markdown=markdown,
        evaluated_instance_count=evaluated_count,
        skipped_instance_count=skipped_count,
        failed_instances=failed_instances,
        blueprint_receipts=receipts,
        source_receipts=source_receipts,
    )


def run_enabled_research_blueprints_and_build_dossier(
    *,
    workspace_dir: str | Path | None = None,
    dossier_date: str | None = None,
    title: str | None = None,
    include_inbox_captures: bool = True,
    max_captures: int = 50,
    signal_payloads: Mapping[str, Any] | None = None,
    source_collector: ResearchSourceCollector | None = None,
    owner_principal_id: str | None = None,
    dry_run: bool = False,
) -> DailyDossierRunResult:
    """Evaluate all enabled research blueprints deterministically (zero LLM) and persist the daily dossier."""
    root = Path(workspace_dir or settings.workspace_dir)
    engine = build_research_blueprint_engine(workspace_dir=root)
    collector = source_collector if source_collector is not None else ResearchSourceCollector()
    captures: list[InboxCaptureItem] = []
    if include_inbox_captures:
        captures, _ = InboxCaptureStore(workspace_dir=root).list_captures(
            limit=max_captures,
            owner_principal_id=owner_principal_id,
        )

    templates_by_id = {tpl.template_id: tpl for tpl in engine.list_templates()}
    instances = engine.list_instances()

    receipts: list[BlueprintRunReceipt] = []
    source_receipts: list[SourceCollectionReceipt] = []
    failed_instances: list[FailedBlueprintInstance] = []
    evaluated_count = 0
    skipped_count = 0

    for instance in instances:
        if not instance.enabled:
            skipped_count += 1
            continue
        template = templates_by_id.get(instance.template_id)
        if template is None:
            failed_instances.append(
                FailedBlueprintInstance(
                    instance_id=instance.instance_id,
                    error=f"blueprint_template_not_found: Blueprint template '{instance.template_id}' not found.",
                )
            )
            continue

        if signal_payloads is not None and instance.instance_id in signal_payloads:
            payload = signal_payloads[instance.instance_id]
        elif template.signal_adapter in _COLLECTED_ADAPTER_KINDS:
            collected = collector.collect(instance, template)
            source_receipts.append(collected.receipt)
            if collected.receipt.status in _SKIP_EVALUATION_SOURCE_STATUSES:
                skipped_count += 1
                continue
            payload = collected.payload
        else:
            payload = _default_signal_payload_for_instance(instance, template, captures)

        try:
            receipt = engine.run_blueprint(
                instance.instance_id,
                signal_payload=payload,
                synthesizer=None,
                dry_run=dry_run,
            )
            receipts.append(receipt)
            evaluated_count += 1
        except BlueprintEngineError as exc:
            failed_instances.append(
                FailedBlueprintInstance(
                    instance_id=instance.instance_id,
                    error=f"{exc.code}: {exc}"[:500],
                )
            )

    return _finalize_daily_dossier_run(
        root=root,
        dossier_date=dossier_date,
        title=title,
        receipts=receipts,
        source_receipts=source_receipts,
        captures=captures,
        evaluated_count=evaluated_count,
        skipped_count=skipped_count,
        failed_instances=failed_instances,
        owner_principal_id=owner_principal_id,
    )


async def run_enabled_research_blueprints_and_build_dossier_async(
    *,
    workspace_dir: str | Path | None = None,
    dossier_date: str | None = None,
    title: str | None = None,
    include_inbox_captures: bool = True,
    max_captures: int = 50,
    signal_payloads: Mapping[str, Any] | None = None,
    source_collector: ResearchSourceCollector | None = None,
    allowed_connectors: frozenset[str] | None = None,
    owner_principal_id: str | None = None,
    dry_run: bool = False,
) -> DailyDossierRunResult:
    """Async counterpart avoiding nested `asyncio.run` loops over shared async DB engines."""
    root = Path(workspace_dir or settings.workspace_dir)
    engine = build_research_blueprint_engine(workspace_dir=root)
    collector = source_collector if source_collector is not None else ResearchSourceCollector(
        allowed_connectors=allowed_connectors
    )
    captures: list[InboxCaptureItem] = []
    if include_inbox_captures:
        captures, _ = await asyncio.to_thread(
            InboxCaptureStore(workspace_dir=root).list_captures,
            limit=max_captures,
            owner_principal_id=owner_principal_id,
        )

    templates_by_id = {tpl.template_id: tpl for tpl in await asyncio.to_thread(engine.list_templates)}
    instances = await asyncio.to_thread(engine.list_instances)

    receipts: list[BlueprintRunReceipt] = []
    source_receipts: list[SourceCollectionReceipt] = []
    failed_instances: list[FailedBlueprintInstance] = []
    evaluated_count = 0
    skipped_count = 0

    for instance in instances:
        if not instance.enabled:
            skipped_count += 1
            continue
        template = templates_by_id.get(instance.template_id)
        if template is None:
            failed_instances.append(
                FailedBlueprintInstance(
                    instance_id=instance.instance_id,
                    error=f"blueprint_template_not_found: Blueprint template '{instance.template_id}' not found.",
                )
            )
            continue

        if signal_payloads is not None and instance.instance_id in signal_payloads:
            payload = signal_payloads[instance.instance_id]
        elif template.signal_adapter in _COLLECTED_ADAPTER_KINDS:
            collected = await collector.collect_async(instance, template)
            source_receipts.append(collected.receipt)
            if collected.receipt.status in _SKIP_EVALUATION_SOURCE_STATUSES:
                skipped_count += 1
                continue
            payload = collected.payload
        else:
            payload = _default_signal_payload_for_instance(instance, template, captures)

        try:
            receipt = await asyncio.to_thread(
                engine.run_blueprint,
                instance.instance_id,
                signal_payload=payload,
                synthesizer=None,
                dry_run=dry_run,
            )
            receipts.append(receipt)
            evaluated_count += 1
        except BlueprintEngineError as exc:
            failed_instances.append(
                FailedBlueprintInstance(
                    instance_id=instance.instance_id,
                    error=f"{exc.code}: {exc}"[:500],
                )
            )

    return await asyncio.to_thread(
        _finalize_daily_dossier_run,
        root=root,
        dossier_date=dossier_date,
        title=title,
        receipts=receipts,
        source_receipts=source_receipts,
        captures=captures,
        evaluated_count=evaluated_count,
        skipped_count=skipped_count,
        failed_instances=failed_instances,
        owner_principal_id=owner_principal_id,
    )


def read_dossier_markdown(
    *,
    dossier_id: str,
    workspace_dir: str | Path | None = None,
    owner_principal_id: str | None = None,
) -> str:
    """Safely read a persisted dossier's Markdown file without following symlinks.

    When ``owner_principal_id`` is provided, validate the sibling JSON record
    strictly belongs to that owner (missing, untagged, or foreign returns 404).
    """
    cleaned_id = dossier_id.strip()
    if not _DOSSIER_ID_RE.match(cleaned_id):
        raise ProactiveResearchError(
            "invalid_dossier_id",
            "Invalid dossier identifier.",
            status_code=422,
        )
    if owner_principal_id is not None and not owner_principal_id.strip():
        raise ProactiveResearchError("dossier_not_found", f"Dossier '{cleaned_id}' not found.", status_code=404)
    clean_owner = owner_principal_id.strip() if owner_principal_id is not None else None
    root = Path(workspace_dir or settings.workspace_dir)
    if _check_safe_existing_dir(root, label="workspace_root") is None:
        raise ProactiveResearchError("dossier_not_found", f"Dossier '{cleaned_id}' not found.", status_code=404)
    artifacts_dir = _check_safe_existing_dir(root / "artifacts", label="artifacts")
    if artifacts_dir is None:
        raise ProactiveResearchError("dossier_not_found", f"Dossier '{cleaned_id}' not found.", status_code=404)
    base_dir = _check_safe_existing_dir(artifacts_dir / "research-dossiers", label="research-dossiers")
    if base_dir is None:
        raise ProactiveResearchError("dossier_not_found", f"Dossier '{cleaned_id}' not found.", status_code=404)

    for entry in sorted(base_dir.iterdir(), key=lambda p: p.name, reverse=True):
        if not _DATE_RE.match(entry.name):
            continue
        date_dir = _check_safe_existing_dir(entry, label=entry.name)
        if date_dir is None:
            continue
        md_file = date_dir / f"{cleaned_id}.md"
        try:
            raw = _read_bounded_regular_file(md_file, max_bytes=_MAX_DOSSIER_BYTES)
        except FileNotFoundError:
            continue
        if clean_owner is not None:
            json_file = date_dir / f"{cleaned_id}.json"
            try:
                json_raw = _read_bounded_regular_file(json_file, max_bytes=_MAX_DOSSIER_BYTES)
                parsed_json = DailyResearchDossier.model_validate(json.loads(json_raw.decode("utf-8")))
            except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                raise ProactiveResearchError("dossier_not_found", f"Dossier '{cleaned_id}' not found.", status_code=404) from None
            if parsed_json.owner_principal_id != clean_owner:
                raise ProactiveResearchError("dossier_not_found", f"Dossier '{cleaned_id}' not found.", status_code=404)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProactiveResearchError(
                "dossier_markdown_corrupt",
                f"Dossier markdown '{cleaned_id}' is not valid UTF-8.",
                status_code=500,
            ) from exc

    raise ProactiveResearchError("dossier_not_found", f"Dossier '{cleaned_id}' not found.", status_code=404)


def _get_telegram_delivery_lock(root: Path) -> asyncio.Lock:
    key = str(root.resolve())
    lock = _TELEGRAM_DELIVERY_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _TELEGRAM_DELIVERY_LOCKS[key] = lock
    return lock


@contextmanager
def _telegram_delivery_file_lock(root: Path) -> Iterator[None]:
    target_dir = _ensure_safe_dir(root, ("artifacts", "research-dossiers"))
    lock_file = target_dir / _TELEGRAM_DELIVERY_LOCK_FILENAME
    try:
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ProactiveResearchError(
                "workspace_symlink_forbidden",
                "Telegram delivery lock file cannot be a symlink.",
                status_code=403,
            ) from exc
        raise ProactiveResearchError(
            "telegram_delivery_lock_failed",
            f"Failed to open Telegram delivery lock file: {exc}",
            status_code=500,
        ) from exc
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _load_telegram_delivery_state_unlocked(root: Path) -> dict[str, dict[str, str]]:
    artifacts_dir = _check_safe_existing_dir(root / "artifacts", label="artifacts")
    if artifacts_dir is None:
        return {}
    base_dir = _check_safe_existing_dir(artifacts_dir / "research-dossiers", label="research-dossiers")
    if base_dir is None:
        return {}
    state_file = base_dir / _TELEGRAM_DELIVERY_STATE_FILENAME
    try:
        raw_bytes = _read_bounded_regular_file(state_file, max_bytes=_MAX_TELEGRAM_DELIVERY_STATE_BYTES)
    except FileNotFoundError:
        return {}
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProactiveResearchError(
            "telegram_delivery_state_corrupt",
            f"Telegram delivery state file is corrupt: {exc}",
            status_code=500,
        ) from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("sent_by_date"), dict):
        raise ProactiveResearchError(
            "telegram_delivery_state_corrupt",
            "Telegram delivery state payload is malformed.",
            status_code=500,
        )
    result: dict[str, dict[str, str]] = {}
    for date_key, entry in parsed["sent_by_date"].items():
        if not isinstance(date_key, str) or _TELEGRAM_DELIVERY_STATE_KEY_RE.fullmatch(date_key) is None or not isinstance(entry, dict):
            raise ProactiveResearchError(
                "telegram_delivery_state_corrupt",
                "Telegram delivery state contains invalid entry.",
                status_code=500,
            )
        result[date_key] = {str(k): str(v) for k, v in entry.items() if isinstance(k, str) and v is not None}
    return result


def _save_telegram_delivery_state_unlocked(root: Path, sent_by_date: dict[str, dict[str, str]]) -> None:
    target_dir = _ensure_safe_dir(root, ("artifacts", "research-dossiers"))
    trimmed_keys = sorted(sent_by_date.keys())[-_MAX_TELEGRAM_DELIVERY_DATES:]
    trimmed = {key: sent_by_date[key] for key in trimmed_keys}
    payload = json.dumps({"schema_version": 1, "sent_by_date": trimmed}, indent=2, sort_keys=True) + "\n"
    _atomic_write_text_0600(
        target_dir / _TELEGRAM_DELIVERY_STATE_FILENAME,
        payload,
        prefix=".dossier-tg-state-",
    )


def format_dossier_telegram_summary(dossier: DailyResearchDossier) -> str:
    """Format a concise operator-facing Telegram notification for a daily dossier."""
    lines = [
        f"Daily Research Dossier ({dossier.dossier_date})",
        dossier.push_summary,
    ]
    if dossier.action_cards:
        lines.append(f"Action cards: {len(dossier.action_cards)}")
    return "\n".join(lines)[:4096]


async def send_dossier_telegram_summary(
    dossier: DailyResearchDossier,
    *,
    workspace_dir: str | Path | None = None,
    telegram_adapter: Any | None = None,
    expected_owner_principal_id: str | None = None,
) -> TelegramDossierNotificationReceipt:
    """Send an idempotent Telegram summary keyed by `dossier_date`; fail-safe if unpaired.

    Uses a per-workspace asyncio lock plus an exclusive file lock around
    check -> claim (`in_flight`) -> reload-merge -> record (`sent`) so
    concurrent invocations for the same date never double-send and concurrent
    dates never clobber each other. Corrupt state files fail closed.
    """
    root = Path(workspace_dir or settings.workspace_dir)
    dossier_date = _validate_iso_date(dossier.dossier_date)
    effective_owner = (
        expected_owner_principal_id.strip()
        if isinstance(expected_owner_principal_id, str) and expected_owner_principal_id.strip()
        else (
            dossier.owner_principal_id.strip()
            if isinstance(dossier.owner_principal_id, str) and dossier.owner_principal_id.strip()
            else None
        )
    )
    if effective_owner is not None:
        owner_hash = hashlib.sha256(effective_owner.encode("utf-8")).hexdigest()[:16]
        state_key = f"{owner_hash}:{dossier_date}"
        idempotency_key = f"research-dossier-daily:{owner_hash}:{dossier_date}"
    else:
        state_key = dossier_date
        idempotency_key = f"research-dossier-daily:{dossier_date}"

    async with _get_telegram_delivery_lock(root):
        with _telegram_delivery_file_lock(root):
            sent_by_date = _load_telegram_delivery_state_unlocked(root)
            existing = sent_by_date.get(state_key)
            if existing is not None:
                existing_status = existing.get("status", "sent")
                reason = "in_flight_for_date" if existing_status == "in_flight" else "already_sent_for_date"
                return TelegramDossierNotificationReceipt(
                    status=TelegramDossierDeliveryStatus.SKIPPED_ALREADY_SENT,
                    dossier_date=dossier_date,
                    dossier_id=dossier.dossier_id,
                    idempotency_key=idempotency_key,
                    reason=reason,
                    external_message_id=existing.get("external_message_id"),
                )
            sent_by_date[state_key] = {
                "status": "in_flight",
                "dossier_id": dossier.dossier_id,
                "idempotency_key": idempotency_key,
                "claimed_at": _utc_now_iso(),
                **({"owner_principal_id": effective_owner} if effective_owner is not None else {}),
            }
            _save_telegram_delivery_state_unlocked(root, sent_by_date)

        from src.extensions.telegram_transport import TelegramTransportError, default_telegram_transport

        adapter = telegram_adapter if telegram_adapter is not None else default_telegram_transport
        content = format_dossier_telegram_summary(dossier)

        delivery: Any = None
        failure_status: TelegramDossierDeliveryStatus | None = None
        failure_reason: str | None = None
        try:
            delivery = await adapter.send_proactive_message(
                content=content,
                idempotency_key=idempotency_key,
                expected_owner_principal_id=expected_owner_principal_id,
            )
        except TelegramTransportError as exc:
            if exc.code in _TELEGRAM_UNPAIRED_CODES:
                failure_status = TelegramDossierDeliveryStatus.SKIPPED_NOT_PAIRED
            else:
                failure_status = TelegramDossierDeliveryStatus.FAILED
            failure_reason = exc.code
        except Exception as exc:
            failure_status = TelegramDossierDeliveryStatus.FAILED
            failure_reason = type(exc).__name__

        if failure_status is None and isinstance(delivery, dict) and delivery.get("status") == "delivered":
            ext_id = delivery.get("external_message_id")
            ext_id_str = str(ext_id) if ext_id is not None else None
            with _telegram_delivery_file_lock(root):
                merged = _load_telegram_delivery_state_unlocked(root)
                merged[state_key] = {
                    "status": "sent",
                    "dossier_id": dossier.dossier_id,
                    "idempotency_key": idempotency_key,
                    "sent_at": _utc_now_iso(),
                    **({"owner_principal_id": effective_owner} if effective_owner is not None else {}),
                    **({"external_message_id": ext_id_str} if ext_id_str is not None else {}),
                }
                _save_telegram_delivery_state_unlocked(root, merged)
            return TelegramDossierNotificationReceipt(
                status=TelegramDossierDeliveryStatus.SENT,
                dossier_date=dossier_date,
                dossier_id=dossier.dossier_id,
                idempotency_key=idempotency_key,
                external_message_id=ext_id_str,
            )

        # Release the in_flight claim on non-delivered outcome so a later retry can succeed.
        with _telegram_delivery_file_lock(root):
            merged = _load_telegram_delivery_state_unlocked(root)
            current_entry = merged.get(state_key)
            if current_entry is not None and current_entry.get("status") == "in_flight":
                merged.pop(state_key, None)
                _save_telegram_delivery_state_unlocked(root, merged)

        if failure_status is not None:
            return TelegramDossierNotificationReceipt(
                status=failure_status,
                dossier_date=dossier_date,
                dossier_id=dossier.dossier_id,
                idempotency_key=idempotency_key,
                reason=failure_reason,
            )

        reason = (
            str(delivery.get("last_error") or delivery.get("status") or "delivery_failed")
            if isinstance(delivery, dict)
            else "delivery_failed"
        )
        return TelegramDossierNotificationReceipt(
            status=TelegramDossierDeliveryStatus.FAILED,
            dossier_date=dossier_date,
            dossier_id=dossier.dossier_id,
            idempotency_key=idempotency_key,
            reason=reason,
        )


__all__ = [
    "ActionCardKind",
    "ActionCardRiskTier",
    "DailyDossierRunResult",
    "DailyResearchDossier",
    "DossierActionCard",
    "DossierArtifactBundle",
    "DossierSection",
    "DossierSynthesizer",
    "FailedBlueprintInstance",
    "INBOX_CAPTURE_DIGEST_TEMPLATE_ID",
    "InboxCaptureItem",
    "InboxCaptureRequest",
    "InboxCaptureSource",
    "InboxCaptureStore",
    "MCP_KNOWLEDGE_DIGEST_TEMPLATE_ID",
    "ProactiveResearchError",
    "TelegramDossierDeliveryStatus",
    "TelegramDossierNotificationReceipt",
    "WORK_AND_PAPER_RADAR_TEMPLATE_ID",
    "build_and_persist_daily_dossier",
    "build_research_blueprint_engine",
    "format_dossier_telegram_summary",
    "list_persisted_dossiers",
    "proactive_research_blueprint_templates",
    "read_dossier_markdown",
    "redact_capture_text",
    "register_proactive_research_blueprints",
    "run_enabled_research_blueprints_and_build_dossier",
    "run_enabled_research_blueprints_and_build_dossier_async",
    "send_dossier_telegram_summary",
]

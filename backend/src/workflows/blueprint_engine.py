"""Deterministic SignalAdapter, ChangePredicate, and HA-style Blueprint Engine.

Zero live LLM calls; synthesis is invoked strictly when ChangePredicate reports
``changed=True``, bounded by ``max_synthesis_items``, and tagged with
``InferencePriority.REPORTS_RESEARCH_MEMORY``.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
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
from typing import Any, Callable, Iterator, Mapping

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fails closed at runtime.
    fcntl = None  # type: ignore[assignment]

from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.extensions.capability_pack import InferencePriority


class SignalAdapterKind(str, Enum):
    """Read-only signal adapter kinds (zero LLM calls)."""

    HTTPS_PINNED = "https_pinned"
    WORKSPACE_TEXT = "workspace_text"
    CONNECTOR_READ = "connector_read"
    MCP_READ_SNAPSHOT = "mcp_read_snapshot"
    INBOX_CAPTURE = "inbox_capture"


class ChangePredicateKind(str, Enum):
    """Deterministic zero-GPU/zero-LLM change detection predicates."""

    HASH_DIFF = "hash_diff"
    CURSOR_ADVANCE = "cursor_advance"
    KEYWORD_FILTER = "keyword_filter"
    DEDUPE = "dedupe"


class DeliveryPolicyKind(str, Enum):
    """Governed output delivery policy for blueprint runs."""

    ARTIFACT_ONLY = "artifact_only"
    SESSION_LOW_RISK_DRAFT = "session_low_risk_draft"
    EXACT_DIGEST_APPROVAL = "exact_digest_approval"


class BlueprintInputType(str, Enum):
    """Supported typed `!input` slot kinds."""

    STRING = "string"
    INTEGER = "integer"
    BOOLEAN = "boolean"
    STRING_LIST = "string_list"
    PATH = "path"


class BlueprintRunStatus(str, Enum):
    """Outcome state of a blueprint evaluation run."""

    SKIPPED_DISABLED = "skipped_disabled"
    SKIPPED_UNCHANGED = "skipped_unchanged"
    SYNTHESIZED = "synthesized"
    EVALUATED_NO_SYNTHESIZER = "evaluated_no_synthesizer"


class BlueprintEngineError(ValueError):
    """Typed domain error raised by BlueprintEngine operations."""

    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message)


class SignalSnapshot(BaseModel):
    """Normalized, read-only snapshot emitted by a SignalAdapter."""

    model_config = ConfigDict(extra="forbid")

    adapter_kind: SignalAdapterKind
    source_id: str = Field(min_length=1, max_length=256)
    items: list[dict[str, Any]] = Field(default_factory=list)
    raw_text: str = ""
    cursor: str | None = None
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    collected_at: str
    read_only: bool = True


class PredicateConfig(BaseModel):
    """Configuration for a deterministic ChangePredicate."""

    model_config = ConfigDict(extra="forbid")

    kind: ChangePredicateKind
    keywords: list[str] = Field(default_factory=list)
    dedupe_key: str = Field(default="id", min_length=1, max_length=128)
    cursor_field: str = Field(default="cursor", min_length=1, max_length=128)
    case_sensitive: bool = False


class PredicateState(BaseModel):
    """Persisted per-instance cursor/hash/dedupe state."""

    model_config = ConfigDict(extra="forbid")

    last_content_hash: str | None = None
    last_cursor: str | None = None
    seen_keys: list[str] = Field(default_factory=list)


class ChangePredicateResult(BaseModel):
    """Deterministic result from evaluating a ChangePredicate."""

    model_config = ConfigDict(extra="forbid")

    kind: ChangePredicateKind
    changed: bool
    matched_items: list[dict[str, Any]] = Field(default_factory=list)
    next_cursor: str | None = None
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    next_seen_keys: list[str] = Field(default_factory=list)
    reason: str = ""


class BlueprintInputSlot(BaseModel):
    """Home-Assistant-style `!input` slot declaration on a BlueprintTemplate."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")
    input_type: BlueprintInputType = BlueprintInputType.STRING
    description: str = ""
    required: bool = True
    default: Any = None


class BlueprintTemplate(BaseModel):
    """Versioned blueprint template with typed `!input` slots and delivery policy."""

    model_config = ConfigDict(extra="forbid")

    template_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    version: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=160)
    description: str = ""
    signal_adapter: SignalAdapterKind
    predicate: PredicateConfig
    delivery_policy: DeliveryPolicyKind = DeliveryPolicyKind.ARTIFACT_ONLY
    input_slots: list[BlueprintInputSlot] = Field(default_factory=list)
    prompt_template: str = ""
    inference_priority: InferencePriority = InferencePriority.REPORTS_RESEARCH_MEMORY
    max_synthesis_items: int = Field(default=25, ge=1, le=200)


class BlueprintInstance(BaseModel):
    """Operator-configured blueprint instance preserving `!input` values across template upgrades."""

    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    template_id: str = Field(min_length=1, max_length=128)
    template_version: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=160)
    enabled: bool = True
    input_values: dict[str, Any] = Field(default_factory=dict)
    predicate_state: PredicateState = Field(default_factory=PredicateState)
    created_at: str
    updated_at: str


class BlueprintSynthesisRequest(BaseModel):
    """Bounded synthesis payload handed to the configured synthesizer at REPORTS_RESEARCH_MEMORY priority."""

    model_config = ConfigDict(extra="forbid")

    instance_id: str
    template_id: str
    template_version: str
    priority: InferencePriority = InferencePriority.REPORTS_RESEARCH_MEMORY
    delivery_policy: DeliveryPolicyKind
    resolved_inputs: dict[str, Any]
    rendered_prompt: str
    matched_items: list[dict[str, Any]]
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class BlueprintRunReceipt(BaseModel):
    """Typed receipt emitted for every blueprint evaluation or run."""

    model_config = ConfigDict(extra="forbid")

    instance_id: str
    template_id: str
    template_version: str
    status: BlueprintRunStatus
    adapter_kind: SignalAdapterKind
    predicate_result: ChangePredicateResult
    delivery_policy: DeliveryPolicyKind
    inference_priority: InferencePriority
    synthesizer_invoked: bool
    resolved_inputs: dict[str, Any]
    rendered_prompt: str | None = None
    synthesis_output: Any = None
    evaluated_at: str


BlueprintSynthesizer = Callable[[BlueprintSynthesisRequest], Any]

_INPUT_PLACEHOLDER_RE: re.Pattern[str] = re.compile(r"!input\s+([a-zA-Z_][a-zA-Z0-9_]*)")
_MAX_WORKSPACE_TEXT_BYTES = 512 * 1024
_MAX_SEEN_KEYS = 1000


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_workspace_relative_path(relative_path: str) -> list[str]:
    """Validate relative workspace path segments; deny traversal, dotfiles, DB files, and blueprints/."""
    if not relative_path or "\x00" in relative_path or "\\" in relative_path or relative_path.startswith("/"):
        raise BlueprintEngineError(
            "invalid_workspace_path",
            "Workspace path must be a clean relative POSIX path without backslashes or null bytes.",
        )
    parts = relative_path.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise BlueprintEngineError(
            "workspace_path_escape",
            "Workspace path contains empty or traversal segments.",
        )
    if parts[0].lower() == "blueprints" or (
        len(parts) >= 2 and parts[0].lower() == "workflows" and parts[1].lower() == "blueprints"
    ):
        raise BlueprintEngineError(
            "workspace_path_forbidden",
            "Reading internal blueprints/ state directory is forbidden.",
            status_code=403,
        )
    for part in parts:
        lowered = part.lower()
        if part.startswith("."):
            raise BlueprintEngineError(
                "workspace_dotfile_forbidden",
                f"Reading hidden dotfile/directory '{part}' is forbidden.",
                status_code=403,
            )
        if lowered == "seraph.db" or lowered.startswith("seraph.db"):
            raise BlueprintEngineError(
                "workspace_db_forbidden",
                "Reading Seraph database files is forbidden.",
                status_code=403,
            )
    return parts


def _read_bounded_workspace_text(workspace_root: Path, relative_path: str) -> str:
    """Walk workspace_root using dir_fd + O_NOFOLLOW without .resolve() and read bounded UTF-8 text."""
    parts = _validate_workspace_relative_path(relative_path)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC

    try:
        dir_fd = os.open(workspace_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise BlueprintEngineError("workspace_root_unreadable", f"Failed to open workspace root: {exc}") from exc

    file_fd = -1
    try:
        for segment in parts[:-1]:
            try:
                child_fd = os.open(segment, dir_flags, dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise BlueprintEngineError(
                        "workspace_symlink_forbidden",
                        "Symlinks are forbidden for WORKSPACE_TEXT.",
                        status_code=403,
                    ) from exc
                raise BlueprintEngineError(
                    "workspace_file_unreadable",
                    f"Failed to traverse workspace directory '{segment}': {exc}",
                ) from exc
            os.close(dir_fd)
            dir_fd = child_fd

        try:
            file_fd = os.open(parts[-1], file_flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise BlueprintEngineError(
                    "workspace_symlink_forbidden",
                    "Symlinks are forbidden for WORKSPACE_TEXT.",
                    status_code=403,
                ) from exc
            raise BlueprintEngineError(
                "workspace_file_unreadable",
                f"Failed to open workspace text file: {exc}",
            ) from exc

        before = os.fstat(file_fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise BlueprintEngineError(
                "workspace_file_not_regular",
                "Target workspace path must be a regular unlinked file.",
                status_code=403,
            )
        if before.st_size > _MAX_WORKSPACE_TEXT_BYTES:
            raise BlueprintEngineError("workspace_file_too_large", "Workspace text exceeds bounded read limit.")

        raw = bytearray()
        while len(raw) <= _MAX_WORKSPACE_TEXT_BYTES:
            chunk = os.read(file_fd, min(65536, _MAX_WORKSPACE_TEXT_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        after = os.fstat(file_fd)
        if len(raw) > _MAX_WORKSPACE_TEXT_BYTES:
            raise BlueprintEngineError("workspace_file_too_large", "Workspace text exceeds bounded read limit.")
        if (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise BlueprintEngineError("workspace_file_changed", "Workspace text file changed during read.")
        try:
            return bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BlueprintEngineError("workspace_file_invalid_utf8", "Workspace text file is not valid UTF-8.") from exc
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(dir_fd)


class SignalAdapter:
    """Read-only, zero-LLM signal collector supporting all SignalAdapterKind variants."""

    @staticmethod
    def collect(
        adapter_kind: SignalAdapterKind,
        *,
        source_id: str,
        payload: Mapping[str, Any] | list[dict[str, Any]] | str | None = None,
        workspace_root: Path | None = None,
        bound_workspace_path: str | None = None,
    ) -> SignalSnapshot:
        """Collect a normalized read-only SignalSnapshot without invoking any LLM or live network."""
        items: list[dict[str, Any]] = []
        raw_text = ""
        cursor: str | None = None

        if adapter_kind is SignalAdapterKind.WORKSPACE_TEXT:
            target_path = bound_workspace_path
            if target_path is None and isinstance(payload, Mapping) and "path" in payload:
                target_path = str(payload["path"])
            if target_path is not None:
                root = workspace_root or Path(settings.workspace_dir)
                raw_text = _read_bounded_workspace_text(root, target_path)
                items = [{"path": target_path, "text": raw_text}]
            elif isinstance(payload, str):
                raw_text = payload
                if raw_text:
                    items = [{"text": raw_text}]
        elif isinstance(payload, str):
            raw_text = payload
            if raw_text:
                items = [{"text": raw_text}]
        elif isinstance(payload, list):
            items = [dict(entry) for entry in payload if isinstance(entry, Mapping)]
        elif isinstance(payload, Mapping):
            raw_items = payload.get("items")
            if isinstance(raw_items, list):
                items = [dict(entry) for entry in raw_items if isinstance(entry, Mapping)]
            raw_text = str(payload.get("raw_text") or payload.get("text") or "")
            raw_cursor = payload.get("cursor")
            if raw_cursor is not None and str(raw_cursor).strip():
                cursor = str(raw_cursor).strip()
            if not items and raw_text:
                items = [{"text": raw_text}]
            elif not items and not raw_text and payload:
                items = [dict(payload)]

        content_hash = _canonical_sha256(
            {
                "adapter_kind": adapter_kind.value,
                "source_id": source_id,
                "items": items,
                "raw_text": raw_text,
                "cursor": cursor,
            }
        )
        return SignalSnapshot(
            adapter_kind=adapter_kind,
            source_id=source_id,
            items=items,
            raw_text=raw_text,
            cursor=cursor,
            content_hash=content_hash,
            collected_at=_utc_now_iso(),
            read_only=True,
        )


def evaluate_change_predicate(
    snapshot: SignalSnapshot,
    config: PredicateConfig,
    state: PredicateState,
) -> ChangePredicateResult:
    """Deterministically evaluate a ChangePredicate with zero GPU/LLM calls."""
    if config.kind is ChangePredicateKind.HASH_DIFF:
        changed = state.last_content_hash != snapshot.content_hash
        matched = list(snapshot.items) if changed else []
        return ChangePredicateResult(
            kind=config.kind,
            changed=changed,
            matched_items=matched,
            next_cursor=snapshot.cursor or state.last_cursor,
            content_hash=snapshot.content_hash,
            next_seen_keys=list(state.seen_keys),
            reason="content_hash_changed" if changed else "content_hash_unchanged",
        )

    if config.kind is ChangePredicateKind.CURSOR_ADVANCE:
        candidate_cursor = snapshot.cursor
        if candidate_cursor is None:
            for item in reversed(snapshot.items):
                val = item.get(config.cursor_field)
                if val is not None and str(val).strip():
                    candidate_cursor = str(val).strip()
                    break
        changed = bool(candidate_cursor is not None and candidate_cursor != state.last_cursor)
        matched_cursor: list[dict[str, Any]] = []
        if changed:
            for item in snapshot.items:
                item_cursor = item.get(config.cursor_field)
                if item_cursor is None or str(item_cursor).strip() != state.last_cursor:
                    matched_cursor.append(item)
        return ChangePredicateResult(
            kind=config.kind,
            changed=changed,
            matched_items=matched_cursor,
            next_cursor=candidate_cursor if candidate_cursor is not None else state.last_cursor,
            content_hash=snapshot.content_hash,
            next_seen_keys=list(state.seen_keys),
            reason="cursor_advanced" if changed else "cursor_unchanged",
        )

    if config.kind is ChangePredicateKind.KEYWORD_FILTER:
        keywords = [kw if config.case_sensitive else kw.lower() for kw in config.keywords if kw]
        matched_kw: list[dict[str, Any]] = []
        for item in snapshot.items:
            blob = json.dumps(item, sort_keys=True, ensure_ascii=False)
            haystack = blob if config.case_sensitive else blob.lower()
            if not keywords or any(kw in haystack for kw in keywords):
                matched_kw.append(item)
        changed = bool(matched_kw) and (state.last_content_hash != snapshot.content_hash)
        return ChangePredicateResult(
            kind=config.kind,
            changed=changed,
            matched_items=matched_kw if changed else [],
            next_cursor=snapshot.cursor or state.last_cursor,
            content_hash=snapshot.content_hash,
            next_seen_keys=list(state.seen_keys),
            reason="keyword_delta_matched" if changed else "no_new_keyword_matches",
        )

    # ChangePredicateKind.DEDUPE
    seen = set(state.seen_keys)
    ordered_seen = list(state.seen_keys)
    new_items: list[dict[str, Any]] = []
    for item in snapshot.items:
        raw_key = item.get(config.dedupe_key)
        key = str(raw_key).strip() if raw_key is not None and str(raw_key).strip() else _canonical_sha256(item)
        if key not in seen:
            seen.add(key)
            ordered_seen.append(key)
            new_items.append(item)
    bounded_seen = ordered_seen[-_MAX_SEEN_KEYS:]
    changed = bool(new_items)
    return ChangePredicateResult(
        kind=config.kind,
        changed=changed,
        matched_items=new_items,
        next_cursor=snapshot.cursor or state.last_cursor,
        content_hash=snapshot.content_hash,
        next_seen_keys=bounded_seen,
        reason="new_unique_items" if changed else "all_items_deduped",
    )


def _validate_slot_value(slot: BlueprintInputSlot, value: Any) -> Any:
    if slot.input_type is BlueprintInputType.STRING:
        if not isinstance(value, str):
            raise BlueprintEngineError("invalid_input_type", f"Input '{slot.name}' must be a string.")
        return value
    if slot.input_type is BlueprintInputType.PATH:
        if not isinstance(value, str):
            raise BlueprintEngineError("invalid_input_type", f"Input '{slot.name}' must be a relative path string.")
        _validate_workspace_relative_path(value)
        return value
    if slot.input_type is BlueprintInputType.INTEGER:
        if isinstance(value, bool) or not isinstance(value, int):
            raise BlueprintEngineError("invalid_input_type", f"Input '{slot.name}' must be an integer.")
        return value
    if slot.input_type is BlueprintInputType.BOOLEAN:
        if not isinstance(value, bool):
            raise BlueprintEngineError("invalid_input_type", f"Input '{slot.name}' must be a boolean.")
        return value
    if slot.input_type is BlueprintInputType.STRING_LIST:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise BlueprintEngineError("invalid_input_type", f"Input '{slot.name}' must be a list of strings.")
        return list(value)
    return value


def resolve_input_bindings(
    template: BlueprintTemplate,
    input_values: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve and type-validate HA-style `!input` bindings for a template."""
    resolved: dict[str, Any] = {}
    for slot in template.input_slots:
        if slot.name in input_values and input_values[slot.name] is not None:
            resolved[slot.name] = _validate_slot_value(slot, input_values[slot.name])
        elif slot.default is not None:
            resolved[slot.name] = _validate_slot_value(slot, slot.default)
        elif slot.required:
            raise BlueprintEngineError(
                "missing_required_input",
                f"Blueprint template '{template.template_id}' requires input '{slot.name}'.",
            )
    return resolved


def render_blueprint_prompt(prompt_template: str, resolved_inputs: Mapping[str, Any]) -> str:
    """Substitute `!input <slot_name>` placeholders with resolved operator values."""
    def _replace(match: re.Match[str]) -> str:
        slot_name = match.group(1)
        if slot_name not in resolved_inputs:
            return match.group(0)
        value = resolved_inputs[slot_name]
        if isinstance(value, list):
            return ", ".join(str(item) for item in value)
        return str(value)

    return _INPUT_PLACEHOLDER_RE.sub(_replace, prompt_template)


def default_blueprint_templates() -> tuple[BlueprintTemplate, ...]:
    """Built-in starter templates available out of the box."""
    return (
        BlueprintTemplate(
            template_id="seraph.blueprint.workspace-digest",
            version="1.0.0",
            name="Workspace Change Digest",
            description="Summarizes workspace text changes only when the SHA-256 hash changes.",
            signal_adapter=SignalAdapterKind.WORKSPACE_TEXT,
            predicate=PredicateConfig(kind=ChangePredicateKind.HASH_DIFF),
            delivery_policy=DeliveryPolicyKind.ARTIFACT_ONLY,
            input_slots=[
                BlueprintInputSlot(
                    name="topic",
                    input_type=BlueprintInputType.STRING,
                    description="Topic label for the digest artifact.",
                    required=True,
                ),
                BlueprintInputSlot(
                    name="source_path",
                    input_type=BlueprintInputType.PATH,
                    description="Relative path inside workspace_dir.",
                    required=False,
                    default="notes.md",
                ),
            ],
            prompt_template="Summarize deltas for !input topic from !input source_path.",
            inference_priority=InferencePriority.REPORTS_RESEARCH_MEMORY,
        ),
        BlueprintTemplate(
            template_id="seraph.blueprint.inbox-triage",
            version="1.0.0",
            name="Inbox Delta Triage",
            description="Advancing-cursor inbox watcher producing low-risk local drafts only on new items.",
            signal_adapter=SignalAdapterKind.INBOX_CAPTURE,
            predicate=PredicateConfig(kind=ChangePredicateKind.CURSOR_ADVANCE, cursor_field="cursor"),
            delivery_policy=DeliveryPolicyKind.SESSION_LOW_RISK_DRAFT,
            input_slots=[
                BlueprintInputSlot(
                    name="focus_area",
                    input_type=BlueprintInputType.STRING,
                    description="Operator priority focus area.",
                    required=True,
                ),
            ],
            prompt_template="Triage new inbox items for !input focus_area.",
            inference_priority=InferencePriority.REPORTS_RESEARCH_MEMORY,
        ),
    )


class BlueprintEngine:
    """Workspace-persisted Blueprint registry, migrator, and deterministic evaluator."""

    def __init__(self, workspace_dir: str | Path | None = None) -> None:
        self._workspace_dir = Path(workspace_dir or settings.workspace_dir)
        self._state_file = self._workspace_dir / "workflows" / "blueprints" / "state.json"
        self._lock_file = self._workspace_dir / "workflows" / "blueprints" / ".state.lock"
        self._thread_lock = threading.RLock()

    @property
    def state_file(self) -> Path:
        return self._state_file

    @contextmanager
    def _state_lock(self) -> Iterator[None]:
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            fd = os.open(self._lock_file, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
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

    def _load_state(self) -> dict[str, Any]:
        if not self._state_file.exists():
            default_templates: dict[str, Any] = {
                tpl.template_id: tpl.model_dump(mode="json")
                for tpl in default_blueprint_templates()
            }
            return {"templates": default_templates, "instances": {}}
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            raise BlueprintEngineError(
                "blueprint_state_corrupt",
                f"Blueprint state file is corrupt or unreadable: {exc}",
                status_code=500,
            ) from exc
        if not isinstance(raw, dict):
            raise BlueprintEngineError("blueprint_state_corrupt", "Blueprint state file is corrupt.", status_code=500)
        raw_templates = raw.get("templates")
        raw_instances = raw.get("instances")
        templates: dict[str, Any] = dict(raw_templates) if isinstance(raw_templates, dict) else {}
        instances: dict[str, Any] = dict(raw_instances) if isinstance(raw_instances, dict) else {}
        if not templates:
            templates = {
                tpl.template_id: tpl.model_dump(mode="json")
                for tpl in default_blueprint_templates()
            }
        return {"templates": templates, "instances": instances}

    def _save_state(self, state: dict[str, Any]) -> None:
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".blueprint-state-",
            suffix=".tmp",
            dir=str(self._state_file.parent),
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._state_file)
        finally:
            if fd >= 0:
                os.close(fd)
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    def register_template(self, template: BlueprintTemplate) -> BlueprintTemplate:
        """Register or upgrade a BlueprintTemplate, preserving operator `!input` values on existing instances."""
        with self._state_lock():
            state = self._load_state()
            state["templates"][template.template_id] = template.model_dump(mode="json")

            now = _utc_now_iso()
            for inst_id, raw_inst in list(state["instances"].items()):
                if raw_inst.get("template_id") != template.template_id:
                    continue
                inst = BlueprintInstance.model_validate(raw_inst)
                preserved = dict(inst.input_values)
                for slot in template.input_slots:
                    if slot.name not in preserved and slot.default is not None:
                        preserved[slot.name] = slot.default
                upgraded = inst.model_copy(
                    update={
                        "template_version": template.version,
                        "input_values": preserved,
                        "updated_at": now,
                    }
                )
                state["instances"][inst_id] = upgraded.model_dump(mode="json")

            self._save_state(state)
        return template

    def list_templates(self) -> list[BlueprintTemplate]:
        with self._state_lock():
            state = self._load_state()
        return [
            BlueprintTemplate.model_validate(raw)
            for _, raw in sorted(state["templates"].items())
        ]

    def get_template(self, template_id: str) -> BlueprintTemplate | None:
        with self._state_lock():
            state = self._load_state()
        raw = state["templates"].get(template_id)
        return BlueprintTemplate.model_validate(raw) if raw is not None else None

    def list_instances(self) -> list[BlueprintInstance]:
        with self._state_lock():
            state = self._load_state()
        return [
            BlueprintInstance.model_validate(raw)
            for _, raw in sorted(state["instances"].items())
        ]

    def get_instance(self, instance_id: str) -> BlueprintInstance | None:
        with self._state_lock():
            state = self._load_state()
        raw = state["instances"].get(instance_id)
        return BlueprintInstance.model_validate(raw) if raw is not None else None

    def upsert_instance(
        self,
        *,
        instance_id: str,
        template_id: str,
        name: str,
        input_values: Mapping[str, Any],
        enabled: bool = True,
    ) -> BlueprintInstance:
        """Create or update a BlueprintInstance with validated `!input` bindings."""
        with self._state_lock():
            state = self._load_state()
            raw_template = state["templates"].get(template_id)
            if raw_template is None:
                raise BlueprintEngineError(
                    "blueprint_template_not_found",
                    f"Blueprint template '{template_id}' not found.",
                    status_code=404,
                )
            template = BlueprintTemplate.model_validate(raw_template)
            resolved = resolve_input_bindings(template, input_values)

            now = _utc_now_iso()
            existing_raw = state["instances"].get(instance_id)
            if existing_raw is not None:
                existing = BlueprintInstance.model_validate(existing_raw)
                created_at = existing.created_at
                predicate_state = existing.predicate_state
            else:
                created_at = now
                predicate_state = PredicateState()

            # Preserve any extra operator values plus validated bindings
            merged_inputs = {**dict(input_values), **resolved}
            instance = BlueprintInstance(
                instance_id=instance_id,
                template_id=template.template_id,
                template_version=template.version,
                name=name,
                enabled=enabled,
                input_values=merged_inputs,
                predicate_state=predicate_state,
                created_at=created_at,
                updated_at=now,
            )
            state["instances"][instance_id] = instance.model_dump(mode="json")
            self._save_state(state)
            return instance

    def run_blueprint(
        self,
        instance_id: str,
        *,
        signal_payload: Mapping[str, Any] | list[dict[str, Any]] | str | None = None,
        synthesizer: BlueprintSynthesizer | None = None,
        dry_run: bool = False,
    ) -> BlueprintRunReceipt:
        """Evaluate SignalAdapter + ChangePredicate; invoke synthesizer ONLY when changed=True."""
        with self._state_lock():
            state = self._load_state()
            raw_inst = state["instances"].get(instance_id)
            if raw_inst is None:
                raise BlueprintEngineError(
                    "blueprint_instance_not_found",
                    f"Blueprint instance '{instance_id}' not found.",
                    status_code=404,
                )
            instance = BlueprintInstance.model_validate(raw_inst)
            raw_tpl = state["templates"].get(instance.template_id)
            if raw_tpl is None:
                raise BlueprintEngineError(
                    "blueprint_template_not_found",
                    f"Blueprint template '{instance.template_id}' not found.",
                    status_code=404,
                )
            template = BlueprintTemplate.model_validate(raw_tpl)
            resolved_inputs = resolve_input_bindings(template, instance.input_values)
            evaluated_at = _utc_now_iso()

            if not instance.enabled:
                return BlueprintRunReceipt(
                    instance_id=instance.instance_id,
                    template_id=template.template_id,
                    template_version=template.version,
                    status=BlueprintRunStatus.SKIPPED_DISABLED,
                    adapter_kind=template.signal_adapter,
                    predicate_result=ChangePredicateResult(
                        kind=template.predicate.kind,
                        changed=False,
                        matched_items=[],
                        next_cursor=instance.predicate_state.last_cursor,
                        content_hash=instance.predicate_state.last_content_hash or _canonical_sha256({}),
                        next_seen_keys=list(instance.predicate_state.seen_keys),
                        reason="instance_disabled",
                    ),
                    delivery_policy=template.delivery_policy,
                    inference_priority=template.inference_priority,
                    synthesizer_invoked=False,
                    resolved_inputs=resolved_inputs,
                    rendered_prompt=None,
                    synthesis_output=None,
                    evaluated_at=evaluated_at,
                )

            bound_workspace_path: str | None = None
            effective_payload = signal_payload
            if template.signal_adapter is SignalAdapterKind.WORKSPACE_TEXT:
                if isinstance(signal_payload, Mapping) and "path" in signal_payload:
                    raise BlueprintEngineError(
                        "workspace_path_override_forbidden",
                        "WORKSPACE_TEXT path is bound to resolved_inputs['source_path'] and cannot be overridden by signal_payload.",
                        status_code=403,
                    )
                source_path = resolved_inputs.get("source_path")
                if not isinstance(source_path, str) or not source_path:
                    raise BlueprintEngineError(
                        "missing_required_input",
                        f"WORKSPACE_TEXT blueprint '{template.template_id}' requires a validated 'source_path' input.",
                    )
                bound_workspace_path = source_path
                effective_payload = None

            snapshot = SignalAdapter.collect(
                template.signal_adapter,
                source_id=instance.instance_id,
                payload=effective_payload,
                workspace_root=self._workspace_dir,
                bound_workspace_path=bound_workspace_path,
            )
            predicate_result = evaluate_change_predicate(
                snapshot,
                template.predicate,
                instance.predicate_state,
            )

            if not predicate_result.changed:
                return BlueprintRunReceipt(
                    instance_id=instance.instance_id,
                    template_id=template.template_id,
                    template_version=template.version,
                    status=BlueprintRunStatus.SKIPPED_UNCHANGED,
                    adapter_kind=template.signal_adapter,
                    predicate_result=predicate_result,
                    delivery_policy=template.delivery_policy,
                    inference_priority=template.inference_priority,
                    synthesizer_invoked=False,
                    resolved_inputs=resolved_inputs,
                    rendered_prompt=None,
                    synthesis_output=None,
                    evaluated_at=evaluated_at,
                )

            bounded_items = predicate_result.matched_items[: template.max_synthesis_items]
            rendered_prompt = render_blueprint_prompt(template.prompt_template, resolved_inputs)

            synthesis_output: Any = None
            status = BlueprintRunStatus.EVALUATED_NO_SYNTHESIZER
            synthesizer_invoked = False
            if synthesizer is not None:
                synthesis_request = BlueprintSynthesisRequest(
                    instance_id=instance.instance_id,
                    template_id=template.template_id,
                    template_version=template.version,
                    priority=template.inference_priority,
                    delivery_policy=template.delivery_policy,
                    resolved_inputs=resolved_inputs,
                    rendered_prompt=rendered_prompt,
                    matched_items=bounded_items,
                    content_hash=predicate_result.content_hash,
                )
                # Commit predicate_state ONLY AFTER synthesizer succeeds so failures retry the delta.
                synthesis_output = synthesizer(synthesis_request)
                status = BlueprintRunStatus.SYNTHESIZED
                synthesizer_invoked = True

            if not dry_run:
                updated_instance = instance.model_copy(
                    update={
                        "template_version": template.version,
                        "predicate_state": PredicateState(
                            last_content_hash=predicate_result.content_hash,
                            last_cursor=predicate_result.next_cursor,
                            seen_keys=predicate_result.next_seen_keys,
                        ),
                        "updated_at": evaluated_at,
                    }
                )
                state["instances"][instance.instance_id] = updated_instance.model_dump(mode="json")
                self._save_state(state)

            return BlueprintRunReceipt(
                instance_id=instance.instance_id,
                template_id=template.template_id,
                template_version=template.version,
                status=status,
                adapter_kind=template.signal_adapter,
                predicate_result=predicate_result,
                delivery_policy=template.delivery_policy,
                inference_priority=template.inference_priority,
                synthesizer_invoked=synthesizer_invoked,
                resolved_inputs=resolved_inputs,
                rendered_prompt=rendered_prompt,
                synthesis_output=synthesis_output,
                evaluated_at=evaluated_at,
            )


__all__ = [
    "BlueprintEngine",
    "BlueprintEngineError",
    "BlueprintInputSlot",
    "BlueprintInputType",
    "BlueprintInstance",
    "BlueprintRunReceipt",
    "BlueprintRunStatus",
    "BlueprintSynthesisRequest",
    "BlueprintSynthesizer",
    "BlueprintTemplate",
    "ChangePredicateKind",
    "ChangePredicateResult",
    "DeliveryPolicyKind",
    "PredicateConfig",
    "PredicateState",
    "SignalAdapter",
    "SignalAdapterKind",
    "SignalSnapshot",
    "default_blueprint_templates",
    "evaluate_change_predicate",
    "render_blueprint_prompt",
    "resolve_input_bindings",
]

"""Local-only unsent drafts API (`POST/GET /api/drafts/local`) for S3a (#1685).

Persists bounded, principal-scoped unsent drafts inside the canonical
workspace's ``artifacts/local-drafts/`` directory using component-wise
``dir_fd`` + ``O_NOFOLLOW`` traversal and logs a metadata-only ``AuditEvent``
in the canonical SQLite database. Never contacts external providers and never
auto-sends.
"""

from __future__ import annotations

from dataclasses import replace as dataclass_replace
import errno
import hashlib
import json
import os
import re
import stat
from datetime import timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.settings import settings
from src.auth.service import AuthenticatedOperator, require_authenticated_operator
from src.db.engine import get_session
from src.db.models import AuditEvent
from src.security.trust_contract import AuthorityGrant
from src.utils.clock import get_clock
from src.workspace import canonical_workspace_root

router = APIRouter()

LOCAL_DRAFT_KIND: Literal["unsent_local_draft"] = "unsent_local_draft"
LOCAL_DRAFT_DELIVERY_MODE: Literal["local_draft_only"] = "local_draft_only"
MAX_LOCAL_DRAFTS_PER_OWNER = 500
MAX_LOCAL_DRAFT_FILE_BYTES = 64 * 1024
_DRAFT_ID_RE = re.compile(r"^draft_[0-9a-f]{32}$")
_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)
_FILE_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NONBLOCK", 0)
)
_FILE_CREATE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


class LocalDraftChannel(str, Enum):
    """Closed set of local draft target channels (never auto-sent)."""

    EMAIL = "email"
    SLACK = "slack"
    DISCORD = "discord"
    TELEGRAM = "telegram"
    NOTE = "note"


class LocalDraftCreateRequest(BaseModel):
    """Strict input contract for creating a local-only unsent draft."""

    model_config = ConfigDict(extra="forbid")

    target_channel: LocalDraftChannel
    recipient: str = Field(min_length=1, max_length=256)
    body: str = Field(min_length=1, max_length=16_000)
    subject: str | None = Field(default=None, max_length=256)
    draft_kind: Literal["unsent_local_draft"] = LOCAL_DRAFT_KIND
    auto_send: Literal[False] = False
    delivery_mode: Literal["local_draft_only"] = LOCAL_DRAFT_DELIVERY_MODE

    @field_validator("recipient", "body")
    @classmethod
    def _require_non_blank(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("field must not be blank")
        return trimmed

    @field_validator("subject")
    @classmethod
    def _clean_subject(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed or None


class LocalDraftRecord(BaseModel):
    """Persisted local-only unsent draft projection."""

    model_config = ConfigDict(extra="forbid")

    draft_id: str
    draft_kind: Literal["unsent_local_draft"] = LOCAL_DRAFT_KIND
    auto_send: Literal[False] = False
    sent: Literal[False] = False
    delivery_mode: Literal["local_draft_only"] = LOCAL_DRAFT_DELIVERY_MODE
    target_channel: LocalDraftChannel
    recipient: str
    subject: str | None = None
    body: str
    body_sha256: str
    created_at: str


class LocalDraftListResponse(BaseModel):
    """Owner-scoped list of persisted local-only unsent drafts."""

    model_config = ConfigDict(extra="forbid")

    drafts: list[LocalDraftRecord]
    total_count: int


class LocalDraftPromoteRequest(BaseModel):
    """Strict request to promote a local draft into an exact-digest pending approval card."""

    model_config = ConfigDict(extra="forbid")

    connector_id: str = Field(min_length=1, max_length=64)
    action_kind: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(default="", max_length=128)
    payload_override: dict[str, Any] | None = None


def _principal_scope_digest(principal_id: str) -> str:
    canonical = json.dumps([principal_id.strip()], separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def _owner_scope_digest(operator: AuthenticatedOperator) -> str:
    """Primary principal-scoped storage digest (survives session rotation)."""
    return _principal_scope_digest(operator.principal.principal_id)


def _legacy_owner_scope_digest(operator: AuthenticatedOperator) -> str:
    """Legacy [principal_id, session_id] digest retained strictly for read-fallback."""
    principal_id = operator.principal.principal_id.strip()
    session_id = operator.session_id.strip()
    canonical = json.dumps([principal_id, session_id], separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def _open_or_create_subdir_fd(parent_fd: int, name: str, *, create: bool, mode: int = 0o700) -> int | None:
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"})
    try:
        fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            os.close(fd)
            raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"})
        return fd
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(name, mode=mode, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc
        try:
            fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc
        try:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                os.close(fd)
                raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"})
            if mode == 0o700:
                try:
                    os.fchmod(fd, 0o700)
                except OSError:
                    pass
        except HTTPException:
            raise
        except OSError as exc:
            os.close(fd)
            raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc
        return fd
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", -1)}:
            raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc


def _open_owner_drafts_dir_fd(
    scope_digest: str,
    *,
    create: bool,
    workspace_dir: str | Path | None = None,
) -> int | None:
    """Open ``<workspace>/artifacts/local-drafts/<scope_digest>`` via ``dir_fd`` + ``O_NOFOLLOW``."""
    workspace_root = canonical_workspace_root(workspace_dir if workspace_dir is not None else settings.workspace_dir)
    if create:
        try:
            workspace_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc

    try:
        cur_fd = os.open(workspace_root, _DIR_OPEN_FLAGS)
    except FileNotFoundError:
        if not create:
            return None
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"})
    except OSError as exc:
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc

    segments = (("artifacts", 0o755), ("local-drafts", 0o700), (scope_digest, 0o700))
    for segment, mode in segments:
        try:
            next_fd = _open_or_create_subdir_fd(cur_fd, segment, create=create, mode=mode)
        finally:
            os.close(cur_fd)
        if next_fd is None:
            return None
        cur_fd = next_fd
    return cur_fd


def _write_draft_atomic_fd(
    owner_fd: int,
    record: LocalDraftRecord,
    *,
    skip_if_exists: bool = False,
) -> bool:
    if not _DRAFT_ID_RE.fullmatch(record.draft_id):
        raise HTTPException(status_code=500, detail={"code": "local_draft_id_invalid"})

    target_name = f"{record.draft_id}.json"
    existing_json = [name for name in os.listdir(owner_fd) if name.endswith(".json") and _DRAFT_ID_RE.fullmatch(name[:-5])]
    if skip_if_exists and target_name in existing_json:
        return False
    if target_name not in existing_json and len(existing_json) >= MAX_LOCAL_DRAFTS_PER_OWNER:
        raise HTTPException(
            status_code=409,
            detail={"code": "local_draft_quota_exceeded"},
        )

    encoded = json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_LOCAL_DRAFT_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail={"code": "local_draft_too_large"},
        )

    if skip_if_exists:
        try:
            fd = os.open(target_name, _FILE_CREATE_FLAGS, 0o600, dir_fd=owner_fd)
        except FileExistsError:
            return False
        except OSError as exc:
            raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                chunk = os.write(fd, view[written:])
                if chunk <= 0:
                    raise OSError("short write")
                written += chunk
            os.fsync(fd)
        except Exception:
            os.close(fd)
            try:
                os.unlink(target_name, dir_fd=owner_fd)
            except OSError:
                pass
            raise
        os.close(fd)
        return True

    tmp_name = f".{record.draft_id}.{os.getpid()}.{uuid4().hex[:8]}.tmp"
    try:
        fd = os.open(tmp_name, _FILE_CREATE_FLAGS, 0o600, dir_fd=owner_fd)
    except OSError as exc:
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc
    try:
        view = memoryview(encoded)
        written = 0
        while written < len(encoded):
            chunk = os.write(fd, view[written:])
            if chunk <= 0:
                raise OSError("short write")
            written += chunk
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp_name, dir_fd=owner_fd)
        except OSError:
            pass
        raise
    os.close(fd)
    try:
        os.replace(tmp_name, target_name, src_dir_fd=owner_fd, dst_dir_fd=owner_fd)
    except OSError as exc:
        try:
            os.unlink(tmp_name, dir_fd=owner_fd)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"}) from exc
    return True


def _read_single_draft_fd(owner_fd: int, entry_name: str) -> LocalDraftRecord | None:
    if not entry_name.endswith(".json") or not _DRAFT_ID_RE.fullmatch(entry_name[:-5]):
        return None
    fd = -1
    try:
        fd = os.open(entry_name, _FILE_READ_FLAGS, dir_fd=owner_fd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_LOCAL_DRAFT_FILE_BYTES:
            return None
        chunks = bytearray()
        while len(chunks) <= MAX_LOCAL_DRAFT_FILE_BYTES:
            block = os.read(fd, min(16_384, MAX_LOCAL_DRAFT_FILE_BYTES + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        if len(chunks) > MAX_LOCAL_DRAFT_FILE_BYTES:
            return None
        parsed: Any = json.loads(bytes(chunks).decode("utf-8"))
        return LocalDraftRecord.model_validate(parsed)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _read_owner_drafts_fd(owner_fd: int) -> list[LocalDraftRecord]:
    records: list[LocalDraftRecord] = []
    for entry_name in os.listdir(owner_fd):
        record = _read_single_draft_fd(owner_fd, entry_name)
        if record is not None:
            records.append(record)
    records.sort(key=lambda item: (item.created_at, item.draft_id), reverse=True)
    return records


def _read_draft_by_id_for_operator(operator: AuthenticatedOperator, draft_id: str) -> LocalDraftRecord | None:
    if not _DRAFT_ID_RE.fullmatch(draft_id):
        return None
    entry_name = f"{draft_id}.json"
    primary_digest = _owner_scope_digest(operator)
    legacy_digest = _legacy_owner_scope_digest(operator)
    digests = (primary_digest,) if legacy_digest == primary_digest else (primary_digest, legacy_digest)
    for digest in digests:
        fd = _open_owner_drafts_dir_fd(digest, create=False)
        if fd is None:
            continue
        try:
            record = _read_single_draft_fd(fd, entry_name)
            if record is not None:
                return record
        finally:
            os.close(fd)
    return None


def _read_all_drafts_for_operator(operator: AuthenticatedOperator) -> list[LocalDraftRecord]:
    primary_digest = _owner_scope_digest(operator)
    legacy_digest = _legacy_owner_scope_digest(operator)
    by_id: dict[str, LocalDraftRecord] = {}
    for digest in (primary_digest, legacy_digest) if legacy_digest != primary_digest else (primary_digest,):
        fd = _open_owner_drafts_dir_fd(digest, create=False)
        if fd is None:
            continue
        try:
            for record in _read_owner_drafts_fd(fd):
                by_id.setdefault(record.draft_id, record)
        finally:
            os.close(fd)
    records = list(by_id.values())
    records.sort(key=lambda item: (item.created_at, item.draft_id), reverse=True)
    return records


def persist_local_draft_for_principal(
    *,
    owner_principal_id: str,
    target_channel: LocalDraftChannel,
    recipient: str,
    body: str,
    subject: str | None = None,
    draft_id: str | None = None,
    workspace_dir: str | Path | None = None,
    skip_if_exists: bool = False,
) -> LocalDraftRecord | None:
    """Persist a bounded principal-scoped unsent draft atomically via ``dir_fd`` + ``O_NOFOLLOW``."""
    now = get_clock().now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    resolved_id = draft_id if draft_id is not None else f"draft_{uuid4().hex}"
    if not _DRAFT_ID_RE.fullmatch(resolved_id):
        raise HTTPException(status_code=500, detail={"code": "local_draft_id_invalid"})
    clean_recipient = recipient.strip()[:256]
    clean_body = body.strip()[:16_000]
    clean_subject = subject.strip()[:256] if isinstance(subject, str) and subject.strip() else None
    if not clean_recipient or not clean_body:
        raise ValueError("recipient and body must not be blank")
    body_sha256 = hashlib.sha256(clean_body.encode("utf-8")).hexdigest()
    record = LocalDraftRecord(
        draft_id=resolved_id,
        draft_kind=LOCAL_DRAFT_KIND,
        auto_send=False,
        sent=False,
        delivery_mode=LOCAL_DRAFT_DELIVERY_MODE,
        target_channel=target_channel,
        recipient=clean_recipient,
        subject=clean_subject,
        body=clean_body,
        body_sha256=body_sha256,
        created_at=now.isoformat().replace("+00:00", "Z"),
    )
    owner_fd = _open_owner_drafts_dir_fd(
        _principal_scope_digest(owner_principal_id),
        create=True,
        workspace_dir=workspace_dir,
    )
    if owner_fd is None:
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"})
    try:
        written = _write_draft_atomic_fd(owner_fd, record, skip_if_exists=skip_if_exists)
    finally:
        os.close(owner_fd)
    return record if written else None


def _default_promote_payload(
    draft: LocalDraftRecord,
    *,
    connector_id: str,
    action_kind: str,
) -> dict[str, Any] | None:
    if connector_id == "slack" and action_kind == "slack.message.post":
        return {"channel": draft.recipient, "text": draft.body}
    if connector_id == "m365" and action_kind == "m365.mail.send":
        return {
            "label": draft.recipient,
            "conversation": draft.subject or draft.draft_id,
            "subject": draft.subject or "(no subject)",
            "body": draft.body,
        }
    # slack.message.reply (requires thread_ts) and gmail.reply.send (requires
    # existing-owner job binding) must supply an explicit payload_override.
    return None


@router.post("/drafts/local", response_model=LocalDraftRecord, status_code=201)
async def create_local_draft(
    http_request: Request,
    body: LocalDraftCreateRequest,
) -> LocalDraftRecord:
    """Create and persist a local-only unsent draft (never auto-sends)."""
    operator = require_authenticated_operator(
        http_request,
        required_grant=AuthorityGrant.INGRESS.value,
    )
    record = persist_local_draft_for_principal(
        owner_principal_id=operator.principal.principal_id,
        target_channel=body.target_channel,
        recipient=body.recipient,
        subject=body.subject,
        body=body.body,
    )
    assert record is not None

    # Record metadata-only audit trail in canonical SQLite (never body/recipient text).
    async with get_session() as db:
        db.add(
            AuditEvent(
                actor=operator.principal.principal_id,
                event_type="local_draft_created",
                tool_name="seraph_create_local_draft",
                risk_level="low",
                summary="Created local-only unsent draft",
                details_json=json.dumps(
                    {
                        "draft_id": record.draft_id,
                        "draft_kind": LOCAL_DRAFT_KIND,
                        "auto_send": False,
                        "sent": False,
                        "target_channel": body.target_channel.value,
                        "body_sha256": record.body_sha256,
                    },
                    sort_keys=True,
                ),
            )
        )
        await db.flush()

    return record


@router.get("/drafts/local", response_model=LocalDraftListResponse)
async def list_local_drafts(
    http_request: Request,
    limit: int = Query(default=20, ge=1, le=50),
) -> LocalDraftListResponse:
    """Read back the authenticated operator's persisted local-only unsent drafts."""
    operator = require_authenticated_operator(
        http_request,
        required_grant=AuthorityGrant.INGRESS.value,
    )
    all_records = _read_all_drafts_for_operator(operator)
    return LocalDraftListResponse(
        drafts=all_records[:limit],
        total_count=len(all_records),
    )


@router.post("/drafts/local/{draft_id}/promote")
async def promote_local_draft_to_external_action(
    http_request: Request,
    draft_id: str,
    body: LocalDraftPromoteRequest,
) -> dict[str, Any]:
    """Promote a local unsent draft into an exact-digest pending approval card (never auto-sends)."""
    operator = require_authenticated_operator(
        http_request,
        required_grant=AuthorityGrant.INGRESS.value,
    )
    if not _DRAFT_ID_RE.fullmatch(draft_id):
        raise HTTPException(status_code=404, detail={"code": "local_draft_not_found"})
    draft = _read_draft_by_id_for_operator(operator, draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail={"code": "local_draft_not_found"})

    connector_id = body.connector_id.strip().lower()
    action_kind = body.action_kind.strip()
    payload = (
        dict(body.payload_override)
        if body.payload_override is not None
        else _default_promote_payload(draft, connector_id=connector_id, action_kind=action_kind)
    )
    if not payload:
        raise HTTPException(
            status_code=422,
            detail={"code": "promote_payload_required"},
        )

    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.governed_write_tools import draft_external_action_async

    grants = {
        str(getattr(grant, "value", grant))
        for grant in (getattr(operator.principal, "grants", ()) or ())
    }
    if AuthorityGrant.CAPABILITY_EXECUTE.value not in grants:
        raise HTTPException(
            status_code=403,
            detail={"code": "capability_execute_grant_required"},
        )
    bound_principal = operator.principal
    if not str(getattr(bound_principal, "operator_session_id", "") or "").strip():
        bound_principal = dataclass_replace(
            bound_principal,
            operator_session_id=operator.session_id,
        )

    idempotency_key = body.idempotency_key.strip() or f"promote:{draft.draft_id}:{connector_id}:{action_kind}"
    tokens = set_runtime_context(
        operator.session_id,
        "balanced",
        trust_principal=bound_principal,
    )
    try:
        raw_result = await draft_external_action_async(
            connector_id=connector_id,
            action_kind=action_kind,
            recipient_summary="",
            subject_or_target="",
            payload_json=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            idempotency_key=idempotency_key,
        )
    finally:
        reset_runtime_context(tokens)

    result = json.loads(raw_result)
    if result.get("status") != "ok":
        raise HTTPException(
            status_code=422,
            detail={"code": str(result.get("reason") or "promote_refused"), "message": str(result.get("message") or "")},
        )
    card = result.get("action_approval_card") if isinstance(result.get("action_approval_card"), dict) else {}
    async with get_session() as db:
        db.add(
            AuditEvent(
                actor=operator.principal.principal_id,
                event_type="local_draft_promoted",
                tool_name="promote_local_draft_to_external_action",
                risk_level="medium",
                summary="Promoted local-only unsent draft to exact-digest approval card",
                details_json=json.dumps(
                    {
                        "draft_id": draft.draft_id,
                        "approval_id": card.get("approval_id"),
                        "connector_id": connector_id,
                        "action_kind": action_kind,
                        "payload_digest": card.get("payload_digest"),
                        "auto_sent": False,
                        "provider_contact": False,
                    },
                    sort_keys=True,
                ),
            )
        )
        await db.flush()
    return {
        "draft_id": draft.draft_id,
        "promoted": True,
        "auto_sent": False,
        "provider_contact": False,
        "approval_status": result.get("approval_status", "pending"),
        "action_approval_card": result.get("action_approval_card"),
    }


__all__ = [
    "LOCAL_DRAFT_DELIVERY_MODE",
    "LOCAL_DRAFT_KIND",
    "LocalDraftChannel",
    "LocalDraftCreateRequest",
    "LocalDraftListResponse",
    "LocalDraftPromoteRequest",
    "LocalDraftRecord",
    "persist_local_draft_for_principal",
    "promote_local_draft_to_external_action",
    "router",
]

"""Local-only unsent drafts API (`POST/GET /api/drafts/local`) for S3a (#1685).

Persists bounded, owner-scoped unsent drafts inside the canonical workspace's
``artifacts/local-drafts/`` directory and logs a metadata-only ``AuditEvent``
in the canonical SQLite database. Never contacts external providers and never
auto-sends.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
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


def _owner_scope_digest(operator: AuthenticatedOperator) -> str:
    principal_id = operator.principal.principal_id.strip()
    session_id = operator.session_id.strip()
    canonical = json.dumps([principal_id, session_id], separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def _owner_drafts_dir(operator: AuthenticatedOperator, *, create: bool) -> Path:
    workspace_root = canonical_workspace_root(settings.workspace_dir)
    artifacts_dir = workspace_root / "artifacts"
    base_dir = artifacts_dir / "local-drafts"
    owner_dir = base_dir / _owner_scope_digest(operator)

    for candidate in (artifacts_dir, base_dir, owner_dir):
        if candidate.is_symlink():
            raise HTTPException(
                status_code=500,
                detail={"code": "local_draft_storage_unsafe"},
            )
    if create:
        owner_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(owner_dir, 0o700)
        except OSError:
            pass

    resolved_root = workspace_root.resolve()
    resolved_owner = owner_dir.resolve() if owner_dir.exists() else (resolved_root / "artifacts" / "local-drafts" / _owner_scope_digest(operator))
    try:
        resolved_owner.relative_to(resolved_root)
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "local_draft_storage_unsafe"},
        ) from exc
    return owner_dir


def _write_draft_atomic(owner_dir: Path, record: LocalDraftRecord) -> None:
    if not _DRAFT_ID_RE.fullmatch(record.draft_id):
        raise HTTPException(status_code=500, detail={"code": "local_draft_id_invalid"})

    existing = [entry for entry in owner_dir.iterdir() if entry.is_file() and entry.suffix == ".json"]
    if len(existing) >= MAX_LOCAL_DRAFTS_PER_OWNER:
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

    target_path = owner_dir / f"{record.draft_id}.json"
    tmp_path = owner_dir / f".{record.draft_id}.{os.getpid()}.{uuid4().hex[:8]}.tmp"
    if target_path.is_symlink() or tmp_path.is_symlink():
        raise HTTPException(status_code=500, detail={"code": "local_draft_storage_unsafe"})

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp_path, target_path)


def _read_owner_drafts(owner_dir: Path) -> list[LocalDraftRecord]:
    if not owner_dir.exists() or not owner_dir.is_dir():
        return []
    records: list[LocalDraftRecord] = []
    for entry in owner_dir.iterdir():
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
            continue
        if not _DRAFT_ID_RE.fullmatch(entry.stem):
            continue
        try:
            if entry.stat().st_size > MAX_LOCAL_DRAFT_FILE_BYTES:
                continue
            raw = entry.read_bytes()
            parsed: Any = json.loads(raw.decode("utf-8"))
            records.append(LocalDraftRecord.model_validate(parsed))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
    records.sort(key=lambda item: (item.created_at, item.draft_id), reverse=True)
    return records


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
    now = get_clock().now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    draft_id = f"draft_{uuid4().hex}"
    body_sha256 = hashlib.sha256(body.body.encode("utf-8")).hexdigest()
    record = LocalDraftRecord(
        draft_id=draft_id,
        draft_kind=LOCAL_DRAFT_KIND,
        auto_send=False,
        sent=False,
        delivery_mode=LOCAL_DRAFT_DELIVERY_MODE,
        target_channel=body.target_channel,
        recipient=body.recipient,
        subject=body.subject,
        body=body.body,
        body_sha256=body_sha256,
        created_at=now.isoformat().replace("+00:00", "Z"),
    )

    owner_dir = _owner_drafts_dir(operator, create=True)
    _write_draft_atomic(owner_dir, record)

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
                        "draft_id": draft_id,
                        "draft_kind": LOCAL_DRAFT_KIND,
                        "auto_send": False,
                        "sent": False,
                        "target_channel": body.target_channel.value,
                        "body_sha256": body_sha256,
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
    owner_dir = _owner_drafts_dir(operator, create=False)
    all_records = _read_owner_drafts(owner_dir)
    return LocalDraftListResponse(
        drafts=all_records[:limit],
        total_count=len(all_records),
    )


__all__ = [
    "LOCAL_DRAFT_DELIVERY_MODE",
    "LOCAL_DRAFT_KIND",
    "LocalDraftChannel",
    "LocalDraftCreateRequest",
    "LocalDraftListResponse",
    "LocalDraftRecord",
    "router",
]

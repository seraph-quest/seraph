"""ADR-044 SESSION_LOW_RISK native tools (`create_local_draft`, `append_local_note`).

Both tools are strictly local-only and reversible (`risk_tier="low_risk_reversible"`):
- ``create_local_draft`` (`action_kind="local_unsent_draft"`) persists a bounded,
  principal-scoped unsent draft under the canonical workspace using ``dir_fd``
  + ``O_NOFOLLOW`` with zero external provider contact.
- ``append_local_note`` (`action_kind="bounded_local_note_append"`) appends up
  to 32 KiB of UTF-8 text to a ``.md`` or ``.txt`` file strictly confined to
  an explicit operator-configured ``settings.note_vault_root`` via ``dir_fd`` +
  ``O_NOFOLLOW`` and ``O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW``, gated by
  an active ``SESSION_LOW_RISK`` grant.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from smolagents import tool  # type: ignore[import-untyped]

from config.settings import settings
from src.api.local_drafts import (
    MAX_LOCAL_DRAFT_FILE_BYTES,
    LocalDraftChannel,
    persist_local_draft_for_principal,
)
from src.approval.grant_scopes import (
    GrantScopeError,
    LowRiskActionKind,
    WriteRiskTier,
    append_bounded_local_note,
    session_low_risk_grant_store,
)
from src.db import engine as db_engine
from src.db.models import AuditEvent
from src.tools._personal_ops_auth import (
    ToolOutcomeStatus,
    assert_live_operator_session,
    require_operator_context,
    run_async,
)

MAX_LOCAL_NOTE_APPEND_BYTES = 32 * 1024
ALLOWED_NOTE_EXTENSIONS: frozenset[str] = frozenset({".md", ".txt"})


def _refused(reason: str, message: str, *, action_kind: str) -> str:
    return json.dumps(
        {
            "status": ToolOutcomeStatus.REFUSED.value,
            "action_kind": action_kind,
            "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            "provider_contact": False,
            "reason": reason,
            "message": message,
        },
        ensure_ascii=False,
    )


async def create_local_draft_async(
    target_channel: str,
    recipient: str,
    body: str,
    subject: str = "",
) -> str:
    """Persist a local-only unsent draft bound to the authenticated operator principal."""
    action_kind = LowRiskActionKind.LOCAL_UNSENT_DRAFT.value
    context = require_operator_context("create_local_draft")

    try:
        channel = LocalDraftChannel(str(target_channel or "").strip().lower())
    except ValueError:
        allowed = ", ".join(c.value for c in LocalDraftChannel)
        return _refused(
            "invalid_target_channel",
            f"target_channel must be one of: {allowed}",
            action_kind=action_kind,
        )

    clean_recipient = str(recipient or "").strip()
    clean_body = str(body or "").strip()
    clean_subject = str(subject or "").strip() or None
    if not clean_recipient or not clean_body:
        return _refused(
            "invalid_draft_content",
            "recipient and body must be non-blank.",
            action_kind=action_kind,
        )
    if len(clean_recipient) > 256:
        return _refused(
            "draft_recipient_too_long",
            "recipient exceeds the 256-character limit.",
            action_kind=action_kind,
        )
    if len(clean_body) > 16_000:
        return _refused(
            "draft_body_too_long",
            "body exceeds the 16000-character limit.",
            action_kind=action_kind,
        )
    if clean_subject is not None and len(clean_subject) > 256:
        return _refused(
            "draft_subject_too_long",
            "subject exceeds the 256-character limit.",
            action_kind=action_kind,
        )
    approx_bytes = len(
        json.dumps(
            {
                "recipient": clean_recipient,
                "body": clean_body,
                "subject": clean_subject,
                "target_channel": channel.value,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    if approx_bytes + 512 > MAX_LOCAL_DRAFT_FILE_BYTES:
        return _refused(
            "local_draft_too_large",
            f"Draft exceeds the {MAX_LOCAL_DRAFT_FILE_BYTES}-byte storage cap.",
            action_kind=action_kind,
        )

    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "create_local_draft")

    decision = session_low_risk_grant_store.evaluate(
        owner_principal_id=context.principal_id,
        operator_session_id=context.operator_session_id,
        action_kind=LowRiskActionKind.LOCAL_UNSENT_DRAFT,
    )
    if not decision.allowed:
        return _refused(
            decision.reason,
            f"SESSION_LOW_RISK grant required for local_unsent_draft ({decision.reason}).",
            action_kind=action_kind,
        )

    try:
        record = persist_local_draft_for_principal(
            owner_principal_id=context.principal_id,
            target_channel=channel,
            recipient=clean_recipient,
            subject=clean_subject,
            body=clean_body,
        )
    except HTTPException as exc:
        detail: dict[str, Any] = exc.detail if isinstance(exc.detail, dict) else {}
        code = str(detail.get("code") or "local_draft_storage_error")
        return _refused(code, f"Local draft refused: {code}.", action_kind=action_kind)
    assert record is not None

    async with db_engine.get_session() as db:
        db.add(
            AuditEvent(
                actor=context.principal_id,
                event_type="local_draft_created",
                tool_name="create_local_draft",
                risk_level="low",
                summary="Created local-only unsent draft via SESSION_LOW_RISK tool",
                details_json=json.dumps(
                    {
                        "draft_id": record.draft_id,
                        "action_kind": action_kind,
                        "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                        "grant_id": decision.grant_id,
                        "auto_send": False,
                        "sent": False,
                        "target_channel": channel.value,
                        "body_sha256": record.body_sha256,
                    },
                    sort_keys=True,
                ),
            )
        )
        await db.flush()

    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "action_kind": action_kind,
            "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            "grant_id": decision.grant_id,
            "provider_contact": False,
            "auto_send": False,
            "sent": False,
            "draft": record.model_dump(mode="json"),
        },
        ensure_ascii=False,
    )


async def append_local_note_async(
    relative_note_path: str,
    content: str,
) -> str:
    """Append bounded UTF-8 text to a .md/.txt note inside settings.note_vault_root."""
    action_kind = LowRiskActionKind.BOUNDED_LOCAL_NOTE_APPEND.value
    context = require_operator_context("append_local_note")

    configured_root = str(getattr(settings, "note_vault_root", "") or "").strip()
    if not configured_root:
        return _refused(
            "note_vault_root_not_configured",
            "settings.note_vault_root must be explicitly configured before appending local notes.",
            action_kind=action_kind,
        )
    configured_path = Path(configured_root)
    if not configured_path.is_absolute() or not configured_path.is_dir():
        return _refused(
            "note_vault_root_invalid",
            "settings.note_vault_root must be an existing absolute directory.",
            action_kind=action_kind,
        )

    raw_rel = str(relative_note_path or "").strip()
    if not raw_rel or "\x00" in raw_rel or raw_rel.startswith(("/", "\\")):
        return _refused(
            "invalid_note_path",
            "relative_note_path must be a safe relative path inside note_vault_root.",
            action_kind=action_kind,
        )
    ext = Path(raw_rel).suffix.lower()
    if ext not in ALLOWED_NOTE_EXTENSIONS:
        return _refused(
            "note_extension_not_allowed",
            "Only .md and .txt note files are allowed for bounded_local_note_append.",
            action_kind=action_kind,
        )

    if type(content) is not str:
        return _refused(
            "invalid_note_content",
            "content must be a UTF-8 string.",
            action_kind=action_kind,
        )
    if not content:
        return _refused(
            "note_content_empty",
            "content must not be empty.",
            action_kind=action_kind,
        )
    encoded = content.encode("utf-8")
    if len(encoded) > MAX_LOCAL_NOTE_APPEND_BYTES:
        return _refused(
            "note_append_too_large",
            f"Note append exceeds the {MAX_LOCAL_NOTE_APPEND_BYTES}-byte per-append cap.",
            action_kind=action_kind,
        )

    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "append_local_note")

    active_grant = session_low_risk_grant_store.get_active_grant(
        context.principal_id,
        context.operator_session_id,
    )
    if active_grant is None or not active_grant.note_vault_root:
        return _refused(
            "session_low_risk_grant_not_active",
            "Active SESSION_LOW_RISK grant with note_vault_root is required.",
            action_kind=action_kind,
        )
    if os.path.realpath(active_grant.note_vault_root) != os.path.realpath(configured_root):
        return _refused(
            "note_vault_root_mismatch",
            "Active grant note_vault_root does not match settings.note_vault_root.",
            action_kind=action_kind,
        )

    try:
        receipt = append_bounded_local_note(
            owner_principal_id=context.principal_id,
            operator_session_id=context.operator_session_id,
            relative_note_path=raw_rel,
            content=content,
            store=session_low_risk_grant_store,
        )
    except GrantScopeError as exc:
        return _refused(exc.code, str(exc), action_kind=action_kind)

    async with db_engine.get_session() as db:
        db.add(
            AuditEvent(
                actor=context.principal_id,
                event_type="local_note_appended",
                tool_name="append_local_note",
                risk_level="low",
                summary="Appended bounded text to local note via SESSION_LOW_RISK tool",
                details_json=json.dumps(
                    {
                        "action_kind": action_kind,
                        "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
                        "grant_id": receipt["grant_id"],
                        "relative_path": receipt["relative_path"],
                        "bytes_appended": receipt["bytes_appended"],
                    },
                    sort_keys=True,
                ),
            )
        )
        await db.flush()

    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "action_kind": action_kind,
            "risk_tier": WriteRiskTier.LOW_RISK_REVERSIBLE.value,
            "provider_contact": False,
            **receipt,
        },
        ensure_ascii=False,
    )


@tool
def create_local_draft(
    target_channel: str,
    recipient: str,
    body: str,
    subject: str = "",
) -> str:
    """Create a local-only unsent draft (action_kind=local_unsent_draft, risk_tier=low_risk_reversible).

    Args:
        target_channel: Draft target channel (email, slack, discord, telegram, or note).
        recipient: Recipient handle or destination label.
        body: Draft body text (stored locally, never auto-sent).
        subject: Optional subject line.
    """
    return run_async(
        create_local_draft_async(
            target_channel=str(target_channel or ""),
            recipient=str(recipient or ""),
            body=str(body or ""),
            subject=str(subject or ""),
        )
    )


@tool
def append_local_note(
    relative_note_path: str,
    content: str,
) -> str:
    """Append bounded UTF-8 text (<=32 KiB) to a .md/.txt file inside settings.note_vault_root.

    Requires an active SESSION_LOW_RISK grant bound to the same note vault root.

    Args:
        relative_note_path: Relative path to a .md or .txt note inside settings.note_vault_root.
        content: UTF-8 text to append (maximum 32 KiB per call).
    """
    return run_async(
        append_local_note_async(
            relative_note_path=str(relative_note_path or ""),
            content=content,
        )
    )


__all__ = [
    "ALLOWED_NOTE_EXTENSIONS",
    "MAX_LOCAL_NOTE_APPEND_BYTES",
    "append_local_note",
    "append_local_note_async",
    "create_local_draft",
    "create_local_draft_async",
]

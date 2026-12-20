"""Canonical governed connector write contract and inline ActionApprovalCard (#1683, ADR-044).

Defines ONE canonical ``ConnectorWriteContract`` and ``ActionApprovalCard`` schema
shared across:

* Native SDK connectors (``slack``, ``m365``) executing
  ``draft -> exact payload-digest approval -> send_draft -> readback_send``
  through ``src.connectors.sender``; and
* Thin tool-level adapters invoking existing migrated write owners
  (``gmail``, ``google_calendar``, ``github``, ``forgejo``) directly without
  introducing a second legacy wrapper table (#1553).

Every external mutation contract carries ``WriteRiskTier.EXTERNAL_MUTATION``
and ``GrantScope.EXACT_PAYLOAD_ONCE`` — never ``SESSION_LOW_RISK``.
Importing this module performs zero I/O, creates no tasks, and holds no mutable
module-level state.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Mapping
from enum import Enum
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.approval.grant_scopes import (
    GrantScope,
    WriteRiskTier,
    coerce_low_risk_action,
)
from src.connectors.sdk import ConnectorRefused, ConnectorTransport, OAuthEndpoints
from src.connectors.sender import (
    ConnectorSender,
    SendOutcome,
    _text_refusal,
    payload_digest as sender_payload_digest,
    readback_send,
    send_draft,
)
from src.connectors.store import ConnectorOwner

_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_PREVIEW_CHARS = 2000
MAX_SUMMARY_CHARS = 240
_MAX_PAYLOAD_DEPTH = 6


class WriteAdapterKind(str, Enum):
    """Execution boundary for a governed connector write contract."""

    SDK_SENDER = "sdk_sender"
    EXISTING_OWNER = "existing_owner"


class ConnectorWriteActionKind(str, Enum):
    """Canonical governed external write action identifiers."""

    SLACK_POST_MESSAGE = "slack.message.post"
    SLACK_REPLY_THREAD = "slack.message.reply"
    M365_SEND_MAIL = "m365.mail.send"
    M365_WRITE_CALENDAR = "m365.calendar.write"
    M365_UPDATE_CALENDAR = "m365.calendar.update"
    GMAIL_REPLY_SEND = "gmail.reply.send"
    CALENDAR_RESCHEDULE = "google_calendar.event.reschedule"
    GITHUB_FOLLOWTHROUGH = "github.followthrough.publish"
    FORGEJO_WRITE = "forgejo.issue.write"


class ConnectorWriteContract(BaseModel):
    """Canonical contract describing one governed external connector write."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connector_id: str = Field(min_length=1, max_length=48)
    action_kind: ConnectorWriteActionKind
    adapter_kind: WriteAdapterKind
    draft_capability_id: str = Field(min_length=1, max_length=96)
    send_capability_id: str = Field(min_length=1, max_length=96)
    readback_capability_id: str = Field(min_length=1, max_length=96)
    risk_tier: WriteRiskTier = WriteRiskTier.EXTERNAL_MUTATION
    grant_scope: GrantScope = GrantScope.EXACT_PAYLOAD_ONCE
    readback_supported: bool = True
    reversible: bool = False
    at_most_once: bool = True

    @model_validator(mode="after")
    def _enforce_adr044_non_relaxation(self) -> ConnectorWriteContract:
        if self.grant_scope is not GrantScope.EXACT_PAYLOAD_ONCE:
            raise ValueError("External connector write contracts must enforce GrantScope.EXACT_PAYLOAD_ONCE")
        if self.risk_tier is WriteRiskTier.LOW_RISK_REVERSIBLE:
            raise ValueError("External connector write contracts cannot be classified as LOW_RISK_REVERSIBLE")
        if not self.at_most_once:
            raise ValueError("External connector write contracts must enforce at_most_once=True")
        return self


class ActionApprovalCard(BaseModel):
    """Structured inline approval card rendered in chat and bound to an exact payload digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    card_id: str = Field(min_length=1, max_length=128)
    connector_id: str = Field(min_length=1, max_length=48)
    action_kind: str = Field(min_length=1, max_length=96)
    risk_tier: WriteRiskTier
    grant_scope: GrantScope
    recipient_summary: str = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)
    subject_or_target: str = Field(min_length=1, max_length=MAX_SUMMARY_CHARS)
    payload_preview: str = Field(min_length=1, max_length=MAX_PREVIEW_CHARS)
    payload_digest: str = Field(pattern=_HEX_SHA256_RE.pattern)
    approval_id: str = Field(min_length=1, max_length=128)
    job_id: str = Field(min_length=1, max_length=128)
    readback_supported: bool
    reversible: bool

    @model_validator(mode="after")
    def _enforce_grant_scope_boundary(self) -> ActionApprovalCard:
        if self.grant_scope is GrantScope.SESSION_LOW_RISK:
            if (
                self.risk_tier is not WriteRiskTier.LOW_RISK_REVERSIBLE
                or coerce_low_risk_action(self.action_kind) is None
            ):
                raise ValueError(
                    "GrantScope.SESSION_LOW_RISK is permitted only for closed ADR-044 LowRiskActionKind actions"
                )
        return self


class GovernedWriteExecutionReceipt(BaseModel):
    """Structured receipt returned after executing an exact approved governed write."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    connector_id: str
    action_kind: str
    approval_id: str
    job_id: str
    payload_digest: str = Field(pattern=_HEX_SHA256_RE.pattern)
    execution_status: str
    readback_status: str | None = None
    provider_ref: str | None = None
    replayed: bool = False


CONNECTOR_WRITE_CONTRACTS: Mapping[ConnectorWriteActionKind, ConnectorWriteContract] = MappingProxyType(
    {
        ConnectorWriteActionKind.SLACK_POST_MESSAGE: ConnectorWriteContract(
            connector_id="slack",
            action_kind=ConnectorWriteActionKind.SLACK_POST_MESSAGE,
            adapter_kind=WriteAdapterKind.SDK_SENDER,
            draft_capability_id="slack.message.draft",
            send_capability_id="slack.message.post",
            readback_capability_id="slack.message.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.SLACK_REPLY_THREAD: ConnectorWriteContract(
            connector_id="slack",
            action_kind=ConnectorWriteActionKind.SLACK_REPLY_THREAD,
            adapter_kind=WriteAdapterKind.SDK_SENDER,
            draft_capability_id="slack.message.draft",
            send_capability_id="slack.message.post",
            readback_capability_id="slack.message.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.M365_SEND_MAIL: ConnectorWriteContract(
            connector_id="m365",
            action_kind=ConnectorWriteActionKind.M365_SEND_MAIL,
            adapter_kind=WriteAdapterKind.SDK_SENDER,
            draft_capability_id="m365.mail.draft",
            send_capability_id="m365.mail.send",
            readback_capability_id="m365.mail.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.M365_WRITE_CALENDAR: ConnectorWriteContract(
            connector_id="m365",
            action_kind=ConnectorWriteActionKind.M365_WRITE_CALENDAR,
            adapter_kind=WriteAdapterKind.SDK_SENDER,
            draft_capability_id="m365.calendar.draft",
            send_capability_id="m365.calendar.write",
            readback_capability_id="m365.calendar.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.M365_UPDATE_CALENDAR: ConnectorWriteContract(
            connector_id="m365",
            action_kind=ConnectorWriteActionKind.M365_UPDATE_CALENDAR,
            adapter_kind=WriteAdapterKind.SDK_SENDER,
            draft_capability_id="m365.calendar.update_draft",
            send_capability_id="m365.calendar.update",
            readback_capability_id="m365.calendar.observe_event",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.GMAIL_REPLY_SEND: ConnectorWriteContract(
            connector_id="gmail",
            action_kind=ConnectorWriteActionKind.GMAIL_REPLY_SEND,
            adapter_kind=WriteAdapterKind.EXISTING_OWNER,
            draft_capability_id="mail.reply.draft",
            send_capability_id="mail.reply.send",
            readback_capability_id="mail.sent.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.CALENDAR_RESCHEDULE: ConnectorWriteContract(
            connector_id="google_calendar",
            action_kind=ConnectorWriteActionKind.CALENDAR_RESCHEDULE,
            adapter_kind=WriteAdapterKind.EXISTING_OWNER,
            draft_capability_id="calendar.event.reschedule.draft",
            send_capability_id="calendar.event.reschedule",
            readback_capability_id="calendar.event.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.GITHUB_FOLLOWTHROUGH: ConnectorWriteContract(
            connector_id="github",
            action_kind=ConnectorWriteActionKind.GITHUB_FOLLOWTHROUGH,
            adapter_kind=WriteAdapterKind.EXISTING_OWNER,
            draft_capability_id="github.followthrough.draft",
            send_capability_id="github.followthrough.publish",
            readback_capability_id="github.followthrough.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
        ConnectorWriteActionKind.FORGEJO_WRITE: ConnectorWriteContract(
            connector_id="forgejo",
            action_kind=ConnectorWriteActionKind.FORGEJO_WRITE,
            adapter_kind=WriteAdapterKind.EXISTING_OWNER,
            draft_capability_id="forgejo.issue.draft",
            send_capability_id="forgejo.issue.write",
            readback_capability_id="forgejo.issue.observe",
            risk_tier=WriteRiskTier.EXTERNAL_MUTATION,
            grant_scope=GrantScope.EXACT_PAYLOAD_ONCE,
            readback_supported=True,
            reversible=False,
        ),
    }
)


def get_write_contract(
    connector_id: str,
    action_kind: str | ConnectorWriteActionKind,
) -> ConnectorWriteContract:
    """Resolve and validate the canonical ``ConnectorWriteContract``; fail closed on mismatch."""
    try:
        kind = (
            action_kind
            if isinstance(action_kind, ConnectorWriteActionKind)
            else ConnectorWriteActionKind(str(action_kind or "").strip())
        )
    except ValueError as exc:
        raise ConnectorRefused("connector_write_action_unknown") from exc
    contract = CONNECTOR_WRITE_CONTRACTS.get(kind)
    if contract is None or contract.connector_id != str(connector_id or "").strip():
        raise ConnectorRefused("connector_write_contract_mismatch")
    return contract


def validate_visible_text(
    value: Any,
    *,
    allow_newlines: bool,
    max_chars: int,
    allow_empty: bool = False,
) -> str:
    """Validate text through the shared ``sender._text_refusal`` invisible/bidi/NFC/look-alike gate."""
    if type(value) is not str:
        raise ConnectorRefused("connector_draft_invalid")
    if len(value) > max_chars:
        raise ConnectorRefused("connector_draft_invalid")
    if not allow_empty and not value.strip():
        raise ConnectorRefused("connector_draft_invalid")
    if not allow_newlines and ("\n" in value or "\t" in value):
        raise ConnectorRefused("connector_draft_invalid")
    refusal = _text_refusal(value)
    if refusal is not None:
        raise ConnectorRefused(refusal)
    return value


def _validate_payload_value(value: Any, *, depth: int) -> Any:
    if depth > _MAX_PAYLOAD_DEPTH:
        raise ConnectorRefused("connector_draft_invalid")
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ConnectorRefused("connector_draft_invalid")
        return value
    if type(value) is str:
        return validate_visible_text(
            value,
            allow_newlines=True,
            max_chars=MAX_PREVIEW_CHARS * 16,
            allow_empty=True,
        )
    if isinstance(value, list):
        return [_validate_payload_value(item, depth=depth + 1) for item in value]
    if isinstance(value, Mapping):
        checked: dict[str, Any] = {}
        for key, item in value.items():
            clean_key = validate_visible_text(key, allow_newlines=False, max_chars=128)
            checked[clean_key] = _validate_payload_value(item, depth=depth + 1)
        return checked
    raise ConnectorRefused("connector_draft_invalid")


def validate_write_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively validate all keys and string values in a governed write payload."""
    if not isinstance(payload, Mapping) or not payload:
        raise ConnectorRefused("connector_draft_invalid")
    checked = _validate_payload_value(payload, depth=0)
    if not isinstance(checked, dict) or not checked:
        raise ConnectorRefused("connector_draft_invalid")
    return checked


def _first_nonempty_str(payload: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = payload.get(key)
        if type(val) is str and val.strip():
            return val.strip()
    return ""


def _first_nonempty_target(payload: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        val = payload.get(key)
        if type(val) is str and val.strip():
            return val.strip()
        if type(val) is int and val > 0:
            return f"#{val}"
    return ""


def derive_and_verify_card_targets(
    contract: ConnectorWriteContract,
    payload: Mapping[str, Any],
    *,
    recipient_summary: str = "",
    subject_or_target: str = "",
) -> tuple[str, str]:
    """Derive canonical ``(recipient_summary, subject_or_target)`` from ``payload`` and refuse spoofing."""
    kind = contract.action_kind
    derived_recipient = ""
    derived_target = ""

    if kind is ConnectorWriteActionKind.SLACK_POST_MESSAGE:
        channel = _first_nonempty_str(payload, ("channel",))
        text_val = _first_nonempty_str(payload, ("text",))
        if not channel or not text_val:
            raise ConnectorRefused("connector_draft_invalid")
        thread_ts = _first_nonempty_str(payload, ("thread_ts",))
        derived_recipient = channel
        derived_target = f"{channel} (thread {thread_ts})" if thread_ts else channel
    elif kind is ConnectorWriteActionKind.SLACK_REPLY_THREAD:
        channel = _first_nonempty_str(payload, ("channel",))
        thread_ts = _first_nonempty_str(payload, ("thread_ts",))
        text_val = _first_nonempty_str(payload, ("text",))
        if not channel or not thread_ts or not text_val:
            raise ConnectorRefused("connector_draft_invalid")
        derived_recipient = channel
        derived_target = f"{channel} (thread {thread_ts})"
    elif kind is ConnectorWriteActionKind.M365_SEND_MAIL:
        recipient = _first_nonempty_str(payload, ("conversation",))
        subject = _first_nonempty_str(payload, ("subject",))
        body = _first_nonempty_str(payload, ("body",))
        if not recipient or not subject or not body:
            raise ConnectorRefused("connector_draft_invalid")
        derived_recipient = recipient
        derived_target = subject
    elif kind is ConnectorWriteActionKind.M365_WRITE_CALENDAR:
        cal = _first_nonempty_str(payload, ("calendar",))
        subject = _first_nonempty_str(payload, ("subject",))
        start_time = _first_nonempty_str(payload, ("start_time",))
        end_time = _first_nonempty_str(payload, ("end_time",))
        if not cal or not subject or not start_time or not end_time:
            raise ConnectorRefused("connector_draft_invalid")
        derived_recipient = cal
        derived_target = subject
    elif kind is ConnectorWriteActionKind.M365_UPDATE_CALENDAR:
        cal = _first_nonempty_str(payload, ("calendar",))
        event_id = _first_nonempty_str(payload, ("conversation",))
        subject = _first_nonempty_str(payload, ("subject",))
        start_time = _first_nonempty_str(payload, ("start_time",))
        end_time = _first_nonempty_str(payload, ("end_time",))
        if not cal or not event_id or not subject or not start_time or not end_time:
            raise ConnectorRefused("connector_draft_invalid")
        derived_recipient = cal
        derived_target = f"{subject} ({event_id})"
    elif kind is ConnectorWriteActionKind.GMAIL_REPLY_SEND:
        derived_recipient = _first_nonempty_str(payload, ("to", "recipient", "conversation"))
        derived_target = _first_nonempty_str(payload, ("subject", "thread_id", "message_id"))
        if not derived_recipient or not derived_target:
            raise ConnectorRefused("connector_draft_invalid")
    elif kind is ConnectorWriteActionKind.CALENDAR_RESCHEDULE:
        derived_recipient = _first_nonempty_str(payload, ("calendar", "calendar_id"))
        derived_target = _first_nonempty_str(payload, ("subject", "summary", "event_id"))
        if not derived_recipient or not derived_target:
            raise ConnectorRefused("connector_draft_invalid")
    elif kind in {ConnectorWriteActionKind.GITHUB_FOLLOWTHROUGH, ConnectorWriteActionKind.FORGEJO_WRITE}:
        derived_recipient = _first_nonempty_str(payload, ("repository", "repo"))
        derived_target = _first_nonempty_target(payload, ("title", "issue_number", "pr_number", "target"))
        if not derived_recipient or not derived_target:
            raise ConnectorRefused("connector_draft_invalid")
    else:
        raise ConnectorRefused("connector_write_action_unknown")

    checked_recipient = validate_visible_text(
        derived_recipient,
        allow_newlines=False,
        max_chars=MAX_SUMMARY_CHARS,
    )
    checked_target = validate_visible_text(
        derived_target,
        allow_newlines=False,
        max_chars=MAX_SUMMARY_CHARS,
    )

    if recipient_summary != "":
        supplied_recipient = validate_visible_text(
            recipient_summary,
            allow_newlines=False,
            max_chars=MAX_SUMMARY_CHARS,
        ).strip()
        if supplied_recipient != checked_recipient:
            raise ConnectorRefused("connector_target_mismatch")

    if subject_or_target != "":
        supplied_target = validate_visible_text(
            subject_or_target,
            allow_newlines=False,
            max_chars=MAX_SUMMARY_CHARS,
        ).strip()
        if supplied_target != checked_target:
            raise ConnectorRefused("connector_target_mismatch")

    return checked_recipient, checked_target


def canonical_write_payload_digest(
    connector_id: str,
    action_kind: str | ConnectorWriteActionKind,
    payload: Mapping[str, Any],
    *,
    recipient_summary: str = "",
    subject_or_target: str = "",
) -> str:
    """Compute the exact canonical SHA-256 digest binding an approval card to its payload and target."""
    capability = action_kind.value if isinstance(action_kind, Enum) else str(action_kind)
    envelope: dict[str, Any] = {"payload": dict(payload)}
    if recipient_summary:
        envelope["recipient_summary"] = recipient_summary
    if subject_or_target:
        envelope["subject_or_target"] = subject_or_target
    return sender_payload_digest(connector_id, capability, envelope)


def format_payload_preview(payload: Mapping[str, Any]) -> str:
    """Format the complete, un-truncated payload preview for exact review; fail closed if too large."""
    checked = validate_write_payload(payload)
    serialized = json.dumps(checked, sort_keys=True, indent=2, ensure_ascii=False)
    if not serialized.strip():
        raise ConnectorRefused("connector_draft_invalid")
    if len(serialized) > MAX_PREVIEW_CHARS:
        raise ConnectorRefused("connector_payload_preview_too_large")
    return serialized


def build_action_approval_card(
    *,
    contract: ConnectorWriteContract,
    recipient_summary: str = "",
    subject_or_target: str = "",
    payload: Mapping[str, Any],
    approval_id: str,
    job_id: str,
    payload_digest: str | None = None,
    card_id: str | None = None,
) -> ActionApprovalCard:
    """Build a canonical, ADR-044 validated ``ActionApprovalCard`` for one staged write."""
    checked_payload = validate_write_payload(payload)
    verified_recipient, verified_target = derive_and_verify_card_targets(
        contract,
        checked_payload,
        recipient_summary=recipient_summary,
        subject_or_target=subject_or_target,
    )
    preview = format_payload_preview(checked_payload)
    computed_digest = canonical_write_payload_digest(
        contract.connector_id,
        contract.action_kind,
        checked_payload,
        recipient_summary=verified_recipient,
        subject_or_target=verified_target,
    )
    if payload_digest is not None and not hmac.compare_digest(payload_digest, computed_digest):
        raise ConnectorRefused("payload_digest_mismatch")
    resolved_card_id = card_id or (
        "card:" + hashlib.sha256(f"{approval_id}:{job_id}:{computed_digest}".encode("utf-8")).hexdigest()[:24]
    )
    return ActionApprovalCard(
        card_id=resolved_card_id,
        connector_id=contract.connector_id,
        action_kind=contract.action_kind.value,
        risk_tier=contract.risk_tier,
        grant_scope=contract.grant_scope,
        recipient_summary=verified_recipient,
        subject_or_target=verified_target,
        payload_preview=preview,
        payload_digest=computed_digest,
        approval_id=approval_id,
        job_id=job_id,
        readback_supported=contract.readback_supported,
        reversible=contract.reversible,
    )


async def execute_sdk_sender_write(
    *,
    owner: ConnectorOwner,
    contract: ConnectorWriteContract,
    job_id: str,
    approval_id: str,
    payload_digest: str,
    provider: ConnectorSender,
    transport: ConnectorTransport,
    endpoints: OAuthEndpoints,
    readback_key: str | None = None,
) -> GovernedWriteExecutionReceipt:
    """Execute a native SDK connector write (``slack``, ``m365``) through ``connectors/sender.py``."""
    if contract.adapter_kind is not WriteAdapterKind.SDK_SENDER:
        raise ConnectorRefused("connector_write_adapter_mismatch")
    outcome: SendOutcome = await send_draft(
        owner,
        contract.connector_id,
        job_id,
        provider=provider,
        transport=transport,
        endpoints=endpoints,
    )
    if outcome.status == "unknown_external_effect" and readback_key is not None:
        outcome = await readback_send(
            owner,
            contract.connector_id,
            job_id,
            provider=provider,
            transport=transport,
            endpoints=endpoints,
            readback_key=readback_key,
        )
    return GovernedWriteExecutionReceipt(
        connector_id=contract.connector_id,
        action_kind=contract.action_kind.value,
        approval_id=approval_id,
        job_id=outcome.job_id,
        payload_digest=payload_digest,
        execution_status=outcome.status,
        readback_status=outcome.readback,
        provider_ref=None,
        replayed=outcome.replayed,
    )


async def execute_existing_owner_write(
    *,
    contract: ConnectorWriteContract,
    operator: Any,
    approval_id: str,
    job_id: str,
    payload_digest: str,
    owner_kwargs: Mapping[str, Any],
) -> GovernedWriteExecutionReceipt:
    """Thin tool-level adapter calling existing Gmail/Calendar/GitHub/Forgejo write contracts directly."""
    if contract.adapter_kind is not WriteAdapterKind.EXISTING_OWNER:
        raise ConnectorRefused("connector_write_adapter_mismatch")

    result: Any
    if contract.action_kind is ConnectorWriteActionKind.GMAIL_REPLY_SEND:
        from src.connectors.gmail_provider import gmail_mail_provider

        report = owner_kwargs.get("report")
        result = await gmail_mail_provider.send_reviewed_reply(
            operator,
            job_id,
            report=dict(report) if isinstance(report, Mapping) else {},
            seam_admitted=bool(owner_kwargs.get("seam_admitted", False)),
        )
    elif contract.action_kind is ConnectorWriteActionKind.CALENDAR_RESCHEDULE:
        from src.integrations import calendar_reschedule_runtime

        report = owner_kwargs.get("report")
        result = await calendar_reschedule_runtime.execute(
            operator,
            job_id,
            report=dict(report) if isinstance(report, Mapping) else {},
            seam_admitted=bool(owner_kwargs.get("seam_admitted", False)),
        )
    elif contract.action_kind is ConnectorWriteActionKind.GITHUB_FOLLOWTHROUGH:
        from src.connectors.github_provider import github_provider

        owner_principal_id = str(owner_kwargs.get("owner_principal_id") or "").strip()
        if not owner_principal_id:
            raise ConnectorRefused("connector_owner_required")
        result = await github_provider.execute(
            owner_principal_id=owner_principal_id,
            job_id=job_id,
            owner_session_id=owner_kwargs.get("owner_session_id"),
            external_mutation_granted=bool(owner_kwargs.get("external_mutation_granted", False)),
        )
    elif contract.action_kind is ConnectorWriteActionKind.FORGEJO_WRITE:
        from src.connectors.forgejo_provider import forgejo_provider

        fencing_token = str(owner_kwargs.get("fencing_token") or "").strip()
        if not fencing_token:
            raise ConnectorRefused("connector_fencing_token_required")
        result = await forgejo_provider.execute(
            operator,
            job_id,
            expected_revision=owner_kwargs.get("expected_revision"),
            fencing_token=fencing_token,
        )
    else:
        raise ConnectorRefused("connector_write_action_unknown")

    status_value = "succeeded"
    readback_value: str | None = None
    provider_ref: str | None = None
    if isinstance(result, Mapping):
        raw_status = result.get("status")
        if isinstance(raw_status, str) and raw_status:
            status_value = raw_status
        raw_readback = result.get("readback") or result.get("readback_status")
        if isinstance(raw_readback, str) and raw_readback:
            readback_value = raw_readback
        raw_ref = result.get("provider_ref") or result.get("message_id") or result.get("event_id")
        if isinstance(raw_ref, str) and raw_ref:
            provider_ref = raw_ref[:128]

    return GovernedWriteExecutionReceipt(
        connector_id=contract.connector_id,
        action_kind=contract.action_kind.value,
        approval_id=approval_id,
        job_id=job_id,
        payload_digest=payload_digest,
        execution_status=status_value,
        readback_status=readback_value,
        provider_ref=provider_ref,
        replayed=False,
    )


__all__ = [
    "CONNECTOR_WRITE_CONTRACTS",
    "MAX_PREVIEW_CHARS",
    "MAX_SUMMARY_CHARS",
    "ActionApprovalCard",
    "ConnectorWriteActionKind",
    "ConnectorWriteContract",
    "GovernedWriteExecutionReceipt",
    "WriteAdapterKind",
    "build_action_approval_card",
    "canonical_write_payload_digest",
    "derive_and_verify_card_targets",
    "execute_existing_owner_write",
    "execute_sdk_sender_write",
    "format_payload_preview",
    "get_write_contract",
    "validate_visible_text",
    "validate_write_payload",
]

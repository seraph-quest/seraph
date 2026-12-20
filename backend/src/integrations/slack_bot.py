"""Bidirectional Slack Socket Mode bot adapter for Seraph (#1685 / S3a).

Mirrors the security, pairing, allowlist, replay-protection, and True Single
Chat dispatch discipline of Seraph's Telegram transport seam:
- Disabled by default (`enabled=False`); zero network I/O on import or in tests.
- Credentials must be `vault://` or `vault:` references (raw secrets rejected).
- Strict workspace team binding, DM/channel/thread pairing mode, and operator
  user-ID allowlist (fail-closed).
- Interactive approval-card callbacks bind exact sender allowlist, constant-time
  >= 64-bit payload digest verification, and fast-path replay protection layered
  over durable single-use CAS in ``BotApprovalHandler``.
- Injectable transport, turn dispatcher, and approval handler protocols for
  100% deterministic offline verification.
"""

from __future__ import annotations

import asyncio
import hmac
import re
from collections import OrderedDict
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.utils.background import track_task
from src.utils.clock import get_clock

SLACK_MAX_CHUNK_CHARS: Final[int] = 3500
MAX_REPLY_CHUNKS: Final[int] = 20
DEFAULT_MAX_INBOUND_CHARS: Final[int] = 16_000
DEFAULT_MAX_REPLAY_ENTRIES: Final[int] = 2048
MIN_APPROVAL_DIGEST_PREFIX_LEN: Final[int] = 16
MAX_APPROVAL_DIGEST_LEN: Final[int] = 64

_VAULT_REF_RE: Final = re.compile(r"^vault:(?://)?[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_SAFE_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# Colons are explicitly disallowed in approval IDs so `deny:<approval_id>` can
# never ambiguously split an ID ending with `:<hex>`.
_APPROVAL_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX_DIGEST_RE: Final = re.compile(r"^[0-9a-f]{16,64}$")
_FULL_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_RAW_SECRET_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bxoxe-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bxapp-\d-[A-Za-z0-9-]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\b(?:MT|OD|Nz|OT)[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:Bearer|Bot)\s+[A-Za-z0-9._-]{12,}\b", re.IGNORECASE),
)
_IGNORED_SLACK_SUBTYPES: Final[frozenset[str]] = frozenset(
    {
        "bot_message",
        "message_changed",
        "message_deleted",
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
        "thread_broadcast",
    }
)


class ChannelPlatform(str, Enum):
    """Canonical messaging channel platform identifiers."""

    SLACK = "slack"
    DISCORD = "discord"
    TELEGRAM = "telegram"


class BotConnectionState(str, Enum):
    """Lifecycle connection state for bidirectional bot adapters."""

    DISABLED = "disabled"
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    DEGRADED = "degraded"
    STOPPED = "stopped"


class BotApprovalAction(str, Enum):
    """Supported interactive approval card button decisions."""

    APPROVE = "approve"
    DENY = "deny"


class BotOutcomeStatus(str, Enum):
    """Deterministic processing outcome for an inbound bot event or interaction."""

    DISPATCHED = "dispatched"
    IGNORED = "ignored"
    REFUSED = "refused"
    DUPLICATE = "duplicate"
    APPROVED = "approved"
    DENIED = "denied"
    ERROR = "error"


class BotRefusalReason(str, Enum):
    """Closed reason vocabulary for ignored, refused, or failed bot operations."""

    ADAPTER_DISABLED = "adapter_disabled"
    BOT_SELF_MESSAGE = "bot_self_message"
    RETRY_IGNORED = "retry_ignored"
    UNSUPPORTED_EVENT = "unsupported_event"
    SENDER_NOT_ALLOWLISTED = "sender_not_allowlisted"
    CHANNEL_NOT_PAIRED = "channel_not_paired"
    GUILD_NOT_ALLOWLISTED = "guild_not_allowlisted"
    WORKSPACE_MISMATCH = "workspace_mismatch"
    PAIRING_REVOKED = "pairing_revoked"
    EMPTY_MESSAGE = "empty_message"
    MESSAGE_TOO_LARGE = "message_too_large"
    INVALID_PAYLOAD = "invalid_payload"
    DUPLICATE_EVENT = "duplicate_event"
    INVALID_APPROVAL_CALLBACK = "invalid_approval_callback"
    APPROVAL_DIGEST_MISMATCH = "approval_digest_mismatch"
    APPROVAL_REPLAYED = "approval_replayed"
    APPROVAL_HANDLER_MISSING = "approval_handler_missing"
    TURN_DISPATCHER_MISSING = "turn_dispatcher_missing"
    CREDENTIAL_REF_INVALID = "credential_ref_invalid"
    RAW_SECRET_REJECTED = "raw_secret_rejected"
    TRANSPORT_ERROR = "transport_error"


class BotPairingMode(str, Enum):
    """Allowed channel delivery/pairing modes."""

    DM = "dm"
    CHANNEL = "channel"
    THREAD = "thread"


def validate_vault_ref(value: str, *, field_name: str = "credential_ref") -> str:
    """Enforce that credentials are stored as `vault://` or `vault:` references only."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a vault:// or vault: reference string")
    trimmed = value.strip()
    if not trimmed or ".." in trimmed or any(ord(ch) < 33 or ord(ch) == 127 for ch in trimmed):
        raise ValueError(f"{field_name} must be a valid vault:// or vault: reference")
    for pattern in _RAW_SECRET_PATTERNS:
        if pattern.search(trimmed):
            raise ValueError(f"{field_name} must not contain raw secret material")
    if not _VAULT_REF_RE.fullmatch(trimmed):
        raise ValueError(f"{field_name} must start with 'vault://' or 'vault:'")
    return trimmed


def strip_vault_prefix(ref: str) -> str:
    """Return the bare vault lookup key from a validated vault reference."""
    validated = validate_vault_ref(ref)
    if validated.startswith("vault://"):
        return validated[len("vault://") :]
    return validated[len("vault:") :]


def contains_raw_secret_pattern(value: Any) -> bool:
    """Recursively verify that no raw Slack/Discord/API/Bearer token appears."""
    if isinstance(value, str):
        return any(pattern.search(value) is not None for pattern in _RAW_SECRET_PATTERNS)
    if isinstance(value, dict):
        return any(
            contains_raw_secret_pattern(k) or contains_raw_secret_pattern(v)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(contains_raw_secret_pattern(item) for item in value)
    return False


def assert_safe_projection(projection: dict[str, Any]) -> dict[str, Any]:
    """Fail closed if a config/status projection ever contains raw secret patterns."""
    if contains_raw_secret_pattern(projection):
        raise ValueError("raw secret detected in bot configuration projection")
    return projection


def normalize_digest_hex(raw: str | None) -> str | None:
    """Normalize a SHA-256 hex digest (stripping optional `sha256:` prefix)."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip().lower()
    if candidate.startswith("sha256:"):
        candidate = candidate[7:]
    if not _FULL_SHA256_RE.fullmatch(candidate):
        return None
    return candidate


def escape_slack_mrkdwn(text: str) -> str:
    """Escape `&`, `<`, and `>` for safe Slack mrkdwn rendering."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def parse_approval_action_token(
    raw_token: str,
) -> tuple[BotApprovalAction, str, str | None] | None:
    """Parse `approve:<approval_id>:<payload_digest_prefix>` or `deny:<approval_id>`.

    `approve` strictly requires a lowercase hex digest prefix of at least 16
    characters (64 bits) so button callbacks are bound to the pending approval
    payload digest. Colons are disallowed inside `approval_id`.
    """
    if not isinstance(raw_token, str):
        return None
    token = raw_token.strip()
    if not token or len(token) > 256 or any(ord(ch) < 33 or ord(ch) == 127 for ch in token):
        return None

    parts = token.split(":")
    if parts[0] == "approve":
        if len(parts) != 3:
            return None
        _, approval_id, digest_prefix = parts
        if not _APPROVAL_ID_RE.fullmatch(approval_id):
            return None
        if not _HEX_DIGEST_RE.fullmatch(digest_prefix):
            return None
        return (BotApprovalAction.APPROVE, approval_id, digest_prefix)

    if parts[0] == "deny":
        if len(parts) == 2:
            _, approval_id = parts
            if not _APPROVAL_ID_RE.fullmatch(approval_id):
                return None
            return (BotApprovalAction.DENY, approval_id, None)
        if len(parts) == 3:
            _, approval_id, digest_prefix = parts
            if not _APPROVAL_ID_RE.fullmatch(approval_id):
                return None
            if not _HEX_DIGEST_RE.fullmatch(digest_prefix):
                return None
            return (BotApprovalAction.DENY, approval_id, digest_prefix)
        return None

    return None


def chunk_message(
    text: str,
    *,
    max_chars: int,
    max_chunks: int = MAX_REPLY_CHUNKS,
) -> list[str]:
    """Deterministically split outbound text into bounded chunks <= `max_chars`."""
    if max_chars < 32:
        raise ValueError("max_chars must be at least 32")
    if max_chunks < 1:
        raise ValueError("max_chunks must be at least 1")
    normalized = text.strip()
    if not normalized:
        return []

    chunks: list[str] = []
    remaining = normalized
    while remaining and len(chunks) < max_chunks:
        if len(remaining) <= max_chars:
            chunks.append(remaining)
            remaining = ""
            break
        window = remaining[:max_chars]
        split_idx = -1
        for sep in ("\n\n", "\n", " "):
            candidate = window.rfind(sep)
            if candidate >= max_chars // 3:
                split_idx = candidate + len(sep)
                break
        if split_idx <= 0:
            split_idx = max_chars
        piece = remaining[:split_idx].rstrip()
        if not piece:
            piece = remaining[:max_chars]
            split_idx = max_chars
        chunks.append(piece)
        remaining = remaining[split_idx:].lstrip()

    if remaining and chunks:
        suffix = "\n...[truncated]"
        last = chunks[-1]
        if len(last) + len(suffix) <= max_chars:
            chunks[-1] = last + suffix
        else:
            keep = max(1, max_chars - len(suffix))
            chunks[-1] = last[:keep].rstrip() + suffix
    return chunks


class BotPairingEntry(BaseModel):
    """Strict DM/channel/thread pairing rule mapping an external surface to single chat.

    When ``canonical_session_id`` is ``None``, the adapter inherits
    ``config.single_chat_session_id``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    channel_id: str = Field(min_length=1, max_length=128)
    allowed_user_ids: frozenset[str] = Field(min_length=1)
    guild_id: str | None = Field(default=None, max_length=128)
    mode: BotPairingMode = BotPairingMode.DM
    canonical_session_id: str | None = Field(default=None, min_length=1, max_length=128)
    active: bool = True

    @field_validator("channel_id")
    @classmethod
    def _validate_channel_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ord(ch) < 33 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("channel_id must be non-empty printable ASCII without whitespace")
        return cleaned

    @field_validator("canonical_session_id", "guild_id")
    @classmethod
    def _validate_optional_identifier(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or any(ord(ch) < 33 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("identifier must be printable ASCII without whitespace")
        return cleaned

    @field_validator("allowed_user_ids")
    @classmethod
    def _validate_users(cls, value: frozenset[str]) -> frozenset[str]:
        normalized: set[str] = set()
        for uid in value:
            cleaned = uid.strip()
            if not cleaned or not _SAFE_ID_RE.fullmatch(cleaned):
                raise ValueError(f"invalid allowlisted user id: {uid!r}")
            normalized.add(cleaned)
        if not normalized:
            raise ValueError("pairing must include at least one allowed user id")
        return frozenset(normalized)

    @model_validator(mode="after")
    def _reject_raw_secrets(self) -> BotPairingEntry:
        if contains_raw_secret_pattern(
            [self.channel_id, self.guild_id, self.canonical_session_id, list(self.allowed_user_ids)]
        ):
            raise ValueError("raw secret material is forbidden in pairing configuration")
        return self


class IncomingBotMessage(BaseModel):
    """Canonical inbound message dispatched into Seraph's True Single Chat."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    platform: ChannelPlatform
    event_id: str = Field(min_length=1, max_length=192)
    message_id: str = Field(min_length=1, max_length=128)
    sender_id: str = Field(min_length=1, max_length=128)
    channel_id: str = Field(min_length=1, max_length=128)
    guild_id: str | None = Field(default=None, max_length=128)
    thread_id: str | None = Field(default=None, max_length=128)
    is_dm: bool = False
    text: str = Field(min_length=1, max_length=32_000)
    canonical_session_id: str = Field(min_length=1, max_length=128)
    received_at: datetime
    metadata: dict[str, str] = Field(default_factory=dict)


class BotApprovalCallback(BaseModel):
    """Validated interactive approval button payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    platform: ChannelPlatform
    interaction_id: str = Field(min_length=1, max_length=128)
    sender_id: str = Field(min_length=1, max_length=128)
    channel_id: str = Field(min_length=1, max_length=128)
    guild_id: str | None = Field(default=None, max_length=128)
    message_id: str | None = Field(default=None, max_length=128)
    action: BotApprovalAction
    approval_id: str = Field(min_length=1, max_length=128)
    payload_digest_prefix: str | None = Field(default=None, min_length=MIN_APPROVAL_DIGEST_PREFIX_LEN, max_length=64)
    callback_token: str = Field(min_length=1, max_length=256)
    received_at: datetime


class BotTurnOutcome(BaseModel):
    """Structured result of handling an inbound message or approval callback."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    platform: ChannelPlatform
    status: BotOutcomeStatus
    accepted: bool
    reason: BotRefusalReason | None = None
    event_id: str | None = None
    canonical_session_id: str | None = None
    reply_chunks_sent: int = Field(default=0, ge=0)
    approval_id: str | None = None
    approval_action: BotApprovalAction | None = None
    ack_sent: bool = False
    detail: str | None = Field(default=None, max_length=256)


class BotTurnDispatcher(Protocol):
    """Injectable True Single Chat turn dispatcher seam."""

    async def dispatch_turn(self, message: IncomingBotMessage) -> str | None: ...


class BotApprovalHandler(Protocol):
    """Injectable approval verification and resolution seam.

    Implementations MUST enforce durable, atomic single-use compare-and-swap
    resolution in the canonical approval repository (e.g., SQLite transaction
    transitioning ``pending -> approved|denied`` once). The bot adapter's
    in-memory replay cache is strictly fast-path defense-in-depth and never a
    substitute for durable repository CAS across process restarts.
    """

    async def expected_payload_digest(self, approval_id: str) -> str | None: ...

    async def resolve_approval(
        self,
        *,
        approval_id: str,
        action: BotApprovalAction,
        actor_id: str,
        platform: ChannelPlatform,
        channel_id: str,
        payload_digest: str | None,
    ) -> bool: ...


class SlackSocketTransport(Protocol):
    """Injectable Slack Socket Mode + Web API effect seam."""

    async def ack_envelope(
        self,
        envelope_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None: ...

    async def post_message(
        self,
        *,
        channel_id: str,
        text: str,
        thread_ts: str | None = None,
        blocks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...


class RecordingSlackTransport:
    """Offline deterministic Slack Socket Mode transport for tests and dry runs."""

    def __init__(self) -> None:
        self.acks: list[dict[str, Any]] = []
        self.posted_messages: list[dict[str, Any]] = []

    async def ack_envelope(
        self,
        envelope_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.acks.append({"envelope_id": envelope_id, "payload": payload})

    async def post_message(
        self,
        *,
        channel_id: str,
        text: str,
        thread_ts: str | None = None,
        blocks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "channel_id": channel_id,
            "text": text,
            "thread_ts": thread_ts,
            "blocks": blocks,
        }
        self.posted_messages.append(entry)
        return {"ok": True, "channel": channel_id, "ts": f"1700000000.{len(self.posted_messages):06d}"}


class SlackBotConfig(BaseModel):
    """Configuration contract for Slack Socket Mode (disabled by default)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    bot_token_ref: str = "vault://slack/bot_token"
    app_token_ref: str = "vault://slack/app_token"
    bot_user_id: str | None = Field(default=None, max_length=64)
    workspace_team_id: str | None = Field(default=None, max_length=64)
    allowed_user_ids: frozenset[str] = Field(default_factory=frozenset)
    paired_channels: dict[str, BotPairingEntry] = Field(default_factory=dict)
    single_chat_session_id: str = Field(default="operator-single-chat", min_length=1, max_length=128)
    max_chunk_chars: int = Field(default=SLACK_MAX_CHUNK_CHARS, ge=100, le=SLACK_MAX_CHUNK_CHARS)
    max_inbound_chars: int = Field(default=DEFAULT_MAX_INBOUND_CHARS, ge=1, le=32_000)
    max_replay_entries: int = Field(default=DEFAULT_MAX_REPLAY_ENTRIES, ge=16, le=16_384)

    @field_validator("bot_token_ref")
    @classmethod
    def _check_bot_token_ref(cls, value: str) -> str:
        return validate_vault_ref(value, field_name="bot_token_ref")

    @field_validator("app_token_ref")
    @classmethod
    def _check_app_token_ref(cls, value: str) -> str:
        return validate_vault_ref(value, field_name="app_token_ref")

    @field_validator("bot_user_id", "workspace_team_id")
    @classmethod
    def _check_optional_slack_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or not _SAFE_ID_RE.fullmatch(cleaned):
            raise ValueError(f"invalid Slack identifier: {value!r}")
        return cleaned

    @field_validator("allowed_user_ids")
    @classmethod
    def _check_allowed_users(cls, value: frozenset[str]) -> frozenset[str]:
        cleaned: set[str] = set()
        for uid in value:
            norm = uid.strip()
            if not norm or not _SAFE_ID_RE.fullmatch(norm):
                raise ValueError(f"invalid Slack allowlisted user id: {uid!r}")
            cleaned.add(norm)
        return frozenset(cleaned)

    @model_validator(mode="after")
    def _check_config_invariants(self) -> SlackBotConfig:
        if contains_raw_secret_pattern(
            [
                self.bot_user_id,
                self.workspace_team_id,
                self.single_chat_session_id,
                list(self.allowed_user_ids),
            ]
        ):
            raise ValueError("raw secret material is forbidden in SlackBotConfig")
        for key, entry in self.paired_channels.items():
            if key != entry.channel_id:
                raise ValueError(f"paired_channels key {key!r} must match entry.channel_id {entry.channel_id!r}")
            if (
                self.workspace_team_id is not None
                and entry.guild_id is not None
                and entry.guild_id != self.workspace_team_id
            ):
                raise ValueError("paired channel workspace team_id conflicts with workspace_team_id")
        if self.enabled and self.workspace_team_id is None:
            if not self.paired_channels or any(entry.guild_id is None for entry in self.paired_channels.values()):
                raise ValueError(
                    "enabled SlackBotConfig requires workspace_team_id or per-channel guild_id for workspace isolation"
                )
        return self

    def safe_projection(self) -> dict[str, Any]:
        """Return an operator-safe status projection containing zero raw secrets."""
        projection: dict[str, Any] = {
            "platform": ChannelPlatform.SLACK.value,
            "enabled": self.enabled,
            "bot_token_ref": self.bot_token_ref,
            "app_token_ref": self.app_token_ref,
            "bot_user_id": self.bot_user_id,
            "workspace_team_id": self.workspace_team_id,
            "allowed_user_count": len(self.allowed_user_ids),
            "paired_channel_count": len(self.paired_channels),
            "single_chat_session_id": self.single_chat_session_id,
            "max_chunk_chars": self.max_chunk_chars,
        }
        return assert_safe_projection(projection)


class _BoundedReplayCache:
    """Bounded FIFO replay guard preventing unbounded memory growth."""

    def __init__(self, max_entries: int) -> None:
        self._max_entries = max(16, max_entries)
        self._entries: OrderedDict[str, str] = OrderedDict()

    def contains(self, key: str) -> bool:
        return key in self._entries

    def record(self, key: str, value: str = "1") -> bool:
        """Insert key if absent; return False if already present (replay)."""
        if key in self._entries:
            return False
        self._entries[key] = value
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return True

    def discard(self, key: str) -> None:
        self._entries.pop(key, None)

    def clear(self) -> None:
        self._entries.clear()


class SlackSocketModeBot:
    """Fail-closed bidirectional Slack Socket Mode adapter."""

    def __init__(
        self,
        config: SlackBotConfig | None = None,
        *,
        transport: SlackSocketTransport | None = None,
        turn_dispatcher: BotTurnDispatcher | None = None,
        approval_handler: BotApprovalHandler | None = None,
    ) -> None:
        self.config: SlackBotConfig = config or SlackBotConfig()
        self.transport: SlackSocketTransport = transport or RecordingSlackTransport()
        self.turn_dispatcher: BotTurnDispatcher | None = turn_dispatcher
        self.approval_handler: BotApprovalHandler | None = approval_handler
        self.state: BotConnectionState = (
            BotConnectionState.DISCONNECTED if self.config.enabled else BotConnectionState.DISABLED
        )
        self._lock = asyncio.Lock()
        self._seen_events = _BoundedReplayCache(self.config.max_replay_entries)
        self._seen_interactions = _BoundedReplayCache(self.config.max_replay_entries)
        self._consumed_approvals = _BoundedReplayCache(self.config.max_replay_entries)
        self._loop_task: asyncio.Task[None] | None = None

    def status_projection(self) -> dict[str, Any]:
        """Return sanitized runtime and config projection (never raw secrets)."""
        projection = self.config.safe_projection()
        projection["connection_state"] = self.state.value
        return assert_safe_projection(projection)

    @staticmethod
    def build_approval_card_blocks(
        *,
        approval_id: str,
        summary: str,
        payload_digest: str,
        digest_prefix_len: int = 16,
    ) -> list[dict[str, Any]]:
        """Construct Slack Block Kit approval card bound to exact payload digest prefix."""
        if not _APPROVAL_ID_RE.fullmatch(approval_id):
            raise ValueError("invalid approval_id")
        normalized_digest = normalize_digest_hex(payload_digest)
        if normalized_digest is None:
            raise ValueError("payload_digest must be a 64-character hex SHA-256 digest")
        prefix_len = max(MIN_APPROVAL_DIGEST_PREFIX_LEN, min(digest_prefix_len, MAX_APPROVAL_DIGEST_LEN))
        digest_prefix = normalized_digest[:prefix_len]
        clean_summary = escape_slack_mrkdwn(summary.strip()[:1000] or "Pending Seraph approval request.")
        return [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"*Seraph Approval Required* (`{approval_id}`)\n{clean_summary}",
                },
            },
            {
                "type": "actions",
                "block_id": f"seraph_approval:{approval_id}",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "seraph_approve",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve"},
                        "value": f"approve:{approval_id}:{digest_prefix}",
                    },
                    {
                        "type": "button",
                        "action_id": "seraph_deny",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Deny"},
                        "value": f"deny:{approval_id}",
                    },
                ],
            },
        ]

    def _authorize_sender_and_channel(
        self,
        *,
        sender_id: str,
        channel_id: str,
        team_id: str | None,
    ) -> tuple[BotPairingEntry | None, BotRefusalReason | None]:
        if not team_id:
            return (None, BotRefusalReason.WORKSPACE_MISMATCH)
        if self.config.workspace_team_id is not None and team_id != self.config.workspace_team_id:
            return (None, BotRefusalReason.WORKSPACE_MISMATCH)
        if not sender_id or sender_id not in self.config.allowed_user_ids:
            return (None, BotRefusalReason.SENDER_NOT_ALLOWLISTED)
        pairing = self.config.paired_channels.get(channel_id)
        if pairing is None:
            return (None, BotRefusalReason.CHANNEL_NOT_PAIRED)
        if not pairing.active:
            return (None, BotRefusalReason.PAIRING_REVOKED)
        expected_team = pairing.guild_id or self.config.workspace_team_id
        if expected_team is None or team_id != expected_team:
            return (None, BotRefusalReason.WORKSPACE_MISMATCH)
        if sender_id not in pairing.allowed_user_ids:
            return (None, BotRefusalReason.SENDER_NOT_ALLOWLISTED)
        return (pairing, None)

    @staticmethod
    def _pairing_mode_matches(*, pairing: BotPairingEntry, is_dm: bool, thread_id: str | None) -> bool:
        if pairing.mode is BotPairingMode.DM:
            return is_dm
        if pairing.mode is BotPairingMode.CHANNEL:
            return not is_dm
        if pairing.mode is BotPairingMode.THREAD:
            return (not is_dm) and (thread_id is not None)
        return False

    async def handle_envelope(self, envelope: dict[str, Any]) -> BotTurnOutcome:
        """Process one Slack Socket Mode envelope deterministically and fail-closed."""
        if not self.config.enabled:
            self.state = BotConnectionState.DISABLED
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.ADAPTER_DISABLED,
                detail="Slack Socket Mode adapter is disabled by default",
            )

        if not isinstance(envelope, dict):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
            )

        envelope_type = envelope.get("type")
        envelope_id_raw = envelope.get("envelope_id")
        envelope_id = (
            envelope_id_raw.strip()
            if isinstance(envelope_id_raw, str) and envelope_id_raw.strip()
            else None
        )

        ack_sent = False
        if envelope_id is not None:
            await self.transport.ack_envelope(envelope_id)
            ack_sent = True

        if envelope_type == "hello":
            self.state = BotConnectionState.CONNECTED
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=True,
                ack_sent=ack_sent,
                detail="socket_mode_hello",
            )

        if envelope_type == "disconnect":
            self.state = BotConnectionState.RECONNECTING
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=True,
                ack_sent=ack_sent,
                detail="socket_mode_disconnect",
            )

        if envelope_type == "events_api":
            return await self._handle_events_api(envelope, ack_sent=ack_sent, envelope_id=envelope_id)

        if envelope_type == "interactive":
            return await self._handle_interactive(envelope, ack_sent=ack_sent, envelope_id=envelope_id)

        return BotTurnOutcome(
            platform=ChannelPlatform.SLACK,
            status=BotOutcomeStatus.IGNORED,
            accepted=False,
            reason=BotRefusalReason.UNSUPPORTED_EVENT,
            ack_sent=ack_sent,
        )

    async def _handle_events_api(
        self,
        envelope: dict[str, Any],
        *,
        ack_sent: bool,
        envelope_id: str | None,
    ) -> BotTurnOutcome:
        retry_attempt = envelope.get("retry_attempt")
        if (isinstance(retry_attempt, int) and not isinstance(retry_attempt, bool) and retry_attempt > 0) or (
            isinstance(envelope.get("retry_reason"), str) and bool(envelope.get("retry_reason"))
        ):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.RETRY_IGNORED,
                event_id=envelope_id,
                ack_sent=ack_sent,
            )

        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
                ack_sent=ack_sent,
            )

        event = payload.get("event")
        if not isinstance(event, dict):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
                ack_sent=ack_sent,
            )

        event_type = event.get("type")
        if event_type not in {"message", "app_mention"}:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.UNSUPPORTED_EVENT,
                ack_sent=ack_sent,
            )

        subtype = event.get("subtype")
        sender_id_raw = event.get("user")
        sender_id = sender_id_raw.strip() if isinstance(sender_id_raw, str) else ""
        if (
            event.get("bot_id") is not None
            or (isinstance(subtype, str) and subtype in _IGNORED_SLACK_SUBTYPES)
            or (self.config.bot_user_id is not None and sender_id == self.config.bot_user_id)
        ):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.BOT_SELF_MESSAGE,
                ack_sent=ack_sent,
            )

        channel_id_raw = event.get("channel")
        channel_id = channel_id_raw.strip() if isinstance(channel_id_raw, str) else ""
        team_id_raw = payload.get("team_id") or event.get("team")
        team_id = team_id_raw.strip() if isinstance(team_id_raw, str) and team_id_raw.strip() else None

        pairing, refusal = self._authorize_sender_and_channel(
            sender_id=sender_id,
            channel_id=channel_id,
            team_id=team_id,
        )
        if refusal is not None or pairing is None or team_id is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=refusal or BotRefusalReason.CHANNEL_NOT_PAIRED,
                ack_sent=ack_sent,
            )

        thread_ts_raw = event.get("thread_ts")
        thread_ts = thread_ts_raw.strip() if isinstance(thread_ts_raw, str) and thread_ts_raw.strip() else None
        is_dm = channel_id.startswith("D") or event.get("channel_type") == "im"
        if not self._pairing_mode_matches(pairing=pairing, is_dm=is_dm, thread_id=thread_ts):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.CHANNEL_NOT_PAIRED,
                ack_sent=ack_sent,
            )

        raw_text = event.get("text")
        if not isinstance(raw_text, str):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.EMPTY_MESSAGE,
                ack_sent=ack_sent,
            )
        if len(raw_text) > self.config.max_inbound_chars:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.MESSAGE_TOO_LARGE,
                ack_sent=ack_sent,
            )
        text = raw_text.strip()
        if not text:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.EMPTY_MESSAGE,
                ack_sent=ack_sent,
            )

        # Require canonical Slack event_id or event.ts (never silently fall back to envelope_id).
        ts_raw = event.get("ts")
        message_ts = ts_raw.strip() if isinstance(ts_raw, str) and ts_raw.strip() else ""
        payload_event_id_raw = payload.get("event_id")
        payload_event_id = (
            payload_event_id_raw.strip()
            if isinstance(payload_event_id_raw, str) and payload_event_id_raw.strip()
            else ""
        )
        if not payload_event_id and not message_ts:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
                ack_sent=ack_sent,
            )
        message_id = message_ts or payload_event_id
        dedup_event_id = (
            f"{team_id}:{payload_event_id}"
            if payload_event_id
            else f"{team_id}:{channel_id}:{message_ts}"
        )

        # Verify dispatcher presence BEFORE consuming the dedup slot.
        if self.turn_dispatcher is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.ERROR,
                accepted=False,
                reason=BotRefusalReason.TURN_DISPATCHER_MISSING,
                event_id=dedup_event_id,
                ack_sent=ack_sent,
            )

        async with self._lock:
            if not self._seen_events.record(dedup_event_id):
                return BotTurnOutcome(
                    platform=ChannelPlatform.SLACK,
                    status=BotOutcomeStatus.DUPLICATE,
                    accepted=False,
                    reason=BotRefusalReason.DUPLICATE_EVENT,
                    event_id=dedup_event_id,
                    ack_sent=ack_sent,
                )

        canonical_session_id = pairing.canonical_session_id or self.config.single_chat_session_id
        incoming = IncomingBotMessage(
            platform=ChannelPlatform.SLACK,
            event_id=dedup_event_id,
            message_id=message_id,
            sender_id=sender_id,
            channel_id=channel_id,
            guild_id=team_id,
            thread_id=thread_ts,
            is_dm=is_dm,
            text=text,
            canonical_session_id=canonical_session_id,
            received_at=get_clock().now(timezone.utc),
            metadata={
                "slack_event_type": str(event_type),
                "pairing_mode": pairing.mode.value,
            },
        )

        try:
            reply_text = await self.turn_dispatcher.dispatch_turn(incoming)
        except Exception:
            async with self._lock:
                self._seen_events.discard(dedup_event_id)
            raise

        chunks_sent = 0
        if isinstance(reply_text, str) and reply_text.strip():
            chunks = chunk_message(reply_text, max_chars=self.config.max_chunk_chars)
            reply_thread = thread_ts if thread_ts is not None else (None if is_dm else message_ts or None)
            for chunk in chunks:
                await self.transport.post_message(
                    channel_id=channel_id,
                    text=chunk,
                    thread_ts=reply_thread,
                )
                chunks_sent += 1

        return BotTurnOutcome(
            platform=ChannelPlatform.SLACK,
            status=BotOutcomeStatus.DISPATCHED,
            accepted=True,
            event_id=dedup_event_id,
            canonical_session_id=canonical_session_id,
            reply_chunks_sent=chunks_sent,
            ack_sent=ack_sent,
        )

    async def _handle_interactive(
        self,
        envelope: dict[str, Any],
        *,
        ack_sent: bool,
        envelope_id: str | None,
    ) -> BotTurnOutcome:
        payload = envelope.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "block_actions":
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.UNSUPPORTED_EVENT,
                ack_sent=ack_sent,
            )

        user_obj = payload.get("user")
        channel_obj = payload.get("channel")
        team_obj = payload.get("team")
        actions = payload.get("actions")
        if (
            not isinstance(user_obj, dict)
            or not isinstance(channel_obj, dict)
            or not isinstance(actions, list)
            or len(actions) != 1
            or not isinstance(actions[0], dict)
            or actions[0].get("type") != "button"
        ):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_APPROVAL_CALLBACK,
                ack_sent=ack_sent,
            )

        sender_id_raw = user_obj.get("id")
        sender_id = sender_id_raw.strip() if isinstance(sender_id_raw, str) else ""
        if (
            user_obj.get("is_bot") is True
            or user_obj.get("is_app_user") is True
            or (self.config.bot_user_id is not None and sender_id == self.config.bot_user_id)
        ):
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.BOT_SELF_MESSAGE,
                ack_sent=ack_sent,
            )

        channel_id_raw = channel_obj.get("id")
        channel_id = channel_id_raw.strip() if isinstance(channel_id_raw, str) else ""
        team_id_raw = team_obj.get("id") if isinstance(team_obj, dict) else None
        team_id = team_id_raw.strip() if isinstance(team_id_raw, str) and team_id_raw.strip() else None

        pairing, refusal = self._authorize_sender_and_channel(
            sender_id=sender_id,
            channel_id=channel_id,
            team_id=team_id,
        )
        if refusal is not None or pairing is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=refusal or BotRefusalReason.SENDER_NOT_ALLOWLISTED,
                ack_sent=ack_sent,
            )

        action_item = actions[0]
        raw_value_obj = action_item.get("value")
        action_id_obj = action_item.get("action_id")
        raw_token: str = (
            raw_value_obj
            if isinstance(raw_value_obj, str)
            else action_id_obj
            if isinstance(action_id_obj, str)
            else ""
        )
        parsed = parse_approval_action_token(raw_token)
        if parsed is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_APPROVAL_CALLBACK,
                ack_sent=ack_sent,
            )
        action, approval_id, digest_prefix = parsed

        trigger_raw = payload.get("trigger_id")
        interaction_id = (
            envelope_id
            or (trigger_raw.strip() if isinstance(trigger_raw, str) and trigger_raw.strip() else None)
            or f"slack-action:{channel_id}:{approval_id}:{action_item.get('action_ts', '')}"
        )
        container = payload.get("container")
        message_ts = (
            container.get("message_ts")
            if isinstance(container, dict) and isinstance(container.get("message_ts"), str)
            else None
        )
        thread_ts = (
            container.get("thread_ts")
            if isinstance(container, dict) and isinstance(container.get("thread_ts"), str)
            else message_ts
        )

        callback = BotApprovalCallback(
            platform=ChannelPlatform.SLACK,
            interaction_id=interaction_id,
            sender_id=sender_id,
            channel_id=channel_id,
            guild_id=team_id,
            message_id=message_ts,
            action=action,
            approval_id=approval_id,
            payload_digest_prefix=digest_prefix,
            callback_token=raw_token.strip(),
            received_at=get_clock().now(timezone.utc),
        )

        if self.approval_handler is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.SLACK,
                status=BotOutcomeStatus.ERROR,
                accepted=False,
                reason=BotRefusalReason.APPROVAL_HANDLER_MISSING,
                event_id=callback.interaction_id,
                approval_id=approval_id,
                approval_action=action,
                ack_sent=ack_sent,
            )

        async with self._lock:
            if self._seen_interactions.contains(callback.interaction_id) or self._consumed_approvals.contains(
                approval_id
            ):
                return BotTurnOutcome(
                    platform=ChannelPlatform.SLACK,
                    status=BotOutcomeStatus.REFUSED,
                    accepted=False,
                    reason=BotRefusalReason.APPROVAL_REPLAYED,
                    event_id=callback.interaction_id,
                    approval_id=approval_id,
                    approval_action=action,
                    ack_sent=ack_sent,
                )

            expected_raw = await self.approval_handler.expected_payload_digest(approval_id)
            expected_digest = normalize_digest_hex(expected_raw)
            if action is BotApprovalAction.APPROVE:
                if (
                    expected_digest is None
                    or callback.payload_digest_prefix is None
                    or not hmac.compare_digest(
                        expected_digest[: len(callback.payload_digest_prefix)],
                        callback.payload_digest_prefix,
                    )
                ):
                    return BotTurnOutcome(
                        platform=ChannelPlatform.SLACK,
                        status=BotOutcomeStatus.REFUSED,
                        accepted=False,
                        reason=BotRefusalReason.APPROVAL_DIGEST_MISMATCH,
                        event_id=callback.interaction_id,
                        approval_id=approval_id,
                        approval_action=action,
                        ack_sent=ack_sent,
                    )
            else:
                if expected_digest is None:
                    return BotTurnOutcome(
                        platform=ChannelPlatform.SLACK,
                        status=BotOutcomeStatus.REFUSED,
                        accepted=False,
                        reason=BotRefusalReason.APPROVAL_DIGEST_MISMATCH,
                        event_id=callback.interaction_id,
                        approval_id=approval_id,
                        approval_action=action,
                        ack_sent=ack_sent,
                    )
                if callback.payload_digest_prefix is not None and not hmac.compare_digest(
                    expected_digest[: len(callback.payload_digest_prefix)],
                    callback.payload_digest_prefix,
                ):
                    return BotTurnOutcome(
                        platform=ChannelPlatform.SLACK,
                        status=BotOutcomeStatus.REFUSED,
                        accepted=False,
                        reason=BotRefusalReason.APPROVAL_DIGEST_MISMATCH,
                        event_id=callback.interaction_id,
                        approval_id=approval_id,
                        approval_action=action,
                        ack_sent=ack_sent,
                    )

            resolved = await self.approval_handler.resolve_approval(
                approval_id=approval_id,
                action=action,
                actor_id=sender_id,
                platform=ChannelPlatform.SLACK,
                channel_id=channel_id,
                payload_digest=expected_digest,
            )
            if not resolved:
                return BotTurnOutcome(
                    platform=ChannelPlatform.SLACK,
                    status=BotOutcomeStatus.ERROR,
                    accepted=False,
                    reason=BotRefusalReason.TRANSPORT_ERROR,
                    event_id=callback.interaction_id,
                    approval_id=approval_id,
                    approval_action=action,
                    ack_sent=ack_sent,
                )
            self._seen_interactions.record(callback.interaction_id, action.value)
            self._consumed_approvals.record(approval_id, action.value)

        decision_word = "approved" if action is BotApprovalAction.APPROVE else "denied"
        await self.transport.post_message(
            channel_id=channel_id,
            text=f"Approval `{approval_id}` {decision_word} by `{sender_id}`.",
            thread_ts=thread_ts,
        )
        return BotTurnOutcome(
            platform=ChannelPlatform.SLACK,
            status=(
                BotOutcomeStatus.APPROVED
                if action is BotApprovalAction.APPROVE
                else BotOutcomeStatus.DENIED
            ),
            accepted=True,
            event_id=callback.interaction_id,
            canonical_session_id=pairing.canonical_session_id or self.config.single_chat_session_id,
            reply_chunks_sent=1,
            approval_id=approval_id,
            approval_action=action,
            ack_sent=ack_sent,
        )

    def start_envelope_loop(self, stream: AsyncIterator[dict[str, Any]]) -> asyncio.Task[None]:
        """Consume an injected async stream of Socket Mode envelopes via `track_task`."""
        if not self.config.enabled:
            raise RuntimeError("Cannot start Slack envelope loop while adapter is disabled")
        if self._loop_task is not None and not self._loop_task.done():
            return self._loop_task

        async def _runner() -> None:
            self.state = BotConnectionState.CONNECTED
            degraded = False
            try:
                async for envelope in stream:
                    try:
                        await self.handle_envelope(envelope)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        degraded = True
                        self.state = BotConnectionState.DEGRADED
                        break
            finally:
                if not degraded and self.state is not BotConnectionState.DISABLED:
                    self.state = BotConnectionState.STOPPED

        self._loop_task = track_task(_runner(), name="slack-socket-mode-loop")
        return self._loop_task

    async def stop(self) -> None:
        """Stop any running background envelope loop cleanly without leaking tasks."""
        task = self._loop_task
        self._loop_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.state = (
            BotConnectionState.STOPPED if self.config.enabled else BotConnectionState.DISABLED
        )


default_slack_bot = SlackSocketModeBot()

__all__ = [
    "BotApprovalAction",
    "BotApprovalCallback",
    "BotApprovalHandler",
    "BotConnectionState",
    "BotOutcomeStatus",
    "BotPairingEntry",
    "BotPairingMode",
    "BotRefusalReason",
    "BotTurnDispatcher",
    "BotTurnOutcome",
    "ChannelPlatform",
    "DEFAULT_MAX_INBOUND_CHARS",
    "DEFAULT_MAX_REPLAY_ENTRIES",
    "IncomingBotMessage",
    "MAX_APPROVAL_DIGEST_LEN",
    "MAX_REPLY_CHUNKS",
    "MIN_APPROVAL_DIGEST_PREFIX_LEN",
    "RecordingSlackTransport",
    "SLACK_MAX_CHUNK_CHARS",
    "SlackBotConfig",
    "SlackSocketModeBot",
    "SlackSocketTransport",
    "assert_safe_projection",
    "chunk_message",
    "contains_raw_secret_pattern",
    "default_slack_bot",
    "escape_slack_mrkdwn",
    "normalize_digest_hex",
    "parse_approval_action_token",
    "strip_vault_prefix",
    "validate_vault_ref",
]

"""Bidirectional Discord Gateway/REST bot adapter for Seraph (#1685 / S3a).

Mirrors the security, pairing, allowlist, replay-protection, and True Single
Chat dispatch discipline of Seraph's Telegram transport seam and Slack Socket
Mode adapter:
- Disabled by default (`enabled=False`); zero network I/O on import or in tests.
- Bot token referenced strictly via `vault://` or `vault:` (raw tokens rejected).
- Strict guild/DM + channel/thread pairing mode and operator user-ID allowlist
  (fail-closed).
- Handles Gateway `MESSAGE_CREATE` and `INTERACTION_CREATE` button approval
  callbacks (`approve:<approval_id>:<payload_digest_prefix>` / `deny:<approval_id>`)
  with strict guild vs DM actor extraction, constant-time >= 64-bit digest
  binding, and replay protection layered over durable CAS in ``BotApprovalHandler``.
- Bounded reply chunking (`<= 1,900` chars) and injectable transport Protocol.
"""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import AsyncIterator
from datetime import timezone
from enum import Enum
from typing import Any, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.integrations.slack_bot import (
    DEFAULT_MAX_INBOUND_CHARS,
    DEFAULT_MAX_REPLAY_ENTRIES,
    MAX_APPROVAL_DIGEST_LEN,
    MAX_REPLY_CHUNKS,
    MIN_APPROVAL_DIGEST_PREFIX_LEN,
    BotApprovalAction,
    BotApprovalCallback,
    BotApprovalHandler,
    BotConnectionState,
    BotOutcomeStatus,
    BotPairingEntry,
    BotPairingMode,
    BotRefusalReason,
    BotTurnDispatcher,
    BotTurnOutcome,
    ChannelPlatform,
    IncomingBotMessage,
    _APPROVAL_ID_RE,
    _SAFE_ID_RE,
    _BoundedReplayCache,
    assert_safe_projection,
    chunk_message,
    contains_raw_secret_pattern,
    normalize_digest_hex,
    parse_approval_action_token,
    strip_vault_prefix,
    validate_vault_ref,
)
from src.utils.background import track_task
from src.utils.clock import get_clock

DISCORD_MAX_CHUNK_CHARS: Final[int] = 1900


class DiscordGatewayOpCode(int, Enum):
    """Relevant Discord Gateway opcodes."""

    DISPATCH = 0
    HEARTBEAT = 1
    IDENTIFY = 2
    RECONNECT = 7
    INVALID_SESSION = 9
    HELLO = 10
    HEARTBEAT_ACK = 11


class DiscordInteractionType(int, Enum):
    """Discord interaction types."""

    PING = 1
    APPLICATION_COMMAND = 2
    MESSAGE_COMPONENT = 3


class DiscordComponentType(int, Enum):
    """Discord message component types."""

    ACTION_ROW = 1
    BUTTON = 2


class DiscordButtonStyle(int, Enum):
    """Discord button styles for approval cards."""

    PRIMARY = 1
    SECONDARY = 2
    SUCCESS = 3
    DANGER = 4


class DiscordInteractionCallbackType(int, Enum):
    """Discord interaction callback response types."""

    PONG = 1
    CHANNEL_MESSAGE_WITH_SOURCE = 4
    DEFERRED_UPDATE_MESSAGE = 6
    UPDATE_MESSAGE = 7


class DiscordBotTransport(Protocol):
    """Injectable Discord Gateway/REST effect seam."""

    async def send_channel_message(
        self,
        *,
        channel_id: str,
        content: str,
        reply_to_message_id: str | None = None,
        components: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]: ...

    async def respond_interaction(
        self,
        *,
        interaction_id: str,
        interaction_token: str,
        callback_type: DiscordInteractionCallbackType,
        content: str | None = None,
        ephemeral: bool = True,
    ) -> dict[str, Any]: ...

    async def send_heartbeat(self, *, sequence: int | None) -> None: ...


class RecordingDiscordTransport:
    """Offline deterministic Discord transport for tests and dry runs."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.interaction_responses: list[dict[str, Any]] = []
        self.heartbeats: list[int | None] = []

    async def send_channel_message(
        self,
        *,
        channel_id: str,
        content: str,
        reply_to_message_id: str | None = None,
        components: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "channel_id": channel_id,
            "content": content,
            "reply_to_message_id": reply_to_message_id,
            "components": components,
        }
        self.sent_messages.append(entry)
        return {"id": f"discord-msg-{len(self.sent_messages)}", "channel_id": channel_id}

    async def respond_interaction(
        self,
        *,
        interaction_id: str,
        interaction_token: str,
        callback_type: DiscordInteractionCallbackType,
        content: str | None = None,
        ephemeral: bool = True,
    ) -> dict[str, Any]:
        # Never persist the raw interaction token in telemetry records.
        entry: dict[str, Any] = {
            "interaction_id": interaction_id,
            "token_present": bool(interaction_token),
            "callback_type": callback_type.value,
            "content": content,
            "ephemeral": ephemeral,
        }
        self.interaction_responses.append(entry)
        return {"ok": True}

    async def send_heartbeat(self, *, sequence: int | None) -> None:
        self.heartbeats.append(sequence)


class DiscordBotConfig(BaseModel):
    """Configuration contract for Discord Gateway/REST bot (disabled by default)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    bot_token_ref: str = "vault://discord/bot_token"
    bot_user_id: str | None = Field(default=None, max_length=64)
    allowed_guild_ids: frozenset[str] = Field(default_factory=frozenset)
    allow_dms: bool = True
    allowed_user_ids: frozenset[str] = Field(default_factory=frozenset)
    paired_channels: dict[str, BotPairingEntry] = Field(default_factory=dict)
    single_chat_session_id: str = Field(default="operator-single-chat", min_length=1, max_length=128)
    max_chunk_chars: int = Field(default=DISCORD_MAX_CHUNK_CHARS, ge=100, le=DISCORD_MAX_CHUNK_CHARS)
    max_inbound_chars: int = Field(default=DEFAULT_MAX_INBOUND_CHARS, ge=1, le=32_000)
    max_replay_entries: int = Field(default=DEFAULT_MAX_REPLAY_ENTRIES, ge=16, le=16_384)

    @field_validator("bot_token_ref")
    @classmethod
    def _check_bot_token_ref(cls, value: str) -> str:
        return validate_vault_ref(value, field_name="bot_token_ref")

    @field_validator("bot_user_id")
    @classmethod
    def _check_bot_user_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or not _SAFE_ID_RE.fullmatch(cleaned):
            raise ValueError(f"invalid Discord bot_user_id: {value!r}")
        return cleaned

    @field_validator("allowed_user_ids", "allowed_guild_ids")
    @classmethod
    def _check_id_sets(cls, value: frozenset[str]) -> frozenset[str]:
        cleaned: set[str] = set()
        for item in value:
            norm = item.strip()
            if not norm or not _SAFE_ID_RE.fullmatch(norm):
                raise ValueError(f"invalid Discord allowlist id: {item!r}")
            cleaned.add(norm)
        return frozenset(cleaned)

    @model_validator(mode="after")
    def _check_config_invariants(self) -> DiscordBotConfig:
        if contains_raw_secret_pattern(
            [
                self.bot_user_id,
                self.single_chat_session_id,
                list(self.allowed_guild_ids),
                list(self.allowed_user_ids),
            ]
        ):
            raise ValueError("raw secret material is forbidden in DiscordBotConfig")
        for key, entry in self.paired_channels.items():
            if key != entry.channel_id:
                raise ValueError(f"paired_channels key {key!r} must match entry.channel_id {entry.channel_id!r}")
        return self

    def safe_projection(self) -> dict[str, Any]:
        """Return an operator-safe status projection containing zero raw secrets."""
        projection: dict[str, Any] = {
            "platform": ChannelPlatform.DISCORD.value,
            "enabled": self.enabled,
            "bot_token_ref": self.bot_token_ref,
            "bot_user_id": self.bot_user_id,
            "allow_dms": self.allow_dms,
            "allowed_guild_count": len(self.allowed_guild_ids),
            "allowed_user_count": len(self.allowed_user_ids),
            "paired_channel_count": len(self.paired_channels),
            "single_chat_session_id": self.single_chat_session_id,
            "max_chunk_chars": self.max_chunk_chars,
        }
        return assert_safe_projection(projection)


class DiscordGatewayBot:
    """Fail-closed bidirectional Discord Gateway/REST adapter."""

    def __init__(
        self,
        config: DiscordBotConfig | None = None,
        *,
        transport: DiscordBotTransport | None = None,
        turn_dispatcher: BotTurnDispatcher | None = None,
        approval_handler: BotApprovalHandler | None = None,
    ) -> None:
        self.config: DiscordBotConfig = config or DiscordBotConfig()
        self.transport: DiscordBotTransport = transport or RecordingDiscordTransport()
        self.turn_dispatcher: BotTurnDispatcher | None = turn_dispatcher
        self.approval_handler: BotApprovalHandler | None = approval_handler
        self.state: BotConnectionState = (
            BotConnectionState.DISCONNECTED if self.config.enabled else BotConnectionState.DISABLED
        )
        self.last_sequence: int | None = None
        self._resolved_bot_user_id: str | None = self.config.bot_user_id
        self._lock = asyncio.Lock()
        self._seen_events = _BoundedReplayCache(self.config.max_replay_entries)
        self._seen_interactions = _BoundedReplayCache(self.config.max_replay_entries)
        self._consumed_approvals = _BoundedReplayCache(self.config.max_replay_entries)
        self._loop_task: asyncio.Task[None] | None = None

    def status_projection(self) -> dict[str, Any]:
        """Return sanitized runtime and config projection (never raw secrets)."""
        projection = self.config.safe_projection()
        projection["connection_state"] = self.state.value
        projection["last_sequence"] = self.last_sequence
        return assert_safe_projection(projection)

    @staticmethod
    def build_approval_card_components(
        *,
        approval_id: str,
        payload_digest: str,
        digest_prefix_len: int = 16,
    ) -> list[dict[str, Any]]:
        """Build Discord ActionRow with digest-bound Approve and Deny buttons."""
        if not _APPROVAL_ID_RE.fullmatch(approval_id):
            raise ValueError("invalid approval_id")
        normalized_digest = normalize_digest_hex(payload_digest)
        if normalized_digest is None:
            raise ValueError("payload_digest must be a 64-character hex SHA-256 digest")
        prefix_len = max(MIN_APPROVAL_DIGEST_PREFIX_LEN, min(digest_prefix_len, MAX_APPROVAL_DIGEST_LEN))
        digest_prefix = normalized_digest[:prefix_len]
        approve_custom_id = f"approve:{approval_id}:{digest_prefix}"
        deny_custom_id = f"deny:{approval_id}"
        if len(approve_custom_id) > 100 or len(deny_custom_id) > 100:
            raise ValueError("Discord button custom_id exceeds 100-character limit")
        return [
            {
                "type": DiscordComponentType.ACTION_ROW.value,
                "components": [
                    {
                        "type": DiscordComponentType.BUTTON.value,
                        "style": DiscordButtonStyle.SUCCESS.value,
                        "label": "Approve",
                        "custom_id": approve_custom_id,
                    },
                    {
                        "type": DiscordComponentType.BUTTON.value,
                        "style": DiscordButtonStyle.DANGER.value,
                        "label": "Deny",
                        "custom_id": deny_custom_id,
                    },
                ],
            }
        ]

    def _effective_bot_user_id(self) -> str | None:
        return self._resolved_bot_user_id or self.config.bot_user_id

    def _authorize_sender_and_channel(
        self,
        *,
        sender_id: str,
        channel_id: str,
        guild_id: str | None,
    ) -> tuple[BotPairingEntry | None, BotRefusalReason | None]:
        if guild_id is not None:
            if guild_id not in self.config.allowed_guild_ids:
                return (None, BotRefusalReason.GUILD_NOT_ALLOWLISTED)
        elif not self.config.allow_dms:
            return (None, BotRefusalReason.CHANNEL_NOT_PAIRED)

        if not sender_id or sender_id not in self.config.allowed_user_ids:
            return (None, BotRefusalReason.SENDER_NOT_ALLOWLISTED)

        pairing = self.config.paired_channels.get(channel_id)
        if pairing is None:
            return (None, BotRefusalReason.CHANNEL_NOT_PAIRED)
        if not pairing.active:
            return (None, BotRefusalReason.PAIRING_REVOKED)
        if pairing.guild_id != guild_id:
            if guild_id is not None or pairing.guild_id is not None:
                return (None, BotRefusalReason.GUILD_NOT_ALLOWLISTED)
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

    async def handle_gateway_payload(self, payload: dict[str, Any]) -> BotTurnOutcome:
        """Process one Discord Gateway frame deterministically and fail-closed."""
        if not self.config.enabled:
            self.state = BotConnectionState.DISABLED
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.ADAPTER_DISABLED,
                detail="Discord bot adapter is disabled by default",
            )

        if not isinstance(payload, dict):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
            )

        seq = payload.get("s")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0:
            self.last_sequence = seq

        op = payload.get("op")
        if not isinstance(op, int) or isinstance(op, bool):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
            )

        if op == DiscordGatewayOpCode.HELLO.value:
            self.state = BotConnectionState.CONNECTED
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=True,
                detail="gateway_hello",
            )

        if op == DiscordGatewayOpCode.HEARTBEAT.value:
            await self.transport.send_heartbeat(sequence=self.last_sequence)
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=True,
                ack_sent=True,
                detail="gateway_heartbeat",
            )

        if op in {DiscordGatewayOpCode.RECONNECT.value, DiscordGatewayOpCode.INVALID_SESSION.value}:
            self.state = BotConnectionState.RECONNECTING
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=True,
                detail="gateway_reconnect",
            )

        if op != DiscordGatewayOpCode.DISPATCH.value:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.UNSUPPORTED_EVENT,
            )

        event_name = payload.get("t")
        data = payload.get("d")
        if not isinstance(event_name, str) or not isinstance(data, dict):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
            )

        if event_name == "READY":
            self.state = BotConnectionState.CONNECTED
            user_obj = data.get("user")
            user_id_raw = user_obj.get("id") if isinstance(user_obj, dict) else None
            if isinstance(user_id_raw, str) and user_id_raw.strip():
                self._resolved_bot_user_id = user_id_raw.strip()
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=True,
                detail="gateway_ready",
            )

        if event_name == "MESSAGE_CREATE":
            return await self._handle_message_create(data)

        if event_name == "INTERACTION_CREATE":
            return await self._handle_interaction_create(data)

        return BotTurnOutcome(
            platform=ChannelPlatform.DISCORD,
            status=BotOutcomeStatus.IGNORED,
            accepted=False,
            reason=BotRefusalReason.UNSUPPORTED_EVENT,
        )

    async def _handle_message_create(self, data: dict[str, Any]) -> BotTurnOutcome:
        author = data.get("author")
        if not isinstance(author, dict):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
            )

        sender_raw = author.get("id")
        sender_id = sender_raw.strip() if isinstance(sender_raw, str) else ""
        bot_uid = self._effective_bot_user_id()
        if (
            author.get("bot") is True
            or data.get("webhook_id") is not None
            or (bot_uid is not None and sender_id == bot_uid)
        ):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.BOT_SELF_MESSAGE,
            )

        channel_raw = data.get("channel_id")
        channel_id = channel_raw.strip() if isinstance(channel_raw, str) else ""
        guild_raw = data.get("guild_id")
        guild_id = guild_raw.strip() if isinstance(guild_raw, str) and guild_raw.strip() else None

        pairing, refusal = self._authorize_sender_and_channel(
            sender_id=sender_id,
            channel_id=channel_id,
            guild_id=guild_id,
        )
        if refusal is not None or pairing is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=refusal or BotRefusalReason.CHANNEL_NOT_PAIRED,
            )

        thread_raw = data.get("thread")
        thread_id_raw = thread_raw.get("id") if isinstance(thread_raw, dict) else None
        thread_id = thread_id_raw.strip() if isinstance(thread_id_raw, str) and thread_id_raw.strip() else None
        is_dm = guild_id is None
        if not self._pairing_mode_matches(pairing=pairing, is_dm=is_dm, thread_id=thread_id):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.CHANNEL_NOT_PAIRED,
            )

        raw_content = data.get("content")
        if not isinstance(raw_content, str):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.EMPTY_MESSAGE,
            )
        if len(raw_content) > self.config.max_inbound_chars:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.MESSAGE_TOO_LARGE,
            )
        content = raw_content.strip()
        if not content:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.EMPTY_MESSAGE,
            )

        msg_id_raw = data.get("id")
        message_id = msg_id_raw.strip() if isinstance(msg_id_raw, str) and msg_id_raw.strip() else ""
        if not message_id:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_PAYLOAD,
            )
        event_id = f"discord:{channel_id}:{message_id}"

        # Verify dispatcher presence BEFORE consuming the dedup slot.
        if self.turn_dispatcher is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.ERROR,
                accepted=False,
                reason=BotRefusalReason.TURN_DISPATCHER_MISSING,
                event_id=event_id,
            )

        async with self._lock:
            if not self._seen_events.record(event_id):
                return BotTurnOutcome(
                    platform=ChannelPlatform.DISCORD,
                    status=BotOutcomeStatus.DUPLICATE,
                    accepted=False,
                    reason=BotRefusalReason.DUPLICATE_EVENT,
                    event_id=event_id,
                )

        canonical_session_id = pairing.canonical_session_id or self.config.single_chat_session_id
        incoming = IncomingBotMessage(
            platform=ChannelPlatform.DISCORD,
            event_id=event_id,
            message_id=message_id,
            sender_id=sender_id,
            channel_id=channel_id,
            guild_id=guild_id,
            thread_id=thread_id,
            is_dm=is_dm,
            text=content,
            canonical_session_id=canonical_session_id,
            received_at=get_clock().now(timezone.utc),
            metadata={
                "discord_event_type": "MESSAGE_CREATE",
                "pairing_mode": pairing.mode.value,
            },
        )

        try:
            reply_text = await self.turn_dispatcher.dispatch_turn(incoming)
        except Exception:
            async with self._lock:
                self._seen_events.discard(event_id)
            raise

        chunks_sent = 0
        if isinstance(reply_text, str) and reply_text.strip():
            chunks = chunk_message(reply_text, max_chars=self.config.max_chunk_chars)
            for idx, chunk in enumerate(chunks):
                await self.transport.send_channel_message(
                    channel_id=channel_id,
                    content=chunk,
                    reply_to_message_id=message_id if idx == 0 else None,
                )
                chunks_sent += 1

        return BotTurnOutcome(
            platform=ChannelPlatform.DISCORD,
            status=BotOutcomeStatus.DISPATCHED,
            accepted=True,
            event_id=event_id,
            canonical_session_id=canonical_session_id,
            reply_chunks_sent=chunks_sent,
        )

    async def _handle_interaction_create(self, data: dict[str, Any]) -> BotTurnOutcome:
        interaction_type = data.get("type")
        if interaction_type != DiscordInteractionType.MESSAGE_COMPONENT.value:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.UNSUPPORTED_EVENT,
            )

        interaction_id_raw = data.get("id")
        interaction_token_raw = data.get("token")
        component_data = data.get("data")
        if (
            not isinstance(interaction_id_raw, str)
            or not interaction_id_raw.strip()
            or not isinstance(interaction_token_raw, str)
            or not interaction_token_raw.strip()
            or not isinstance(component_data, dict)
            or component_data.get("component_type") != DiscordComponentType.BUTTON.value
        ):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_APPROVAL_CALLBACK,
            )

        interaction_id = interaction_id_raw.strip()
        interaction_token = interaction_token_raw.strip()
        guild_raw = data.get("guild_id")
        guild_id = guild_raw.strip() if isinstance(guild_raw, str) and guild_raw.strip() else None

        # Strictly gate actor extraction on guild vs DM context (no cross-fallback).
        if guild_id is not None:
            member = data.get("member")
            user_obj = member.get("user") if isinstance(member, dict) else None
        else:
            user_obj = data.get("user")

        if not isinstance(user_obj, dict):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_APPROVAL_CALLBACK,
                event_id=interaction_id,
            )

        sender_raw = user_obj.get("id")
        sender_id = sender_raw.strip() if isinstance(sender_raw, str) else ""
        bot_uid = self._effective_bot_user_id()
        if user_obj.get("bot") is True or (bot_uid is not None and sender_id == bot_uid):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.IGNORED,
                accepted=False,
                reason=BotRefusalReason.BOT_SELF_MESSAGE,
            )

        channel_raw = data.get("channel_id")
        channel_id = channel_raw.strip() if isinstance(channel_raw, str) else ""

        pairing, refusal = self._authorize_sender_and_channel(
            sender_id=sender_id,
            channel_id=channel_id,
            guild_id=guild_id,
        )
        if refusal is not None or pairing is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=refusal or BotRefusalReason.SENDER_NOT_ALLOWLISTED,
                event_id=interaction_id,
            )

        custom_id_raw = component_data.get("custom_id")
        if not isinstance(custom_id_raw, str):
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_APPROVAL_CALLBACK,
                event_id=interaction_id,
            )

        parsed = parse_approval_action_token(custom_id_raw)
        if parsed is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.REFUSED,
                accepted=False,
                reason=BotRefusalReason.INVALID_APPROVAL_CALLBACK,
                event_id=interaction_id,
            )
        action, approval_id, digest_prefix = parsed

        message_obj = data.get("message")
        message_id_raw = message_obj.get("id") if isinstance(message_obj, dict) else None
        message_id = message_id_raw.strip() if isinstance(message_id_raw, str) and message_id_raw.strip() else None

        callback = BotApprovalCallback(
            platform=ChannelPlatform.DISCORD,
            interaction_id=interaction_id,
            sender_id=sender_id,
            channel_id=channel_id,
            guild_id=guild_id,
            message_id=message_id,
            action=action,
            approval_id=approval_id,
            payload_digest_prefix=digest_prefix,
            callback_token=custom_id_raw.strip(),
            received_at=get_clock().now(timezone.utc),
        )

        if self.approval_handler is None:
            return BotTurnOutcome(
                platform=ChannelPlatform.DISCORD,
                status=BotOutcomeStatus.ERROR,
                accepted=False,
                reason=BotRefusalReason.APPROVAL_HANDLER_MISSING,
                event_id=callback.interaction_id,
                approval_id=approval_id,
                approval_action=action,
            )

        async with self._lock:
            if self._seen_interactions.contains(callback.interaction_id) or self._consumed_approvals.contains(
                approval_id
            ):
                return BotTurnOutcome(
                    platform=ChannelPlatform.DISCORD,
                    status=BotOutcomeStatus.REFUSED,
                    accepted=False,
                    reason=BotRefusalReason.APPROVAL_REPLAYED,
                    event_id=callback.interaction_id,
                    approval_id=approval_id,
                    approval_action=action,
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
                        platform=ChannelPlatform.DISCORD,
                        status=BotOutcomeStatus.REFUSED,
                        accepted=False,
                        reason=BotRefusalReason.APPROVAL_DIGEST_MISMATCH,
                        event_id=callback.interaction_id,
                        approval_id=approval_id,
                        approval_action=action,
                    )
            else:
                if expected_digest is None:
                    return BotTurnOutcome(
                        platform=ChannelPlatform.DISCORD,
                        status=BotOutcomeStatus.REFUSED,
                        accepted=False,
                        reason=BotRefusalReason.APPROVAL_DIGEST_MISMATCH,
                        event_id=callback.interaction_id,
                        approval_id=approval_id,
                        approval_action=action,
                    )
                if callback.payload_digest_prefix is not None and not hmac.compare_digest(
                    expected_digest[: len(callback.payload_digest_prefix)],
                    callback.payload_digest_prefix,
                ):
                    return BotTurnOutcome(
                        platform=ChannelPlatform.DISCORD,
                        status=BotOutcomeStatus.REFUSED,
                        accepted=False,
                        reason=BotRefusalReason.APPROVAL_DIGEST_MISMATCH,
                        event_id=callback.interaction_id,
                        approval_id=approval_id,
                        approval_action=action,
                    )

            resolved = await self.approval_handler.resolve_approval(
                approval_id=approval_id,
                action=action,
                actor_id=sender_id,
                platform=ChannelPlatform.DISCORD,
                channel_id=channel_id,
                payload_digest=expected_digest,
            )
            if not resolved:
                return BotTurnOutcome(
                    platform=ChannelPlatform.DISCORD,
                    status=BotOutcomeStatus.ERROR,
                    accepted=False,
                    reason=BotRefusalReason.TRANSPORT_ERROR,
                    event_id=callback.interaction_id,
                    approval_id=approval_id,
                    approval_action=action,
                )
            self._seen_interactions.record(callback.interaction_id, action.value)
            self._consumed_approvals.record(approval_id, action.value)

        decision_word = "approved" if action is BotApprovalAction.APPROVE else "denied"
        await self.transport.respond_interaction(
            interaction_id=interaction_id,
            interaction_token=interaction_token,
            callback_type=DiscordInteractionCallbackType.CHANNEL_MESSAGE_WITH_SOURCE,
            content=f"Approval `{approval_id}` {decision_word} by `{sender_id}`.",
            ephemeral=True,
        )
        return BotTurnOutcome(
            platform=ChannelPlatform.DISCORD,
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
            ack_sent=True,
        )

    def start_gateway_loop(self, stream: AsyncIterator[dict[str, Any]]) -> asyncio.Task[None]:
        """Consume an injected async stream of Discord Gateway frames via `track_task`."""
        if not self.config.enabled:
            raise RuntimeError("Cannot start Discord gateway loop while adapter is disabled")
        if self._loop_task is not None and not self._loop_task.done():
            return self._loop_task

        async def _runner() -> None:
            self.state = BotConnectionState.CONNECTED
            degraded = False
            try:
                async for frame in stream:
                    try:
                        await self.handle_gateway_payload(frame)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        degraded = True
                        self.state = BotConnectionState.DEGRADED
                        break
            finally:
                if not degraded and self.state is not BotConnectionState.DISABLED:
                    self.state = BotConnectionState.STOPPED

        self._loop_task = track_task(_runner(), name="discord-gateway-loop")
        return self._loop_task

    async def stop(self) -> None:
        """Stop any running background gateway loop cleanly without leaking tasks."""
        task = self._loop_task
        self._loop_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.state = (
            BotConnectionState.STOPPED if self.config.enabled else BotConnectionState.DISABLED
        )


default_discord_bot = DiscordGatewayBot()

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
    "DISCORD_MAX_CHUNK_CHARS",
    "DiscordBotConfig",
    "DiscordBotTransport",
    "DiscordButtonStyle",
    "DiscordComponentType",
    "DiscordGatewayBot",
    "DiscordGatewayOpCode",
    "DiscordInteractionCallbackType",
    "DiscordInteractionType",
    "IncomingBotMessage",
    "MAX_APPROVAL_DIGEST_LEN",
    "MAX_REPLY_CHUNKS",
    "MIN_APPROVAL_DIGEST_PREFIX_LEN",
    "RecordingDiscordTransport",
    "assert_safe_projection",
    "chunk_message",
    "contains_raw_secret_pattern",
    "default_discord_bot",
    "normalize_digest_hex",
    "parse_approval_action_token",
    "strip_vault_prefix",
    "validate_vault_ref",
]

"""Deterministic offline tests for Slack Socket Mode and Discord bot adapters (#1685 / S3a)."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from pydantic import ValidationError

from src.integrations.discord_bot import (
    DISCORD_MAX_CHUNK_CHARS,
    DiscordBotConfig,
    DiscordComponentType,
    DiscordGatewayBot,
    DiscordGatewayOpCode,
    DiscordInteractionCallbackType,
    DiscordInteractionType,
    RecordingDiscordTransport,
    default_discord_bot,
)
from src.integrations.slack_bot import (
    MAX_REPLY_CHUNKS,
    MIN_APPROVAL_DIGEST_PREFIX_LEN,
    SLACK_MAX_CHUNK_CHARS,
    BotApprovalAction,
    BotConnectionState,
    BotOutcomeStatus,
    BotPairingEntry,
    BotPairingMode,
    BotRefusalReason,
    ChannelPlatform,
    IncomingBotMessage,
    RecordingSlackTransport,
    SlackBotConfig,
    SlackSocketModeBot,
    assert_safe_projection,
    chunk_message,
    default_slack_bot,
    escape_slack_mrkdwn,
    parse_approval_action_token,
    strip_vault_prefix,
    validate_vault_ref,
)


class RecordingTurnDispatcher:
    """Offline single-chat turn dispatcher for deterministic tests."""

    def __init__(
        self,
        reply_text: str = "Acknowledged from Seraph single chat.",
        *,
        fail_once: bool = False,
    ) -> None:
        self.reply_text = reply_text
        self.fail_once = fail_once
        self.messages: list[IncomingBotMessage] = []

    async def dispatch_turn(self, message: IncomingBotMessage) -> str | None:
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("transient_dispatch_failure")
        self.messages.append(message)
        return self.reply_text


class RecordingApprovalHandler:
    """Offline approval digest + atomic single-use CAS resolution seam for tests."""

    def __init__(
        self,
        digests: dict[str, str],
        *,
        resolve_result: bool = True,
        yield_in_resolve: bool = False,
    ) -> None:
        self.digests = dict(digests)
        self.resolve_result = resolve_result
        self.yield_in_resolve = yield_in_resolve
        self.consumed: set[str] = set()
        self.digest_lookups: list[str] = []
        self.resolutions: list[dict[str, Any]] = []

    async def expected_payload_digest(self, approval_id: str) -> str | None:
        self.digest_lookups.append(approval_id)
        return self.digests.get(approval_id)

    async def resolve_approval(
        self,
        *,
        approval_id: str,
        action: BotApprovalAction,
        actor_id: str,
        platform: ChannelPlatform,
        channel_id: str,
        payload_digest: str | None,
    ) -> bool:
        if self.yield_in_resolve:
            await asyncio.sleep(0)
        if not self.resolve_result or approval_id in self.consumed:
            return False
        self.consumed.add(approval_id)
        self.resolutions.append(
            {
                "approval_id": approval_id,
                "action": action,
                "actor_id": actor_id,
                "platform": platform,
                "channel_id": channel_id,
                "payload_digest": payload_digest,
            }
        )
        return True


def _sample_digest(seed: str = "payload-1") -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _enabled_slack_bot(
    *,
    reply_text: str = "Slack reply ok.",
    digests: dict[str, str] | None = None,
    pairing_active: bool = True,
    single_chat_session_id: str = "single-chat-main",
    resolve_result: bool = True,
    yield_in_resolve: bool = False,
) -> tuple[SlackSocketModeBot, RecordingSlackTransport, RecordingTurnDispatcher, RecordingApprovalHandler]:
    transport = RecordingSlackTransport()
    dispatcher = RecordingTurnDispatcher(reply_text=reply_text)
    approvals = RecordingApprovalHandler(
        digests or {"appr-1": _sample_digest("appr-1")},
        resolve_result=resolve_result,
        yield_in_resolve=yield_in_resolve,
    )
    config = SlackBotConfig(
        enabled=True,
        bot_token_ref="vault://slack/bot_token",
        app_token_ref="vault:slack.app_token",
        bot_user_id="U_BOT",
        workspace_team_id="T_SERAPH",
        allowed_user_ids=frozenset({"U_OPERATOR"}),
        paired_channels={
            "D_PAIR_1": BotPairingEntry(
                channel_id="D_PAIR_1",
                allowed_user_ids=frozenset({"U_OPERATOR"}),
                guild_id="T_SERAPH",
                mode=BotPairingMode.DM,
                canonical_session_id=None,  # Inherits config.single_chat_session_id
                active=pairing_active,
            ),
            "C_PAIR_2": BotPairingEntry(
                channel_id="C_PAIR_2",
                allowed_user_ids=frozenset({"U_OPERATOR"}),
                guild_id="T_SERAPH",
                mode=BotPairingMode.CHANNEL,
                canonical_session_id=None,
                active=pairing_active,
            ),
            "C_THREAD_3": BotPairingEntry(
                channel_id="C_THREAD_3",
                allowed_user_ids=frozenset({"U_OPERATOR"}),
                guild_id="T_SERAPH",
                mode=BotPairingMode.THREAD,
                canonical_session_id=None,
                active=pairing_active,
            ),
        },
        single_chat_session_id=single_chat_session_id,
    )
    bot = SlackSocketModeBot(
        config=config,
        transport=transport,
        turn_dispatcher=dispatcher,
        approval_handler=approvals,
    )
    return bot, transport, dispatcher, approvals


def _enabled_discord_bot(
    *,
    reply_text: str = "Discord reply ok.",
    digests: dict[str, str] | None = None,
    pairing_active: bool = True,
    allow_dms: bool = True,
    single_chat_session_id: str = "single-chat-main",
    resolve_result: bool = True,
    yield_in_resolve: bool = False,
) -> tuple[DiscordGatewayBot, RecordingDiscordTransport, RecordingTurnDispatcher, RecordingApprovalHandler]:
    transport = RecordingDiscordTransport()
    dispatcher = RecordingTurnDispatcher(reply_text=reply_text)
    approvals = RecordingApprovalHandler(
        digests or {"appr-d1": _sample_digest("appr-d1")},
        resolve_result=resolve_result,
        yield_in_resolve=yield_in_resolve,
    )
    config = DiscordBotConfig(
        enabled=True,
        bot_token_ref="vault://discord/bot_token",
        bot_user_id="999000111",
        allowed_guild_ids=frozenset({"G_ALLOWED"}),
        allow_dms=allow_dms,
        allowed_user_ids=frozenset({"U_OP_DISCORD"}),
        paired_channels={
            "CH_GUILD_1": BotPairingEntry(
                channel_id="CH_GUILD_1",
                allowed_user_ids=frozenset({"U_OP_DISCORD"}),
                guild_id="G_ALLOWED",
                mode=BotPairingMode.CHANNEL,
                canonical_session_id=None,  # Inherits config.single_chat_session_id
                active=pairing_active,
            ),
            "CH_DM_1": BotPairingEntry(
                channel_id="CH_DM_1",
                allowed_user_ids=frozenset({"U_OP_DISCORD"}),
                guild_id=None,
                mode=BotPairingMode.DM,
                canonical_session_id=None,
                active=pairing_active,
            ),
        },
        single_chat_session_id=single_chat_session_id,
    )
    bot = DiscordGatewayBot(
        config=config,
        transport=transport,
        turn_dispatcher=dispatcher,
        approval_handler=approvals,
    )
    return bot, transport, dispatcher, approvals


# ── Shared Contracts, Defaults, Vault Refs & Chunking ─────────────────────


async def test_bots_are_disabled_by_default_and_fail_closed_with_zero_side_effects() -> None:
    assert default_slack_bot.config.enabled is False
    assert default_slack_bot.state is BotConnectionState.DISABLED
    assert default_discord_bot.config.enabled is False
    assert default_discord_bot.state is BotConnectionState.DISABLED

    slack_transport = RecordingSlackTransport()
    slack_dispatcher = RecordingTurnDispatcher()
    slack_approvals = RecordingApprovalHandler({"appr-1": _sample_digest("appr-1")})
    slack_bot = SlackSocketModeBot(
        transport=slack_transport,
        turn_dispatcher=slack_dispatcher,
        approval_handler=slack_approvals,
    )
    outcome = await slack_bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-disabled",
            "payload": {"event": {"type": "message", "user": "U1", "channel": "D1", "text": "hello", "ts": "1.1"}},
        }
    )
    assert outcome.status is BotOutcomeStatus.REFUSED
    assert outcome.reason is BotRefusalReason.ADAPTER_DISABLED
    assert outcome.accepted is False
    assert outcome.ack_sent is False
    assert slack_transport.acks == []
    assert slack_transport.posted_messages == []
    assert slack_dispatcher.messages == []
    assert slack_approvals.resolutions == []

    discord_transport = RecordingDiscordTransport()
    discord_dispatcher = RecordingTurnDispatcher()
    discord_bot = DiscordGatewayBot(transport=discord_transport, turn_dispatcher=discord_dispatcher)
    d_outcome = await discord_bot.handle_gateway_payload(
        {
            "op": DiscordGatewayOpCode.DISPATCH.value,
            "t": "MESSAGE_CREATE",
            "d": {"id": "m1", "channel_id": "c1", "author": {"id": "u1"}, "content": "hi"},
        }
    )
    assert d_outcome.status is BotOutcomeStatus.REFUSED
    assert d_outcome.reason is BotRefusalReason.ADAPTER_DISABLED
    assert discord_transport.sent_messages == []
    assert discord_dispatcher.messages == []


def test_vault_refs_and_config_validators_reject_raw_secrets_and_missing_slack_workspace() -> None:
    assert validate_vault_ref("vault://slack/bot_token") == "vault://slack/bot_token"
    assert validate_vault_ref("vault:discord.bot.token") == "vault:discord.bot.token"
    assert strip_vault_prefix("vault://slack/bot_token") == "slack/bot_token"
    assert strip_vault_prefix("vault:discord.bot.token") == "discord.bot.token"

    for bad_slack_ref in (
        "xoxb-1234567890-abcdefghijkl",
        "xoxe-1-1234567890-abcdefgh",
        "xapp-1-A0123456789-abcdefgh",
        "sk-proj-1234567890abcdef",
        "ghp_1234567890abcdefghij",
        "github_pat_1234567890abcdef",
        "plain-token",
        "vault://../escape",
        "vault://has space",
        "",
    ):
        with pytest.raises(ValidationError):
            SlackBotConfig(bot_token_ref=bad_slack_ref)
        with pytest.raises(ValidationError):
            SlackBotConfig(app_token_ref=bad_slack_ref)

    for bad_discord_ref in (
        "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA.AbCdEf.1234567890abcdef123456",
        "Bot secret-token-value-123456",
        "sk-1234567890abcdefghij",
        "raw-discord-token",
        "vault://",
    ):
        with pytest.raises(ValidationError):
            DiscordBotConfig(bot_token_ref=bad_discord_ref)

    # Raw secrets rejected even in non-credential config fields
    with pytest.raises(ValidationError):
        SlackBotConfig(single_chat_session_id="sk-proj-secret1234567890")
    with pytest.raises(ValidationError):
        DiscordBotConfig(single_chat_session_id="ghp_secret123456789012")
    with pytest.raises(ValidationError):
        BotPairingEntry(channel_id="D1", allowed_user_ids=frozenset({"xoxe-1234567890"}))

    # Enabled SlackBotConfig MUST require workspace_team_id or per-channel guild_id
    with pytest.raises(ValidationError):
        SlackBotConfig(enabled=True, allowed_user_ids=frozenset({"U1"}))
    with pytest.raises(ValidationError):
        SlackBotConfig(
            enabled=True,
            allowed_user_ids=frozenset({"U1"}),
            paired_channels={
                "D1": BotPairingEntry(channel_id="D1", allowed_user_ids=frozenset({"U1"}), guild_id=None)
            },
        )

    # Safe projections succeed for valid vault configs and reject leaked raw secrets
    slack_proj = SlackBotConfig().safe_projection()
    assert slack_proj["bot_token_ref"] == "vault://slack/bot_token"
    assert slack_proj["enabled"] is False
    discord_proj = DiscordBotConfig().safe_projection()
    assert discord_proj["bot_token_ref"] == "vault://discord/bot_token"

    for leaked in (
        "xoxb-1234567890-secretsecret",
        "xoxe-1234567890-secretsecret",
        "sk-1234567890abcdef",
        "ghp_1234567890abcdef",
        "Bearer secret_token_1234567890",
    ):
        with pytest.raises(ValueError):
            assert_safe_projection({"leaked": leaked})


def test_approval_action_token_parser_requires_16_hex_chars_and_forbids_colons_in_id() -> None:
    assert MIN_APPROVAL_DIGEST_PREFIX_LEN == 16
    digest = _sample_digest("strict-check")
    parsed_approve = parse_approval_action_token(f"approve:appr-123:{digest[:16]}")
    assert parsed_approve == (BotApprovalAction.APPROVE, "appr-123", digest[:16])

    parsed_deny = parse_approval_action_token("deny:appr-123")
    assert parsed_deny == (BotApprovalAction.DENY, "appr-123", None)

    parsed_deny_with_digest = parse_approval_action_token(f"deny:appr-123:{digest[:16]}")
    assert parsed_deny_with_digest == (BotApprovalAction.DENY, "appr-123", digest[:16])

    for bad in (
        "approve:appr-123",  # missing digest prefix
        f"approve:appr-123:{digest[:15]}",  # < 16 hex chars (below 64-bit minimum)
        f"approve:appr-123:{digest[:8]}",  # old 8-char prefix rejected
        "approve:appr:with:colon:0123456789abcdef",  # colons forbidden in approval_id
        "deny:appr:with:colon",  # colons forbidden in approval_id
        "approve:appr-123:ZZZZZZZZZZZZZZZZ",  # non-hex
        "approve::0123456789abcdef",  # empty id
        "deny:",  # empty id
        f"execute:appr-123:{digest[:16]}",  # unsupported action
        f"approve:appr-123:{digest[:16]} trailing",  # whitespace
    ):
        assert parse_approval_action_token(bad) is None


def test_chunk_message_bounds_slack_and_discord_limits() -> None:
    long_text = "\n\n".join(f"Paragraph {i}: " + ("word " * 120) for i in range(25))

    slack_chunks = chunk_message(long_text, max_chars=SLACK_MAX_CHUNK_CHARS)
    assert len(slack_chunks) > 1
    assert all(1 <= len(chunk) <= SLACK_MAX_CHUNK_CHARS for chunk in slack_chunks)

    discord_chunks = chunk_message(long_text, max_chars=DISCORD_MAX_CHUNK_CHARS)
    assert len(discord_chunks) > len(slack_chunks)
    assert all(1 <= len(chunk) <= DISCORD_MAX_CHUNK_CHARS for chunk in discord_chunks)

    unbroken = "A" * (DISCORD_MAX_CHUNK_CHARS * (MAX_REPLY_CHUNKS + 5))
    capped = chunk_message(unbroken, max_chars=DISCORD_MAX_CHUNK_CHARS)
    assert len(capped) == MAX_REPLY_CHUNKS
    assert all(len(chunk) <= DISCORD_MAX_CHUNK_CHARS for chunk in capped)
    assert capped[-1].endswith("...[truncated]")


# ── Slack Socket Mode Tests ───────────────────────────────────────────────


async def test_slack_socket_mode_lifecycle_ack_inheritance_and_message_dispatch() -> None:
    long_reply = "S" * (SLACK_MAX_CHUNK_CHARS * 2 + 250)
    bot, transport, dispatcher, _ = _enabled_slack_bot(
        reply_text=long_reply,
        single_chat_session_id="custom-operator-session",
    )

    hello = await bot.handle_envelope({"type": "hello", "envelope_id": "env-hello"})
    assert hello.accepted is True
    assert hello.ack_sent is True
    assert bot.state is BotConnectionState.CONNECTED

    msg_env = {
        "type": "events_api",
        "envelope_id": "env-msg-1",
        "payload": {
            "event_id": "Ev001",
            "team_id": "T_SERAPH",
            "event": {
                "type": "message",
                "user": "U_OPERATOR",
                "channel": "D_PAIR_1",
                "channel_type": "im",
                "text": "Status update on S3a?",
                "ts": "1700000001.000100",
            },
        },
    }
    outcome = await bot.handle_envelope(msg_env)
    assert outcome.status is BotOutcomeStatus.DISPATCHED
    assert outcome.accepted is True
    assert outcome.ack_sent is True
    # Pairing entry had canonical_session_id=None -> inherits config.single_chat_session_id
    assert outcome.canonical_session_id == "custom-operator-session"
    assert outcome.reply_chunks_sent == 3
    assert len(dispatcher.messages) == 1
    assert dispatcher.messages[0].platform is ChannelPlatform.SLACK
    assert dispatcher.messages[0].canonical_session_id == "custom-operator-session"
    assert dispatcher.messages[0].event_id == "T_SERAPH:Ev001"
    assert dispatcher.messages[0].is_dm is True
    assert len(transport.posted_messages) == 3
    assert all(len(msg["text"]) <= SLACK_MAX_CHUNK_CHARS for msg in transport.posted_messages)
    assert [a["envelope_id"] for a in transport.acks] == ["env-hello", "env-msg-1"]

    # Duplicate event_id is ignored without re-dispatching
    dup = await bot.handle_envelope({**msg_env, "envelope_id": "env-msg-dup"})
    assert dup.status is BotOutcomeStatus.DUPLICATE
    assert dup.reason is BotRefusalReason.DUPLICATE_EVENT
    assert dup.ack_sent is True
    assert len(dispatcher.messages) == 1

    # Disconnect frame transitions state to RECONNECTING
    disc = await bot.handle_envelope({"type": "disconnect", "envelope_id": "env-disc"})
    assert disc.accepted is True
    assert bot.state is BotConnectionState.RECONNECTING


async def test_slack_ignores_self_retries_enforces_modes_length_and_dedup_safety() -> None:
    bot, transport, dispatcher, _ = _enabled_slack_bot()

    # Bot self-messages (bot_id, subtype, or matching bot_user_id)
    for idx, event in enumerate(
        [
            {"type": "message", "bot_id": "B123", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "echo", "ts": "1.0"},
            {"type": "message", "subtype": "bot_message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "echo", "ts": "2.0"},
            {"type": "message", "user": "U_BOT", "channel": "D_PAIR_1", "text": "self", "ts": "3.0"},
        ]
    ):
        res = await bot.handle_envelope(
            {"type": "events_api", "envelope_id": f"env-self-{idx}", "payload": {"team_id": "T_SERAPH", "event": event}}
        )
        assert res.status is BotOutcomeStatus.IGNORED
        assert res.reason is BotRefusalReason.BOT_SELF_MESSAGE

    # Socket Mode retry ignored
    retry_res = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-retry",
            "retry_attempt": 1,
            "retry_reason": "timeout",
            "payload": {
                "team_id": "T_SERAPH",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "hi", "ts": "4.1"},
            },
        }
    )
    assert retry_res.status is BotOutcomeStatus.IGNORED
    assert retry_res.reason is BotRefusalReason.RETRY_IGNORED

    # Missing team_id fails closed with WORKSPACE_MISMATCH
    missing_team = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-no-team",
            "payload": {
                "event_id": "EvNoTeam",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "hi", "ts": "4.5"},
            },
        }
    )
    assert missing_team.status is BotOutcomeStatus.REFUSED
    assert missing_team.reason is BotRefusalReason.WORKSPACE_MISMATCH

    # Missing both payload.event_id and event.ts fails closed (never falls back to envelope_id)
    missing_ids = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-no-ts",
            "payload": {
                "team_id": "T_SERAPH",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "hi"},
            },
        }
    )
    assert missing_ids.status is BotOutcomeStatus.REFUSED
    assert missing_ids.reason is BotRefusalReason.INVALID_PAYLOAD

    # Pairing mode enforcement: THREAD pairing rejects non-thread message; DM pairing rejects channel msg
    non_thread_on_thread_mode = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-thread-mismatch",
            "payload": {
                "team_id": "T_SERAPH",
                "event_id": "EvThreadMiss",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "C_THREAD_3", "text": "top-level", "ts": "4.8"},
            },
        }
    )
    assert non_thread_on_thread_mode.status is BotOutcomeStatus.REFUSED
    assert non_thread_on_thread_mode.reason is BotRefusalReason.CHANNEL_NOT_PAIRED

    # Raw inbound length checked BEFORE .strip()
    padded_oversized = (" " * (bot.config.max_inbound_chars + 10)) + "x"
    too_big = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-too-big",
            "payload": {
                "team_id": "T_SERAPH",
                "event_id": "EvTooBig",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": padded_oversized, "ts": "4.9"},
            },
        }
    )
    assert too_big.status is BotOutcomeStatus.REFUSED
    assert too_big.reason is BotRefusalReason.MESSAGE_TOO_LARGE

    # Unauthorized user / unpaired channel / wrong workspace
    unauth_user = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-unauth-user",
            "payload": {
                "team_id": "T_SERAPH",
                "event": {"type": "message", "user": "U_INTRUDER", "channel": "D_PAIR_1", "text": "run shell", "ts": "5.1"},
            },
        }
    )
    assert unauth_user.status is BotOutcomeStatus.REFUSED
    assert unauth_user.reason is BotRefusalReason.SENDER_NOT_ALLOWLISTED

    unpaired_ch = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-unpaired-ch",
            "payload": {
                "team_id": "T_SERAPH",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "C_RANDOM", "text": "hi", "ts": "6.1"},
            },
        }
    )
    assert unpaired_ch.status is BotOutcomeStatus.REFUSED
    assert unpaired_ch.reason is BotRefusalReason.CHANNEL_NOT_PAIRED

    wrong_team = await bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-wrong-team",
            "payload": {
                "team_id": "T_OTHER",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "hi", "ts": "7.1"},
            },
        }
    )
    assert wrong_team.status is BotOutcomeStatus.REFUSED
    assert wrong_team.reason is BotRefusalReason.WORKSPACE_MISMATCH

    assert dispatcher.messages == []
    assert transport.posted_messages == []

    # Dispatcher missing does NOT consume dedup slot; transient exception discards dedup slot
    bot.turn_dispatcher = None
    event_retryable = {
        "type": "events_api",
        "envelope_id": "env-missing-disp",
        "payload": {
            "team_id": "T_SERAPH",
            "event_id": "EvRetryable",
            "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "retry me", "ts": "9.1"},
        },
    }
    err_missing = await bot.handle_envelope(event_retryable)
    assert err_missing.status is BotOutcomeStatus.ERROR
    assert err_missing.reason is BotRefusalReason.TURN_DISPATCHER_MISSING

    flaky_dispatcher = RecordingTurnDispatcher(fail_once=True)
    bot.turn_dispatcher = flaky_dispatcher
    with pytest.raises(RuntimeError, match="transient_dispatch_failure"):
        await bot.handle_envelope(event_retryable)

    # Same event succeeds on retry after transient failure because dedup slot was discarded
    ok_after_retry = await bot.handle_envelope(event_retryable)
    assert ok_after_retry.status is BotOutcomeStatus.DISPATCHED
    assert len(flaky_dispatcher.messages) == 1

    # Revoked pairing fails closed
    revoked_bot, _, revoked_dispatcher, _ = _enabled_slack_bot(pairing_active=False)
    revoked_res = await revoked_bot.handle_envelope(
        {
            "type": "events_api",
            "envelope_id": "env-revoked",
            "payload": {
                "team_id": "T_SERAPH",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "hi", "ts": "8.1"},
            },
        }
    )
    assert revoked_res.status is BotOutcomeStatus.REFUSED
    assert revoked_res.reason is BotRefusalReason.PAIRING_REVOKED
    assert revoked_dispatcher.messages == []


async def test_slack_interactive_approval_card_hardening_concurrency_and_failure() -> None:
    digest_1 = _sample_digest("approve-payload-1")
    digest_2 = _sample_digest("deny-payload-2")
    digest_3 = _sample_digest("concurrent-payload-3")
    bot, transport, _, approvals = _enabled_slack_bot(
        digests={"appr-1": digest_1, "appr-2": digest_2, "appr-3": digest_3},
        yield_in_resolve=True,
    )

    # Escapes &, <, > in Slack mrkdwn summary
    assert escape_slack_mrkdwn("A & <B> > C") == "A &amp; &lt;B&gt; &gt; C"
    blocks = SlackSocketModeBot.build_approval_card_blocks(
        approval_id="appr-1",
        summary="Send <http://evil|link> & summary",
        payload_digest=digest_1,
    )
    assert "&lt;http://evil|link&gt; &amp; summary" in blocks[0]["text"]["text"]
    approve_value = blocks[1]["elements"][0]["value"]
    deny_value = blocks[1]["elements"][1]["value"]
    assert approve_value == f"approve:appr-1:{digest_1[:16]}"
    assert deny_value == "deny:appr-1"

    def _interactive_env(
        *,
        envelope_id: str,
        user_id: str,
        channel_id: str,
        value: str,
        user_extra: dict[str, Any] | None = None,
        actions_override: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        user_payload: dict[str, Any] = {"id": user_id}
        if user_extra:
            user_payload.update(user_extra)
        actions = actions_override if actions_override is not None else [
            {"type": "button", "action_id": "seraph_approve", "value": value}
        ]
        return {
            "type": "interactive",
            "envelope_id": envelope_id,
            "payload": {
                "type": "block_actions",
                "team": {"id": "T_SERAPH"},
                "user": user_payload,
                "channel": {"id": channel_id},
                "container": {"message_ts": "1700000010.000100"},
                "actions": actions,
            },
        }

    # Bot/app user interactive callbacks ignored
    for extra in ({"is_bot": True}, {"is_app_user": True}):
        ignored = await bot.handle_envelope(
            _interactive_env(
                envelope_id="env-int-bot",
                user_id="U_OPERATOR",
                channel_id="D_PAIR_1",
                value=approve_value,
                user_extra=extra,
            )
        )
        assert ignored.status is BotOutcomeStatus.IGNORED
        assert ignored.reason is BotRefusalReason.BOT_SELF_MESSAGE

    # Non-button action or multiple actions fail closed
    non_btn = await bot.handle_envelope(
        _interactive_env(
            envelope_id="env-non-btn",
            user_id="U_OPERATOR",
            channel_id="D_PAIR_1",
            value=approve_value,
            actions_override=[{"type": "static_select", "value": approve_value}],
        )
    )
    assert non_btn.status is BotOutcomeStatus.REFUSED
    assert non_btn.reason is BotRefusalReason.INVALID_APPROVAL_CALLBACK

    multi_act = await bot.handle_envelope(
        _interactive_env(
            envelope_id="env-multi-act",
            user_id="U_OPERATOR",
            channel_id="D_PAIR_1",
            value=approve_value,
            actions_override=[
                {"type": "button", "value": approve_value},
                {"type": "button", "value": deny_value},
            ],
        )
    )
    assert multi_act.status is BotOutcomeStatus.REFUSED
    assert multi_act.reason is BotRefusalReason.INVALID_APPROVAL_CALLBACK

    # Unauthorized sender fails closed before touching approval handler
    unauth = await bot.handle_envelope(
        _interactive_env(
            envelope_id="env-int-unauth",
            user_id="U_INTRUDER",
            channel_id="D_PAIR_1",
            value=approve_value,
        )
    )
    assert unauth.status is BotOutcomeStatus.REFUSED
    assert unauth.reason is BotRefusalReason.SENDER_NOT_ALLOWLISTED
    assert approvals.digest_lookups == []

    # Tampered digest on approve AND deny:<id>:<bad-digest> fail closed
    tampered = await bot.handle_envelope(
        _interactive_env(
            envelope_id="env-int-bad-digest",
            user_id="U_OPERATOR",
            channel_id="D_PAIR_1",
            value="approve:appr-1:00000000deadbeef",
        )
    )
    assert tampered.status is BotOutcomeStatus.REFUSED
    assert tampered.reason is BotRefusalReason.APPROVAL_DIGEST_MISMATCH

    deny_bad_digest = await bot.handle_envelope(
        _interactive_env(
            envelope_id="env-int-deny-bad-digest",
            user_id="U_OPERATOR",
            channel_id="D_PAIR_1",
            value="deny:appr-2:00000000deadbeef",
        )
    )
    assert deny_bad_digest.status is BotOutcomeStatus.REFUSED
    assert deny_bad_digest.reason is BotRefusalReason.APPROVAL_DIGEST_MISMATCH
    assert approvals.resolutions == []

    # Concurrent duplicate approve clicks via asyncio.gather: strictly ONE succeeds!
    c1, c2 = await asyncio.gather(
        bot.handle_envelope(
            _interactive_env(
                envelope_id="env-conc-1",
                user_id="U_OPERATOR",
                channel_id="D_PAIR_1",
                value=f"approve:appr-3:{digest_3[:16]}",
            )
        ),
        bot.handle_envelope(
            _interactive_env(
                envelope_id="env-conc-2",
                user_id="U_OPERATOR",
                channel_id="D_PAIR_1",
                value=f"approve:appr-3:{digest_3[:16]}",
            )
        ),
    )
    statuses = {c1.status, c2.status}
    assert statuses == {BotOutcomeStatus.APPROVED, BotOutcomeStatus.REFUSED}
    refused_one = c1 if c1.status is BotOutcomeStatus.REFUSED else c2
    assert refused_one.reason is BotRefusalReason.APPROVAL_REPLAYED
    assert len(approvals.resolutions) == 1

    # Valid deny:<approval_id> succeeds once and rejects replay
    denied = await bot.handle_envelope(
        _interactive_env(
            envelope_id="env-int-deny-1",
            user_id="U_OPERATOR",
            channel_id="C_PAIR_2",
            value="deny:appr-2",
        )
    )
    assert denied.status is BotOutcomeStatus.DENIED
    assert denied.accepted is True
    assert len(approvals.resolutions) == 2

    # resolve_approval returning False returns ERROR and posts no false approval confirmation
    failing_bot, failing_transport, _, _ = _enabled_slack_bot(
        digests={"appr-fail": digest_1},
        resolve_result=False,
    )
    failed = await failing_bot.handle_envelope(
        _interactive_env(
            envelope_id="env-fail-1",
            user_id="U_OPERATOR",
            channel_id="D_PAIR_1",
            value=f"approve:appr-fail:{digest_1[:16]}",
        )
    )
    assert failed.status is BotOutcomeStatus.ERROR
    assert failed.accepted is False
    assert failing_transport.posted_messages == []


# ── Discord Gateway/REST Tests ────────────────────────────────────────────


async def test_discord_gateway_lifecycle_inheritance_message_dispatch_and_chunking() -> None:
    long_reply = "D" * (DISCORD_MAX_CHUNK_CHARS * 2 + 123)
    bot, transport, dispatcher, _ = _enabled_discord_bot(
        reply_text=long_reply,
        single_chat_session_id="discord-inherited-session",
    )

    hello = await bot.handle_gateway_payload({"op": DiscordGatewayOpCode.HELLO.value, "d": {"heartbeat_interval": 41250}})
    assert hello.accepted is True
    assert bot.state is BotConnectionState.CONNECTED

    ready = await bot.handle_gateway_payload(
        {"op": DiscordGatewayOpCode.DISPATCH.value, "s": 1, "t": "READY", "d": {"user": {"id": "999000111"}}}
    )
    assert ready.accepted is True
    assert bot.last_sequence == 1

    hb = await bot.handle_gateway_payload({"op": DiscordGatewayOpCode.HEARTBEAT.value})
    assert hb.ack_sent is True
    assert transport.heartbeats == [1]

    msg_frame = {
        "op": DiscordGatewayOpCode.DISPATCH.value,
        "s": 2,
        "t": "MESSAGE_CREATE",
        "d": {
            "id": "dmsg-1",
            "guild_id": "G_ALLOWED",
            "channel_id": "CH_GUILD_1",
            "author": {"id": "U_OP_DISCORD", "bot": False},
            "content": "Summarize pending WorkBoard tasks.",
        },
    }
    outcome = await bot.handle_gateway_payload(msg_frame)
    assert outcome.status is BotOutcomeStatus.DISPATCHED
    assert outcome.accepted is True
    assert outcome.canonical_session_id == "discord-inherited-session"
    assert outcome.reply_chunks_sent == 3
    assert len(dispatcher.messages) == 1
    assert dispatcher.messages[0].platform is ChannelPlatform.DISCORD
    assert dispatcher.messages[0].is_dm is False
    assert len(transport.sent_messages) == 3
    assert all(len(m["content"]) <= DISCORD_MAX_CHUNK_CHARS for m in transport.sent_messages)
    assert transport.sent_messages[0]["reply_to_message_id"] == "dmsg-1"
    assert transport.sent_messages[1]["reply_to_message_id"] is None

    dup = await bot.handle_gateway_payload({**msg_frame, "s": 3})
    assert dup.status is BotOutcomeStatus.DUPLICATE
    assert dup.reason is BotRefusalReason.DUPLICATE_EVENT
    assert len(dispatcher.messages) == 1

    dm_outcome = await bot.handle_gateway_payload(
        {
            "op": DiscordGatewayOpCode.DISPATCH.value,
            "s": 4,
            "t": "MESSAGE_CREATE",
            "d": {
                "id": "dmsg-dm-1",
                "channel_id": "CH_DM_1",
                "author": {"id": "U_OP_DISCORD", "bot": False},
                "content": "DM follow-up",
            },
        }
    )
    assert dm_outcome.status is BotOutcomeStatus.DISPATCHED
    assert dm_outcome.canonical_session_id == "discord-inherited-session"
    assert dispatcher.messages[1].is_dm is True


async def test_discord_ignores_bot_messages_and_enforces_guild_dm_and_user_allowlists() -> None:
    bot, transport, dispatcher, _ = _enabled_discord_bot()

    for data in (
        {"id": "b-0", "guild_id": "G_ALLOWED", "channel_id": "CH_GUILD_1", "author": {"id": "U_OP_DISCORD", "bot": True}, "content": "bot"},
        {"id": "s-0", "guild_id": "G_ALLOWED", "channel_id": "CH_GUILD_1", "author": {"id": "999000111"}, "content": "self"},
        {"id": "w-0", "guild_id": "G_ALLOWED", "channel_id": "CH_GUILD_1", "webhook_id": "WH1", "author": {"id": "U_OP_DISCORD"}, "content": "hook"},
    ):
        res = await bot.handle_gateway_payload(
            {"op": DiscordGatewayOpCode.DISPATCH.value, "t": "MESSAGE_CREATE", "d": data}
        )
        assert res.status is BotOutcomeStatus.IGNORED
        assert res.reason is BotRefusalReason.BOT_SELF_MESSAGE

    bad_guild = await bot.handle_gateway_payload(
        {
            "op": DiscordGatewayOpCode.DISPATCH.value,
            "t": "MESSAGE_CREATE",
            "d": {
                "id": "g-bad",
                "guild_id": "G_ROGUE",
                "channel_id": "CH_GUILD_1",
                "author": {"id": "U_OP_DISCORD"},
                "content": "hi",
            },
        }
    )
    assert bad_guild.status is BotOutcomeStatus.REFUSED
    assert bad_guild.reason is BotRefusalReason.GUILD_NOT_ALLOWLISTED

    bad_user = await bot.handle_gateway_payload(
        {
            "op": DiscordGatewayOpCode.DISPATCH.value,
            "t": "MESSAGE_CREATE",
            "d": {
                "id": "u-bad",
                "guild_id": "G_ALLOWED",
                "channel_id": "CH_GUILD_1",
                "author": {"id": "U_ATTACKER"},
                "content": "hi",
            },
        }
    )
    assert bad_user.status is BotOutcomeStatus.REFUSED
    assert bad_user.reason is BotRefusalReason.SENDER_NOT_ALLOWLISTED

    bad_channel = await bot.handle_gateway_payload(
        {
            "op": DiscordGatewayOpCode.DISPATCH.value,
            "t": "MESSAGE_CREATE",
            "d": {
                "id": "c-bad",
                "guild_id": "G_ALLOWED",
                "channel_id": "CH_UNPAIRED",
                "author": {"id": "U_OP_DISCORD"},
                "content": "hi",
            },
        }
    )
    assert bad_channel.status is BotOutcomeStatus.REFUSED
    assert bad_channel.reason is BotRefusalReason.CHANNEL_NOT_PAIRED

    no_dm_bot, _, no_dm_dispatcher, _ = _enabled_discord_bot(allow_dms=False)
    dm_refused = await no_dm_bot.handle_gateway_payload(
        {
            "op": DiscordGatewayOpCode.DISPATCH.value,
            "t": "MESSAGE_CREATE",
            "d": {"id": "dm-blocked", "channel_id": "CH_DM_1", "author": {"id": "U_OP_DISCORD"}, "content": "hi"},
        }
    )
    assert dm_refused.status is BotOutcomeStatus.REFUSED
    assert dm_refused.reason is BotRefusalReason.CHANNEL_NOT_PAIRED
    assert no_dm_dispatcher.messages == []

    assert dispatcher.messages == []
    assert transport.sent_messages == []


async def test_discord_interaction_strict_actor_extraction_concurrency_and_replay() -> None:
    digest_1 = _sample_digest("discord-appr-1")
    digest_2 = _sample_digest("discord-appr-2")
    bot, transport, _, approvals = _enabled_discord_bot(
        digests={"appr-d1": digest_1, "appr-d2": digest_2},
        yield_in_resolve=True,
    )

    components = DiscordGatewayBot.build_approval_card_components(
        approval_id="appr-d1",
        payload_digest=digest_1,
    )
    approve_id = components[0]["components"][0]["custom_id"]
    deny_id = components[0]["components"][1]["custom_id"]
    assert approve_id == f"approve:appr-d1:{digest_1[:16]}"
    assert deny_id == "deny:appr-d1"

    def _interaction_frame(
        *,
        interaction_id: str,
        user_id: str,
        channel_id: str,
        custom_id: str,
        guild_id: str | None = "G_ALLOWED",
        force_top_level_user_only: bool = False,
        force_member_only: bool = False,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": interaction_id,
            "token": "secret-interaction-token-never-logged",
            "type": DiscordInteractionType.MESSAGE_COMPONENT.value,
            "channel_id": channel_id,
            "data": {
                "component_type": DiscordComponentType.BUTTON.value,
                "custom_id": custom_id,
            },
            "message": {"id": "card-msg-1"},
        }
        if guild_id is not None:
            body["guild_id"] = guild_id
            if force_top_level_user_only:
                body["user"] = {"id": user_id, "bot": False}
            else:
                body["member"] = {"user": {"id": user_id, "bot": False}}
        else:
            if force_member_only:
                body["member"] = {"user": {"id": user_id, "bot": False}}
            else:
                body["user"] = {"id": user_id, "bot": False}
        return {"op": DiscordGatewayOpCode.DISPATCH.value, "t": "INTERACTION_CREATE", "d": body}

    # Guild interaction missing member.user MUST fail closed (no fallback to data.user!)
    guild_missing_member = await bot.handle_gateway_payload(
        _interaction_frame(
            interaction_id="int-guild-no-member",
            user_id="U_OP_DISCORD",
            channel_id="CH_GUILD_1",
            custom_id=approve_id,
            guild_id="G_ALLOWED",
            force_top_level_user_only=True,
        )
    )
    assert guild_missing_member.status is BotOutcomeStatus.REFUSED
    assert guild_missing_member.reason is BotRefusalReason.INVALID_APPROVAL_CALLBACK

    # DM interaction missing data.user MUST fail closed (no fallback to member.user!)
    dm_missing_user = await bot.handle_gateway_payload(
        _interaction_frame(
            interaction_id="int-dm-no-user",
            user_id="U_OP_DISCORD",
            channel_id="CH_DM_1",
            custom_id="deny:appr-d2",
            guild_id=None,
            force_member_only=True,
        )
    )
    assert dm_missing_user.status is BotOutcomeStatus.REFUSED
    assert dm_missing_user.reason is BotRefusalReason.INVALID_APPROVAL_CALLBACK
    assert approvals.digest_lookups == []

    # Unauthorized sender & digest mismatch fail closed
    unauth = await bot.handle_gateway_payload(
        _interaction_frame(
            interaction_id="int-unauth",
            user_id="U_OTHER",
            channel_id="CH_GUILD_1",
            custom_id=approve_id,
        )
    )
    assert unauth.status is BotOutcomeStatus.REFUSED
    assert unauth.reason is BotRefusalReason.SENDER_NOT_ALLOWLISTED

    bad_digest = await bot.handle_gateway_payload(
        _interaction_frame(
            interaction_id="int-bad-digest",
            user_id="U_OP_DISCORD",
            channel_id="CH_GUILD_1",
            custom_id="approve:appr-d1:ffffffffdeadbeef",
        )
    )
    assert bad_digest.status is BotOutcomeStatus.REFUSED
    assert bad_digest.reason is BotRefusalReason.APPROVAL_DIGEST_MISMATCH
    assert approvals.resolutions == []

    # Concurrent duplicate approval clicks: strictly ONE succeeds!
    r1, r2 = await asyncio.gather(
        bot.handle_gateway_payload(
            _interaction_frame(
                interaction_id="int-ok-1",
                user_id="U_OP_DISCORD",
                channel_id="CH_GUILD_1",
                custom_id=approve_id,
            )
        ),
        bot.handle_gateway_payload(
            _interaction_frame(
                interaction_id="int-ok-2",
                user_id="U_OP_DISCORD",
                channel_id="CH_GUILD_1",
                custom_id=approve_id,
            )
        ),
    )
    assert {r1.status, r2.status} == {BotOutcomeStatus.APPROVED, BotOutcomeStatus.REFUSED}
    assert len(approvals.resolutions) == 1
    assert len(transport.interaction_responses) == 1
    assert transport.interaction_responses[0]["callback_type"] == DiscordInteractionCallbackType.CHANNEL_MESSAGE_WITH_SOURCE.value
    assert "secret-interaction-token-never-logged" not in str(transport.interaction_responses)

    # Valid DM deny succeeds once
    denied = await bot.handle_gateway_payload(
        _interaction_frame(
            interaction_id="int-dm-deny-1",
            user_id="U_OP_DISCORD",
            channel_id="CH_DM_1",
            custom_id="deny:appr-d2",
            guild_id=None,
        )
    )
    assert denied.status is BotOutcomeStatus.DENIED
    assert denied.accepted is True
    assert denied.approval_action is BotApprovalAction.DENY
    assert len(approvals.resolutions) == 2

    # resolve_approval -> False returns ERROR without sending interaction approval confirmation
    failing_bot, failing_transport, _, _ = _enabled_discord_bot(
        digests={"appr-dfail": digest_1},
        resolve_result=False,
    )
    failed = await failing_bot.handle_gateway_payload(
        _interaction_frame(
            interaction_id="int-fail-1",
            user_id="U_OP_DISCORD",
            channel_id="CH_GUILD_1",
            custom_id=f"approve:appr-dfail:{digest_1[:16]}",
        )
    )
    assert failed.status is BotOutcomeStatus.ERROR
    assert failed.accepted is False
    assert failing_transport.interaction_responses == []


# ── True Single Chat Convergence & Loop Error Degradation ─────────────────


async def test_slack_and_discord_converge_to_single_chat_and_degrade_on_loop_error() -> None:
    shared_dispatcher = RecordingTurnDispatcher(reply_text="Unified reply.")
    slack_bot, _, _, _ = _enabled_slack_bot()
    slack_bot.turn_dispatcher = shared_dispatcher
    discord_bot, _, _, _ = _enabled_discord_bot()
    discord_bot.turn_dispatcher = shared_dispatcher

    async def _slack_stream() -> AsyncIterator[dict[str, Any]]:
        yield {
            "type": "events_api",
            "envelope_id": "env-stream-1",
            "payload": {
                "event_id": "EvStream1",
                "team_id": "T_SERAPH",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "from slack", "ts": "10.1"},
            },
        }

    async def _discord_stream() -> AsyncIterator[dict[str, Any]]:
        yield {
            "op": DiscordGatewayOpCode.DISPATCH.value,
            "s": 1,
            "t": "MESSAGE_CREATE",
            "d": {
                "id": "dstream-1",
                "guild_id": "G_ALLOWED",
                "channel_id": "CH_GUILD_1",
                "author": {"id": "U_OP_DISCORD"},
                "content": "from discord",
            },
        }

    slack_task = slack_bot.start_envelope_loop(_slack_stream())
    discord_task = discord_bot.start_gateway_loop(_discord_stream())
    await slack_task
    await discord_task
    await slack_bot.stop()
    await discord_bot.stop()

    assert len(shared_dispatcher.messages) == 2
    assert {m.platform for m in shared_dispatcher.messages} == {
        ChannelPlatform.SLACK,
        ChannelPlatform.DISCORD,
    }
    assert {m.canonical_session_id for m in shared_dispatcher.messages} == {"single-chat-main"}

    # Unhandled per-frame exception transitions background loop to DEGRADED cleanly
    crash_bot, _, _, _ = _enabled_slack_bot()
    crash_bot.turn_dispatcher = RecordingTurnDispatcher(fail_once=True)

    async def _crashing_stream() -> AsyncIterator[dict[str, Any]]:
        yield {
            "type": "events_api",
            "envelope_id": "env-crash-1",
            "payload": {
                "event_id": "EvCrash1",
                "team_id": "T_SERAPH",
                "event": {"type": "message", "user": "U_OPERATOR", "channel": "D_PAIR_1", "text": "boom", "ts": "11.1"},
            },
        }

    crash_task = crash_bot.start_envelope_loop(_crashing_stream())
    await crash_task
    assert crash_bot.state is BotConnectionState.DEGRADED
    await crash_bot.stop()

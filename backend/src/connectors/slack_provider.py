"""Slack read-only connector provider (#1310).

Reads only operator-selected channels and direct messages as provenance-bearing
``ConnectorEvidence`` rows (``workspace``, ``channel``, ``ts``). Every HTTP
contact crosses ``ctx.credential.send`` (no raw sockets or direct tokens).

Importing this module has zero side effects (no settings read, no runtime
registration, no circular import with ``runtime.py``).
"""

from __future__ import annotations

import json
import math
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from src.utils.http_body import closing_body

from .evidence import MAX_ITEMS, MAX_TEXT, EvidenceItem
from .grants import MAX_HOW_FAR_BACK_DAYS
from .manifest import ConnectorManifest, load_manifest
from .runner import ReadContext, ReadRequest, ReadResult
from .sdk import (
    ConnectorRefused,
    ConnectorRequest,
    ConnectorResponse,
    ConnectorTransport,
    OAuthEndpoints,
)
from .sender import ClaimedIntent, Draft, DraftContext, DraftRequest, SendContext, SendReceipt

if TYPE_CHECKING:
    from .runtime import ConnectorRuntimeEntry

SLACK_CONNECTOR_ID = "slack"
SLACK_MANIFEST_PATH = Path(__file__).with_name("slack_manifest.json")
SLACK_API_BASE = "https://slack.com/api"
SLACK_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
SLACK_TOKEN_URL = f"{SLACK_API_BASE}/oauth.v2.access"
SLACK_REVOKE_URL = f"{SLACK_API_BASE}/auth.revoke"

_MAX_PAGES = 5
_MAX_CHANNELS_PER_PAGE = 200
_MAX_MESSAGES_PER_PAGE = 100
_MAX_POST_TEXT_CHARS = 4000
_READBACK_LOOKBACK_SECONDS = 300.0
_READBACK_FUTURE_SKEW_SECONDS = 60.0
_HTTP_TIMEOUT_SECONDS = 20.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def load_slack_manifest() -> ConnectorManifest:
    """Load and validate the bundled Slack connector manifest."""
    return load_manifest(SLACK_MANIFEST_PATH.read_bytes(), connector_id=SLACK_CONNECTOR_ID)


def slack_write_manifest_bytes() -> bytes:
    """Return canonical bytes for the Slack manifest extended with governed post/reply + readback."""
    raw = json.loads(SLACK_MANIFEST_PATH.read_text(encoding="utf-8"))
    scopes = list(raw["auth_methods"][0]["scopes"])
    if not any(entry.get("scope") == "chat:write" for entry in scopes):
        scopes.append(
            {
                "scope": "chat:write",
                "why": "Post the exact Slack message or thread reply you approve.",
            }
        )
    raw["auth_methods"][0]["scopes"] = scopes
    capabilities = list(raw["capabilities"])
    existing_ids = {cap["id"] for cap in capabilities}
    if "slack.message.observe" not in existing_ids:
        capabilities.append(
            {
                "id": "slack.message.observe",
                "kind": "read",
                "auth_method": "slack_oauth",
                "scopes": ["channels:history", "groups:history", "im:history"],
                "data_classes": ["channel_message", "direct_message"],
                "grant_selectors": ["channel"],
                "effect_readback": True,
            }
        )
    if "slack.message.draft" not in existing_ids:
        capabilities.append(
            {
                "id": "slack.message.draft",
                "kind": "draft",
                "auth_method": "slack_oauth",
                "scopes": [],
                "data_classes": ["channel_message", "direct_message"],
                "drafts_for": "slack.message.post",
            }
        )
    if "slack.message.post" not in existing_ids:
        capabilities.append(
            {
                "id": "slack.message.post",
                "kind": "send",
                "auth_method": "slack_oauth",
                "scopes": ["chat:write"],
                "data_classes": ["channel_message", "direct_message"],
                "effect": "external_write",
                "approval": "exact",
                "at_most_once": True,
                "readback": "slack.message.observe",
                "payload_fields": ["channel", "thread_ts", "text"],
                "target_fields": ["channel"],
            }
        )
    raw["capabilities"] = capabilities
    return json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")


def load_slack_write_manifest() -> ConnectorManifest:
    """Load and validate the write-capable Slack connector manifest."""
    return load_manifest(slack_write_manifest_bytes(), connector_id=SLACK_CONNECTOR_ID)


def _clean_text(raw: Any, *, max_length: int) -> str:
    if not isinstance(raw, str):
        return ""
    return raw[:max_length]


def _validate_channel_id(raw: Any) -> str:
    if (
        type(raw) is not str
        or not 1 <= len(raw) <= 64
        or any(ord(ch) < 33 or ord(ch) == 127 for ch in raw)
    ):
        raise ConnectorRefused("connector_selectors_invalid")
    return raw


def _parse_slack_json(resp: ConnectorResponse) -> dict[str, Any]:
    if resp.status != 200:
        raise ConnectorRefused("connector_provider_error")
    body = resp.body
    if not isinstance(body, dict):
        raise ConnectorRefused("connector_provider_error")
    if body.get("ok") is not True:
        raise ConnectorRefused("connector_provider_error")
    return body


def _next_cursor(body: dict[str, Any]) -> str:
    meta = body.get("response_metadata")
    if not isinstance(meta, dict):
        return ""
    cursor = meta.get("next_cursor")
    return cursor.strip() if isinstance(cursor, str) else ""


def _parse_ts_float(raw_ts: str) -> float | None:
    try:
        return float(raw_ts)
    except ValueError:
        return None


class SlackConnectorProvider:
    """Slack connector implementing ``ConnectorReader`` and opt-in ``ConnectorSender``."""

    connector_id = SLACK_CONNECTOR_ID

    def __init__(
        self,
        manifest: ConnectorManifest | None = None,
        *,
        writes_enabled: bool | None = None,
    ) -> None:
        self._manifest = manifest
        self._writes_enabled = writes_enabled

    def manifest(self) -> ConnectorManifest:
        if self._manifest is None:
            if self._writes_enabled is None:
                from config.settings import settings

                enabled = bool(getattr(settings, "slack_connector_writes_enabled", False))
            else:
                enabled = self._writes_enabled
            self._manifest = load_slack_write_manifest() if enabled else load_slack_manifest()
        return self._manifest

    async def read(self, ctx: ReadContext, request: ReadRequest) -> ReadResult:
        if ctx.capability_id == "slack.channels.list":
            return await self._list_channels(ctx)
        if ctx.capability_id == "slack.messages.read":
            return await self._read_messages(ctx)
        if ctx.capability_id == "slack.message.observe":
            return await self._observe_message(ctx)
        raise ConnectorRefused("connector_capability_unknown")

    async def draft(self, ctx: DraftContext, request: DraftRequest) -> Draft:
        """Build an exact local-only Slack post/reply payload (zero external contact)."""
        if ctx.capability_id != "slack.message.draft" or ctx.send_capability_id != "slack.message.post":
            raise ConnectorRefused("connector_capability_unknown")
        channel = _validate_channel_id(request.content.get("channel"))
        raw_text = request.content.get("text")
        if type(raw_text) is not str or not 1 <= len(raw_text.strip()) <= _MAX_POST_TEXT_CHARS:
            raise ConnectorRefused("connector_draft_invalid")
        payload: dict[str, Any] = {"channel": channel, "text": raw_text}
        raw_thread_ts = request.content.get("thread_ts")
        if raw_thread_ts is not None and raw_thread_ts != "":
            if (
                type(raw_thread_ts) is not str
                or not 1 <= len(raw_thread_ts) <= 64
                or any(ord(ch) < 33 or ord(ch) == 127 for ch in raw_thread_ts)
            ):
                raise ConnectorRefused("connector_draft_invalid")
            payload["thread_ts"] = raw_thread_ts
        return Draft(payload=payload, readback_selectors={"channel": [channel]})

    async def send(self, ctx: SendContext, intent: ClaimedIntent) -> SendReceipt:
        """Post one exact approved Slack message or thread reply via ``chat.postMessage``."""
        if ctx.capability_id != "slack.message.post":
            raise ConnectorRefused("connector_capability_unknown")
        channel = _validate_channel_id(intent.payload.get("channel"))
        text = intent.payload.get("text")
        if type(text) is not str or not text:
            raise ConnectorRefused("connector_draft_invalid")
        body_payload: dict[str, Any] = {"channel": channel, "text": text}
        thread_ts = intent.payload.get("thread_ts")
        if isinstance(thread_ts, str) and thread_ts:
            body_payload["thread_ts"] = thread_ts
        resp = await ctx.credential.send(
            ConnectorRequest(
                method="POST",
                url=f"{SLACK_API_BASE}/chat.postMessage",
                json_body=body_payload,
            )
        )
        if resp.status == 200 and isinstance(resp.body, dict):
            if resp.body.get("ok") is True:
                ts_val = resp.body.get("ts")
                provider_ref = ts_val if isinstance(ts_val, str) and 1 <= len(ts_val) <= 128 else None
                return SendReceipt(status="sent", provider_ref=provider_ref)
            if resp.body.get("ok") is False:
                return SendReceipt(status="rejected", provider_ref=None)
        if 400 <= resp.status < 500:
            return SendReceipt(status="rejected", provider_ref=None)
        return SendReceipt(status="in_doubt", provider_ref=None)

    async def _observe_message(self, ctx: ReadContext) -> ReadResult:
        """Effect-readback check for a posted Slack message or thread reply."""
        raw_channels = ctx.selectors.get("channel")
        if not isinstance(raw_channels, (list, tuple)) or not raw_channels:
            raise ConnectorRefused("connector_selectors_invalid")
        channel_id = _validate_channel_id(raw_channels[0])
        probe = ctx.effect
        if probe is None:
            return ReadResult(items=(), effect_observed=None)
        thread_ts = probe.payload.get("thread_ts")
        if isinstance(thread_ts, str) and thread_ts:
            url = (
                f"{SLACK_API_BASE}/conversations.replies"
                f"?channel={quote(channel_id, safe='')}&ts={quote(thread_ts, safe='')}&limit=50"
            )
        else:
            url = (
                f"{SLACK_API_BASE}/conversations.history"
                f"?channel={quote(channel_id, safe='')}&limit=50"
            )
        resp = await ctx.credential.send(ConnectorRequest(method="GET", url=url))
        body = _parse_slack_json(resp)
        messages = body.get("messages")
        if not isinstance(messages, list):
            raise ConnectorRefused("connector_provider_error")
        expected_text = probe.payload.get("text")
        if probe.provider_ref:
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                if msg.get("ts") == probe.provider_ref:
                    if expected_text is None or msg.get("text") == expected_text:
                        return ReadResult(items=(), effect_observed=True)
            return ReadResult(items=(), effect_observed=False)

        # Without a provider_ref, require a single unambiguous match inside the
        # bounded recent dispatch window so an older or repeated message never
        # falsely resolves an in-doubt send as succeeded.
        now_ts = ctx.now().timestamp()
        min_ts = now_ts - _READBACK_LOOKBACK_SECONDS
        max_ts = now_ts + _READBACK_FUTURE_SKEW_SECONDS
        matches = 0
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            raw_msg_ts = msg.get("ts")
            if type(raw_msg_ts) is not str:
                continue
            parsed_ts = _parse_ts_float(raw_msg_ts)
            if parsed_ts is None or not math.isfinite(parsed_ts) or not (min_ts <= parsed_ts <= max_ts):
                continue
            if expected_text is not None and msg.get("text") == expected_text:
                if not thread_ts or msg.get("thread_ts") == thread_ts:
                    matches += 1
        return ReadResult(items=(), effect_observed=(matches == 1))

    async def _list_channels(self, ctx: ReadContext) -> ReadResult:
        items: list[EvidenceItem] = []
        cursor = ""
        for _ in range(_MAX_PAGES):
            url = (
                f"{SLACK_API_BASE}/conversations.list"
                f"?types=public_channel,private_channel,im&exclude_archived=true"
                f"&limit={_MAX_CHANNELS_PER_PAGE}"
            )
            if cursor:
                url = f"{url}&cursor={quote(cursor, safe='')}"
            resp = await ctx.credential.send(ConnectorRequest(method="GET", url=url))
            body = _parse_slack_json(resp)
            channels = body.get("channels")
            if not isinstance(channels, list):
                raise ConnectorRefused("connector_provider_error")
            for ch in channels:
                if not isinstance(ch, dict):
                    continue
                ch_id = ch.get("id")
                if type(ch_id) is not str or not 1 <= len(ch_id) <= 128:
                    continue
                summary = {
                    "id": ch_id,
                    "name": _clean_text(ch.get("name"), max_length=128),
                    "is_im": bool(ch.get("is_im", False)),
                    "is_private": bool(ch.get("is_private", False)),
                }
                items.append(
                    EvidenceItem(
                        provenance={},
                        data_class="channel_list",
                        text=json.dumps(summary, ensure_ascii=False, separators=(",", ":"))[:MAX_TEXT],
                    )
                )
                if len(items) >= MAX_ITEMS:
                    return ReadResult(items=tuple(items))
            cursor = _next_cursor(body)
            if not cursor:
                break
        return ReadResult(items=tuple(items))

    async def _resolve_workspace_id(self, ctx: ReadContext) -> str:
        resp = await ctx.credential.send(
            ConnectorRequest(method="GET", url=f"{SLACK_API_BASE}/auth.test")
        )
        body = _parse_slack_json(resp)
        team_id = body.get("team_id")
        if (
            type(team_id) is not str
            or not 1 <= len(team_id) <= 128
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in team_id)
        ):
            raise ConnectorRefused("connector_provider_error")
        return team_id

    async def _read_messages(self, ctx: ReadContext) -> ReadResult:
        raw_channels = ctx.selectors.get("channel")
        raw_days = ctx.selectors.get("how_far_back")
        if not isinstance(raw_channels, (list, tuple)) or not raw_channels:
            raise ConnectorRefused("connector_selectors_invalid")
        if type(raw_days) is not int or not 1 <= raw_days <= MAX_HOW_FAR_BACK_DAYS:
            raise ConnectorRefused("connector_selectors_invalid")

        channel_ids = [_validate_channel_id(ch) for ch in raw_channels]
        oldest_dt = ctx.now() - timedelta(days=raw_days)
        oldest_val = max(0.0, oldest_dt.timestamp())
        oldest_ts = f"{oldest_val:.6f}"
        workspace_id = await self._resolve_workspace_id(ctx)

        items: list[EvidenceItem] = []
        for ch_id in channel_ids:
            is_dm = ch_id.startswith("D")
            data_class = "direct_message" if is_dm else "channel_message"
            cursor = ""
            for _ in range(_MAX_PAGES):
                url = (
                    f"{SLACK_API_BASE}/conversations.history"
                    f"?channel={quote(ch_id, safe='')}&limit={_MAX_MESSAGES_PER_PAGE}"
                    f"&oldest={quote(oldest_ts, safe='')}"
                )
                if cursor:
                    url = f"{url}&cursor={quote(cursor, safe='')}"
                resp = await ctx.credential.send(ConnectorRequest(method="GET", url=url))
                body = _parse_slack_json(resp)
                messages = body.get("messages")
                if not isinstance(messages, list):
                    raise ConnectorRefused("connector_provider_error")
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    msg_ts = msg.get("ts")
                    if (
                        type(msg_ts) is not str
                        or not 1 <= len(msg_ts) <= 64
                        or any(ord(ch) < 32 or ord(ch) == 127 for ch in msg_ts)
                    ):
                        continue
                    parsed_ts = _parse_ts_float(msg_ts)
                    if parsed_ts is None or not math.isfinite(parsed_ts) or parsed_ts < oldest_val:
                        continue
                    msg_text = _clean_text(msg.get("text"), max_length=MAX_TEXT)
                    items.append(
                        EvidenceItem(
                            provenance={
                                "workspace": workspace_id,
                                "channel": ch_id,
                                "ts": msg_ts,
                            },
                            data_class=data_class,
                            text=msg_text,
                        )
                    )
                    if len(items) >= MAX_ITEMS:
                        return ReadResult(items=tuple(items))
                cursor = _next_cursor(body)
                if not cursor:
                    break
        return ReadResult(items=tuple(items))


def slack_oauth_endpoints(redirect_uri: str, *, client_id: str | None = None) -> OAuthEndpoints:
    """Build Slack OAuth2 PKCE endpoints using explicit or configured client id."""
    if client_id is not None:
        resolved_client_id = client_id
    else:
        from config.settings import settings

        resolved_client_id = getattr(settings, "slack_oauth_client_id", "")
    if type(resolved_client_id) is not str or not resolved_client_id.strip():
        raise ConnectorRefused("connector_endpoint_invalid")
    return OAuthEndpoints(
        client_id=resolved_client_id.strip(),
        authorize_url=SLACK_AUTHORIZE_URL,
        token_url=SLACK_TOKEN_URL,
        redirect_uri=redirect_uri,
        revoke_url=SLACK_REVOKE_URL,
    )


def slack_account_label(body: Any) -> str | None:
    """Extract a display-only workspace label from Slack's OAuth token response."""
    if not isinstance(body, dict):
        return None
    team = body.get("team")
    if isinstance(team, dict):
        name = team.get("name") or team.get("id")
        if isinstance(name, str) and name.strip():
            return name.strip()[:120]
    team_id = body.get("team_id")
    if isinstance(team_id, str) and team_id.strip():
        return team_id.strip()[:120]
    return None


def httpx_connector_transport() -> ConnectorTransport:
    """Production single-shot transport: no redirects, no env proxies, bounded body."""
    import httpx

    async def _send(request: ConnectorRequest) -> ConnectorResponse:
        async with httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT_SECONDS,
            follow_redirects=False,
            trust_env=False,
            verify=True,
        ) as client:
            async with client.stream(
                request.method,
                request.url,
                headers=dict(request.headers),
                data=dict(request.form) if request.form is not None else None,
                json=request.json_body,
            ) as resp:
                buf = bytearray()
                async with closing_body(resp.aiter_bytes()) as chunks:
                    async for chunk in chunks:
                        if len(buf) + len(chunk) > _MAX_RESPONSE_BYTES:
                            raise ConnectorRefused("connector_provider_error")
                        buf.extend(chunk)
                try:
                    parsed: Any = json.loads(bytes(buf))
                except (UnicodeDecodeError, ValueError):
                    parsed = None
                return ConnectorResponse(
                    status=resp.status_code,
                    body=parsed,
                    headers=dict(resp.headers),
                )

    return _send


def slack_runtime_entry() -> ConnectorRuntimeEntry:
    """Construct the runtime descriptor for Slack without circular imports."""
    from .runtime import ConnectorRuntimeEntry

    return ConnectorRuntimeEntry(
        provider=SlackConnectorProvider,
        endpoints=slack_oauth_endpoints,
        transport=httpx_connector_transport,
        account_label=slack_account_label,
    )


__all__ = [
    "SLACK_CONNECTOR_ID",
    "SLACK_MANIFEST_PATH",
    "SlackConnectorProvider",
    "httpx_connector_transport",
    "load_slack_manifest",
    "load_slack_write_manifest",
    "slack_account_label",
    "slack_oauth_endpoints",
    "slack_runtime_entry",
    "slack_write_manifest_bytes",
]

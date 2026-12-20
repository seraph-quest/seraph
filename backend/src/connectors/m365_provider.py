"""Microsoft 365 read-only connector provider (#1311).

Reads only operator-selected Outlook mail folders and calendars via Microsoft
Graph as provenance-bearing ``ConnectorEvidence`` rows. Every HTTP contact
crosses ``ctx.credential.send`` (zero raw sockets, zero ambient tokens, zero
import-time side effects).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .evidence import MAX_ITEMS, MAX_PROVENANCE_VALUE, MAX_TEXT, EvidenceItem
from .grants import MAX_HOW_FAR_BACK_DAYS, MAX_SELECTOR_VALUE
from .manifest import ConnectorManifest, load_manifest
from .runner import ReadContext, ReadRequest, ReadResult
from .sdk import ConnectorRefused, ConnectorRequest, ConnectorResponse, OAuthEndpoints

M365_CONNECTOR_ID = "m365"
M365_MANIFEST_PATH = Path(__file__).with_name("m365_manifest.json")
M365_GRAPH_HOST = "graph.microsoft.com"
M365_GRAPH_BASE = f"https://{M365_GRAPH_HOST}/v1.0"
M365_AUTHORIZE_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
M365_TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"

_MAX_PAGES = 5
_MAX_ITEMS_PER_PAGE = 50
_MAX_NEXT_LINK_LEN = 2048
_FORBIDDEN_SELECTOR_CHARS = frozenset("/\\?#%")
_MAX_SELECTOR_LEN = min(MAX_SELECTOR_VALUE, MAX_PROVENANCE_VALUE)


def load_m365_manifest() -> ConnectorManifest:
    """Load and validate the bundled Microsoft 365 connector manifest."""
    return load_manifest(M365_MANIFEST_PATH.read_bytes(), connector_id=M365_CONNECTOR_ID)


def _clean_text(raw: Any, *, max_length: int) -> str:
    if not isinstance(raw, str):
        return ""
    return raw[:max_length]


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_selector_id(raw: Any) -> str:
    if (
        type(raw) is not str
        or not 1 <= len(raw) <= _MAX_SELECTOR_LEN
        or raw in {".", ".."}
        or ".." in raw
        or _has_control_chars(raw)
        or any(ch.isspace() or ch in _FORBIDDEN_SELECTOR_CHARS for ch in raw)
    ):
        raise ConnectorRefused("connector_selectors_invalid")
    return raw


def _is_safe_item_id(raw: Any) -> bool:
    return (
        type(raw) is str
        and 1 <= len(raw) <= MAX_PROVENANCE_VALUE
        and not _has_control_chars(raw)
    )


def _parse_iso_utc(raw: Any) -> datetime | None:
    if type(raw) is not str or not raw.strip():
        return None
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _parse_graph_event_start(start_obj: Any) -> datetime | None:
    """Parse Graph calendarView ``start`` honoring ``timeZone`` and UTC offsets."""
    if not isinstance(start_obj, dict):
        return None
    start_raw = start_obj.get("dateTime")
    tz_raw = start_obj.get("timeZone")
    if type(start_raw) is not str or not start_raw.strip():
        return None
    parsed = _parse_iso_utc(start_raw)
    if parsed is not None:
        return parsed
    # Naive timestamp: only treat as UTC when Graph explicitly declared UTC (requested via Prefer header).
    if isinstance(tz_raw, str) and tz_raw.strip().upper() == "UTC":
        return _parse_iso_utc(f"{start_raw.strip()}Z")
    return None


def _parse_graph_json(resp: ConnectorResponse) -> dict[str, Any]:
    if resp.status != 200 or not isinstance(resp.body, dict):
        raise ConnectorRefused("connector_provider_error")
    return resp.body


def _next_link(body: dict[str, Any], *, expected_path: str) -> str:
    """Confine ``@odata.nextLink`` strictly to the granted Graph collection path."""
    raw = body.get("@odata.nextLink")
    if type(raw) is not str or len(raw) > _MAX_NEXT_LINK_LEN:
        return ""
    parts = urlsplit(raw)
    if (
        parts.scheme != "https"
        or parts.netloc != M365_GRAPH_HOST
        or parts.hostname != M365_GRAPH_HOST
        or parts.port is not None
        or parts.fragment
        or parts.path != expected_path
        or ".." in parts.path
    ):
        return ""
    return raw


class M365ConnectorProvider:
    """Read-only Microsoft 365 connector implementing ``ConnectorReader``."""

    connector_id = M365_CONNECTOR_ID

    def __init__(self, manifest: ConnectorManifest | None = None) -> None:
        self._manifest = manifest

    def manifest(self) -> ConnectorManifest:
        if self._manifest is None:
            self._manifest = load_m365_manifest()
        return self._manifest

    async def read(self, ctx: ReadContext, request: ReadRequest) -> ReadResult:
        if ctx.capability_id == "m365.mail.read":
            return await self._read_mail(ctx)
        if ctx.capability_id == "m365.calendar.read":
            return await self._read_calendar(ctx)
        raise ConnectorRefused("connector_capability_unknown")

    async def _resolve_account_id(self, ctx: ReadContext) -> str:
        """Resolve stable account identity via ``/me?$select=id`` (works for Entra org & personal MSA)."""
        resp = await ctx.credential.send(
            ConnectorRequest(method="GET", url=f"{M365_GRAPH_BASE}/me?$select=id")
        )
        body = _parse_graph_json(resp)
        account_id = body.get("id")
        if not _is_safe_item_id(account_id):
            raise ConnectorRefused("connector_provider_error")
        return str(account_id)

    async def _read_mail(self, ctx: ReadContext) -> ReadResult:
        raw_labels = ctx.selectors.get("label")
        raw_days = ctx.selectors.get("how_far_back")
        if not isinstance(raw_labels, (list, tuple)) or not raw_labels:
            raise ConnectorRefused("connector_selectors_invalid")
        if type(raw_days) is not int or not 1 <= raw_days <= MAX_HOW_FAR_BACK_DAYS:
            raise ConnectorRefused("connector_selectors_invalid")

        folder_ids = [_validate_selector_id(label) for label in raw_labels]
        now = ctx.now()
        cutoff = now - timedelta(days=raw_days)
        cutoff_iso = cutoff.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tenant_id = await self._resolve_account_id(ctx)

        items: list[EvidenceItem] = []
        for folder_id in folder_ids:
            quoted_folder = quote(folder_id, safe="")
            expected_path = f"/v1.0/me/mailFolders/{quoted_folder}/messages"
            next_url = (
                f"{M365_GRAPH_BASE}/me/mailFolders/{quoted_folder}/messages"
                f"?$top={_MAX_ITEMS_PER_PAGE}"
                f"&$orderby=receivedDateTime%20desc"
                f"&$select=id,subject,receivedDateTime,bodyPreview"
                f"&$filter=receivedDateTime%20ge%20{quote(cutoff_iso, safe='')}"
            )
            for _ in range(_MAX_PAGES):
                resp = await ctx.credential.send(ConnectorRequest(method="GET", url=next_url))
                body = _parse_graph_json(resp)
                messages = body.get("value")
                if not isinstance(messages, list):
                    raise ConnectorRefused("connector_provider_error")
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    item_id = msg.get("id")
                    received_dt = _parse_iso_utc(msg.get("receivedDateTime"))
                    if not _is_safe_item_id(item_id) or received_dt is None:
                        continue
                    if received_dt < cutoff:
                        continue
                    subject = _clean_text(msg.get("subject"), max_length=256)
                    preview = _clean_text(msg.get("bodyPreview"), max_length=MAX_TEXT)
                    text = f"{subject}\n{preview}".strip()[:MAX_TEXT] if subject else preview
                    items.append(
                        EvidenceItem(
                            provenance={
                                "tenant_id": tenant_id,
                                "item_id": str(item_id),
                                "received_at": received_dt.isoformat(),
                            },
                            data_class="message_metadata",
                            text=text,
                        )
                    )
                    if len(items) >= MAX_ITEMS:
                        return ReadResult(items=tuple(items))
                next_url = _next_link(body, expected_path=expected_path)
                if not next_url:
                    break
        return ReadResult(items=tuple(items))

    async def _read_calendar(self, ctx: ReadContext) -> ReadResult:
        raw_cals = ctx.selectors.get("calendar")
        raw_days = ctx.selectors.get("how_far_back")
        if not isinstance(raw_cals, (list, tuple)) or not raw_cals:
            raise ConnectorRefused("connector_selectors_invalid")
        if type(raw_days) is not int or not 1 <= raw_days <= MAX_HOW_FAR_BACK_DAYS:
            raise ConnectorRefused("connector_selectors_invalid")

        calendar_ids = [_validate_selector_id(c) for c in raw_cals]
        now = ctx.now()
        cutoff = now - timedelta(days=raw_days)
        end_dt = now + timedelta(days=30)
        start_iso = cutoff.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = end_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tenant_id = await self._resolve_account_id(ctx)

        items: list[EvidenceItem] = []
        for cal_id in calendar_ids:
            quoted_cal = quote(cal_id, safe="")
            expected_path = f"/v1.0/me/calendars/{quoted_cal}/calendarView"
            next_url = (
                f"{M365_GRAPH_BASE}/me/calendars/{quoted_cal}/calendarView"
                f"?startDateTime={quote(start_iso, safe='')}&endDateTime={quote(end_iso, safe='')}"
                f"&$top={_MAX_ITEMS_PER_PAGE}&$select=id,subject,start"
            )
            for _ in range(_MAX_PAGES):
                resp = await ctx.credential.send(
                    ConnectorRequest(
                        method="GET",
                        url=next_url,
                        headers={"Prefer": 'outlook.timezone="UTC"'},
                    )
                )
                body = _parse_graph_json(resp)
                events = body.get("value")
                if not isinstance(events, list):
                    raise ConnectorRefused("connector_provider_error")
                for ev in events:
                    if not isinstance(ev, dict):
                        continue
                    item_id = ev.get("id")
                    start_dt = _parse_graph_event_start(ev.get("start"))
                    if not _is_safe_item_id(item_id) or start_dt is None:
                        continue
                    if start_dt < cutoff:
                        continue
                    subject = _clean_text(ev.get("subject"), max_length=256)
                    items.append(
                        EvidenceItem(
                            provenance={
                                "tenant_id": tenant_id,
                                "item_id": str(item_id),
                                "start_at": start_dt.isoformat(),
                            },
                            data_class="calendar_event",
                            text=subject,
                        )
                    )
                    if len(items) >= MAX_ITEMS:
                        return ReadResult(items=tuple(items))
                next_url = _next_link(body, expected_path=expected_path)
                if not next_url:
                    break
        return ReadResult(items=tuple(items))


def m365_oauth_endpoints(redirect_uri: str, *, client_id: str | None = None) -> OAuthEndpoints:
    """Build Microsoft 365 OAuth2 PKCE endpoints using explicit or configured client id."""
    if client_id is not None:
        resolved_client_id = client_id
    else:
        from config.settings import settings

        resolved_client_id = getattr(settings, "m365_oauth_client_id", "")
    if type(resolved_client_id) is not str or not resolved_client_id.strip():
        raise ConnectorRefused("connector_endpoint_invalid")
    return OAuthEndpoints(
        client_id=resolved_client_id.strip(),
        authorize_url=M365_AUTHORIZE_URL,
        token_url=M365_TOKEN_URL,
        redirect_uri=redirect_uri,
    )

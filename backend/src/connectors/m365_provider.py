"""Microsoft 365 read-only connector provider (#1311).

Reads only operator-selected Outlook mail folders and calendars via Microsoft
Graph as provenance-bearing ``ConnectorEvidence`` rows. Every HTTP contact
crosses ``ctx.credential.send`` (zero raw sockets, zero ambient tokens, zero
import-time side effects).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from .evidence import MAX_ITEMS, MAX_PROVENANCE_VALUE, MAX_TEXT, EvidenceItem
from .grants import MAX_HOW_FAR_BACK_DAYS, MAX_SELECTOR_VALUE
from .manifest import ConnectorManifest, load_manifest
from .runner import ReadContext, ReadRequest, ReadResult
from .sdk import ConnectorRefused, ConnectorRequest, ConnectorResponse, OAuthEndpoints
from .sender import ClaimedIntent, Draft, DraftContext, DraftRequest, SendContext, SendReceipt

if TYPE_CHECKING:
    from .runtime import ConnectorRuntimeEntry

M365_CONNECTOR_ID = "m365"
M365_MANIFEST_PATH = Path(__file__).with_name("m365_manifest.json")
M365_GRAPH_HOST = "graph.microsoft.com"
M365_GRAPH_BASE = f"https://{M365_GRAPH_HOST}/v1.0"
M365_AUTHORIZE_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
M365_TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"

_MAX_PAGES = 5
_MAX_ITEMS_PER_PAGE = 50
_MAX_NEXT_LINK_LEN = 2048
_MAX_MAIL_BODY_CHARS = 16_000
_MAX_SUBJECT_CHARS = 256
_READBACK_LOOKBACK_SECONDS = 300.0
_READBACK_FUTURE_SKEW_SECONDS = 60.0
_FORBIDDEN_SELECTOR_CHARS = frozenset("/\\?#%")
_MAX_SELECTOR_LEN = min(MAX_SELECTOR_VALUE, MAX_PROVENANCE_VALUE)


def load_m365_manifest() -> ConnectorManifest:
    """Load and validate the bundled Microsoft 365 connector manifest."""
    return load_manifest(M365_MANIFEST_PATH.read_bytes(), connector_id=M365_CONNECTOR_ID)


def m365_write_manifest_bytes() -> bytes:
    """Return canonical bytes for the M365 manifest extended with governed mail/calendar writes + readback."""
    raw = json.loads(M365_MANIFEST_PATH.read_text(encoding="utf-8"))
    scopes = list(raw["auth_methods"][0]["scopes"])
    existing_scopes = {entry.get("scope") for entry in scopes}
    if "Mail.Send" not in existing_scopes:
        scopes.append(
            {
                "scope": "Mail.Send",
                "why": "Send the exact Outlook email you approve.",
            }
        )
    if "Calendars.ReadWrite" not in existing_scopes:
        scopes.append(
            {
                "scope": "Calendars.ReadWrite",
                "why": "Create or update the exact Outlook calendar event you approve.",
            }
        )
    raw["auth_methods"][0]["scopes"] = scopes
    capabilities = list(raw["capabilities"])
    existing_ids = {cap["id"] for cap in capabilities}
    if "m365.mail.observe" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.mail.observe",
                "kind": "read",
                "auth_method": "m365_oauth",
                "scopes": ["Mail.Read", "User.Read", "offline_access"],
                "data_classes": ["message_metadata"],
                "grant_selectors": ["label", "conversation"],
                "effect_readback": True,
            }
        )
    if "m365.mail.draft" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.mail.draft",
                "kind": "draft",
                "auth_method": "m365_oauth",
                "scopes": [],
                "data_classes": ["message_body"],
                "drafts_for": "m365.mail.send",
            }
        )
    if "m365.mail.send" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.mail.send",
                "kind": "send",
                "auth_method": "m365_oauth",
                "scopes": ["Mail.Send", "User.Read", "offline_access"],
                "data_classes": ["message_body"],
                "effect": "external_write",
                "approval": "exact",
                "at_most_once": True,
                "readback": "m365.mail.observe",
                "payload_fields": ["label", "conversation", "subject", "body"],
                "target_fields": ["label", "conversation"],
            }
        )
    if "m365.calendar.observe" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.calendar.observe",
                "kind": "read",
                "auth_method": "m365_oauth",
                "scopes": ["Calendars.Read", "User.Read", "offline_access"],
                "data_classes": ["calendar_event"],
                "grant_selectors": ["calendar"],
                "effect_readback": True,
            }
        )
    if "m365.calendar.draft" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.calendar.draft",
                "kind": "draft",
                "auth_method": "m365_oauth",
                "scopes": [],
                "data_classes": ["calendar_event"],
                "drafts_for": "m365.calendar.write",
            }
        )
    if "m365.calendar.write" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.calendar.write",
                "kind": "write",
                "auth_method": "m365_oauth",
                "scopes": ["Calendars.ReadWrite", "User.Read", "offline_access"],
                "data_classes": ["calendar_event"],
                "effect": "external_write",
                "approval": "exact",
                "at_most_once": True,
                "readback": "m365.calendar.observe",
                "payload_fields": ["calendar", "subject", "start_time", "end_time"],
                "target_fields": ["calendar"],
            }
        )
    if "m365.calendar.observe_event" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.calendar.observe_event",
                "kind": "read",
                "auth_method": "m365_oauth",
                "scopes": ["Calendars.Read", "User.Read", "offline_access"],
                "data_classes": ["calendar_event"],
                "grant_selectors": ["calendar", "conversation"],
                "effect_readback": True,
            }
        )
    if "m365.calendar.update_draft" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.calendar.update_draft",
                "kind": "draft",
                "auth_method": "m365_oauth",
                "scopes": [],
                "data_classes": ["calendar_event"],
                "drafts_for": "m365.calendar.update",
            }
        )
    if "m365.calendar.update" not in existing_ids:
        capabilities.append(
            {
                "id": "m365.calendar.update",
                "kind": "write",
                "auth_method": "m365_oauth",
                "scopes": ["Calendars.ReadWrite", "User.Read", "offline_access"],
                "data_classes": ["calendar_event"],
                "effect": "external_write",
                "approval": "exact",
                "at_most_once": True,
                "readback": "m365.calendar.observe_event",
                "payload_fields": ["calendar", "conversation", "subject", "start_time", "end_time"],
                "target_fields": ["calendar", "conversation"],
            }
        )
    raw["capabilities"] = capabilities
    return json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")


def load_m365_write_manifest() -> ConnectorManifest:
    """Load and validate the write-capable Microsoft 365 connector manifest."""
    return load_manifest(m365_write_manifest_bytes(), connector_id=M365_CONNECTOR_ID)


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
    """Microsoft 365 connector implementing ``ConnectorReader`` and opt-in ``ConnectorSender``."""

    connector_id = M365_CONNECTOR_ID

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

                enabled = bool(getattr(settings, "m365_connector_writes_enabled", False))
            else:
                enabled = self._writes_enabled
            self._manifest = load_m365_write_manifest() if enabled else load_m365_manifest()
        return self._manifest

    async def read(self, ctx: ReadContext, request: ReadRequest) -> ReadResult:
        if ctx.capability_id == "m365.mail.read":
            return await self._read_mail(ctx)
        if ctx.capability_id == "m365.calendar.read":
            return await self._read_calendar(ctx)
        if ctx.capability_id == "m365.mail.observe":
            return await self._observe_mail(ctx)
        if ctx.capability_id in {"m365.calendar.observe", "m365.calendar.observe_event"}:
            return await self._observe_calendar(ctx)
        raise ConnectorRefused("connector_capability_unknown")

    async def draft(self, ctx: DraftContext, request: DraftRequest) -> Draft:
        """Build an exact local-only M365 mail or calendar write payload (zero external contact)."""
        if ctx.capability_id == "m365.mail.draft" and ctx.send_capability_id == "m365.mail.send":
            label = _validate_selector_id(request.content.get("label") or "SentItems")
            conversation = _validate_selector_id(request.content.get("conversation"))
            subject = request.content.get("subject")
            body = request.content.get("body")
            if (
                type(subject) is not str
                or not 1 <= len(subject.strip()) <= _MAX_SUBJECT_CHARS
                or type(body) is not str
                or not 1 <= len(body.strip()) <= _MAX_MAIL_BODY_CHARS
            ):
                raise ConnectorRefused("connector_draft_invalid")
            return Draft(
                payload={
                    "label": label,
                    "conversation": conversation,
                    "subject": subject,
                    "body": body,
                },
                readback_selectors={"label": [label], "conversation": [conversation]},
            )
        if ctx.capability_id == "m365.calendar.draft" and ctx.send_capability_id == "m365.calendar.write":
            calendar_id = _validate_selector_id(request.content.get("calendar"))
            subject = request.content.get("subject")
            start_time = request.content.get("start_time")
            end_time = request.content.get("end_time")
            start_dt = _parse_iso_utc(start_time)
            end_dt = _parse_iso_utc(end_time)
            if (
                type(subject) is not str
                or not 1 <= len(subject.strip()) <= _MAX_SUBJECT_CHARS
                or start_dt is None
                or end_dt is None
                or end_dt <= start_dt
            ):
                raise ConnectorRefused("connector_draft_invalid")
            payload: dict[str, Any] = {
                "calendar": calendar_id,
                "subject": subject,
                "start_time": str(start_time).strip(),
                "end_time": str(end_time).strip(),
            }
            return Draft(payload=payload, readback_selectors={"calendar": [calendar_id]})
        if ctx.capability_id == "m365.calendar.update_draft" and ctx.send_capability_id == "m365.calendar.update":
            calendar_id = _validate_selector_id(request.content.get("calendar"))
            event_id = _validate_selector_id(request.content.get("conversation"))
            subject = request.content.get("subject")
            start_time = request.content.get("start_time")
            end_time = request.content.get("end_time")
            start_dt = _parse_iso_utc(start_time)
            end_dt = _parse_iso_utc(end_time)
            if (
                type(subject) is not str
                or not 1 <= len(subject.strip()) <= _MAX_SUBJECT_CHARS
                or start_dt is None
                or end_dt is None
                or end_dt <= start_dt
            ):
                raise ConnectorRefused("connector_draft_invalid")
            return Draft(
                payload={
                    "calendar": calendar_id,
                    "conversation": event_id,
                    "subject": subject,
                    "start_time": str(start_time).strip(),
                    "end_time": str(end_time).strip(),
                },
                readback_selectors={"calendar": [calendar_id], "conversation": [event_id]},
            )
        raise ConnectorRefused("connector_capability_unknown")

    async def send(self, ctx: SendContext, intent: ClaimedIntent) -> SendReceipt:
        """Execute one exact approved M365 mail send or calendar write via Microsoft Graph."""
        if ctx.capability_id == "m365.mail.send":
            conversation = _validate_selector_id(intent.payload.get("conversation"))
            subject = intent.payload.get("subject")
            body_text = intent.payload.get("body")
            if type(subject) is not str or type(body_text) is not str:
                raise ConnectorRefused("connector_draft_invalid")
            resp = await ctx.credential.send(
                ConnectorRequest(
                    method="POST",
                    url=f"{M365_GRAPH_BASE}/me/sendMail",
                    json_body={
                        "message": {
                            "subject": subject,
                            "body": {"contentType": "Text", "content": body_text},
                            "toRecipients": [{"emailAddress": {"address": conversation}}],
                        },
                        "saveToSentItems": True,
                    },
                )
            )
            if resp.status in {200, 202}:
                provider_ref: str | None = None
                if isinstance(resp.body, dict) and isinstance(resp.body.get("id"), str) and resp.body["id"]:
                    provider_ref = resp.body["id"][:128]
                return SendReceipt(status="sent", provider_ref=provider_ref)
            if 400 <= resp.status < 500:
                return SendReceipt(status="rejected", provider_ref=None)
            return SendReceipt(status="in_doubt", provider_ref=None)

        if ctx.capability_id in {"m365.calendar.write", "m365.calendar.update"}:
            calendar_id = _validate_selector_id(intent.payload.get("calendar"))
            subject = intent.payload.get("subject")
            start_time = intent.payload.get("start_time")
            end_time = intent.payload.get("end_time")
            start_dt = _parse_iso_utc(start_time)
            end_dt = _parse_iso_utc(end_time)
            if (
                type(subject) is not str
                or type(start_time) is not str
                or type(end_time) is not str
                or start_dt is None
                or end_dt is None
                or end_dt <= start_dt
            ):
                raise ConnectorRefused("connector_draft_invalid")
            quoted_cal = quote(calendar_id, safe="")
            if ctx.capability_id == "m365.calendar.update":
                event_id = _validate_selector_id(intent.payload.get("conversation"))
                method = "PATCH"
                url = f"{M365_GRAPH_BASE}/me/calendars/{quoted_cal}/events/{quote(event_id, safe='')}"
            else:
                method = "POST"
                url = f"{M365_GRAPH_BASE}/me/calendars/{quoted_cal}/events"
            resp = await ctx.credential.send(
                ConnectorRequest(
                    method=method,
                    url=url,
                    json_body={
                        "subject": subject,
                        "start": {"dateTime": start_time, "timeZone": "UTC"},
                        "end": {"dateTime": end_time, "timeZone": "UTC"},
                    },
                )
            )
            if resp.status in {200, 201} and isinstance(resp.body, dict):
                ev_id = resp.body.get("id")
                provider_ref = ev_id[:128] if isinstance(ev_id, str) and ev_id else None
                return SendReceipt(status="sent", provider_ref=provider_ref)
            if 400 <= resp.status < 500:
                return SendReceipt(status="rejected", provider_ref=None)
            return SendReceipt(status="in_doubt", provider_ref=None)

        raise ConnectorRefused("connector_capability_unknown")

    async def _observe_mail(self, ctx: ReadContext) -> ReadResult:
        """Effect-readback check for a sent M365 email in the granted folder."""
        raw_labels = ctx.selectors.get("label")
        if not isinstance(raw_labels, (list, tuple)) or not raw_labels:
            raise ConnectorRefused("connector_selectors_invalid")
        folder_id = _validate_selector_id(raw_labels[0])
        probe = ctx.effect
        if probe is None:
            return ReadResult(items=(), effect_observed=None)
        quoted_folder = quote(folder_id, safe="")
        url = (
            f"{M365_GRAPH_BASE}/me/mailFolders/{quoted_folder}/messages"
            f"?$top=25&$orderby=sentDateTime%20desc&$select=id,subject,bodyPreview,toRecipients,sentDateTime"
        )
        resp = await ctx.credential.send(ConnectorRequest(method="GET", url=url))
        body = _parse_graph_json(resp)
        messages = body.get("value")
        if not isinstance(messages, list):
            raise ConnectorRefused("connector_provider_error")
        expected_subject = probe.payload.get("subject")
        expected_recipient = probe.payload.get("conversation")
        expected_body_norm = " ".join(str(probe.payload.get("body") or "").split())

        if probe.provider_ref:
            for msg in messages:
                if isinstance(msg, dict) and msg.get("id") == probe.provider_ref:
                    return ReadResult(items=(), effect_observed=True)
            return ReadResult(items=(), effect_observed=False)

        now_dt = ctx.now()
        min_dt = now_dt - timedelta(seconds=_READBACK_LOOKBACK_SECONDS)
        max_dt = now_dt + timedelta(seconds=_READBACK_FUTURE_SKEW_SECONDS)
        matches = 0
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            sent_dt = _parse_iso_utc(msg.get("sentDateTime"))
            if sent_dt is None or not (min_dt <= sent_dt <= max_dt):
                continue
            if expected_subject is None or msg.get("subject") != expected_subject:
                continue
            recipients = msg.get("toRecipients")
            if not isinstance(recipients, list):
                continue
            addresses = {
                str(r.get("emailAddress", {}).get("address", "")).strip()
                for r in recipients
                if isinstance(r, dict) and isinstance(r.get("emailAddress"), dict)
            }
            if expected_recipient not in addresses:
                continue
            raw_preview = msg.get("bodyPreview")
            if type(raw_preview) is not str:
                continue
            norm_preview = " ".join(raw_preview.split())
            min_prefix_len = min(len(expected_body_norm), 120)
            if (
                not norm_preview
                or len(norm_preview) < min_prefix_len
                or not expected_body_norm.startswith(norm_preview[:120])
            ):
                continue
            matches += 1
        return ReadResult(items=(), effect_observed=(matches == 1))

    async def _observe_calendar(self, ctx: ReadContext) -> ReadResult:
        """Effect-readback check for a created or updated M365 calendar event."""
        raw_cals = ctx.selectors.get("calendar")
        if not isinstance(raw_cals, (list, tuple)) or not raw_cals:
            raise ConnectorRefused("connector_selectors_invalid")
        cal_id = _validate_selector_id(raw_cals[0])
        probe = ctx.effect
        if probe is None:
            return ReadResult(items=(), effect_observed=None)
        quoted_cal = quote(cal_id, safe="")
        url = f"{M365_GRAPH_BASE}/me/calendars/{quoted_cal}/events?$top=25&$select=id,subject,start,end"
        resp = await ctx.credential.send(
            ConnectorRequest(
                method="GET",
                url=url,
                headers={"Prefer": 'outlook.timezone="UTC"'},
            )
        )
        body = _parse_graph_json(resp)
        events = body.get("value")
        if not isinstance(events, list):
            raise ConnectorRefused("connector_provider_error")
        expected_subject = probe.payload.get("subject")
        expected_start = _parse_iso_utc(probe.payload.get("start_time"))
        expected_end = _parse_iso_utc(probe.payload.get("end_time"))
        expected_event_id = probe.payload.get("conversation")
        observed = False
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_id = ev.get("id")
            if probe.provider_ref and ev_id != probe.provider_ref:
                continue
            if isinstance(expected_event_id, str) and expected_event_id and ev_id != expected_event_id:
                continue
            if expected_subject is not None and ev.get("subject") != expected_subject:
                continue
            start_dt = _parse_graph_event_start(ev.get("start"))
            end_dt = _parse_graph_event_start(ev.get("end"))
            if expected_start is not None and start_dt != expected_start:
                continue
            if expected_end is not None and end_dt != expected_end:
                continue
            observed = True
            break
        return ReadResult(items=(), effect_observed=observed)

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


def m365_account_label(body: Any) -> str | None:
    """Extract a display-only account label from an M365 token response, when present."""
    if not isinstance(body, dict):
        return None
    for key in ("preferred_username", "upn", "email", "account_label"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
    return None


def m365_runtime_entry() -> ConnectorRuntimeEntry:
    """Construct the runtime descriptor for Microsoft 365 without circular imports."""
    from .runtime import ConnectorRuntimeEntry
    from .slack_provider import httpx_connector_transport

    return ConnectorRuntimeEntry(
        provider=M365ConnectorProvider,
        endpoints=m365_oauth_endpoints,
        transport=httpx_connector_transport,
        account_label=m365_account_label,
    )


__all__ = [
    "M365_AUTHORIZE_URL",
    "M365_CONNECTOR_ID",
    "M365_GRAPH_BASE",
    "M365_GRAPH_HOST",
    "M365_MANIFEST_PATH",
    "M365_TOKEN_URL",
    "M365ConnectorProvider",
    "load_m365_manifest",
    "load_m365_write_manifest",
    "m365_account_label",
    "m365_oauth_endpoints",
    "m365_runtime_entry",
    "m365_write_manifest_bytes",
]

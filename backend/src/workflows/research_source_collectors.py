"""Read-only proactive research source collectors (MCP, pinned HTTPS, connectors).

Zero LLM calls, zero ambient credentials, strict pinned-HTTPS/SSRF/MCP/byte/timeout
bounds, and honest sanitized receipts whenever a source is unconfigured, empty,
degraded, or blocked.
"""

from __future__ import annotations

import asyncio
import codecs
import concurrent.futures
import contextvars
from dataclasses import dataclass
from datetime import timezone
from enum import StrEnum
from html.parser import HTMLParser
import inspect
import ipaddress
import json
import logging
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit
import xml.etree.ElementTree as ET
from xml.parsers import expat

from pydantic import BaseModel, ConfigDict, Field

from src.security.http_transport import PinnedTransportError, fetch_pinned_https, parse_public_https_url
from src.security.site_policy import evaluate_site_access
from src.utils.clock import get_clock
from src.workflows.blueprint_engine import (
    BlueprintInstance,
    BlueprintTemplate,
    SignalAdapterKind,
)

logger = logging.getLogger(__name__)

_MAX_HTTPS_RESPONSE_BYTES = 512 * 1024
_MAX_XML_BYTES = 512 * 1024
_MAX_FEED_URLS = 10
_MAX_FEED_ITEMS = 50
_MAX_TEXT_FIELD_CHARS = 500
_MAX_HTML_TAG_TEXT_CHARS = 2048
_DEFAULT_HTTP_TIMEOUT_SECONDS = 10.0
_ALLOWED_BROWSER_HOOK_CONTEXT_KEYS = frozenset({"max_bytes", "timeout_seconds", "read_only", "viewport"})
_CONNECTOR_ALLOWED_READERS = frozenset({"github", "gmail", "calendar", "slack", "m365", "repos"})
_NATIVE_SDK_READ_CAPABILITIES: Mapping[str, frozenset[str]] = {
    "slack": frozenset({"slack.channels.list", "slack.messages.read"}),
    "m365": frozenset({"m365.mail.read", "m365.calendar.read"}),
}
_DEFAULT_CONNECTOR_LIMIT = 20
_FAILED_SKIP_STATUSES = frozenset(
    {
        "degraded",
        "blocked",
        "unconfigured",
    }
)


class ResearchSourceStatus(StrEnum):
    """Honest outcome status for a single research source collection attempt."""

    COLLECTED = "collected"
    EMPTY = "empty"
    UNCONFIGURED = "unconfigured"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


class BrowserLaneSnapshotStatus(StrEnum):
    """Honest outcome status for a governed opt-in Browser Lane snapshot attempt."""

    COLLECTED = "collected"
    EMPTY = "empty"
    DISABLED = "disabled"
    UNCONFIGURED = "unconfigured"
    POLICY_BLOCKED = "policy_blocked"
    DEGRADED = "degraded"


class BrowserLaneSnapshotRequest(BaseModel):
    """Validated opt-in request for a governed Browser Lane snapshot."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=2048)
    enabled: bool = False
    consent_granted: bool = False
    max_bytes: int = Field(default=65536, ge=1024, le=_MAX_HTTPS_RESPONSE_BYTES)


class BrowserLaneSnapshotReceipt(BaseModel):
    """Typed receipt emitted for a Browser Lane snapshot hook attempt."""

    model_config = ConfigDict(extra="forbid")

    status: BrowserLaneSnapshotStatus
    url: str = Field(min_length=1, max_length=256)
    item_count: int = Field(ge=0)
    detail: str = Field(default="", max_length=500)
    collected_at: str


@dataclass(frozen=True)
class BrowserLaneSnapshotResult:
    """Normalized items paired with a governed Browser Lane snapshot receipt."""

    items: list[dict[str, Any]]
    receipt: BrowserLaneSnapshotReceipt


class SourceCollectionReceipt(BaseModel):
    """Typed receipt emitted for every external research source collection attempt."""

    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(min_length=1, max_length=128)
    template_id: str = Field(min_length=1, max_length=128)
    adapter_kind: SignalAdapterKind
    source_id: str = Field(min_length=1, max_length=256)
    status: ResearchSourceStatus
    item_count: int = Field(ge=0)
    detail: str = Field(default="", max_length=500)
    collected_at: str


@dataclass(frozen=True)
class SourceCollectionResult:
    """Normalized signal payload paired with its collection receipt."""

    payload: dict[str, Any]
    receipt: SourceCollectionReceipt


@dataclass(frozen=True)
class FetchedHttpResponse:
    """Bounded HTTP response returned by the default or injected HTTPS fetcher."""

    status_code: int
    headers: dict[str, str]
    content: bytes


class _BlockedSourceError(ValueError):
    """Raised with a safe typed reason code when a fetch violates a security boundary."""


class _DegradedSourceError(RuntimeError):
    """Raised with a safe typed reason code when an upstream source fails transiently."""


def _utc_now_iso() -> str:
    return get_clock().now(timezone.utc).isoformat()


def _truncate(value: Any, limit: int = _MAX_TEXT_FIELD_CHARS) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 3)].rstrip() + "..."


def _sanitize_url_for_receipt(raw_url: str) -> str:
    """Strip userinfo, query parameters, and fragments before placing a URL in receipts."""
    try:
        parsed = urlsplit(raw_url.strip())
    except ValueError:
        return "invalid_url"
    if not parsed.scheme or not parsed.hostname:
        return "invalid_url"
    hostname = parsed.hostname.lower()
    host_display = f"[{hostname}]" if ":" in hostname else hostname
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is not None and port != 443:
        netloc = f"{host_display}:{port}"
    else:
        netloc = host_display
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", "", ""))[:256]


def _classify_pinned_transport_error(exc: PinnedTransportError) -> str:
    """Map PinnedTransportError messages to safe typed codes without echoing URLs or secrets."""
    msg = str(exc).lower()
    if "redirect" in msg:
        return "redirect_blocked"
    if "port 443" in msg:
        return "non_443_port_forbidden"
    if "fragment" in msg:
        return "url_fragment_forbidden"
    if "credential" in msg:
        return "url_credentials_forbidden"
    if "non-global" in msg or "invalid address" in msg:
        return "non_global_address_blocked"
    if "https" in msg:
        return "non_https_scheme_forbidden"
    if "too large" in msg or "exceed" in msg or "byte" in msg or "limit" in msg:
        return "response_exceeds_byte_cap"
    if "did not resolve" in msg:
        return "dns_resolution_failed"
    return "pinned_transport_blocked"


def _run_async(coro: Any) -> Any:
    """Execute a coroutine from sync code while preserving contextvars."""
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


async def _resolve_maybe_awaitable_async(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def _strip_xml_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _find_child_text(element: ET.Element, *names: str) -> str:
    targets = {name.lower() for name in names}
    for child in element:
        if _strip_xml_tag(child.tag) in targets:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _find_atom_link(element: ET.Element) -> str:
    fallback = ""
    for child in element:
        if _strip_xml_tag(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or "").strip()
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if href and rel == "alternate":
            return href
        if href and not fallback:
            fallback = href
        text = "".join(child.itertext()).strip()
        if text and not fallback:
            fallback = text
    return fallback


def _decode_prefix_bom_safe(raw_bytes: bytes, max_chars: int = 256) -> str:
    sample = raw_bytes[: max_chars * 4]
    if sample.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return sample.decode("utf-32", errors="replace").lstrip()[:max_chars]
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return sample.decode("utf-16", errors="replace").lstrip()[:max_chars]
    if len(sample) >= 4 and sample[0] == 0x00 and sample[1] != 0x00 and sample[2] == 0x00:
        return sample.decode("utf-16-be", errors="replace").lstrip()[:max_chars]
    if len(sample) >= 4 and sample[0] != 0x00 and sample[1] == 0x00 and sample[3] == 0x00:
        return sample.decode("utf-16-le", errors="replace").lstrip()[:max_chars]
    if sample.startswith(codecs.BOM_UTF8):
        return sample[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace").lstrip()[:max_chars]
    return sample.decode("utf-8", errors="replace").lstrip()[:max_chars]


def _validate_xml_no_dtd_or_entities(raw_bytes: bytes) -> None:
    """Reject any DTD, entity, notation, or external entity declaration via expat."""
    parser = expat.ParserCreate()
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def _reject_doctype(*_args: Any, **_kwargs: Any) -> None:
        raise _BlockedSourceError("xml_dtd_or_entity_forbidden")

    def _reject_entity(*_args: Any, **_kwargs: Any) -> None:
        raise _BlockedSourceError("xml_dtd_or_entity_forbidden")

    def _reject_notation(*_args: Any, **_kwargs: Any) -> None:
        raise _BlockedSourceError("xml_dtd_or_entity_forbidden")

    def _reject_external_entity(*_args: Any, **_kwargs: Any) -> int:
        raise _BlockedSourceError("xml_dtd_or_entity_forbidden")

    parser.StartDoctypeDeclHandler = _reject_doctype
    parser.EntityDeclHandler = _reject_entity
    parser.NotationDeclHandler = _reject_notation
    parser.ExternalEntityRefHandler = _reject_external_entity

    try:
        parser.Parse(raw_bytes, True)
    except _BlockedSourceError:
        raise
    except expat.ExpatError as exc:
        raise _DegradedSourceError(f"xml_parse_error:code_{exc.code}") from exc


def _parse_xml_feed(raw_bytes: bytes, source_url: str) -> list[dict[str, Any]]:
    """Parse Atom or RSS XML safely after rejecting DTD/entity/notation declarations."""
    if len(raw_bytes) > _MAX_XML_BYTES:
        raise _BlockedSourceError("xml_payload_too_large")
    _validate_xml_no_dtd_or_entities(raw_bytes)
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise _DegradedSourceError("xml_parse_error") from exc

    items: list[dict[str, Any]] = []
    for elem in root.iter():
        tag = _strip_xml_tag(elem.tag)
        if tag == "entry":
            title = _truncate(_find_child_text(elem, "title"))
            link = _truncate(_find_atom_link(elem), 1024)
            entry_id = _truncate(_find_child_text(elem, "id") or link or title, 256)
            summary = _truncate(_find_child_text(elem, "summary", "content"))
            published = _truncate(_find_child_text(elem, "published", "updated"), 64)
            if title or link:
                items.append(
                    {
                        "id": entry_id,
                        "title": title or link,
                        "url": link or source_url,
                        "summary": summary,
                        "published_at": published,
                        "source_url": source_url,
                    }
                )
        elif tag == "item":
            title = _truncate(_find_child_text(elem, "title"))
            link = _truncate(_find_child_text(elem, "link"), 1024)
            guid = _truncate(_find_child_text(elem, "guid") or link or title, 256)
            summary = _truncate(_find_child_text(elem, "description", "summary"))
            published = _truncate(_find_child_text(elem, "pubdate", "date"), 64)
            if title or link:
                items.append(
                    {
                        "id": guid,
                        "title": title or link,
                        "url": link or source_url,
                        "summary": summary,
                        "published_at": published,
                        "source_url": source_url,
                    }
                )
        if len(items) >= _MAX_FEED_ITEMS:
            break
    return items


def _normalize_json_entry(entry: Mapping[str, Any], source_url: str, idx: int) -> dict[str, Any] | None:
    title = _truncate(entry.get("title") or entry.get("display_name") or entry.get("name") or "")
    raw_url = (
        entry.get("url")
        or entry.get("html_url")
        or entry.get("doi")
        or entry.get("external_url")
        or ""
    )
    url = _truncate(raw_url, 1024)
    if url.startswith("10."):
        url = f"https://doi.org/{url}"
    entry_id = _truncate(
        entry.get("id") or entry.get("paperId") or entry.get("capture_id") or url or title or f"item-{idx}",
        256,
    )
    raw_summary = (
        entry.get("summary")
        or entry.get("content_text")
        or entry.get("abstract")
        or entry.get("description")
        or ""
    )
    summary = _truncate(raw_summary)
    published = _truncate(
        entry.get("published_at")
        or entry.get("date_published")
        or entry.get("publication_date")
        or entry.get("year")
        or "",
        64,
    )
    if not (title or url or summary):
        return None
    return {
        "id": entry_id,
        "title": title or url or entry_id,
        "url": url or source_url,
        "summary": summary,
        "published_at": published,
        "source_url": source_url,
    }


def _parse_json_feed(raw_bytes: bytes, source_url: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise _DegradedSourceError("json_parse_error") from exc

    raw_items: Sequence[Any]
    if isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, dict):
        candidate = None
        for key in ("items", "results", "data", "entries"):
            val = parsed.get(key)
            if isinstance(val, list):
                candidate = val
                break
        if candidate is None:
            single = _normalize_json_entry(parsed, source_url, 0)
            return [single] if single is not None else []
        raw_items = candidate
    else:
        return []

    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items):
        if len(items) >= _MAX_FEED_ITEMS:
            break
        if isinstance(entry, Mapping):
            normalized = _normalize_json_entry(entry, source_url, idx)
            if normalized is not None:
                items.append(normalized)
    return items


class _HtmlLinkExtractor(HTMLParser):
    """Minimal safe HTML `<title>` and `<a>` link extractor with per-tag bounds."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._in_title = False
        self._current_href: str | None = None
        self._current_text: list[str] = []
        self._current_text_len = 0
        self.page_title: str = ""
        self.links: list[tuple[str, str]] = []
        self._seen_urls: set[str] = set()

    def _reset_text(self) -> None:
        self._current_text = []
        self._current_text_len = 0

    def _append_text(self, data: str) -> None:
        if self._current_text_len >= _MAX_HTML_TAG_TEXT_CHARS:
            return
        remaining = _MAX_HTML_TAG_TEXT_CHARS - self._current_text_len
        chunk = data[:remaining]
        self._current_text.append(chunk)
        self._current_text_len += len(chunk)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered == "title":
            self._in_title = True
            self._reset_text()
        elif lowered == "a":
            href = ""
            for key, value in attrs:
                if key.lower() == "href" and value:
                    href = value.strip()
                    break
            if href:
                resolved = urljoin(self._base_url, href)
                parsed = urlparse(resolved)
                if (
                    parsed.scheme.lower() in {"http", "https"}
                    and parsed.hostname
                    and parsed.username is None
                    and parsed.password is None
                    and "@" not in (parsed.netloc or "")
                ):
                    self._current_href = resolved
                    self._reset_text()
                else:
                    self._current_href = None
            else:
                self._current_href = None

    def handle_data(self, data: str) -> None:
        if self._in_title or self._current_href is not None:
            self._append_text(data)

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered == "title" and self._in_title:
            self._in_title = False
            if not self.page_title:
                self.page_title = _truncate("".join(self._current_text))
            self._reset_text()
        elif lowered == "a" and self._current_href is not None:
            href = self._current_href
            text = _truncate("".join(self._current_text))
            self._current_href = None
            self._reset_text()
            if href not in self._seen_urls and len(self.links) < _MAX_FEED_ITEMS:
                self._seen_urls.add(href)
                self.links.append((href, text))


def _parse_html_links(raw_bytes: bytes, source_url: str) -> list[dict[str, Any]]:
    parser = _HtmlLinkExtractor(source_url)
    parser.feed(raw_bytes.decode("utf-8", errors="replace"))
    parser.close()
    items: list[dict[str, Any]] = []
    for idx, (href, text) in enumerate(parser.links):
        items.append(
            {
                "id": f"link-{idx}:{href}"[:256],
                "title": text or parser.page_title or href,
                "url": href[:1024],
                "summary": parser.page_title if text and parser.page_title and text != parser.page_title else "",
                "published_at": "",
                "source_url": source_url,
            }
        )
    if not items and parser.page_title:
        items.append(
            {
                "id": f"page:{source_url}"[:256],
                "title": parser.page_title,
                "url": source_url,
                "summary": "",
                "published_at": "",
                "source_url": source_url,
            }
        )
    return items


def _looks_like_xml(raw_bytes: bytes, content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in {"application/xml", "text/xml", "application/atom+xml", "application/rss+xml"} or ct.endswith("+xml"):
        return True
    if "html" in ct:
        return False
    prefix = _decode_prefix_bom_safe(raw_bytes, max_chars=256).lower()
    return prefix.startswith(("<?xml", "<feed", "<rss", "<rdf:rdf"))


def _parse_feed_payload(raw_bytes: bytes, content_type: str, source_url: str) -> list[dict[str, Any]]:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    prefix = _decode_prefix_bom_safe(raw_bytes, max_chars=64)
    if ct == "application/json" or ct.endswith("+json") or prefix.startswith(("{", "[")):
        return _parse_json_feed(raw_bytes, source_url)
    if _looks_like_xml(raw_bytes, content_type):
        return _parse_xml_feed(raw_bytes, source_url)
    return _parse_html_links(raw_bytes, source_url)


def _validate_https_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise _BlockedSourceError("invalid_url")
    try:
        parsed = parse_public_https_url(url)
    except PinnedTransportError as exc:
        raise _BlockedSourceError(_classify_pinned_transport_error(exc)) from exc
    if "@" in (parsed.netloc or ""):
        raise _BlockedSourceError("url_credentials_forbidden")
    hostname = (parsed.hostname or "").lower()
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and (not literal_ip.is_global or literal_ip.is_multicast):
        raise _BlockedSourceError("non_global_address_blocked")
    decision = evaluate_site_access(url, resolve_dns=False)
    if not decision.allowed:
        raise _BlockedSourceError(f"site_policy_blocked:{decision.reason or 'denied'}")
    return url


def _validate_browser_lane_url(raw_url: str) -> str:
    """Strict Browser Lane URL check: public HTTPS + site policy + fail-closed DNS resolution."""
    url = _validate_https_url(raw_url)
    decision = evaluate_site_access(url, resolve_dns=True)
    if not decision.allowed:
        raise _BlockedSourceError(f"site_policy_blocked:{decision.reason or 'denied'}")
    resolved = decision.resolved_addresses
    if not resolved:
        import socket

        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        try:
            literal = ipaddress.ip_address(hostname)
            resolved = (str(literal),)
        except ValueError:
            try:
                infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise _BlockedSourceError("dns_resolution_failed") from exc
            resolved = tuple(str(info[4][0]) for info in infos if info[4])
    if not resolved:
        raise _BlockedSourceError("dns_resolution_failed")
    for addr in resolved:
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as exc:
            raise _BlockedSourceError("invalid_resolved_address") from exc
        if not ip.is_global or ip.is_multicast:
            raise _BlockedSourceError("non_global_address_blocked")
    return url


def _sanitize_browser_item_url(raw_url: Any) -> str | None:
    if not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return None
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    decision = evaluate_site_access(candidate, resolve_dns=False)
    if not decision.allowed:
        return None
    return _sanitize_url_for_receipt(candidate)


def _coerce_http_response(raw: Any) -> FetchedHttpResponse:
    if isinstance(raw, FetchedHttpResponse):
        return raw
    if isinstance(raw, tuple) and len(raw) == 3:
        status_code, headers, content = raw
        norm_headers = {str(k).lower(): str(v) for k, v in dict(headers).items()}
        raw_bytes = content if isinstance(content, (bytes, bytearray)) else str(content).encode("utf-8")
        return FetchedHttpResponse(status_code=int(status_code), headers=norm_headers, content=bytes(raw_bytes))
    if isinstance(raw, Mapping):
        status_code = int(raw.get("status_code", 200))
        headers_raw = raw.get("headers") or {}
        norm_headers = {str(k).lower(): str(v) for k, v in dict(headers_raw).items()}
        body = raw.get("content")
        if body is None:
            body = raw.get("body", b"")
        raw_bytes = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        return FetchedHttpResponse(status_code=status_code, headers=norm_headers, content=bytes(raw_bytes))
    raise _DegradedSourceError(f"unsupported_http_fetcher_response:{type(raw).__name__}")


def _normalize_items_payload(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return [{"title": _truncate(stripped, 200), "summary": _truncate(stripped, _MAX_TEXT_FIELD_CHARS)}]
        return _normalize_items_payload(parsed)
    if isinstance(raw, Mapping):
        raw_items = raw.get("items")
        if isinstance(raw_items, list):
            return [dict(item) for item in raw_items[:_MAX_FEED_ITEMS] if isinstance(item, Mapping)]
        return [dict(raw)]
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return [dict(item) for item in raw[:_MAX_FEED_ITEMS] if isinstance(item, Mapping)]
    return []


def _extract_mcp_target(instance: BlueprintInstance) -> tuple[str, str]:
    values = instance.input_values
    server = str(values.get("mcp_server") or values.get("server_id") or "").strip()
    tool = str(values.get("read_tool") or values.get("tool_name") or "").strip()
    return server, tool


def _extract_feed_urls(instance: BlueprintInstance) -> list[str]:
    values = instance.input_values
    raw_urls = values.get("feed_urls")
    if isinstance(raw_urls, list):
        return [str(u).strip() for u in raw_urls if isinstance(u, str) and str(u).strip()][:_MAX_FEED_URLS]
    for key in ("feed_url", "url"):
        single = values.get(key)
        if isinstance(single, str) and single.strip():
            return [single.strip()]
    return []


def _extract_connectors(instance: BlueprintInstance) -> list[str]:
    values = instance.input_values
    raw_list = values.get("connectors")
    if isinstance(raw_list, list):
        cleaned = [str(c).strip().lower() for c in raw_list if isinstance(c, str) and str(c).strip()]
        if cleaned:
            return cleaned[:10]
    single = values.get("connector")
    if isinstance(single, str) and single.strip():
        return [single.strip().lower()]
    return []


async def _read_local_connectors_async(
    connector_name: str,
    input_values: Mapping[str, Any],
) -> tuple[ResearchSourceStatus, list[dict[str, Any]], str]:
    """Read-only snapshot from existing local Seraph connector owners (zero external provider contact)."""
    from src.approval.runtime import get_current_trust_principal

    principal = get_current_trust_principal()
    if principal is None:
        return ResearchSourceStatus.UNCONFIGURED, [], f"connector:{connector_name}:no_operator_context"

    limit_raw = input_values.get("limit", _DEFAULT_CONNECTOR_LIMIT)
    try:
        limit = max(
            1,
            min(int(limit_raw) if not isinstance(limit_raw, bool) else _DEFAULT_CONNECTOR_LIMIT, _MAX_FEED_ITEMS),
        )
    except (TypeError, ValueError):
        limit = _DEFAULT_CONNECTOR_LIMIT

    if connector_name == "github":
        from src.tools.github_tools import _collect_window_items

        days_raw = input_values.get("days", 1)
        try:
            days = max(1, min(int(days_raw) if not isinstance(days_raw, bool) else 1, 7))
        except (TypeError, ValueError):
            days = 1
        source, error, collected = await _collect_window_items(principal=principal, days=days)
        if error is not None or source is None:
            return ResearchSourceStatus.UNCONFIGURED, [], "github_unconfigured"
        items = collected[:limit]
        status = ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY
        return status, items, f"github:{len(items)}_item(s)"

    if connector_name == "repos":
        return await _read_repos_composite_async(principal, input_values, limit)

    if connector_name in {"gmail", "calendar"}:
        return await _read_google_connector_bindings(connector_name, principal, limit)

    if connector_name in {"slack", "m365"}:
        return await _read_native_sdk_connector_evidence(connector_name, principal, limit)

    return ResearchSourceStatus.UNCONFIGURED, [], f"unsupported_connector:{connector_name}"


async def _read_repos_composite_async(
    principal: Any,
    input_values: Mapping[str, Any],
    limit: int,
) -> tuple[ResearchSourceStatus, list[dict[str, Any]], str]:
    """Composite read-only Git/PR collector over local GitHub & Forgejo DB records.

    Makes zero external network calls and spawns zero ``gh`` subprocesses.
    Never fabricates PR/commit records when a source is unconfigured,
    disconnected, or missing read consent.
    """
    from sqlalchemy import func
    from sqlmodel import col, select

    from src.db import engine as db_engine
    from src.db.models import (
        ForgejoConnection,
        GitHubActivityItem,
        GitHubActivitySource,
        GitHubFollowthroughConnection,
        OperatorIdentity,
        OperatorSession,
    )
    from src.integrations.forgejo_controls import read_consent_active

    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()
    if not principal_id:
        return ResearchSourceStatus.UNCONFIGURED, [], "repos:no_operator_context"

    raw_repos = input_values.get("repos")
    repo_filters = (
        {str(r).strip().lower() for r in raw_repos if isinstance(r, str) and r.strip()}
        if isinstance(raw_repos, list)
        else set()
    )

    items: list[dict[str, Any]] = []
    source_notes: list[str] = []
    degraded = False
    configured_any = False

    async with db_engine.get_session() as db:
        # 1. Resolve operator identity for GitHubActivitySource (local DB read only).
        identity_id: str | None = None
        if operator_session_id:
            sess = await db.get(OperatorSession, operator_session_id)
            if (
                sess is not None
                and sess.principal_id == principal_id
                and sess.revoked_at is None
                and not bool(sess.is_bearer_tombstone)
                and sess.operator_identity_id
            ):
                ident = await db.get(OperatorIdentity, sess.operator_identity_id)
                if ident is not None and ident.revoked_at is None:
                    identity_id = str(ident.id)

        if identity_id:
            gh_source = (
                await db.execute(
                    select(GitHubActivitySource)
                    .where(col(GitHubActivitySource.owner_identity_id) == identity_id)
                    .limit(1)
                )
            ).scalars().first()
            if gh_source is not None:
                configured_any = True
                if gh_source.state != "active" or gh_source.revoked_at is not None:
                    degraded = True
                    source_notes.append(f"github:{gh_source.state}")
                else:
                    gh_stmt = select(GitHubActivityItem).where(
                        col(GitHubActivityItem.owner_identity_id) == identity_id
                    )
                    if repo_filters:
                        gh_stmt = gh_stmt.where(
                            func.lower(col(GitHubActivityItem.repository)).in_(repo_filters)
                        )
                    gh_rows = (
                        await db.execute(
                            gh_stmt.order_by(
                                col(GitHubActivityItem.occurred_at).desc(),
                                col(GitHubActivityItem.id).asc(),
                            ).limit(limit)
                        )
                    ).scalars().all()
                    matched_gh = 0
                    for row in gh_rows:
                        repo_slug = str(row.repository or "")
                        items.append(
                            {
                                "id": f"github:{row.id}",
                                "title": f"[{row.kind}] {repo_slug}: {_truncate(row.title, 200)}",
                                "url": row.html_url,
                                "provider": "github",
                                "repository": repo_slug,
                                "kind": str(row.kind),
                                "number": row.number,
                                "occurred_at": row.occurred_at.isoformat() if row.occurred_at is not None else None,
                            }
                        )
                        matched_gh += 1
                    source_notes.append(f"github:{matched_gh}_item(s)")

        # Check GitHubFollowthroughConnection metadata if no GitHubActivitySource items were configured.
        if not any(note.startswith("github:") for note in source_notes):
            ft_rows = (
                await db.execute(
                    select(GitHubFollowthroughConnection)
                    .where(col(GitHubFollowthroughConnection.owner_principal_id) == principal_id)
                )
            ).scalars().all()
            if ft_rows:
                configured_any = True
                active_ft = [
                    r for r in ft_rows
                    if r.mode == "enabled" and r.consent_revoked_at is None
                ]
                if active_ft:
                    source_notes.append(f"github_followthrough:{len(active_ft)}_repo(s)_configured")
                else:
                    degraded = True
                    source_notes.append("github_followthrough:consent_revoked_or_disabled")

        # 2. Check ForgejoConnection (fixed-site read-only status; no local PR cache table).
        fj_row = (
            await db.execute(
                select(ForgejoConnection)
                .where(col(ForgejoConnection.owner_principal_id) == principal_id)
                .limit(1)
            )
        ).scalars().first()
        if fj_row is not None:
            configured_any = True
            if fj_row.state != "active":
                degraded = True
                source_notes.append(f"forgejo:{fj_row.state}")
            elif not read_consent_active(fj_row):
                degraded = True
                source_notes.append("forgejo:read_consent_required")
            else:
                source_notes.append("forgejo:connected_no_local_snapshot")

    if not configured_any:
        return ResearchSourceStatus.UNCONFIGURED, [], "repos:no_git_source_configured"
    if items:
        return ResearchSourceStatus.COLLECTED, items[:limit], "; ".join(source_notes)
    if degraded:
        return ResearchSourceStatus.DEGRADED, [], "; ".join(source_notes)
    return ResearchSourceStatus.EMPTY, [], "; ".join(source_notes)


async def _read_native_sdk_connector_evidence(
    connector_name: str,
    principal: Any,
    limit: int,
) -> tuple[ResearchSourceStatus, list[dict[str, Any]], str]:
    """Read-only metadata snapshot from local ConnectorEvidence for Slack/M365 (zero external contact)."""
    from sqlalchemy import select as sa_select
    from sqlmodel import col, select

    from config.settings import settings
    from src.db import engine as db_engine
    from src.db.models import ConnectorConnection, ConnectorEvidence, ConnectorGrant

    enabled_attr = f"{connector_name}_connector_enabled"
    if not bool(getattr(settings, enabled_attr, False)):
        return ResearchSourceStatus.UNCONFIGURED, [], f"{connector_name}_connector_disabled"

    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()
    if not principal_id or not operator_session_id:
        return ResearchSourceStatus.UNCONFIGURED, [], f"{connector_name}_operator_binding_missing"

    async with db_engine.get_session() as db:
        conns = (
            await db.execute(
                select(ConnectorConnection).where(
                    col(ConnectorConnection.owner_principal_id) == principal_id,
                    col(ConnectorConnection.connector_id) == connector_name,
                    col(ConnectorConnection.state) == "ready",
                )
            )
        ).scalars().all()
        if not conns:
            return ResearchSourceStatus.UNCONFIGURED, [], f"{connector_name}_not_connected"
        conn_revisions = {c.connection_id: int(c.revision) for c in conns}
        conn_ids = set(conn_revisions.keys())
        read_caps = _NATIVE_SDK_READ_CAPABILITIES.get(connector_name, frozenset())
        grants = (
            await db.execute(
                select(ConnectorGrant).where(
                    col(ConnectorGrant.owner_principal_id) == principal_id,
                    col(ConnectorGrant.connector_id) == connector_name,
                    col(ConnectorGrant.connection_id).in_(conn_ids),
                    col(ConnectorGrant.capability_id).in_(read_caps),
                    col(ConnectorGrant.state) == "active",
                )
            )
        ).scalars().all()
        valid_grants = [
            g for g in grants if int(g.connection_revision) == conn_revisions.get(g.connection_id)
        ]
        if not valid_grants:
            return ResearchSourceStatus.UNCONFIGURED, [], f"{connector_name}_read_consent_required"
        granted_conn_ids = {g.connection_id for g in valid_grants}
        granted_caps = {g.capability_id for g in valid_grants}
        rows = (
            await db.execute(
                sa_select(
                    col(ConnectorEvidence.evidence_id),
                    col(ConnectorEvidence.connection_id),
                    col(ConnectorEvidence.capability_id),
                    col(ConnectorEvidence.data_class),
                    col(ConnectorEvidence.dedupe_digest),
                    col(ConnectorEvidence.created_at),
                )
                .where(
                    col(ConnectorEvidence.owner_principal_id) == principal_id,
                    col(ConnectorEvidence.connector_id) == connector_name,
                    col(ConnectorEvidence.connection_id).in_(granted_conn_ids),
                    col(ConnectorEvidence.capability_id).in_(granted_caps),
                    col(ConnectorEvidence.purged_at).is_(None),
                )
                .order_by(col(ConnectorEvidence.created_at).desc(), col(ConnectorEvidence.evidence_id).asc())
                .limit(limit)
            )
        ).all()
        items = [
            {
                "id": str(row[0]),
                "title": f"{connector_name} {row[2]} update",
                "connector": connector_name,
                "connection_id": str(row[1]),
                "capability_id": str(row[2]),
                "data_class": str(row[3]),
                "dedupe_digest": str(row[4]),
                "created_at": row[5].isoformat() if row[5] is not None else None,
            }
            for row in rows
        ]
    status = ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY
    return status, items, f"{connector_name}:{len(items)}_item(s)"


async def _read_google_connector_bindings(
    connector_name: str,
    principal: Any,
    limit: int,
) -> tuple[ResearchSourceStatus, list[dict[str, Any]], str]:
    from sqlalchemy import select as sa_select
    from sqlmodel import col, select

    from src.db import engine as db_engine
    from src.db.models import (
        CalendarEventBinding,
        CalendarReadConsent,
        GoogleServiceConnection,
        MailMessageBinding,
        MailReadConsent,
    )
    from src.integrations.gmail_read import GMAIL_SERVICE
    from src.tools._personal_ops_auth import aware_utc, safe_utc_iso

    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()
    if not principal_id or not operator_session_id:
        return ResearchSourceStatus.UNCONFIGURED, [], f"{connector_name}_operator_binding_missing"

    service_name = GMAIL_SERVICE if connector_name == "gmail" else "calendar_readonly"
    now = get_clock().now(timezone.utc)
    async with db_engine.get_session() as db:
        conns = (
            await db.execute(
                select(GoogleServiceConnection).where(
                    col(GoogleServiceConnection.owner_principal_id) == principal_id,
                    col(GoogleServiceConnection.owner_session_id) == operator_session_id,
                    col(GoogleServiceConnection.service) == service_name,
                    col(GoogleServiceConnection.state) == "active",
                )
            )
        ).scalars().all()
        if not conns:
            return ResearchSourceStatus.UNCONFIGURED, [], f"{connector_name}_not_connected"
        conn_revisions: dict[str, int] = {c.connection_id: int(c.revision) for c in conns}
        conn_ids = set(conn_revisions.keys())

        if connector_name == "gmail":
            consents = (
                await db.execute(
                    select(MailReadConsent).where(
                        col(MailReadConsent.owner_principal_id) == principal_id,
                        col(MailReadConsent.owner_session_id) == operator_session_id,
                        col(MailReadConsent.connection_id).in_(conn_ids),
                        col(MailReadConsent.state) == "active",
                        col(MailReadConsent.source_read_allowed) == True,  # noqa: E712
                    )
                )
            ).scalars().all()
            valid_consents = {
                c.consent_id: (c.connection_id, int(c.connection_revision), int(c.revision))
                for c in consents
                if int(c.connection_revision) == conn_revisions.get(c.connection_id)
                and (exp := aware_utc(c.expires_at)) is not None
                and exp > now
            }
            if not valid_consents:
                return ResearchSourceStatus.UNCONFIGURED, [], "gmail_read_consent_required"
            rows = (
                await db.execute(
                    sa_select(
                        col(MailMessageBinding.message_binding_id),
                        col(MailMessageBinding.connection_id),
                        col(MailMessageBinding.connection_revision),
                        col(MailMessageBinding.source_consent_id),
                        col(MailMessageBinding.source_consent_revision),
                        col(MailMessageBinding.message_key),
                        col(MailMessageBinding.thread_key),
                        col(MailMessageBinding.received_at),
                        col(MailMessageBinding.status),
                    )
                    .where(
                        col(MailMessageBinding.owner_principal_id) == principal_id,
                        col(MailMessageBinding.owner_session_id) == operator_session_id,
                        col(MailMessageBinding.connection_id).in_(conn_ids),
                        col(MailMessageBinding.source_consent_id).in_(set(valid_consents.keys())),
                        col(MailMessageBinding.status).notin_(("deleted", "redacted")),
                    )
                    .order_by(col(MailMessageBinding.received_at).desc())
                    .limit(limit)
                )
            ).all()
            items = []
            for row in rows:
                conn_id = str(row[1])
                conn_rev = int(row[2])
                consent_id = str(row[3])
                consent_rev = row[4]
                expected = valid_consents.get(consent_id)
                if (
                    expected is None
                    or consent_rev is None
                    or (conn_id, conn_rev, int(consent_rev)) != expected
                ):
                    continue
                items.append(
                    {
                        "id": str(row[0]),
                        "title": f"Gmail message {row[5]}",
                        "connector": "gmail",
                        "connection_id": conn_id,
                        "thread_key": str(row[6]),
                        "received_at": safe_utc_iso(row[7]) if row[7] is not None else None,
                        "status": str(row[8]),
                    }
                )
        else:
            consents_cal = (
                await db.execute(
                    select(CalendarReadConsent).where(
                        col(CalendarReadConsent.owner_principal_id) == principal_id,
                        col(CalendarReadConsent.owner_session_id) == operator_session_id,
                        col(CalendarReadConsent.connection_id).in_(conn_ids),
                        col(CalendarReadConsent.state) == "active",
                    )
                )
            ).scalars().all()
            valid_cal_consents = {
                c.consent_id: (c.connection_id, int(c.connection_revision), int(c.revision))
                for c in consents_cal
                if int(c.connection_revision) == conn_revisions.get(c.connection_id)
                and (exp := aware_utc(c.expires_at)) is not None
                and exp > now
            }
            if not valid_cal_consents:
                return ResearchSourceStatus.UNCONFIGURED, [], "calendar_read_consent_required"
            rows_cal = (
                await db.execute(
                    sa_select(
                        col(CalendarEventBinding.event_binding_id),
                        col(CalendarEventBinding.connection_id),
                        col(CalendarEventBinding.connection_revision),
                        col(CalendarEventBinding.consent_id),
                        col(CalendarEventBinding.consent_revision),
                        col(CalendarEventBinding.event_key),
                        col(CalendarEventBinding.fetched_at),
                        col(CalendarEventBinding.state),
                    )
                    .where(
                        col(CalendarEventBinding.owner_principal_id) == principal_id,
                        col(CalendarEventBinding.owner_session_id) == operator_session_id,
                        col(CalendarEventBinding.connection_id).in_(conn_ids),
                        col(CalendarEventBinding.consent_id).in_(set(valid_cal_consents.keys())),
                        col(CalendarEventBinding.state) != "revoked",
                    )
                    .order_by(col(CalendarEventBinding.fetched_at).desc())
                    .limit(limit)
                )
            ).all()
            items = []
            for cal_row in rows_cal:
                conn_id = str(cal_row[1])
                conn_rev = int(cal_row[2])
                consent_id = str(cal_row[3])
                consent_rev = int(cal_row[4])
                expected = valid_cal_consents.get(consent_id)
                if expected is None or (conn_id, conn_rev, consent_rev) != expected:
                    continue
                items.append(
                    {
                        "id": str(cal_row[0]),
                        "title": f"Calendar event {cal_row[5]}",
                        "connector": "calendar",
                        "connection_id": conn_id,
                        "fetched_at": safe_utc_iso(cal_row[6]),
                        "status": str(cal_row[7]),
                    }
                )

    status = ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY
    return status, items, f"{connector_name}:{len(items)}_item(s)"


class ResearchSourceCollector:
    """Deterministic collector wiring MCP, pinned HTTPS, and local connector reads."""

    def __init__(
        self,
        *,
        mcp_caller: Callable[[str, str, dict[str, Any]], Any] | None = None,
        http_fetcher: Callable[[str], Any] | None = None,
        connector_reader: Callable[[str, Mapping[str, Any]], Any] | None = None,
        repo_reader: Callable[[Sequence[str], Mapping[str, Any]], Any] | None = None,
        browser_snapshot_hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
        allowed_connectors: frozenset[str] | None = None,
        timeout_seconds: float = _DEFAULT_HTTP_TIMEOUT_SECONDS,
        max_response_bytes: int = _MAX_HTTPS_RESPONSE_BYTES,
    ) -> None:
        self._mcp_caller = mcp_caller
        self._http_fetcher = http_fetcher
        self._connector_reader = connector_reader
        self._repo_reader = repo_reader
        self._browser_snapshot_hook = browser_snapshot_hook
        self._allowed_connectors = (
            frozenset(c.strip().lower() for c in allowed_connectors if c.strip())
            if allowed_connectors is not None
            else None
        )
        self._timeout_seconds = max(0.5, min(float(timeout_seconds), 60.0))
        self._max_response_bytes = max(1024, min(int(max_response_bytes), _MAX_HTTPS_RESPONSE_BYTES))

    async def collect_browser_lane_snapshot_async(
        self,
        req: BrowserLaneSnapshotRequest,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> BrowserLaneSnapshotResult:
        """Execute a strictly opt-in, policy-gated Browser Lane snapshot hook.

        Disabled by default; requires both ``enabled=True`` and ``consent_granted=True``,
        enforces public HTTPS URL & site-policy checks, and returns honest typed
        status when the lane or hook is unavailable.
        """
        safe_url = _sanitize_url_for_receipt(req.url)
        if not req.enabled:
            return BrowserLaneSnapshotResult(
                items=[],
                receipt=BrowserLaneSnapshotReceipt(
                    status=BrowserLaneSnapshotStatus.DISABLED,
                    url=safe_url,
                    item_count=0,
                    detail="browser_lane_disabled",
                    collected_at=_utc_now_iso(),
                ),
            )
        if not req.consent_granted:
            return BrowserLaneSnapshotResult(
                items=[],
                receipt=BrowserLaneSnapshotReceipt(
                    status=BrowserLaneSnapshotStatus.POLICY_BLOCKED,
                    url=safe_url,
                    item_count=0,
                    detail="browser_lane_consent_required",
                    collected_at=_utc_now_iso(),
                ),
            )
        try:
            validated_url = _validate_browser_lane_url(req.url)
        except _BlockedSourceError as exc:
            return BrowserLaneSnapshotResult(
                items=[],
                receipt=BrowserLaneSnapshotReceipt(
                    status=BrowserLaneSnapshotStatus.POLICY_BLOCKED,
                    url=safe_url,
                    item_count=0,
                    detail=str(exc),
                    collected_at=_utc_now_iso(),
                ),
            )

        if self._browser_snapshot_hook is None:
            return BrowserLaneSnapshotResult(
                items=[],
                receipt=BrowserLaneSnapshotReceipt(
                    status=BrowserLaneSnapshotStatus.UNCONFIGURED,
                    url=safe_url,
                    item_count=0,
                    detail="browser_lane_unavailable",
                    collected_at=_utc_now_iso(),
                ),
            )

        hook_context: dict[str, Any] = {"max_bytes": req.max_bytes}
        if context:
            for key, value in context.items():
                if key in _ALLOWED_BROWSER_HOOK_CONTEXT_KEYS and isinstance(value, (str, int, float, bool)):
                    hook_context[key] = value
        hook_context["max_bytes"] = req.max_bytes
        try:
            raw_output = await _resolve_maybe_awaitable_async(
                self._browser_snapshot_hook(validated_url, hook_context)
            )
        except Exception as exc:
            return BrowserLaneSnapshotResult(
                items=[],
                receipt=BrowserLaneSnapshotReceipt(
                    status=BrowserLaneSnapshotStatus.DEGRADED,
                    url=safe_url,
                    item_count=0,
                    detail=f"browser_lane_error:{type(exc).__name__}",
                    collected_at=_utc_now_iso(),
                ),
            )

        # Enforce strict response byte cap before normalizing.
        if isinstance(raw_output, (bytes, bytearray)):
            encoded_len = len(raw_output)
        elif isinstance(raw_output, str):
            encoded_len = len(raw_output.encode("utf-8"))
        else:
            try:
                encoded_len = len(json.dumps(raw_output, ensure_ascii=False).encode("utf-8"))
            except (TypeError, ValueError):
                return BrowserLaneSnapshotResult(
                    items=[],
                    receipt=BrowserLaneSnapshotReceipt(
                        status=BrowserLaneSnapshotStatus.DEGRADED,
                        url=safe_url,
                        item_count=0,
                        detail="browser_lane_unserializable_response",
                        collected_at=_utc_now_iso(),
                    ),
                )
        if encoded_len > req.max_bytes:
            return BrowserLaneSnapshotResult(
                items=[],
                receipt=BrowserLaneSnapshotReceipt(
                    status=BrowserLaneSnapshotStatus.DEGRADED,
                    url=safe_url,
                    item_count=0,
                    detail="browser_lane_response_too_large",
                    collected_at=_utc_now_iso(),
                ),
            )

        # Check item count cap before silent truncation (including JSON strings).
        count_source: Any = raw_output
        if isinstance(raw_output, str):
            stripped_raw = raw_output.strip()
            if stripped_raw.startswith(("{", "[")):
                try:
                    count_source = json.loads(stripped_raw)
                except json.JSONDecodeError:
                    count_source = raw_output
        raw_count = 0
        if isinstance(count_source, Mapping) and isinstance(count_source.get("items"), list):
            raw_count = len(count_source["items"])
        elif isinstance(count_source, Sequence) and not isinstance(count_source, (str, bytes, bytearray)):
            raw_count = len(count_source)
        if raw_count > _MAX_FEED_ITEMS:
            return BrowserLaneSnapshotResult(
                items=[],
                receipt=BrowserLaneSnapshotReceipt(
                    status=BrowserLaneSnapshotStatus.DEGRADED,
                    url=safe_url,
                    item_count=0,
                    detail="browser_lane_too_many_items",
                    collected_at=_utc_now_iso(),
                ),
            )

        normalized_items = _normalize_items_payload(raw_output)
        items: list[dict[str, Any]] = []
        for entry in normalized_items:
            cleaned = dict(entry)
            if "url" in cleaned:
                sanitized = _sanitize_browser_item_url(cleaned.get("url"))
                if sanitized is None:
                    cleaned.pop("url", None)
                else:
                    cleaned["url"] = sanitized
            items.append(cleaned)

        status = BrowserLaneSnapshotStatus.COLLECTED if items else BrowserLaneSnapshotStatus.EMPTY
        return BrowserLaneSnapshotResult(
            items=items,
            receipt=BrowserLaneSnapshotReceipt(
                status=status,
                url=safe_url,
                item_count=len(items),
                detail=f"browser_lane:{len(items)}_item(s)",
                collected_at=_utc_now_iso(),
            ),
        )

    def _receipt(
        self,
        instance: BlueprintInstance,
        template: BlueprintTemplate,
        *,
        source_id: str,
        status: ResearchSourceStatus,
        item_count: int,
        detail: str = "",
    ) -> SourceCollectionReceipt:
        return SourceCollectionReceipt(
            instance_id=instance.instance_id,
            template_id=template.template_id,
            adapter_kind=template.signal_adapter,
            source_id=source_id[:256] or instance.instance_id,
            status=status,
            item_count=max(0, item_count),
            detail=_truncate(detail, 500),
            collected_at=_utc_now_iso(),
        )

    def collect(
        self,
        instance: BlueprintInstance,
        template: BlueprintTemplate,
    ) -> SourceCollectionResult:
        """Synchronous convenience wrapper around `collect_async` for sync callers/tests."""
        return _run_async(self.collect_async(instance, template))

    async def collect_async(
        self,
        instance: BlueprintInstance,
        template: BlueprintTemplate,
    ) -> SourceCollectionResult:
        """Collect normalized read-only signal payload and an honest receipt asynchronously."""
        if template.signal_adapter is SignalAdapterKind.MCP_READ_SNAPSHOT:
            return await self._collect_mcp_async(instance, template)
        if template.signal_adapter is SignalAdapterKind.HTTPS_PINNED:
            return await self._collect_https_pinned_async(instance, template)
        if template.signal_adapter is SignalAdapterKind.CONNECTOR_READ:
            return await self._collect_connector_async(instance, template)
        return SourceCollectionResult(
            payload={"items": []},
            receipt=self._receipt(
                instance,
                template,
                source_id=template.signal_adapter.value,
                status=ResearchSourceStatus.UNCONFIGURED,
                item_count=0,
                detail=f"no_collector_for_adapter:{template.signal_adapter.value}",
            ),
        )

    async def _collect_mcp_async(
        self,
        instance: BlueprintInstance,
        template: BlueprintTemplate,
    ) -> SourceCollectionResult:
        server_name, tool_name = _extract_mcp_target(instance)
        if not server_name or not tool_name:
            return SourceCollectionResult(
                payload={"items": []},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id="mcp:unconfigured",
                    status=ResearchSourceStatus.UNCONFIGURED,
                    item_count=0,
                    detail="mcp_server_or_tool_unconfigured",
                ),
            )

        source_id = f"mcp:{server_name}/{tool_name}"
        arguments: dict[str, Any] = {}
        raw_keywords = instance.input_values.get("keywords")
        if isinstance(raw_keywords, list) and raw_keywords:
            arguments["keywords"] = [str(k) for k in raw_keywords if isinstance(k, str) and k.strip()]

        if self._mcp_caller is not None:
            try:
                raw_output = await _resolve_maybe_awaitable_async(self._mcp_caller(server_name, tool_name, arguments))
            except Exception as exc:
                return SourceCollectionResult(
                    payload={"items": []},
                    receipt=self._receipt(
                        instance,
                        template,
                        source_id=source_id,
                        status=ResearchSourceStatus.DEGRADED,
                        item_count=0,
                        detail=f"mcp_call_failed:{type(exc).__name__}",
                    ),
                )
            items = _normalize_items_payload(raw_output)
            status = ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY
            return SourceCollectionResult(
                payload={"items": items},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id=source_id,
                    status=status,
                    item_count=len(items),
                    detail=f"collected:{len(items)}_item(s)",
                ),
            )

        # Enforce MCP policy mode before touching local or mesh MCP servers.
        from src.tools.mcp_manager import MCPToolNotAllowed, mcp_manager
        from src.tools.policy import get_current_mcp_policy_mode

        policy_mode = get_current_mcp_policy_mode()
        if policy_mode == "disabled":
            return SourceCollectionResult(
                payload={"items": []},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id=source_id,
                    status=ResearchSourceStatus.BLOCKED,
                    item_count=0,
                    detail="mcp_policy_disabled",
                ),
            )

        # Default path 1: local connected mcp_manager server (never falls through on denial/error).
        if mcp_manager.is_connected(server_name):
            allowed_names = mcp_manager.allowed_tool_names(server_name)
            if allowed_names is None:
                return SourceCollectionResult(
                    payload={"items": []},
                    receipt=self._receipt(
                        instance,
                        template,
                        source_id=source_id,
                        status=ResearchSourceStatus.BLOCKED,
                        item_count=0,
                        detail="mcp_unmanaged_or_unpinned_server",
                    ),
                )
            server_tools = mcp_manager.get_server_tools(server_name)
            matched = next(
                (tool for tool in server_tools if str(getattr(tool, "name", "")) == tool_name),
                None,
            )
            if matched is None:
                return SourceCollectionResult(
                    payload={"items": []},
                    receipt=self._receipt(
                        instance,
                        template,
                        source_id=source_id,
                        status=ResearchSourceStatus.BLOCKED,
                        item_count=0,
                        detail="mcp_tool_not_allowed",
                    ),
                )
            try:
                mcp_manager.verify_tool_allowed_for_execution(server_name, tool_name, tool=matched)
            except MCPToolNotAllowed as exc:
                return SourceCollectionResult(
                    payload={"items": []},
                    receipt=self._receipt(
                        instance,
                        template,
                        source_id=source_id,
                        status=ResearchSourceStatus.BLOCKED,
                        item_count=0,
                        detail=f"mcp_tool_denied:{exc.code}",
                    ),
                )
            if mcp_manager.tool_always_asks(server_name, tool_name):
                return SourceCollectionResult(
                    payload={"items": []},
                    receipt=self._receipt(
                        instance,
                        template,
                        source_id=source_id,
                        status=ResearchSourceStatus.BLOCKED,
                        item_count=0,
                        detail="mcp_tool_not_verified_readonly",
                    ),
                )
            try:
                raw_local = await _resolve_maybe_awaitable_async(matched(**arguments))
            except Exception as exc:
                return SourceCollectionResult(
                    payload={"items": []},
                    receipt=self._receipt(
                        instance,
                        template,
                        source_id=source_id,
                        status=ResearchSourceStatus.DEGRADED,
                        item_count=0,
                        detail=f"local_mcp_failed:{type(exc).__name__}",
                    ),
                )
            items = _normalize_items_payload(raw_local)
            status = ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY
            return SourceCollectionResult(
                payload={"items": items},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id=source_id,
                    status=status,
                    item_count=len(items),
                    detail=f"collected_local:{len(items)}_item(s)",
                ),
            )

        # Default path 2: paired Edge Mesh node advertising the server/tool.
        try:
            from src.approval.runtime import get_current_operator
            from src.nodes.mesh import (
                MeshDispatchAction,
                MeshError,
                MeshNodeStatus,
                build_device_mesh,
                dispatch_to_mesh_node,
            )

            operator = get_current_operator()
            if operator is not None:
                snapshot = build_device_mesh(operator)
                node = next(
                    (
                        candidate
                        for candidate in snapshot.nodes
                        if candidate.paired
                        and not candidate.revoked
                        and candidate.can_dispatch
                        and server_name in candidate.mcp_servers
                    ),
                    None,
                )
                if node is not None:
                    node_source_id = f"{source_id}@{node.node_id}"
                    if node.status is not MeshNodeStatus.ONLINE:
                        return SourceCollectionResult(
                            payload={"items": []},
                            receipt=self._receipt(
                                instance,
                                template,
                                source_id=node_source_id,
                                status=ResearchSourceStatus.DEGRADED,
                                item_count=0,
                                detail="mesh_node_offline",
                            ),
                        )
                    allowed_names = mcp_manager.allowed_tool_names(server_name)
                    if allowed_names is None or tool_name not in allowed_names:
                        return SourceCollectionResult(
                            payload={"items": []},
                            receipt=self._receipt(
                                instance,
                                template,
                                source_id=node_source_id,
                                status=ResearchSourceStatus.BLOCKED,
                                item_count=0,
                                detail="mcp_tool_unpinned_on_mesh",
                            ),
                        )
                    try:
                        mcp_manager.verify_tool_allowed_for_execution(server_name, tool_name)
                    except MCPToolNotAllowed as exc:
                        return SourceCollectionResult(
                            payload={"items": []},
                            receipt=self._receipt(
                                instance,
                                template,
                                source_id=node_source_id,
                                status=ResearchSourceStatus.BLOCKED,
                                item_count=0,
                                detail=f"mcp_tool_denied:{exc.code}",
                            ),
                        )
                    if mcp_manager.tool_always_asks(server_name, tool_name):
                        return SourceCollectionResult(
                            payload={"items": []},
                            receipt=self._receipt(
                                instance,
                                template,
                                source_id=node_source_id,
                                status=ResearchSourceStatus.BLOCKED,
                                item_count=0,
                                detail="mcp_tool_not_verified_readonly",
                            ),
                        )
                    # Do NOT pass confirmed=True for background/unconfirmed mesh dispatch.
                    try:
                        dispatch_result = await dispatch_to_mesh_node(
                            operator,
                            node.node_id,
                            action=MeshDispatchAction.MCP_TOOL,
                            server_name=server_name,
                            tool_name=tool_name,
                            arguments=arguments,
                            confirmed=False,
                        )
                    except MeshError as exc:
                        mesh_status = (
                            ResearchSourceStatus.BLOCKED
                            if exc.status_code == 403
                            else ResearchSourceStatus.DEGRADED
                        )
                        return SourceCollectionResult(
                            payload={"items": []},
                            receipt=self._receipt(
                                instance,
                                template,
                                source_id=node_source_id,
                                status=mesh_status,
                                item_count=0,
                                detail=f"mesh_dispatch_denied:{exc.code}",
                            ),
                        )
                    items = _normalize_items_payload(dispatch_result.output)
                    status = ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY
                    return SourceCollectionResult(
                        payload={"items": items},
                        receipt=self._receipt(
                            instance,
                            template,
                            source_id=node_source_id,
                            status=status,
                            item_count=len(items),
                            detail=f"collected_mesh:{len(items)}_item(s)",
                        ),
                    )
        except Exception as exc:
            return SourceCollectionResult(
                payload={"items": []},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id=source_id,
                    status=ResearchSourceStatus.DEGRADED,
                    item_count=0,
                    detail=f"mesh_mcp_failed:{type(exc).__name__}",
                ),
            )

        return SourceCollectionResult(
            payload={"items": []},
            receipt=self._receipt(
                instance,
                template,
                source_id=source_id,
                status=ResearchSourceStatus.UNCONFIGURED,
                item_count=0,
                detail="mcp_server_not_connected",
            ),
        )

    async def _collect_https_pinned_async(
        self,
        instance: BlueprintInstance,
        template: BlueprintTemplate,
    ) -> SourceCollectionResult:
        feed_urls = _extract_feed_urls(instance)
        if not feed_urls:
            return SourceCollectionResult(
                payload={"items": []},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id="https_pinned:unconfigured",
                    status=ResearchSourceStatus.UNCONFIGURED,
                    item_count=0,
                    detail="no_https_feed_urls_configured",
                ),
            )

        collected_items: list[dict[str, Any]] = []
        blocked_reasons: list[str] = []
        degraded_reasons: list[str] = []
        succeeded_urls = 0

        for raw_url in feed_urls:
            safe_label = _sanitize_url_for_receipt(raw_url)
            try:
                url = _validate_https_url(raw_url)
                if self._http_fetcher is not None:
                    response = _coerce_http_response(await _resolve_maybe_awaitable_async(self._http_fetcher(url)))
                else:
                    pinned = await fetch_pinned_https(
                        url,
                        timeout_seconds=self._timeout_seconds,
                        max_bytes=self._max_response_bytes,
                    )
                    response = FetchedHttpResponse(
                        status_code=pinned.status_code,
                        headers={str(k).lower(): str(v) for k, v in pinned.headers.items()},
                        content=pinned.content,
                    )
                if 300 <= response.status_code < 400 or "location" in response.headers:
                    raise _BlockedSourceError(f"redirect_blocked:{response.status_code}")
                if len(response.content) > self._max_response_bytes:
                    raise _BlockedSourceError("response_exceeds_byte_cap")
                if not (200 <= response.status_code < 300):
                    raise _DegradedSourceError(f"http_status_{response.status_code}")
                parsed_items = _parse_feed_payload(
                    response.content,
                    response.headers.get("content-type", ""),
                    url,
                )
                succeeded_urls += 1
                remaining = _MAX_FEED_ITEMS - len(collected_items)
                if remaining > 0:
                    collected_items.extend(parsed_items[:remaining])
            except _BlockedSourceError as exc:
                blocked_reasons.append(f"{safe_label}:{exc}")
            except PinnedTransportError as exc:
                blocked_reasons.append(f"{safe_label}:{_classify_pinned_transport_error(exc)}")
            except _DegradedSourceError as exc:
                degraded_reasons.append(f"{safe_label}:{exc}")
            except Exception as exc:
                degraded_reasons.append(f"{safe_label}:{type(exc).__name__}")

        source_id = (
            _sanitize_url_for_receipt(feed_urls[0])
            if len(feed_urls) == 1
            else f"https_pinned:{len(feed_urls)}_feeds"
        )
        if collected_items:
            notes = [f"collected:{len(collected_items)}_item(s)_from_{succeeded_urls}/{len(feed_urls)}"]
            if blocked_reasons:
                notes.append(f"blocked:{len(blocked_reasons)}")
            if degraded_reasons:
                notes.append(f"degraded:{len(degraded_reasons)}")
            return SourceCollectionResult(
                payload={"items": collected_items},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id=source_id,
                    status=ResearchSourceStatus.COLLECTED,
                    item_count=len(collected_items),
                    detail=" ".join(notes),
                ),
            )
        if blocked_reasons and succeeded_urls == 0:
            return SourceCollectionResult(
                payload={"items": []},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id=source_id,
                    status=ResearchSourceStatus.BLOCKED,
                    item_count=0,
                    detail="; ".join(blocked_reasons),
                ),
            )
        if degraded_reasons and succeeded_urls == 0:
            return SourceCollectionResult(
                payload={"items": []},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id=source_id,
                    status=ResearchSourceStatus.DEGRADED,
                    item_count=0,
                    detail="; ".join(degraded_reasons),
                ),
            )
        return SourceCollectionResult(
            payload={"items": []},
            receipt=self._receipt(
                instance,
                template,
                source_id=source_id,
                status=ResearchSourceStatus.EMPTY,
                item_count=0,
                detail=f"empty:{succeeded_urls}/{len(feed_urls)}_feeds",
            ),
        )

    async def _collect_connector_async(
        self,
        instance: BlueprintInstance,
        template: BlueprintTemplate,
    ) -> SourceCollectionResult:
        connectors = _extract_connectors(instance)
        if not connectors:
            return SourceCollectionResult(
                payload={"items": []},
                receipt=self._receipt(
                    instance,
                    template,
                    source_id="connector:unconfigured",
                    status=ResearchSourceStatus.UNCONFIGURED,
                    item_count=0,
                    detail="no_connector_configured",
                ),
            )

        all_items: list[dict[str, Any]] = []
        statuses: list[ResearchSourceStatus] = []
        details: list[str] = []

        for connector_name in connectors:
            if connector_name == "repos" and self._repo_reader is not None:
                if (
                    self._allowed_connectors is not None
                    and connector_name not in self._allowed_connectors
                ):
                    statuses.append(ResearchSourceStatus.BLOCKED)
                    details.append("repos:connector_not_in_delegated_grant")
                    continue
                raw_repos = instance.input_values.get("repos")
                repo_list = (
                    [str(r).strip() for r in raw_repos if isinstance(r, str) and r.strip()]
                    if isinstance(raw_repos, list)
                    else []
                )
                try:
                    raw = await _resolve_maybe_awaitable_async(
                        self._repo_reader(repo_list, instance.input_values)
                    )
                except Exception as exc:
                    statuses.append(ResearchSourceStatus.DEGRADED)
                    details.append(f"repos:{type(exc).__name__}")
                    continue
                if raw is None:
                    statuses.append(ResearchSourceStatus.UNCONFIGURED)
                    details.append("repos:unconfigured")
                    continue
                items = _normalize_items_payload(raw)
                statuses.append(ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY)
                details.append(f"repos:{len(items)}_item(s)")
                remaining = _MAX_FEED_ITEMS - len(all_items)
                if remaining > 0:
                    all_items.extend(items[:remaining])
            elif self._connector_reader is not None:
                try:
                    raw = await _resolve_maybe_awaitable_async(
                        self._connector_reader(connector_name, instance.input_values)
                    )
                except Exception as exc:
                    statuses.append(ResearchSourceStatus.DEGRADED)
                    details.append(f"{connector_name}:{type(exc).__name__}")
                    continue
                if raw is None:
                    statuses.append(ResearchSourceStatus.UNCONFIGURED)
                    details.append(f"{connector_name}:unconfigured")
                    continue
                items = _normalize_items_payload(raw)
                statuses.append(ResearchSourceStatus.COLLECTED if items else ResearchSourceStatus.EMPTY)
                details.append(f"{connector_name}:{len(items)}_item(s)")
                remaining = _MAX_FEED_ITEMS - len(all_items)
                if remaining > 0:
                    all_items.extend(items[:remaining])
            elif connector_name in _CONNECTOR_ALLOWED_READERS:
                if (
                    self._allowed_connectors is not None
                    and connector_name not in self._allowed_connectors
                ):
                    statuses.append(ResearchSourceStatus.BLOCKED)
                    details.append(f"{connector_name}:connector_not_in_delegated_grant")
                    continue
                try:
                    status, items, detail = await _read_local_connectors_async(connector_name, instance.input_values)
                except Exception as exc:
                    statuses.append(ResearchSourceStatus.DEGRADED)
                    details.append(f"{connector_name}:{type(exc).__name__}")
                    continue
                statuses.append(status)
                details.append(detail)
                remaining = _MAX_FEED_ITEMS - len(all_items)
                if remaining > 0:
                    all_items.extend(items[:remaining])
            else:
                statuses.append(ResearchSourceStatus.UNCONFIGURED)
                details.append(f"unsupported_connector:{connector_name}")

        source_id = f"connector:{','.join(connectors)}"
        if all_items:
            final_status = ResearchSourceStatus.COLLECTED
        elif ResearchSourceStatus.BLOCKED in statuses:
            final_status = ResearchSourceStatus.BLOCKED
        elif ResearchSourceStatus.DEGRADED in statuses:
            final_status = ResearchSourceStatus.DEGRADED
        elif ResearchSourceStatus.EMPTY in statuses:
            final_status = ResearchSourceStatus.EMPTY
        else:
            final_status = ResearchSourceStatus.UNCONFIGURED

        return SourceCollectionResult(
            payload={"items": all_items},
            receipt=self._receipt(
                instance,
                template,
                source_id=source_id,
                status=final_status,
                item_count=len(all_items),
                detail="; ".join(details),
            ),
        )


async def collect_browser_lane_snapshot(
    req: BrowserLaneSnapshotRequest,
    *,
    browser_snapshot_hook: Callable[[str, Mapping[str, Any]], Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> BrowserLaneSnapshotResult:
    """Convenience wrapper for a single governed opt-in Browser Lane snapshot."""
    collector = ResearchSourceCollector(browser_snapshot_hook=browser_snapshot_hook)
    return await collector.collect_browser_lane_snapshot_async(req, context=context)


__all__ = [
    "BrowserLaneSnapshotReceipt",
    "BrowserLaneSnapshotRequest",
    "BrowserLaneSnapshotResult",
    "BrowserLaneSnapshotStatus",
    "FetchedHttpResponse",
    "ResearchSourceCollector",
    "ResearchSourceStatus",
    "SourceCollectionReceipt",
    "SourceCollectionResult",
    "collect_browser_lane_snapshot",
]

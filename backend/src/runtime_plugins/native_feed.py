"""Bounded RSS 2.0 / Atom 1.0 parser with zero DTD, external, or custom entities.

Pure-Python port of ``runtime/cordis/src/plugins/source_extraction/rss-atom.ts``.
Rejects ``DOCTYPE``/``ENTITY`` and every ``<!`` construct except comments and
CDATA, resolves only the five predefined XML entities and valid numeric
character references, and enforces depth, element, item, and byte caps.
Links are returned as inert text; nothing here fetches or follows them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import html
import re

from src.guardian.source_watch import _strip_comments, _strip_scripts, _strip_tags

MAX_FEED_INPUT_BYTES = 262_144
MAX_FEED_DEPTH = 32
MAX_FEED_ELEMENTS = 4096
MAX_FEED_ITEMS = 64
MAX_FEED_FIELD_BYTES = 4096

_ELLIPSIS = "\u2026"
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]{0,127}")
_XML_DECL_RE = re.compile(r"<\?xml([ \t\r\n][^?]*)?\?>")
_XML_VERSION_RE = re.compile(r"""\bversion[ \t\r\n]*=[ \t\r\n]*["']1\.[0-9]["']""")
_XML_ENCODING_RE = re.compile(r"""\bencoding[ \t\r\n]*=[ \t\r\n]*["']([^"']*)["']""")
_XML_PI_TARGET_RE = re.compile(r"<\?xml(?![A-Za-z0-9_.:-])", re.I)
_XML_DTD_RE = re.compile(r"<!(DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)", re.I)
_XML_SPACE_RUN_RE = re.compile(r"[ \t\r\n]*")
_NON_XML_SPACE_RE = re.compile(r"[^ \t\r\n]")
_ATTR_RE = re.compile(
    r"""([A-Za-z_][A-Za-z0-9_.:-]{0,127})[ \t\r\n]*=[ \t\r\n]*("([^"]*)"|'([^']*)')"""
)
_ENTITY_REF_RE = re.compile(r"&([^;&\s]{0,16});?")
_NUMERIC_ENTITY_RE = re.compile(r"#(?:x([0-9A-Fa-f]{1,6})|([0-9]{1,7}))\Z")
_BLOCK_CLOSE_RE = re.compile(r"</(p|div|li|h[1-6]|br|tr|section|article)>", re.I)

_PREDEFINED_ENTITIES: dict[str, str] = {
    "amp": "&",
    "lt": "<",
    "gt": ">",
    "quot": '"',
    "apos": "'",
}

_XHTML_SKIPPED = frozenset({"script", "style", "noscript"})
_XHTML_BLOCKS = frozenset({
    "p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "td", "th",
    "section", "article", "blockquote", "pre", "ul", "ol", "table", "dt", "dd",
})


class FeedRejectionReason(StrEnum):
    """Finite typed rejection codes matching ``rss-atom.ts``."""

    MALFORMED = "source_feed_malformed"
    DTD_FORBIDDEN = "source_feed_dtd_forbidden"
    ENTITY_FORBIDDEN = "source_feed_entity_forbidden"
    OVERSIZE = "source_output_oversize"


class FeedRejected(ValueError):
    """Raised when a feed violates XML safety or structural bounds."""

    def __init__(self, reason: FeedRejectionReason) -> None:
        self.reason = reason.value
        super().__init__(self.reason)


@dataclass
class FeedElement:
    """One element in the bounded XML tree; ``parts`` preserves document order."""

    name: str
    attributes: dict[str, str] = field(default_factory=dict)
    children: list[FeedElement] = field(default_factory=list)
    text: str = ""
    byte_count: int = 0
    parts: list[str | FeedElement] = field(default_factory=list)


def _is_xml_char(codepoint: int) -> bool:
    return (
        codepoint in (0x9, 0xA, 0xD)
        or (0x20 <= codepoint <= 0xD7FF)
        or (0xE000 <= codepoint <= 0xFFFD)
        or (0x10000 <= codepoint <= 0x10FFFF)
    )


def _decode_entities(raw: str) -> str:
    if "<" in raw:
        raise FeedRejected(FeedRejectionReason.MALFORMED)

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if not token.endswith(";"):
            raise FeedRejected(FeedRejectionReason.MALFORMED)
        name = match.group(1)
        if name in _PREDEFINED_ENTITIES:
            return _PREDEFINED_ENTITIES[name]
        numeric = _NUMERIC_ENTITY_RE.fullmatch(name)
        if numeric is None:
            raise FeedRejected(FeedRejectionReason.ENTITY_FORBIDDEN)
        value = int(numeric.group(1), 16) if numeric.group(1) is not None else int(numeric.group(2), 10)
        if not _is_xml_char(value):
            raise FeedRejected(FeedRejectionReason.MALFORMED)
        return chr(value)

    return _ENTITY_REF_RE.sub(_replace, raw)


def normalize_lines(value: str) -> str:
    """Collapse whitespace runs per line and drop empty lines (matching ``html.ts``)."""
    return "\n".join(
        collapsed
        for line in value.split("\n")
        if (collapsed := " ".join(line.split()))
    )


def _normalize_html_uncapped(value: str) -> str:
    """Normalize inline HTML for feed summaries before field truncation."""
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = _strip_comments(text)
    text = _strip_scripts(text)
    text = _BLOCK_CLOSE_RE.sub("\n", text)
    text = _strip_tags(text)
    text = html.unescape(text)
    return normalize_lines(text)


def parse_xml(source: str) -> FeedElement:
    """Parse one well-formed UTF-8 XML document into a bounded element tree."""
    # At most one UTF-8 BOM may precede the declaration; a second BOM stays malformed.
    if source.startswith("\ufeff"):
        source = source[1:]
    # Check character count before validating codepoints so lone surrogates never
    # raise UnicodeEncodeError and oversized strings are rejected before iterating.
    if len(source) > MAX_FEED_INPUT_BYTES:
        raise FeedRejected(FeedRejectionReason.OVERSIZE)
    for char in source:
        if not _is_xml_char(ord(char)):
            raise FeedRejected(FeedRejectionReason.MALFORMED)
    if len(source.encode("utf-8")) > MAX_FEED_INPUT_BYTES:
        raise FeedRejected(FeedRejectionReason.OVERSIZE)

    offset = 0
    elements = 0
    declaration = _XML_DECL_RE.match(source, 0)
    if declaration is not None:
        attrs = declaration.group(1) or ""
        if _XML_VERSION_RE.search(attrs) is None:
            raise FeedRejected(FeedRejectionReason.MALFORMED)
        encoding = _XML_ENCODING_RE.search(attrs)
        if encoding is not None and encoding.group(1).lower() != "utf-8":
            raise FeedRejected(FeedRejectionReason.MALFORMED)
        offset = declaration.end()

    stack: list[FeedElement] = []
    root: FeedElement | None = None

    def _append(text: str) -> None:
        if stack:
            current = stack[-1]
            current.byte_count += len(text.encode("utf-8"))
            if current.byte_count > MAX_FEED_INPUT_BYTES:
                raise FeedRejected(FeedRejectionReason.OVERSIZE)
            current.text += text
            current.parts.append(text)
        elif _NON_XML_SPACE_RE.search(text) is not None:
            raise FeedRejected(FeedRejectionReason.MALFORMED)

    length = len(source)
    while offset < length:
        nxt = source.find("<", offset)
        if nxt < 0:
            _append(_decode_entities(source[offset:]))
            break
        if nxt > offset:
            _append(_decode_entities(source[offset:nxt]))
        offset = nxt

        if source.startswith("<!--", offset):
            end = source.find("-->", offset + 4)
            if end < 0 or "--" in source[offset + 4:end]:
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            offset = end + 3
        elif source.startswith("<![CDATA[", offset):
            end = source.find("]]>", offset + 9)
            if end < 0 or not stack:
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            _append(source[offset + 9:end])
            offset = end + 3
        elif source.startswith("<!", offset):
            if _XML_DTD_RE.match(source, offset) is not None:
                raise FeedRejected(FeedRejectionReason.DTD_FORBIDDEN)
            raise FeedRejected(FeedRejectionReason.MALFORMED)
        elif source.startswith("<?", offset):
            end = source.find("?>", offset + 2)
            if end < 0 or _XML_PI_TARGET_RE.match(source, offset) is not None:
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            offset = end + 2
        elif source.startswith("</", offset):
            name_match = _NAME_RE.match(source, offset + 2)
            if not stack or name_match is None:
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            current = stack.pop()
            if current.name != name_match.group(0):
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            offset = name_match.end()
            space = _XML_SPACE_RUN_RE.match(source, offset)
            if space is not None:
                offset = space.end()
            if offset >= length or source[offset] != ">":
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            offset += 1
        else:
            name_match = _NAME_RE.match(source, offset + 1)
            if name_match is None:
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            elements += 1
            if elements > MAX_FEED_ELEMENTS or len(stack) >= MAX_FEED_DEPTH:
                raise FeedRejected(FeedRejectionReason.OVERSIZE)
            element = FeedElement(name=name_match.group(0))
            offset = name_match.end()
            self_closing = False
            while True:
                space = _XML_SPACE_RUN_RE.match(source, offset)
                spaced = (space.end() - offset) if space is not None else 0
                offset += spaced
                if source.startswith("/>", offset):
                    self_closing = True
                    offset += 2
                    break
                if offset < length and source[offset] == ">":
                    offset += 1
                    break
                attr_match = _ATTR_RE.match(source, offset)
                if spaced == 0 or attr_match is None or attr_match.group(1) in element.attributes:
                    raise FeedRejected(FeedRejectionReason.MALFORMED)
                raw_attr = attr_match.group(3) if attr_match.group(3) is not None else (attr_match.group(4) or "")
                element.attributes[attr_match.group(1)] = _decode_entities(raw_attr)
                offset = attr_match.end()

            if stack:
                parent = stack[-1]
                parent.children.append(element)
                parent.parts.append(element)
            elif root is not None:
                raise FeedRejected(FeedRejectionReason.MALFORMED)
            else:
                root = element
            if not self_closing:
                stack.append(element)

    if root is None or stack:
        raise FeedRejected(FeedRejectionReason.MALFORMED)
    return root


def _local(name: str) -> str:
    colon = name.find(":")
    return name[colon + 1:] if colon >= 0 else name


def _child(element: FeedElement, name: str) -> FeedElement | None:
    return next((item for item in element.children if _local(item.name) == name), None)


def _truncate_field(text: str) -> str:
    if len(text.encode("utf-8")) <= MAX_FEED_FIELD_BYTES:
        return text
    budget = MAX_FEED_FIELD_BYTES - len(_ELLIPSIS.encode("utf-8"))
    parts: list[str] = []
    size = 0
    for char in text:
        char_bytes = len(char.encode("utf-8"))
        if size + char_bytes > budget:
            break
        parts.append(char)
        size += char_bytes
    return "".join(parts).rstrip() + _ELLIPSIS


def _field(value: str | None, *, html_content: bool = False) -> str:
    raw = value or ""
    normalized = _normalize_html_uncapped(raw) if html_content else normalize_lines(raw)
    return _truncate_field(normalized.replace("\n", " "))


def _link_field(value: str | None) -> str:
    # A link is either exact or absent: a truncated URL could read as a different resource.
    text = normalize_lines(value or "").replace("\n", " ")
    return text if len(text.encode("utf-8")) <= MAX_FEED_FIELD_BYTES else ""


def _deep_text(element: FeedElement) -> str:
    pieces: list[str] = []
    for part in element.parts:
        if isinstance(part, str):
            pieces.append(part)
            continue
        name = _local(part.name).lower()
        if name in _XHTML_SKIPPED:
            pieces.append("\n")
        elif name in _XHTML_BLOCKS:
            pieces.append(f"\n{_deep_text(part)}\n")
        else:
            pieces.append(_deep_text(part))
    return "".join(pieces)


def _summary(element: FeedElement | None, *, atom: bool) -> str:
    if element is None:
        return ""
    content_type = element.attributes.get("type")
    if atom and content_type == "xhtml":
        return _field(_deep_text(element))
    if atom and content_type == "text":
        return _field(element.text)
    return _field(element.text, html_content=True)


def feed_text(source: str) -> str:
    """Return normalized inert text lines: feed title and each entry's fields."""
    root = parse_xml(source)
    root_local = _local(root.name)
    if root_local == "rss":
        channel = _child(root, "channel")
        if channel is None:
            raise FeedRejected(FeedRejectionReason.MALFORMED)
        title_el = _child(channel, "title")
        title = _field(title_el.text if title_el is not None else None)
        entries = [item for item in channel.children if _local(item.name) == "item"]
        atom = False
    elif root_local == "feed":
        title_el = _child(root, "title")
        title = _field(title_el.text if title_el is not None else None)
        entries = [item for item in root.children if _local(item.name) == "entry"]
        atom = True
    else:
        raise FeedRejected(FeedRejectionReason.MALFORMED)

    if len(entries) > MAX_FEED_ITEMS:
        raise FeedRejected(FeedRejectionReason.OVERSIZE)

    lines: list[str] = [f"Feed: {title}"] if title else []
    for entry in entries:
        entry_title_el = _child(entry, "title")
        link: str | None
        if atom:
            link_el = next(
                (
                    item
                    for item in entry.children
                    if _local(item.name) == "link" and item.attributes.get("rel", "alternate") == "alternate"
                ),
                None,
            )
            link = link_el.attributes.get("href", "") if link_el is not None else ""
            date_el = _child(entry, "updated")
            summary_el = _child(entry, "summary") or _child(entry, "content")
        else:
            link_el = _child(entry, "link")
            link = link_el.text if link_el is not None else None
            date_el = _child(entry, "pubDate")
            summary_el = _child(entry, "description")

        values = (
            ("Item", _field(entry_title_el.text if entry_title_el is not None else None)),
            ("Link", _link_field(link)),
            ("Published", _field(date_el.text if date_el is not None else None)),
            ("Summary", _summary(summary_el, atom=atom)),
        )
        for label, value in values:
            if value:
                lines.append(f"{label}: {value}")
    return normalize_lines("\n".join(lines))

"""The operator's own model server: endpoint rules and the pinned client (ADR-040).

One owner for what the operator may name as their own OpenAI-compatible
server and how Seraph reaches it:

- the base URL shape (``http``/``https``, a host, an optional port and a path
  ending in ``/v1``; dot segments, empty segments, percent-encoded
  separators, zone ids, user info, query and fragment refused);
- the allowed addresses (loopback, RFC 1918, ULA, ``100.64.0.0/10``) and the
  refusals (link-local, unspecified, multicast, public, Tailscale's own
  service addresses, translated forms, Seraph's own loopback ports);
- resolution through an injectable seam (``system_resolver``, the system
  ``getaddrinfo`` off the event loop); an IP-literal base is never resolved;
- the pinned HTTP client: ``trust_env=False``, no redirects, identity
  encoding, byte-capped reads and duplicate-key JSON rejection, connecting to
  the first stored address with the ``Host`` header (and, for ``https``, the
  TLS server name) set to the entered host name.

It makes no policy, consent or accounting decision; callers keep those.
Every failure is a content-safe ``OwnServerError(code)``; server bodies are
never echoed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import ipaddress
import math
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from src.utils.clock import get_clock
from src.utils.http_body import close_body, closing_body


class OwnServerError(RuntimeError):
    """Content-safe own-server failure code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


ALLOWED_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7", "100.64.0.0/10"))
# Tailscale's own service addresses (MagicDNS and the local API).
TAILSCALE_SERVICE_ADDRESSES = frozenset({ipaddress.ip_address("100.100.100.100"),
    ipaddress.ip_address("fd7a:115c:a1e0::53")})
# NAT64 and other translated IPv6 forms: never judged by an embedded IPv4.
TRANSLATED_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "::/96"))
MAX_BASE_URL_LENGTH = 512
MAX_RESOLVED_ADDRESSES = 32
MODELS_RESPONSE_CAP = 1024 * 1024
MAX_LISTED_MODELS = 256
MAX_MODEL_ID_LENGTH = 256
STREAM_LINE_CAP = 65536
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9._~-]{1,64}$")


@dataclass(frozen=True)
class OwnServerBase:
    """A normalized, shape-checked base URL (no resolution, no contact)."""

    base_url: str
    scheme: str
    host: str
    port: int
    path: str
    ip_literal: bool


def _host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def parse_base_url(raw: object) -> OwnServerBase:
    """Normalize the operator's base URL or refuse it (ADR-040 "Shape")."""
    if not isinstance(raw, str):
        raise OwnServerError("own_server_url_invalid")
    value = raw.strip()
    if (not value or len(value) > MAX_BASE_URL_LENGTH
            or any(ord(char) < 33 or ord(char) > 126 for char in value)):
        raise OwnServerError("own_server_url_invalid")
    if "\\" in value:
        raise OwnServerError("own_server_url_encoded_separator")
    if "?" in value or "#" in value:
        raise OwnServerError("own_server_url_query_forbidden")
    scheme, separator, rest = value.partition("://")
    scheme = scheme.lower()
    if not separator or scheme not in {"http", "https"}:
        raise OwnServerError("own_server_url_scheme_invalid")
    authority, slash, raw_path = rest.partition("/")
    if "@" in authority:
        raise OwnServerError("own_server_url_credentials_forbidden")
    if "%" in authority:
        # An IPv6 zone id (``%25...``) or any other escape in the host.
        raise OwnServerError("own_server_url_zone_id_forbidden" if authority.startswith("[")
            else "own_server_url_invalid")
    raw_path = slash + raw_path
    lowered = raw_path.lower()
    if any(code in lowered for code in ("%2f", "%5c", "%2e")):
        raise OwnServerError("own_server_url_encoded_separator")
    if "%" in raw_path:
        raise OwnServerError("own_server_url_path_invalid")
    try:
        parsed = urlsplit(f"{scheme}://{authority}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise OwnServerError("own_server_url_invalid") from None
    if not hostname or parsed.username is not None or parsed.password is not None:
        raise OwnServerError("own_server_url_invalid")
    hostname = hostname.lower()
    ip_literal = False
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    if address is not None:
        ip_literal = True
        hostname = str(address)
    elif authority.startswith("["):
        raise OwnServerError("own_server_url_invalid")
    else:
        labels = hostname.split(".")
        if len(hostname) > 253 or any(_HOST_LABEL.fullmatch(label) is None for label in labels):
            raise OwnServerError("own_server_url_invalid")
    default_port = 443 if scheme == "https" else 80
    if port is None:
        if authority.endswith(":"):
            raise OwnServerError("own_server_url_invalid")
        port = default_port
    if not 1 <= port <= 65535:
        raise OwnServerError("own_server_url_invalid")
    path = _normalized_path(raw_path)
    port_part = "" if port == default_port else f":{port}"
    return OwnServerBase(base_url=f"{scheme}://{_host_for_url(hostname)}{port_part}{path}", scheme=scheme,
        host=hostname, port=port, path=path, ip_literal=ip_literal)


def _normalized_path(raw_path: str) -> str:
    if raw_path in ("", "/"):
        # Seraph appends /v1 to an empty path.
        return "/v1"
    if not raw_path.startswith("/"):
        raise OwnServerError("own_server_url_path_invalid")
    segments = raw_path[1:].split("/")
    if len(segments) > 1 and segments[-1] == "":
        # One trailing slash is dropped; any other empty segment is refused.
        segments = segments[:-1]
    for segment in segments:
        if segment == "":
            raise OwnServerError("own_server_url_empty_segment")
        if segment in {".", ".."}:
            raise OwnServerError("own_server_url_dot_segment")
        if _PATH_SEGMENT.fullmatch(segment) is None or len(segments) > 8:
            raise OwnServerError("own_server_url_path_invalid")
    if segments[-1] != "v1":
        raise OwnServerError("own_server_url_path_not_v1")
    return "/" + "/".join(segments)


def address_refusal(value: object, port: int, *, seraph_ports: frozenset[int] | None = None) -> str | None:
    """Why ``value`` may not be pinned for ``port`` (None when allowed)."""
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError:
        return "own_server_address_invalid"
    if isinstance(address, ipaddress.IPv6Address):
        if address.scope_id is not None:
            return "own_server_address_zone_id_forbidden"
        if address.ipv4_mapped is not None:
            # An IPv4-mapped address is judged by its IPv4 address.
            address = address.ipv4_mapped
        elif (not address.is_loopback and not address.is_unspecified
                and any(address in network for network in TRANSLATED_NETWORKS)):
            return "own_server_address_translated"
    if address in TAILSCALE_SERVICE_ADDRESSES:
        return "own_server_address_tailscale_service"
    if address.is_unspecified:
        return "own_server_address_unspecified"
    if address.is_multicast:
        return "own_server_address_multicast"
    if address.is_link_local:
        return "own_server_address_link_local"
    if not any(address in network for network in ALLOWED_NETWORKS):
        return "own_server_address_public"
    if address.is_loopback:
        if seraph_ports is None:
            from src.execution.agent_network_allowlist import seraph_ports as current_seraph_ports
            seraph_ports = current_seraph_ports()
        if port in seraph_ports:
            return "own_server_address_seraph_port"
    return None


def sorted_addresses(values) -> tuple[str, ...]:
    """Unique normalized addresses, IPv4 before IPv6, then in numeric order."""
    parsed = {ipaddress.ip_address(str(value)) for value in values}
    return tuple(str(item) for item in sorted(parsed, key=lambda item: (item.version, int(item))))


async def system_resolver(host: str, port: int) -> list[str]:
    """The system resolver (``getaddrinfo`` off the event loop, through the
    shared egress resolver). Tests replace this seam; it is never called for
    an IP-literal base."""
    from src.security.http_transport import default_resolver
    return list(await default_resolver(host, port))


OWN_SERVER_DEADLINE_CODE = "own_server_deadline_insufficient"
# The bounded wait of a name lookup (a seam for deterministic tests).
_wait_for = asyncio.wait_for


def _remaining(deadline: float | None) -> float | None:
    """Seconds left before ``deadline`` (clock time); refuses when none are left."""
    if deadline is None:
        return None
    remaining = deadline - get_clock().time()
    if remaining <= 0:
        raise OwnServerError(OWN_SERVER_DEADLINE_CODE)
    return remaining


async def resolve_addresses(base: OwnServerBase, *, deadline: float | None = None) -> tuple[str, ...]:
    """The checked address set of ``base`` (a local resolver lookup, no contact).

    Raises ``own_server_address_unresolved`` when the name does not resolve
    and the first refusal code when any resolved address is not allowed. The
    lookup is bounded by ``deadline`` (clock time): no time left, or a lookup
    still running at the deadline, raises ``own_server_deadline_insufficient``.
    """
    if base.ip_literal:
        raw = [base.host]
    else:
        remaining = _remaining(deadline)
        try:
            lookup = system_resolver(base.host, base.port)
            raw = await (lookup if remaining is None else _wait_for(lookup, remaining))
        except asyncio.TimeoutError:
            raise OwnServerError(OWN_SERVER_DEADLINE_CODE) from None
        except (OSError, UnicodeError, ValueError):
            raise OwnServerError("own_server_address_unresolved") from None
        if not isinstance(raw, (list, tuple)):
            raise OwnServerError("own_server_address_unresolved")
    try:
        addresses = sorted_addresses(raw)
    except ValueError:
        raise OwnServerError("own_server_address_invalid") from None
    if not addresses:
        raise OwnServerError("own_server_address_unresolved")
    if len(addresses) > MAX_RESOLVED_ADDRESSES:
        raise OwnServerError("own_server_address_set_too_large")
    from src.execution.agent_network_allowlist import seraph_ports
    ports = seraph_ports()
    for address in addresses:
        if reason := address_refusal(address, base.port, seraph_ports=ports):
            raise OwnServerError(reason)
    return addresses


async def confirm_pinned_addresses(base: OwnServerBase, stored: tuple[str, ...], *,
                                   deadline: float | None = None) -> None:
    """Re-check the address before a request, bounded by ``deadline``.

    A different set or a failed lookup refuses before contact with
    ``own_server_address_changed``; an IP-literal base is judged again by
    ``address_refusal`` (its refusal code); no time left refuses with
    ``own_server_deadline_insufficient``.
    """
    if base.ip_literal:
        _remaining(deadline)
        if tuple(stored) != (base.host,):
            raise OwnServerError("own_server_address_changed")
        from src.execution.agent_network_allowlist import seraph_ports
        if reason := address_refusal(base.host, base.port, seraph_ports=seraph_ports()):
            raise OwnServerError(reason)
        return
    try:
        current = await resolve_addresses(base, deadline=deadline)
    except OwnServerError as exc:
        if exc.code == OWN_SERVER_DEADLINE_CODE:
            raise
        raise OwnServerError("own_server_address_changed") from None
    if current != tuple(stored):
        raise OwnServerError("own_server_address_changed")


@dataclass(frozen=True)
class PinnedTarget:
    """Where one request goes: the pinned address, the entered host name."""

    base: OwnServerBase
    address: str

    def url(self, path: str) -> str:
        if not path.startswith("/") or "//" in path or "?" in path or "#" in path or ".." in path:
            raise OwnServerError("own_server_request_path_invalid")
        default_port = 443 if self.base.scheme == "https" else 80
        port_part = "" if self.base.port == default_port else f":{self.base.port}"
        return f"{self.base.scheme}://{_host_for_url(self.address)}{port_part}{self.base.path}{path}"

    def headers(self, *, key: str | None, json_body: bool) -> dict[str, str]:
        default_port = 443 if self.base.scheme == "https" else 80
        host = _host_for_url(self.base.host)
        headers = {"Host": host if self.base.port == default_port else f"{host}:{self.base.port}",
            "Accept-Encoding": "identity", "Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Authorization"] = "Bearer " + key
        return headers

    def extensions(self) -> dict[str, Any]:
        # https verifies the certificate against the entered host name.
        return {"sni_hostname": self.base.host} if self.base.scheme == "https" else {}


def pinned_target(base: OwnServerBase, addresses: tuple[str, ...]) -> PinnedTarget:
    if not addresses:
        raise OwnServerError("own_server_not_checked")
    return PinnedTarget(base=base, address=sorted_addresses(addresses)[0])


def own_server_http_client() -> httpx.AsyncClient:
    """The one client shape every own-server request uses (ADR-040 "Pinning")."""
    client = httpx.AsyncClient(verify=True, trust_env=False, follow_redirects=False)
    return client


def _transport_code(exc: BaseException) -> str:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "own_server_unreachable"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "own_server_timeout"
    return "own_server_transport_failed"


def _check_response(response) -> None:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise OwnServerError("own_server_response_encoding_invalid")
    if 300 <= response.status_code < 400:
        # Redirects are never followed; a 30x is a failure.
        raise OwnServerError("own_server_redirect_refused")
    if response.status_code != 200:
        raise OwnServerError("own_server_http_error")


async def read_pinned_response(client: httpx.AsyncClient, target: PinnedTarget, path: str, *,
                               body: bytes | None, key: str | None, timeout: float, cap: int,
                               method: str = "POST",
                               preemption_check: Callable[[], None] | None = None) -> bytes:
    """One bounded request to the pinned address; returns the raw body bytes."""
    if preemption_check is not None:
        preemption_check()
    if timeout <= 0:
        raise OwnServerError("own_server_deadline_expired")
    url = target.url(path)
    headers = target.headers(key=key, json_body=body is not None)
    try:
        async with get_clock().timeout(timeout):
            async with client.stream(method, url, content=body, headers=headers, timeout=timeout,
                    extensions=target.extensions()) as response:
                if preemption_check is not None:
                    preemption_check()
                _check_response(response)
                raw = bytearray()
                async with closing_body(response.aiter_raw()) as chunks:
                    async for chunk in chunks:
                        if preemption_check is not None:
                            preemption_check()
                        if len(raw) + len(chunk) > cap:
                            raise OwnServerError("own_server_response_too_large")
                        raw.extend(chunk)
                return bytes(raw)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise OwnServerError(_transport_code(exc)) from None


async def stream_pinned_events(client: httpx.AsyncClient, target: PinnedTarget, path: str, *, body: bytes,
                               key: str | None, stream_deadline: float, cap: int,
                               on_open: Callable[[Any], None],
                               preemption_check: Callable[[], None] | None = None):
    """Bounded server-sent-events read from the pinned address.

    Same rules as the NEAR stream reader: identity encoding, HTTP 200 and
    ``text/event-stream`` required, no redirects, capped bytes and line
    length, strict JSON per event, normal return only at ``[DONE]``.
    ``on_open`` gets the response headers as soon as a response exists.
    """
    from .near_client import strict_json_object

    def remaining() -> float:
        value = stream_deadline - get_clock().monotonic()
        if value <= 0:
            raise OwnServerError("own_server_timeout")
        return value

    if preemption_check is not None:
        preemption_check()
    headers = target.headers(key=key, json_body=True)
    headers["Accept"] = "text/event-stream"
    request = client.build_request("POST", target.url(path), content=body, headers=headers, timeout=remaining(),
        extensions=target.extensions())
    try:
        async with get_clock().timeout(remaining()):
            response = await client.send(request, stream=True, follow_redirects=False)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise OwnServerError(_transport_code(exc)) from None
    iterator = None
    try:
        if preemption_check is not None:
            preemption_check()
        on_open(response.headers)
        _check_response(response)
        if response.headers.get("content-type", "").split(";")[0].strip().lower() != "text/event-stream":
            raise OwnServerError("own_server_stream_content_type_invalid")
        iterator = response.aiter_raw()
        total = 0
        buffer = bytearray()
        data_lines: list[bytes] = []
        while True:
            if preemption_check is not None:
                preemption_check()
            try:
                async with get_clock().timeout(remaining()):
                    chunk = await iterator.__anext__()
            except StopAsyncIteration:
                break
            except TimeoutError:
                raise OwnServerError("own_server_timeout") from None
            except httpx.HTTPError:
                raise OwnServerError("own_server_stream_interrupted") from None
            if preemption_check is not None:
                preemption_check()
            total += len(chunk)
            if total > cap:
                raise OwnServerError("own_server_response_too_large")
            buffer.extend(chunk)
            while (index := buffer.find(b"\n")) >= 0:
                line = bytes(buffer[:index]).rstrip(b"\r")
                del buffer[:index + 1]
                if line:
                    if line.startswith(b"data:"):
                        data_lines.append(line[5:].removeprefix(b" "))
                    continue
                if not data_lines:
                    continue
                data = b"\n".join(data_lines)
                data_lines = []
                if data.strip() == b"[DONE]":
                    return
                try:
                    payload = strict_json_object(data)
                except (ValueError, UnicodeDecodeError, RecursionError):
                    raise OwnServerError("own_server_stream_invalid") from None
                if preemption_check is not None:
                    preemption_check()
                yield payload
            if len(buffer) > STREAM_LINE_CAP:
                raise OwnServerError("own_server_stream_line_too_large")
        if data_lines and b"\n".join(data_lines).strip() == b"[DONE]":
            return
        raise OwnServerError("own_server_stream_incomplete")
    finally:
        try:
            if iterator is not None:
                await close_body(iterator)
        finally:
            await response.aclose()


def bounded_model_id(value: object) -> str | None:
    """A server-supplied model id, or None when it breaks the ADR-040 bound."""
    if (not isinstance(value, str) or not 1 <= len(value) <= MAX_MODEL_ID_LENGTH
            or any(not 33 <= ord(char) <= 126 for char in value)):
        return None
    return value


_CAPABILITY_NAMES = frozenset({"tools", "vision", "reasoning", "embedding"})
_SAMPLING_BOUNDS: dict[str, tuple[float, float, bool, bool]] = {
    # key: (min, max, min_inclusive, int_only)
    "temperature": (0.0, 2.0, True, False),
    "top_p": (0.0, 1.0, False, False),
    "top_k": (1.0, 1000.0, True, True),
    "min_p": (0.0, 1.0, True, False),
    "presence_penalty": (-2.0, 2.0, True, False),
    "repetition_penalty": (0.0, 5.0, False, False),
}


def _sanitize_sampling_params(raw: object) -> dict[str, float | int]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, float | int] = {}
    for key, (low, high, min_inc, int_only) in _SAMPLING_BOUNDS.items():
        val = raw.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            continue
        if int_only and not isinstance(val, int):
            continue
        if (val < low if min_inc else val <= low) or val > high:
            continue
        cleaned[key] = int(val) if int_only else float(val)
    return cleaned


def _sanitize_model_metadata(entry: Mapping[object, object]) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    ctx = entry.get("context_length") if entry.get("context_length") is not None else entry.get("max_model_len")
    if type(ctx) is int and 1 <= ctx <= 2_097_152:
        meta["context_length"] = ctx
    out = entry.get("max_completion_tokens") if entry.get("max_completion_tokens") is not None else entry.get("max_output_tokens")
    if type(out) is int and 1 <= out <= 131_072:
        meta["max_completion_tokens"] = out
    caps = entry.get("capabilities")
    if isinstance(caps, list):
        kept_caps: list[str] = []
        for cap in caps:
            if isinstance(cap, str) and cap in _CAPABILITY_NAMES and cap not in kept_caps:
                kept_caps.append(cap)
        if kept_caps:
            meta["capabilities"] = kept_caps
    status = entry.get("status")
    if isinstance(status, str) and status in {"up", "parked"}:
        meta["status"] = status
    default_params = _sanitize_sampling_params(entry.get("default_parameters"))
    if default_params:
        meta["default_parameters"] = default_params
    mode_params = entry.get("mode_parameters")
    if isinstance(mode_params, dict):
        non_thinking = _sanitize_sampling_params(mode_params.get("non_thinking"))
        if non_thinking:
            meta["mode_parameters"] = {"non_thinking": non_thinking}
    return meta


def parse_models_with_metadata(raw: bytes) -> tuple[tuple[str, ...], int, dict[str, dict[str, Any]]]:
    """Parse ``GET /models`` returning ``(model_ids, dropped_count, model_metadata)``."""
    from .near_client import strict_json_object
    try:
        payload = strict_json_object(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise OwnServerError("own_server_models_invalid") from None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise OwnServerError("own_server_models_invalid")
    listed: list[str] = []
    metadata: dict[str, dict[str, Any]] = {}
    dropped = 0
    for entry in data:
        model = bounded_model_id(entry.get("id") if isinstance(entry, dict) else None)
        if model is None or model in listed or len(listed) >= MAX_LISTED_MODELS:
            dropped += 1
            continue
        listed.append(model)
        if isinstance(entry, dict):
            model_meta = _sanitize_model_metadata(entry)
            if model_meta:
                metadata[model] = model_meta
    return tuple(listed), dropped, metadata


def parse_models(raw: bytes) -> tuple[tuple[str, ...], int]:
    """``data[].id`` of a ``GET /models`` body: (listed ids, dropped count).

    At most 256 ids of at most 256 printable ASCII characters without
    whitespace are kept, in server order without duplicates; every other
    entry is dropped and counted. Parked (not loaded) models are listed.
    """
    listed, dropped, _ = parse_models_with_metadata(raw)
    return listed, dropped

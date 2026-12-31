from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from enum import Enum
import hashlib
import hmac
import json
import re
import threading
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlmodel import col
from starlette.middleware.base import BaseHTTPMiddleware
from urllib.parse import urlsplit

from config.settings import settings
from src.db.engine import (
    StateProviderUnavailable,
    get_session,
    is_database_locked,
    maintenance_control_scope,
)
from src.db.models import OperatorIdentity, OperatorSession
from src.auth.service import (
    AuthFailure,
    AuthenticatedOperator,
    _operator_for_record,
    _ownership_metadata,
    auth_enabled,
    authenticate_local_operator,
    authenticate_token,
    is_loopback_host,
    local_no_login_active,
    test_bypass_operator,
)
from src.auth.tailscale_transport import is_tailscale_https_transport


_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_BOOTSTRAP_LOCAL_SECRET_PATH = "/api/auth/bootstrap-local-secret"
_PUBLIC_PATHS = {"/health", "/api/auth/login", _BOOTSTRAP_LOCAL_SECRET_PATH}
_PAIRED_EDGE_INGRESS_PATHS = {
    "/api/nodes/edge/heartbeat",
    "/api/nodes/edge/upload",
    "/api/nodes/edge/ingest",
}
# Native-client ingress that may omit Origin. Mirrors the PAIRED_PATHS
# precedent: only when the request carries neither Origin nor a cookie, so no
# browser ambient authority can ride it; the host allow-list still applies and
# the handler's bearer credential is mandatory.
_NATIVE_NO_ORIGIN_PATHS = {"/api/observer/captures", "/api/observer/context"}
# Native no-Origin paths that are otherwise operator-authenticated (#1248).
# With an Origin they keep the browser origin and operator-session path; on
# the no-Origin native path the middleware skips the operator session and
# marks the request so the handler requires the paired-edge credential.
_NATIVE_EDGE_AUTH_PATHS = {"/api/observer/captures", "/api/observer/context"}
# The daemon's notification receipts (#1258): ack, fail and display-attempted
# for one notification id. Matched as an exact template, so no other
# notification route (dismiss, dismiss-all, test, reconcile, recovery) gains a
# no-Origin pass. The operator session is still resolved here, because the
# receipt is fenced to the claim made under it, and the handler additionally
# requires the paired-edge credential before reading the body.
_NATIVE_NOTIFICATION_RECEIPT_PATH = re.compile(
    r"/api/observer/notifications/[0-9A-Za-z_-]{1,128}/(?:ack|fail|display-attempted)"
)
_DESKTOP_RPC_RESULT_PATH = re.compile(
    r"/api/nodes/edge/desktop-rpc/[0-9A-Za-z_-]{1,128}/result"
)


def _is_native_notification_receipt_path(path: str) -> bool:
    return _NATIVE_NOTIFICATION_RECEIPT_PATH.fullmatch(path) is not None


def _is_daemon_desktop_rpc_result_path(path: str) -> bool:
    return _DESKTOP_RPC_RESULT_PATH.fullmatch(path) is not None


_DAEMON_EDGE_GET_PATHS = frozenset({
    "/api/settings/screen-analysis",
    "/api/observer/notifications/next",
    "/api/nodes/edge/desktop-rpc/poll",
})


class McpServeScope(str, Enum):
    """Server-side scope vocabulary for scoped `seraph-mcp-serve` bearer tokens."""

    MEMORY_READ = "memory:read"
    FACTS_READ = "facts:read"
    TASKS_READ = "tasks:read"
    TASKS_WRITE = "tasks:write"
    DRAFTS_CREATE = "drafts:create"


@dataclass(frozen=True)
class McpServeTokenBinding:
    """Server-owned binding for a scoped `seraph-mcp-serve` bearer credential."""

    token_id: str
    token_sha256: str
    scopes: frozenset[McpServeScope]
    owner_principal_id: str
    operator_session_id: str
    active: bool = True


_MCP_SERVE_TOKENS: dict[str, McpServeTokenBinding] = {}
_MCP_SERVE_VAULT_SNAPSHOT: dict[str, McpServeTokenBinding] = {}
_MCP_SERVE_REVOKED_IDS: set[str] = set()
_MCP_SERVE_REVOKED_DIGESTS: set[str] = set()
_MCP_SERVE_TOKENS_LOCK = threading.Lock()
_MCP_SERVE_VAULT_KEY = "mcp_serve.tokens"
MCP_SERVE_VAULT_PREFIX = "seraph/mcp-serve/"
MCP_SERVE_TOKEN_ID_RE = re.compile(r"^mcp_tok_[0-9a-f]{32}$")
_MCP_SERVE_MIN_TOKEN_BYTES = 16
_MCP_SERVE_SEGMENT = r"[A-Za-z0-9._:-]{1,128}"
_MCP_SERVE_ENTITY_FACTS_RE = re.compile(rf"/api/memory/entities/({_MCP_SERVE_SEGMENT})/facts")
_MCP_SERVE_WORKBOARD_TASK_RE = re.compile(rf"/api/work-board/tasks/({_MCP_SERVE_SEGMENT})")


def mcp_serve_vault_key(token_id: str) -> str:
    """Return the canonical per-token vault key for a minted `seraph-mcp-serve` credential."""
    clean_id = str(token_id or "").strip()
    if not clean_id or "/" in clean_id or clean_id in {".", ".."}:
        raise ValueError("invalid mcp_serve token_id")
    return f"{MCP_SERVE_VAULT_PREFIX}{clean_id}"


def is_mcp_serve_token_revoked(token_id: str) -> bool:
    """Return True if ``token_id`` has been monotonically revoked in this process."""
    normalized_id = str(token_id or "").strip()
    if not normalized_id:
        return True
    with _MCP_SERVE_TOKENS_LOCK:
        return normalized_id in _MCP_SERVE_REVOKED_IDS


def _parse_mcp_serve_scopes(scopes: Iterable[McpServeScope | str]) -> frozenset[McpServeScope]:
    parsed: set[McpServeScope] = set()
    for item in scopes:
        if isinstance(item, McpServeScope):
            parsed.add(item)
        elif isinstance(item, str):
            parsed.add(McpServeScope(item.strip()))
        else:
            raise ValueError(f"invalid mcp_serve scope: {item!r}")
    return frozenset(parsed)


def register_mcp_serve_token(
    *,
    token: str,
    scopes: Iterable[McpServeScope | str],
    owner_principal_id: str,
    operator_session_id: str,
    token_id: str | None = None,
) -> McpServeTokenBinding:
    """Register a server-side scoped bearer token for `seraph-mcp-serve`."""
    raw = str(token or "").strip()
    if len(raw.encode("utf-8")) < _MCP_SERVE_MIN_TOKEN_BYTES:
        raise ValueError("mcp_serve bearer token must be at least 16 bytes")
    owner = str(owner_principal_id or "").strip()
    session = str(operator_session_id or "").strip()
    if not owner or not session:
        raise ValueError("owner_principal_id and operator_session_id are required")
    resolved_scopes = _parse_mcp_serve_scopes(scopes)
    resolved_id = (token_id or f"mcp-serve:{uuid4().hex}").strip()
    token_digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    binding = McpServeTokenBinding(
        token_id=resolved_id,
        token_sha256=token_digest,
        scopes=resolved_scopes,
        owner_principal_id=owner,
        operator_session_id=session,
        active=True,
    )
    with _MCP_SERVE_TOKENS_LOCK:
        if resolved_id in _MCP_SERVE_REVOKED_IDS or token_digest in _MCP_SERVE_REVOKED_DIGESTS:
            raise ValueError("cannot re-register a revoked mcp_serve token")
        _MCP_SERVE_TOKENS[resolved_id] = binding
    return binding


def revoke_mcp_serve_token(token_id: str, *, token_sha256: str | None = None) -> bool:
    """Monotonically revoke an in-memory or vault-loaded `seraph-mcp-serve` token."""
    normalized_id = str(token_id or "").strip()
    if not normalized_id:
        return False
    normalized_digest = (
        token_sha256.strip().lower()
        if isinstance(token_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", token_sha256.strip().lower())
        else None
    )
    with _MCP_SERVE_TOKENS_LOCK:
        _MCP_SERVE_REVOKED_IDS.add(normalized_id)
        if normalized_digest is not None:
            _MCP_SERVE_REVOKED_DIGESTS.add(normalized_digest)
        found = False
        existing = _MCP_SERVE_TOKENS.get(normalized_id)
        if existing is not None:
            _MCP_SERVE_REVOKED_DIGESTS.add(existing.token_sha256)
            _MCP_SERVE_TOKENS[normalized_id] = McpServeTokenBinding(
                token_id=existing.token_id,
                token_sha256=existing.token_sha256,
                scopes=existing.scopes,
                owner_principal_id=existing.owner_principal_id,
                operator_session_id=existing.operator_session_id,
                active=False,
            )
            found = True
        vault_existing = _MCP_SERVE_VAULT_SNAPSHOT.pop(normalized_id, None)
        if vault_existing is not None:
            _MCP_SERVE_REVOKED_DIGESTS.add(vault_existing.token_sha256)
            found = True
        return found


def clear_mcp_serve_tokens() -> None:
    """Clear in-memory `seraph-mcp-serve` token bindings, vault snapshot, and revocations."""
    with _MCP_SERVE_TOKENS_LOCK:
        _MCP_SERVE_TOKENS.clear()
        _MCP_SERVE_VAULT_SNAPSHOT.clear()
        _MCP_SERVE_REVOKED_IDS.clear()
        _MCP_SERVE_REVOKED_DIGESTS.clear()


def mcp_serve_required_scopes(
    method: str,
    path: str,
    *,
    query_params: dict[str, str] | None = None,
    kind_values: list[str] | None = None,
) -> frozenset[McpServeScope] | None:
    """Return required server-side scopes for the closed 5-path MCP-serve allowlist.

    Returns ``None`` for any disallowed route, method, duplicate ``kind`` query
    parameter, or traversal segment.
    """
    segments = path.split("/")
    if any(seg in {".", ".."} for seg in segments):
        return None
    upper = method.upper()
    if upper == "GET" and path == "/api/memory/records":
        if kind_values is not None:
            if len(kind_values) > 1:
                return None
            kind = kind_values[0].strip().lower() if kind_values else ""
        else:
            kind = (query_params or {}).get("kind", "").strip().lower()
        if kind == "fact":
            return frozenset({McpServeScope.FACTS_READ, McpServeScope.MEMORY_READ})
        return frozenset({McpServeScope.MEMORY_READ})
    if upper == "GET":
        match = _MCP_SERVE_ENTITY_FACTS_RE.fullmatch(path)
        if match and ".." not in match.group(1) and match.group(1) != ".":
            return frozenset({McpServeScope.FACTS_READ})
        if path == "/api/work-board/tasks":
            return frozenset({McpServeScope.TASKS_READ})
        task_match = _MCP_SERVE_WORKBOARD_TASK_RE.fullmatch(path)
        if task_match and ".." not in task_match.group(1) and task_match.group(1) != ".":
            return frozenset({McpServeScope.TASKS_READ})
        return None
    if upper == "POST" and path == "/api/work-board/tasks":
        return frozenset({McpServeScope.TASKS_WRITE})
    if upper == "POST" and path == "/api/drafts/local":
        return frozenset({McpServeScope.DRAFTS_CREATE})
    return None


def _parse_mcp_serve_vault_entry(
    item: object,
    *,
    expected_owner: str | None,
    expected_token_id: str | None,
    revoked_ids: set[str],
    revoked_digests: set[str],
) -> McpServeTokenBinding | None:
    if not isinstance(item, dict) or item.get("active", True) is not True:
        return None
    token_id = item.get("token_id")
    token_sha256 = item.get("token_sha256")
    raw_token = item.get("token")
    owner = item.get("owner_principal_id")
    session = item.get("operator_session_id")
    raw_scopes = item.get("scopes")
    if (
        not isinstance(token_id, str)
        or not token_id.strip()
        or not isinstance(owner, str)
        or not owner.strip()
        or not isinstance(session, str)
        or not session.strip()
        or not isinstance(raw_scopes, list)
    ):
        return None
    clean_id = token_id.strip()
    clean_owner = owner.strip()
    if expected_token_id is not None and clean_id != expected_token_id:
        return None
    if expected_owner is not None and clean_owner != expected_owner:
        return None
    digest: str | None = None
    if "token_sha256" in item:
        if isinstance(token_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", token_sha256.strip().lower()):
            digest = token_sha256.strip().lower()
        else:
            # Fail closed when token_sha256 is present but malformed (no fallback to plaintext).
            return None
    elif (
        expected_token_id is None
        and isinstance(raw_token, str)
        and len(raw_token.strip().encode("utf-8")) >= _MCP_SERVE_MIN_TOKEN_BYTES
    ):
        # Plaintext token fallback is allowed only for legacy mcp_serve.tokens entries.
        digest = hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()
    if digest is None:
        return None
    if clean_id in revoked_ids or digest in revoked_digests:
        return None
    if not raw_scopes:
        return None
    try:
        scopes = _parse_mcp_serve_scopes(raw_scopes)
    except ValueError:
        return None
    if not scopes:
        return None
    return McpServeTokenBinding(
        token_id=clean_id,
        token_sha256=digest,
        scopes=scopes,
        owner_principal_id=clean_owner,
        operator_session_id=session.strip(),
        active=True,
    )


async def reload_mcp_serve_tokens_from_vault(
    *,
    owner_principal_id: str | None = None,
) -> int:
    """Explicitly load owner-scoped vault MCP-serve token bindings into memory.

    Reads both per-token entries under ``seraph/mcp-serve/<token_id>`` (canonical
    multi-owner storage) and legacy list entries at ``mcp_serve.tokens``. Never
    called from the per-request HTTP middleware path, preventing DB/audit write
    amplification on invalid inbound bearer tokens. Monotonically skips revoked
    token IDs and digests, and enforces owner matching against the vault row
    owner (and ``owner_principal_id`` when specified).
    """
    from src.vault.repository import vault_repository

    normalized_owner = (
        owner_principal_id.strip()
        if isinstance(owner_principal_id, str) and owner_principal_id.strip()
        else None
    )
    loaded: dict[str, McpServeTokenBinding] = {}
    with _MCP_SERVE_TOKENS_LOCK:
        revoked_ids = set(_MCP_SERVE_REVOKED_IDS)
        revoked_digests = set(_MCP_SERVE_REVOKED_DIGESTS)

    # 1. Per-token owner-scoped entries: seraph/mcp-serve/<token_id>
    per_token_rows = await vault_repository.list_by_prefix(
        MCP_SERVE_VAULT_PREFIX,
        owner_principal_id=normalized_owner,
    )
    for key, raw_val, row_owner in per_token_rows:
        if not row_owner or not row_owner.strip():
            continue
        expected_owner = normalized_owner if normalized_owner is not None else row_owner.strip()
        if row_owner.strip() != expected_owner:
            continue
        expected_token_id = key.removeprefix(MCP_SERVE_VAULT_PREFIX)
        if not MCP_SERVE_TOKEN_ID_RE.fullmatch(expected_token_id):
            continue
        try:
            parsed_item = json.loads(raw_val)
        except ValueError:
            continue
        binding = _parse_mcp_serve_vault_entry(
            parsed_item,
            expected_owner=expected_owner,
            expected_token_id=expected_token_id,
            revoked_ids=revoked_ids,
            revoked_digests=revoked_digests,
        )
        if binding is not None:
            loaded[binding.token_id] = binding

    # 2. Legacy single-key list entry: mcp_serve.tokens
    if normalized_owner is not None:
        legacy_raw = await vault_repository.get(
            _MCP_SERVE_VAULT_KEY,
            owner_principal_id=normalized_owner,
        )
        legacy_rows: list[tuple[str, str, str | None]] = (
            [(_MCP_SERVE_VAULT_KEY, legacy_raw, normalized_owner)] if legacy_raw else []
        )
    else:
        legacy_rows = [
            row
            for row in await vault_repository.list_by_prefix(_MCP_SERVE_VAULT_KEY)
            if row[0] == _MCP_SERVE_VAULT_KEY
        ]
    for _key, raw, row_owner in legacy_rows:
        if not row_owner or not row_owner.strip():
            continue
        expected_owner = normalized_owner if normalized_owner is not None else row_owner.strip()
        if row_owner.strip() != expected_owner:
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(parsed, list):
            continue
        for item in parsed:
            binding = _parse_mcp_serve_vault_entry(
                item,
                expected_owner=expected_owner,
                expected_token_id=None,
                revoked_ids=revoked_ids,
                revoked_digests=revoked_digests,
            )
            if binding is not None and binding.token_id not in loaded:
                loaded[binding.token_id] = binding

    with _MCP_SERVE_TOKENS_LOCK:
        if normalized_owner is not None:
            stale = [
                tid
                for tid, existing in _MCP_SERVE_VAULT_SNAPSHOT.items()
                if existing.owner_principal_id == normalized_owner
            ]
            for tid in stale:
                _MCP_SERVE_VAULT_SNAPSHOT.pop(tid, None)
        else:
            _MCP_SERVE_VAULT_SNAPSHOT.clear()
        for tid, binding in loaded.items():
            if tid not in _MCP_SERVE_REVOKED_IDS and binding.token_sha256 not in _MCP_SERVE_REVOKED_DIGESTS:
                _MCP_SERVE_VAULT_SNAPSHOT[tid] = binding
        return sum(
            1
            for tid in loaded
            if tid in _MCP_SERVE_VAULT_SNAPSHOT
        )


def _resolve_mcp_serve_binding(presented_token: str) -> McpServeTokenBinding | None:
    """Pure in-memory constant-time lookup of an active, unrevoked MCP-serve token."""
    trimmed = presented_token.strip()
    if len(trimmed.encode("utf-8")) < _MCP_SERVE_MIN_TOKEN_BYTES:
        return None
    presented_digest = hashlib.sha256(trimmed.encode("utf-8")).hexdigest()
    with _MCP_SERVE_TOKENS_LOCK:
        revoked_ids = tuple(_MCP_SERVE_REVOKED_IDS)
        revoked_digests = tuple(_MCP_SERVE_REVOKED_DIGESTS)
        candidates = list(_MCP_SERVE_TOKENS.values()) + list(_MCP_SERVE_VAULT_SNAPSHOT.values())

    revoked_match = False
    for revoked_digest in revoked_digests:
        if hmac.compare_digest(presented_digest, revoked_digest):
            revoked_match = True

    matched: McpServeTokenBinding | None = None
    for candidate in candidates:
        if hmac.compare_digest(presented_digest, candidate.token_sha256):
            if not candidate.active or candidate.token_id in revoked_ids:
                revoked_match = True
            elif matched is None:
                matched = candidate
    if revoked_match:
        return None
    return matched


def _is_mcp_serve_bearer_request(request: Request) -> bool:
    """Identify non-coach, non-daemon bearer requests intended for MCP-serve auth."""
    if "authorization" not in request.headers:
        return False
    if "x-seraph-coach-pairing" in request.headers or "x-seraph-node-pairing" in request.headers:
        return False
    path = request.url.path
    if not path.startswith("/api/"):
        return False
    if (
        path in _PUBLIC_PATHS
        or path in _PAIRED_EDGE_INGRESS_PATHS
        or path in _NATIVE_NO_ORIGIN_PATHS
        or _is_native_notification_receipt_path(path)
        or _is_daemon_desktop_rpc_result_path(path)
    ):
        return False
    from src.workflows.selected_context_contract import PAIRED_PATHS
    if path in PAIRED_PATHS:
        return False
    return True
_DAEMON_SINGLE_VALUE_HEADERS = (
    "host",
    "authorization",
    "x-seraph-node-credential",
    "x-seraph-node-device",
    "x-seraph-node-pairing",
    "x-seraph-node-extension",
    "x-seraph-node-reference",
    "x-seraph-daemon-id",
)


def _has_smuggled_daemon_headers(request: Request) -> bool:
    for name in _DAEMON_SINGLE_VALUE_HEADERS:
        values = _header_values(request.headers, name)
        if len(values) > 1 or (name == "host" and len(values) != 1):
            return True
    return "authorization" in request.headers and "x-seraph-node-credential" in request.headers


def _is_daemon_edge_transport_allowed(request: Request) -> bool:
    peer = request.client.host if request.client else None
    if is_loopback_host(peer):
        forwarded: list[str] = []
        for value in _header_values(request.headers, "x-forwarded-for"):
            forwarded.extend(item.strip() for item in value.split(","))
        forwarded.extend(item.strip() for item in _header_values(request.headers, "x-real-ip"))
        for value in _header_values(request.headers, "forwarded"):
            forwarded.extend(_forwarded_for_hosts(value))
        return not any(not is_loopback_host(item) for item in forwarded)
    return is_tailscale_https_transport(
        scheme=request.url.scheme,
        host=_hostname(request.headers.get("host", "")),
        peer=peer,
    )


def _csv(value: str) -> set[str]:
    return {item.strip().rstrip("/") for item in value.split(",") if item.strip()}


def _hostname(value: str) -> str:
    """Normalize a Host header or configured host to its hostname.

    Starlette exposes the port-bearing Host header verbatim (for example
    ``127.0.0.1:8004``).  Comparing it directly with a hostname allow-list
    rejects the managed dev/prod listeners.  Parsing the authority also keeps
    IPv6 literals and optional ports well-defined without accepting a path or
    userinfo component.
    """
    raw = str(value or "").strip()
    if not raw:
        return ""
    if any(character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F for character in raw):
        return ""
    try:
        parsed = urlsplit(f"//{raw}")
        # A Host value is an authority, never a URL with userinfo, path, query,
        # or fragment.  Comparing netloc also rejects control characters that
        # urlsplit silently strips while parsing.
        if parsed.netloc != raw or parsed.path or parsed.query or parsed.fragment:
            return ""
        if parsed.username is not None or parsed.password is not None:
            return ""
        hostname = parsed.hostname
        if not hostname:
            return ""
        # Accessing .port validates both the numeric form and the 0..65535
        # range.  An explicit trailing colon is an empty, invalid port.
        parsed.port
        if raw.endswith(":"):
            return ""
        # Unbracketed IPv6 authorities are ambiguous with host:port and must
        # be rejected; valid IPv6 Host values use brackets.
        if not raw.startswith("[") and raw.count(":") > 1:
            return ""
    except ValueError:
        return ""
    return hostname.strip().rstrip(".").lower()


def _origin_hostname(origin: str) -> str:
    try:
        return (urlsplit(origin).hostname or "").lower()
    except ValueError:
        return ""


_LOCALHOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _is_localhost_subdomain(hostname: str | None) -> bool:
    """True for a well-formed ``<label>(.<label>)*.localhost`` name.

    RFC 6761 reserves ``.localhost``: browsers resolve every such name to
    loopback themselves and never ask DNS, so a page cannot rebind it to
    another address. Case and one trailing dot are normalised first; every
    label must be a non-empty LDH label, so ``.localhost``,
    ``a..localhost``, ``localhost.evil.com`` and ``evil-localhost`` fail.
    """
    raw = str(hostname or "").strip().lower()
    if raw.endswith("."):
        raw = raw[:-1]
    labels = raw.split(".")
    if len(labels) < 2 or labels[-1] != "localhost" or len(raw) > 253:
        return False
    return all(_LOCALHOST_LABEL.fullmatch(label) for label in labels[:-1])


def _local_no_login_name(hostname: str | None) -> bool:
    """Loopback test for the no-login Host/Origin checks only.

    Callers check membership in OPERATOR_AUTH_ALLOWED_HOSTS or
    OPERATOR_AUTH_ALLOWED_ORIGINS first, so a ``*.localhost`` name is
    accepted only when the operator listed it explicitly. Peer, forwarded-hop,
    bind and startup checks keep using ``is_loopback_host``.
    """
    return is_loopback_host(hostname) or _is_localhost_subdomain(hostname)


def validate_request_boundary(*, host: str, origin: str | None, method: str) -> str | None:
    allowed_hosts = {_hostname(item) for item in _csv(settings.operator_auth_allowed_hosts)}
    if not _hostname(host) or _hostname(host) not in allowed_hosts:
        return "origin_forbidden"
    local = local_no_login_active()
    if local and not _local_no_login_name(_hostname(host)):
        # No-login authority is loopback-only: a configured LAN or test host
        # name never reaches it (DNS-rebinding defence). A listed
        # ``*.localhost`` name counts, because browsers pin it to loopback.
        return "origin_forbidden"
    if method.upper() not in _SAFE_METHODS:
        if not origin:
            return "mutation_origin_required"
        if origin.rstrip("/") not in _csv(settings.operator_auth_allowed_origins):
            return "origin_forbidden"
    if local and origin:
        # Without a login there is no cookie to withhold from a cross-site
        # page, so any Origin a browser sends must be an allowed loopback one,
        # even on a safe method. The membership test comes first, so the name
        # test only refuses listed origins that are not loopback names.
        if (
            origin.rstrip("/") not in _csv(settings.operator_auth_allowed_origins)
            or not _local_no_login_name(_origin_hostname(origin))
        ):
            return "origin_forbidden"
    return None


def local_peer_error(peer: str | None) -> str | None:
    """No-login requests must come from a loopback peer."""
    if not is_loopback_host(peer):
        return "local_peer_forbidden"
    return None


def _header_values(headers, name: str) -> list[str]:
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        return [str(value) for value in getlist(name)]
    value = headers.get(name) if hasattr(headers, "get") else None
    return [str(value)] if value is not None else []


def _forwarded_for_hosts(value: str) -> list[str]:
    hosts: list[str] = []
    for element in value.split(","):
        for pair in element.split(";"):
            key, separator, raw = pair.strip().partition("=")
            if not separator or key.strip().lower() != "for":
                continue
            host = raw.strip().strip('"')
            if host.startswith("["):
                host = host[1:].split("]", 1)[0]
            elif host.count(":") == 1:
                host = host.split(":", 1)[0]
            hosts.append(host)
    return hosts


def local_request_error(peer: str | None, headers, *, allow_cross_site: bool = False) -> str | None:
    """The no-login per-request origin checks beyond Host/Origin (#1161).

    - The peer uvicorn reports must be loopback.  A loopback reverse proxy
      such as the Vite dev server forwards the real client in
      ``X-Forwarded-For`` (``xfwd``); every forwarded hop must be loopback
      too, so a LAN client reaching an exposed proxy is refused even if the
      backend's proxy-header handling is disabled.
    - ``Sec-Fetch-Site: cross-site`` is refused, covering Origin-less
      browser requests such as no-cors GETs and image loads.
    """
    peer_error = local_peer_error(peer)
    if peer_error:
        return peer_error
    forwarded: list[str] = []
    for value in _header_values(headers, "x-forwarded-for"):
        forwarded.extend(item.strip() for item in value.split(","))
    forwarded.extend(item.strip() for item in _header_values(headers, "x-real-ip"))
    for value in _header_values(headers, "forwarded"):
        forwarded.extend(_forwarded_for_hosts(value))
    if any(not is_loopback_host(item) for item in forwarded):
        return "local_peer_forbidden"
    sites = {value.strip().lower() for value in _header_values(headers, "sec-fetch-site")}
    if "cross-site" in sites and not allow_cross_site:
        return "cross_site_forbidden"
    return None


def test_bypass_enabled() -> bool:
    return (
        settings.operator_auth_allow_unauthenticated_tests
        and settings.deployment_environment == "test"
    )


def _calendar_auth_failure(path: str, code: str) -> bool:
    """Use the Calendar contract's safe error envelope at the auth edge.

    Calendar setup/control callers need a recoverable, bounded response even
    when the request is rejected before FastAPI reaches the route.  Keep this
    narrow so existing API auth responses retain their established shape.
    """
    return path.startswith("/api/calendar") or path.startswith("/api/governed-schedules")


def is_auth_storage_busy(exc: BaseException) -> bool:
    """Auth-store contention: retryable, never an authentication verdict (#702)."""
    return isinstance(exc, SQLAlchemyTimeoutError) or (
        isinstance(exc, OperationalError) and is_database_locked(exc)
    )


def _auth_failure_response(path: str, code: str, *, status_code: int) -> JSONResponse:
    if _calendar_auth_failure(path, code):
        if code in {"auth_not_configured", "authentication_required", "invalid_token", "session_unavailable"}:
            message = "Authentication is required"
            recovery = "login"
        elif code == "auth_storage_busy":
            # Contention is not a session verdict; the cookie remains valid.
            message = "The operator session could not be checked; retry shortly"
            recovery = "retry_existing_request"
        else:
            message = "The operator session is unavailable"
            recovery = "login"
        return JSONResponse(
            {"detail": {"code": str(code)[:128], "message": message, "recovery_action": recovery}},
            status_code=status_code,
        )
    return JSONResponse({"detail": {"code": str(code)[:128]}}, status_code=status_code)


# ``ownership_proof_invalid`` is a rejected presented credential (continuity
# cookie or recovery code); ``/api/auth/login`` establishes it as 401.
# ``ownership_proof_required`` is an authenticated root without an enrolled
# identity; ``/api/auth/ownership/*`` establishes it as 403.
_AUTH_FAILURE_UNAUTHENTICATED = {
    "authentication_required", "invalid_token", "ownership_proof_invalid",
    "session_expired", "session_revoked", "session_unavailable",
    "coach_phone_pairing_revoked", "coach_phone_pairing_invalid", "coach_phone_owner_revoked",
    "coach_phone_sign_in_changed",
}
_AUTH_FAILURE_FORBIDDEN = {
    "legacy_ownership_unproved", "mutation_origin_required", "ownership_proof_required",
}


def auth_failure_status(code: str) -> int:
    """Typed HTTP status for an ``AuthFailure`` a route did not map itself.

    Session verdicts are 401 (the middleware's own status), boundary and
    ownership-proof refusals 403, a missing recovery record 404, an
    unconfigured authority 503 (as at the middleware edge), and any other
    ownership/recovery state conflict 409 (as ``/api/auth/ownership/*``).
    """
    if code in _AUTH_FAILURE_UNAUTHENTICATED:
        return 401
    if code in _AUTH_FAILURE_FORBIDDEN or code.endswith("_forbidden"):
        return 403
    if code == "recovery_record_unavailable":
        return 404
    if code == "auth_not_configured":
        return 503
    return 409


async def auth_failure_handler(request: Request, exc: AuthFailure) -> JSONResponse:
    """App-wide guard: an ``AuthFailure`` is never surfaced as a 500 (#1175)."""
    code = str(getattr(exc, "code", "") or "authentication_required")
    return _auth_failure_response(request.url.path, code, status_code=auth_failure_status(code))


async def authenticate_websocket(websocket) -> AuthenticatedOperator:
    """Authenticate a WebSocket before accepting it.

    WebSockets do not pass through Starlette's HTTP middleware stack, so the
    handshake must enforce the same host/origin and session-cookie (or paired
    Tailscale phone) boundary.
    """
    if "x-seraph-coach-pairing" in getattr(websocket, "headers", ()):
        from src.auth.coach_phone import (
            authenticate_coach_phone,
            coach_phone_ws_route_allowed,
            is_coach_phone_ws_transport,
        )

        if not coach_phone_ws_route_allowed(websocket.url.path):
            raise AuthFailure("coach_phone_scope_forbidden")
        if (
            not auth_enabled()
            or "cookie" in websocket.headers
            or "origin" in websocket.headers
            or len(_header_values(websocket.headers, "x-seraph-coach-pairing")) != 1
            or len(_header_values(websocket.headers, "authorization")) != 1
            or validate_request_boundary(host=websocket.headers.get("host", ""), origin=None, method="GET") is not None
            or not is_coach_phone_ws_transport(
                scheme=websocket.url.scheme,
                host=_hostname(websocket.headers.get("host", "")),
                peer=websocket.client.host if websocket.client else None,
            )
        ):
            raise AuthFailure("coach_phone_transport_denied")
        scheme, _, credential = websocket.headers["authorization"].partition(" ")
        if scheme != "Bearer":
            raise AuthFailure("coach_phone_pairing_invalid")
        return await authenticate_coach_phone(websocket.headers["x-seraph-coach-pairing"], credential)

    local = False
    if not auth_enabled():
        if test_bypass_enabled():
            return test_bypass_operator()
        if not local_no_login_active():
            raise AuthFailure("auth_not_configured")
        local = True
        client = getattr(websocket, "client", None)
        peer_error = local_request_error(getattr(client, "host", None), websocket.headers)
        if peer_error:
            raise AuthFailure(peer_error)
    boundary_error = validate_request_boundary(
        host=websocket.headers.get("host", ""),
        origin=websocket.headers.get("origin"),
        method="POST",
    )
    if boundary_error:
        raise AuthFailure(boundary_error)
    if local:
        return await authenticate_local_operator()
    return await authenticate_token(
        websocket.cookies.get(settings.operator_auth_cookie_name)
    )


# The maintenance status and abort routes (#1024) authenticate even while a
# maintenance step drains, so the operator can always see and end the window.
_MAINTENANCE_CONTROL_ROUTES = frozenset({("GET", "/api/runtime/maintenance"),
                                         ("POST", "/api/runtime/maintenance/abort")})
MAINTENANCE_CONTROL_PATHS = frozenset(path for _method, path in _MAINTENANCE_CONTROL_ROUTES)


def typed_unavailable_body(code: str, recovery_action: str, *, domain: str | None = None, state: str | None = None,
                           recovery: str | None = None) -> dict:
    """The shared typed 503 body: ``{detail: {code, automatic_retry, recovery_action}}``.

    A blocked runtime domain (#1208, D4) adds ``domain``, ``state`` and the
    operator ``recovery`` text to the same shape; ``code`` is its reason. A
    closed state gate keeps exactly the three original fields.
    """
    detail = {"code": code, "automatic_retry": False, "recovery_action": recovery_action}
    if domain is not None:
        detail.update(domain=domain, state=state, recovery=recovery)
    return {"detail": detail}


def state_provider_unavailable_response(reason_code: str) -> JSONResponse:
    """The one typed 503 for a closed state gate, shared with the app handler."""
    return JSONResponse(status_code=503, content=typed_unavailable_body(reason_code, "retry_after_maintenance"))


class OperatorAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if "x-seraph-coach-pairing" in request.headers:
            return await self._coach_phone(request, call_next)
        if _is_mcp_serve_bearer_request(request):
            mcp_response = await self._mcp_serve_bearer(request, call_next)
            if mcp_response is not None:
                return mcp_response
        local = False
        if not auth_enabled():
            if test_bypass_enabled():
                request.state.operator = test_bypass_operator()
                return await call_next(request)
            if not local_no_login_active():
                if request.url.path.startswith("/api") and not (
                    request.method == "POST" and request.url.path == _BOOTSTRAP_LOCAL_SECRET_PATH
                ):
                    return _auth_failure_response(request.url.path, "auth_not_configured", status_code=503)
                if not request.url.path.startswith("/api"):
                    return await call_next(request)
            else:
                # Local single-operator mode (#1161): no login, but every request
                # must come from a loopback peer and pass the Host/Origin boundary.
                local = True
                from src.workflows.selected_context_contract import COMPANION_ORIGIN, PAIRED_PATHS
                # The paired MV3 companion is a cross-site extension by design; its
                # exact origin and pairing bearer are checked on that closed path.
                companion = (
                    request.method == "POST"
                    and request.url.path in PAIRED_PATHS
                    and request.headers.get("origin") == COMPANION_ORIGIN
                )
                peer_error = local_request_error(
                    request.client.host if request.client else None,
                    request.headers,
                    allow_cross_site=companion,
                )
                if peer_error:
                    return JSONResponse({"detail": {"code": peer_error}}, status_code=403)
        from src.workflows.selected_context_contract import COMPANION_ORIGIN, PAIRED_PATHS
        if request.method == "POST" and request.url.path in PAIRED_PATHS:
            # Closed MV3 ingress only. Never grant browser cookie authority or
            # broaden global CORS, nodes, absent-Origin or OPTIONS behavior.
            boundary_error = validate_request_boundary(
                host=request.headers.get("host", ""), origin=None, method="GET")
            if boundary_error or request.headers.get("origin") != COMPANION_ORIGIN or "cookie" in request.headers:
                return JSONResponse({"detail": {"code": "selected_context_transport_denied"}}, status_code=403)
            return await call_next(request)
        daemon_no_origin = "origin" not in request.headers and "cookie" not in request.headers
        is_desktop_rpc_relay_path = (
            request.url.path == "/api/nodes/edge/desktop-rpc/poll"
            or _is_daemon_desktop_rpc_result_path(request.url.path)
        )
        if is_desktop_rpc_relay_path and not daemon_no_origin:
            return JSONResponse({"detail": {"code": "daemon_edge_transport_denied"}}, status_code=403)
        native_no_origin = (
            request.method == "POST"
            and (
                request.url.path in _NATIVE_NO_ORIGIN_PATHS
                or _is_native_notification_receipt_path(request.url.path)
                or _is_daemon_desktop_rpc_result_path(request.url.path)
            )
            and daemon_no_origin
        )
        boundary_error = validate_request_boundary(
            host=request.headers.get("host", ""),
            origin=request.headers.get("origin"),
            # A safe-method check validates the host without demanding an
            # Origin a native daemon does not send.
            method="GET" if native_no_origin else request.method,
        )
        if boundary_error:
            return JSONResponse({"detail": {"code": boundary_error}}, status_code=403)
        is_daemon_get = (
            not local
            and request.method == "GET"
            and request.url.path in _DAEMON_EDGE_GET_PATHS
            and daemon_no_origin
            and "x-seraph-node-pairing" in request.headers
        )
        if not local and (native_no_origin or is_daemon_get):
            if _has_smuggled_daemon_headers(request) or not _is_daemon_edge_transport_allowed(request):
                return JSONResponse({"detail": {"code": "daemon_edge_transport_denied"}}, status_code=403)
            if is_daemon_get or (
                native_no_origin
                and (
                    _is_native_notification_receipt_path(request.url.path)
                    or _is_daemon_desktop_rpc_result_path(request.url.path)
                )
                and "x-seraph-node-pairing" in request.headers
            ):
                from src.api.observer import authenticate_paired_daemon_operator

                try:
                    uploader, operator = await authenticate_paired_daemon_operator(request)
                except HTTPException as exc:
                    content = (
                        {"detail": exc.detail}
                        if not isinstance(exc.detail, dict) or "detail" not in exc.detail
                        else exc.detail
                    )
                    return JSONResponse(status_code=exc.status_code, content=content, headers=exc.headers)
                except AuthFailure as exc:
                    return _auth_failure_response(request.url.path, exc.code, status_code=401)
                except StateProviderUnavailable as exc:
                    return state_provider_unavailable_response(exc.reason_code)
                except (OperationalError, SQLAlchemyTimeoutError) as exc:
                    if not is_auth_storage_busy(exc):
                        raise
                    return _auth_failure_response(request.url.path, "auth_storage_busy", status_code=503)
                request.state.native_edge_ingress = True
                request.state.operator = operator
                request.state.paired_daemon_uploader = uploader
                return await call_next(request)
        if native_no_origin and request.url.path in _NATIVE_EDGE_AUTH_PATHS:
            # No operator session is established here; the handler must
            # verify the paired-edge credential before acting (#1248).
            request.state.native_edge_ingress = True
            return await call_next(request)
        if native_no_origin and (
            _is_native_notification_receipt_path(request.url.path)
            or _is_daemon_desktop_rpc_result_path(request.url.path)
        ):
            # Falls through to the operator session below; the handler must
            # also verify the paired-edge credential before acting (#1258).
            request.state.native_edge_ingress = True
        # The paired edge authenticates with its scoped node credential at the
        # ingress handler.  Keep the host/origin boundary enforced here, but do
        # not require a browser operator cookie that a native daemon cannot
        # safely hold. Artifact readback and pairing mutations remain operator
        # authenticated because only these exact ingress paths are exempted.
        if (
            request.url.path in _PUBLIC_PATHS
            or request.url.path in _PAIRED_EDGE_INGRESS_PATHS
            or not request.url.path.startswith("/api")
        ):
            return await call_next(request)
        try:
            control = (request.url.path in MAINTENANCE_CONTROL_PATHS
                       and (request.method, request.url.path) in _MAINTENANCE_CONTROL_ROUTES)
            with maintenance_control_scope() if control else nullcontext():
                operator = await self._authenticate(request, local)
        except AuthFailure as exc:
            return _auth_failure_response(request.url.path, exc.code, status_code=401)
        except StateProviderUnavailable as exc:
            # A closed state gate (maintenance or shutdown, #1024) is not an
            # authentication verdict: a typed 503 that keeps the cookie valid.
            return state_provider_unavailable_response(exc.reason_code)
        except (OperationalError, SQLAlchemyTimeoutError) as exc:
            # Storage contention is not an authentication verdict: answer an
            # explicit retryable 503 (the session cookie stays valid), never a
            # bare 500 and never a 401 that would send the operator to login.
            if not is_auth_storage_busy(exc):
                raise
            return _auth_failure_response(request.url.path, "auth_storage_busy", status_code=503)
        request.state.operator = operator
        return await call_next(request)

    @staticmethod
    async def _coach_phone(request: Request, call_next):
        from src.auth.coach_phone import (
            authenticate_coach_phone, coach_phone_route_allowed, is_coach_phone_transport,
        )

        from src.runtime_plugins.capability_seams import CapabilityUnavailable, blocked_body
        from src.runtime_plugins.coach_seam import coach_seam

        path = request.url.path
        if not coach_phone_route_allowed(request.method, path):
            return _auth_failure_response(path, "coach_phone_scope_forbidden", status_code=403)
        # Coach off (or not ready) fails closed for Coach routes, while allowing
        # paired phone requests to unified Seraph /api/voice/* and /api/sessions*.
        if path.startswith("/api/coach/"):
            try:
                coach_seam.journal()
            except CapabilityUnavailable as error:
                return JSONResponse(blocked_body(error.block, authenticated=False), status_code=503)
        if (
            not auth_enabled()
            or "cookie" in request.headers
            or "origin" in request.headers
            or len(_header_values(request.headers, "x-seraph-coach-pairing")) != 1
            or len(_header_values(request.headers, "authorization")) != 1
            or validate_request_boundary(host=request.headers.get("host", ""), origin=None, method="GET")
            or not is_coach_phone_transport(
                scheme=request.url.scheme, host=_hostname(request.headers.get("host", "")),
                peer=request.client.host if request.client else None,
            )
        ):
            return _auth_failure_response(path, "coach_phone_transport_denied", status_code=403)
        scheme, _, credential = request.headers["authorization"].partition(" ")
        if scheme != "Bearer":
            return _auth_failure_response(path, "coach_phone_pairing_invalid", status_code=401)
        try:
            request.state.operator = await authenticate_coach_phone(
                request.headers["x-seraph-coach-pairing"], credential,
            )
        except AuthFailure as exc:
            return _auth_failure_response(path, exc.code, status_code=401)
        except StateProviderUnavailable as exc:
            return state_provider_unavailable_response(exc.reason_code)
        except (OperationalError, SQLAlchemyTimeoutError) as exc:
            if not is_auth_storage_busy(exc):
                raise
            return _auth_failure_response(path, "auth_storage_busy", status_code=503)
        return await call_next(request)

    @staticmethod
    async def _mcp_serve_bearer(request: Request, call_next):
        """Authenticate scoped `seraph-mcp-serve` bearer requests on the 5 allowlisted paths.

        Enforces:
        - No ``Cookie`` or ``Origin`` headers for MCP-serve tokens (prevents browser ambient
          authority or CSRF). Non-MCP bearer requests that carry browser ``Origin``/``Cookie``
          fall through to standard operator auth so unrelated credentials keep their normal
          401/403 behavior.
        - Loopback or Tailscale Serve HTTPS transport plus allowed ``Host``.
        - Constant-time verification against server-side registered/vault-backed scoped tokens.
        - Closed 5-path route allowlist and server-side scope checks (never trusting client
          ``X-Seraph-Mcp-Scope`` headers).
        - Exempts ONLY authenticated MCP-serve bearer requests on allowlisted POST paths from
          browser ``Origin`` CSRF requirements.
        """
        path = request.url.path
        if not auth_enabled() and not local_no_login_active():
            return _auth_failure_response(path, "auth_not_configured", status_code=503)
        if (
            len(_header_values(request.headers, "authorization")) != 1
            or len(_header_values(request.headers, "host")) != 1
            or validate_request_boundary(host=request.headers.get("host", ""), origin=None, method="GET")
            or not _is_daemon_edge_transport_allowed(request)
        ):
            return _auth_failure_response(path, "mcp_serve_transport_denied", status_code=403)
        scheme, _, credential = request.headers["authorization"].partition(" ")
        has_browser_context = "cookie" in request.headers or "origin" in request.headers
        if scheme != "Bearer" or not credential.strip():
            if has_browser_context:
                return None
            return _auth_failure_response(path, "mcp_serve_token_invalid", status_code=401)

        binding = _resolve_mcp_serve_binding(credential)
        if binding is None:
            if has_browser_context:
                return None
            return _auth_failure_response(path, "mcp_serve_token_invalid", status_code=401)

        if has_browser_context:
            return _auth_failure_response(path, "mcp_serve_transport_denied", status_code=403)

        kind_values = request.query_params.getlist("kind")
        if request.method.upper() == "GET" and path == "/api/memory/records" and len(kind_values) > 1:
            return _auth_failure_response(path, "mcp_serve_query_invalid", status_code=400)

        required_scopes = mcp_serve_required_scopes(
            request.method,
            path,
            query_params=dict(request.query_params),
            kind_values=kind_values,
        )
        if required_scopes is None:
            return _auth_failure_response(path, "mcp_serve_route_forbidden", status_code=403)
        if not (binding.scopes & required_scopes):
            return _auth_failure_response(path, "mcp_serve_scope_denied", status_code=403)

        try:
            async with get_session() as db:
                record = await db.scalar(
                    select(OperatorSession)
                    .where(
                        col(OperatorSession.id) == binding.operator_session_id,
                        col(OperatorSession.principal_id) == binding.owner_principal_id,
                        col(OperatorSession.is_bearer_tombstone).is_(False),
                    )
                    .execution_options(populate_existing=True)
                )
                if record is None or record.revoked_at is not None or record.replaced_by_id:
                    return _auth_failure_response(path, "mcp_serve_owner_unavailable", status_code=401)
                from datetime import timezone
                from src.auth.service import _aware
                from src.utils.clock import get_clock
                now = get_clock().now(timezone.utc)
                if now >= _aware(record.idle_expires_at) or now >= _aware(record.absolute_expires_at):
                    return _auth_failure_response(path, "mcp_serve_owner_unavailable", status_code=401)
                if record.operator_identity_id:
                    identity = await db.get(
                        OperatorIdentity,
                        record.operator_identity_id,
                        populate_existing=True,
                    )
                    if identity is None or identity.revoked_at is not None:
                        return _auth_failure_response(path, "mcp_serve_owner_unavailable", status_code=401)
                continuity, recovery = await _ownership_metadata(db, record)
                operator = _operator_for_record(
                    record,
                    token_hash=record.token_hash,
                    ownership_continuity=continuity,
                    ownership_recovery_action=recovery,
                )
        except AuthFailure as exc:
            return _auth_failure_response(path, exc.code, status_code=401)
        except StateProviderUnavailable as exc:
            return state_provider_unavailable_response(exc.reason_code)
        except (OperationalError, SQLAlchemyTimeoutError) as exc:
            if not is_auth_storage_busy(exc):
                raise
            return _auth_failure_response(path, "auth_storage_busy", status_code=503)

        request.state.operator = operator
        request.state.mcp_serve_token_id = binding.token_id
        request.state.mcp_serve_scopes = binding.scopes
        return await call_next(request)

    @staticmethod
    async def _authenticate(request: Request, local: bool):
        if local:
            return await authenticate_local_operator()
        if request.method == "GET" and request.url.path == "/api/operator/continuation":
            from src.auth.service import authenticate_home_token_readonly
            return await authenticate_home_token_readonly(request.cookies.get(settings.operator_auth_cookie_name))
        return await authenticate_token(request.cookies.get(settings.operator_auth_cookie_name))

"""Shared connector SDK types (#1309, slice 2): bindings, OAuth endpoints, the transport boundary.

* ``ConnectorBinding`` is one composed connector: its validated manifest and
  the digest the booted profile pins. ``resolve_binding`` builds it from the
  composition this process booted through (never from a provider's say-so).
* ``OAuthEndpoints`` are a provider's authorize, token and revoke URLs. Each
  host must be the one its manifest declares (``authorize_host``,
  ``token_host``; a revoke URL only when ``revoke.supported`` and its host is in
  ``egress``).
* ``ConnectorTransport`` is the one network boundary every connector contact
  crosses: an async callable taking a ``ConnectorRequest``. Tests pass fakes.
  ``checked_url`` refuses any URL whose host is not an exact ``egress`` host.
* Vault keys follow ``connector/<connector_id>/<connection_id>/<field>``;
  ``ConnectorConnection.vault_secret_key`` holds the prefix as a reference.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import stat
from typing import Any, Mapping, Protocol
from urllib.parse import urlsplit

from . import manifest as _manifest
from .manifest import ConnectorAuthMethod, ConnectorManifest, load_manifest, manifest_digest

# The vault fields one SDK connection may hold.
ACCESS_TOKEN = "access_token"
REFRESH_TOKEN = "refresh_token"
PKCE_VERIFIER = "pkce_verifier"
# The per-connection data key that encrypts and keys the digests of evidence text
# (slice 3). Disconnect deletes it with the other fields: crypto-shredding.
EVIDENCE_KEY = "evidence_key"
VAULT_FIELDS = (ACCESS_TOKEN, REFRESH_TOKEN, PKCE_VERIFIER, EVIDENCE_KEY)
# A local cockpit may receive the callback over plain HTTP only on loopback.
LOOPBACK_REDIRECT_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class ConnectorRefused(RuntimeError):
    """A typed refusal; ``code`` is a fixed string, never provider or operator text."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ConnectorRequest:
    method: str
    url: str
    # Never in ``repr``: a signed request carries the bearer token here.
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    # A form body (OAuth endpoints) or a JSON body; at most one.
    form: Mapping[str, str] | None = field(default=None, repr=False)
    json_body: Any = field(default=None, repr=False)


@dataclass(frozen=True)
class ConnectorResponse:
    status: int
    body: Any = field(default=None, repr=False)
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


class ConnectorTransport(Protocol):
    """The one network boundary. One call is one request, sent once.

    A transport must never follow a redirect: it returns a 3xx answer as it
    is, so a signed request can never be replayed to a host the manifest does
    not list (the SDK checks every URL it sends to, not URLs a provider
    answers with). It never retries.
    """

    async def __call__(self, request: ConnectorRequest) -> ConnectorResponse: ...


def checked_url(url: Any, hosts: tuple[str, ...] | frozenset[str]) -> str:
    """``url`` when it is ``https://<exact host>/...`` for one of ``hosts``; else ``connector_egress_refused``."""
    if type(url) is not str or len(url) > 2048 or any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise ConnectorRefused("connector_egress_refused")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ConnectorRefused("connector_egress_refused") from None
    # No user info, no port, no case games: the network location is exactly the host.
    if (parts.scheme != "https" or port is not None or parts.netloc != parts.hostname
            or parts.hostname not in hosts or parts.fragment):
        raise ConnectorRefused("connector_egress_refused")
    return url


@dataclass(frozen=True)
class ConnectorBinding:
    """One composed connector: the validated manifest and its pinned digest."""
    manifest: ConnectorManifest
    digest: str

    @property
    def connector_id(self) -> str:
        return self.manifest.connector_id

    @classmethod
    def from_bytes(cls, data: bytes, *, connector_id: str | None = None) -> "ConnectorBinding":
        return cls(load_manifest(data, connector_id=connector_id), manifest_digest(data))


def read_regular_manifest_bytes(
    base_dir: Path,
    rel_path: str,
    *,
    max_bytes: int = _manifest.MAX_MANIFEST_BYTES,
) -> bytes:
    """Safely read a regular non-symlink manifest file under ``base_dir``.

    Resolves ``base_dir`` first so symlinked deployment roots (for example
    ``/var -> /private/var``) work while rejecting symlinks on the manifest
    file itself or traversal outside ``base_dir``, opening with ``O_NOFOLLOW``
    and validating ``S_ISREG`` via ``fstat``.
    """
    base_resolved = base_dir.resolve(strict=True)
    candidate = base_resolved / rel_path
    if (
        not candidate.parent.resolve(strict=True).is_relative_to(base_resolved)
        or candidate.resolve(strict=True) != candidate
    ):
        raise OSError("connector manifest path is unsafe")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(candidate, flags)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            raise OSError("connector manifest is not a bounded regular file")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def native_writes_enabled(connector_id: str) -> bool:
    """Return True unless a Python-native connector has write opt-in disabled."""
    if connector_id not in _manifest.NATIVE_CONNECTOR_PROVIDERS:
        return True
    from config.settings import settings

    return bool(getattr(settings, f"{connector_id}_connector_writes_enabled", False))


def resolve_binding(connector_id: str, *, require_enabled: bool = True) -> ConnectorBinding:
    """The binding of a connector the booted composition pins (and, by default, turns on).

    Refuses ``connector_provider_not_composed`` (not reviewed, or the booted
    profile pins no digest for it), ``connector_provider_off`` (its
    ``seraph.connectors.v1#provider_<id>`` row, else its reviewed default or
    native opt-in setting, is off) and ``connector_manifest_changed`` (the file
    no longer matches the pinned/reviewed digest, or is missing, symlinked, or
    invalid). Disconnect resolves with ``require_enabled=False``: turning a
    connector off never blocks removing it.
    """
    from src.runtime_plugins import composition
    from src.runtime_plugins.profiles import booted_profile, connector_row_id
    from .manifest import ConnectorManifestInvalid, MAX_MANIFEST_BYTES

    providers = _manifest.registered_connector_providers()
    entry = providers.get(connector_id)
    if entry is None:
        raise ConnectorRefused("connector_provider_not_composed")

    is_native = (
        connector_id in _manifest.NATIVE_CONNECTOR_PROVIDERS
        and connector_id not in _manifest.CONNECTOR_PROVIDERS
    )
    booted = booted_profile()
    pinned = None if booted is None else booted.connectors.get(connector_id)
    if pinned is None:
        raise ConnectorRefused("connector_provider_not_composed")
    if require_enabled:
        set_by_patch, value = booted.value(connector_row_id(connector_id))
        if set_by_patch:
            enabled = bool(value)
        elif is_native:
            from config.settings import settings

            enabled = bool(getattr(settings, f"{connector_id}_connector_enabled", entry.default_enabled))
        else:
            enabled = entry.default_enabled
        if not enabled:
            raise ConnectorRefused("connector_provider_off")
    base_dir = Path(__file__).resolve().parent if is_native else composition.PACKAGE_ROOT
    try:
        data = read_regular_manifest_bytes(base_dir, entry.manifest_path, max_bytes=MAX_MANIFEST_BYTES)
        binding = ConnectorBinding.from_bytes(data, connector_id=connector_id)
    except (OSError, ConnectorManifestInvalid):
        raise ConnectorRefused("connector_manifest_changed") from None
    if binding.digest != pinned:
        raise ConnectorRefused("connector_manifest_changed")
    if is_native:
        reviewed_digest = _manifest.NATIVE_CONNECTOR_MANIFEST_DIGESTS.get(connector_id)
        if reviewed_digest is None or binding.digest != reviewed_digest:
            raise ConnectorRefused("connector_manifest_changed")
    return binding


def _endpoint(url: Any, host: str | None) -> str:
    if host is None:
        raise ConnectorRefused("connector_endpoint_invalid")
    try:
        checked_url(url, (host,))
    except ConnectorRefused:
        raise ConnectorRefused("connector_endpoint_invalid") from None
    if urlsplit(url).query:
        raise ConnectorRefused("connector_endpoint_invalid")
    return url


@dataclass(frozen=True)
class OAuthEndpoints:
    """A provider's OAuth 2 endpoints for one ``oauth2_pkce`` auth method (public client, PKCE S256)."""
    client_id: str
    authorize_url: str
    token_url: str
    # The cockpit's own callback origin and path (design question 8).
    redirect_uri: str
    revoke_url: str | None = None

    def checked(self, manifest: ConnectorManifest, method: ConnectorAuthMethod) -> "OAuthEndpoints":
        if method.kind != "oauth2_pkce":
            raise ConnectorRefused("connector_auth_method_unsupported")
        if (type(self.client_id) is not str or not 1 <= len(self.client_id) <= 256
                or any(ord(char) < 33 or ord(char) > 126 for char in self.client_id)):
            raise ConnectorRefused("connector_endpoint_invalid")
        _endpoint(self.authorize_url, method.authorize_host)
        _endpoint(self.token_url, method.token_host)
        if self.revoke_url is not None:
            if not method.revoke_supported:
                raise ConnectorRefused("connector_endpoint_invalid")
            _endpoint(self.revoke_url, self.revoke_url_host(manifest))
        redirect = self.redirect_uri
        if type(redirect) is not str or len(redirect) > 512 or any(ord(char) < 33 for char in redirect):
            raise ConnectorRefused("connector_endpoint_invalid")
        try:
            parts = urlsplit(redirect)
        except ValueError:
            raise ConnectorRefused("connector_endpoint_invalid") from None
        if not parts.hostname or parts.fragment or parts.username or parts.password:
            raise ConnectorRefused("connector_endpoint_invalid")
        # The cockpit's own origin: HTTPS, or plain HTTP only on this machine's loopback.
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK_REDIRECT_HOSTS):
            raise ConnectorRefused("connector_endpoint_invalid")
        return self

    def revoke_url_host(self, manifest: ConnectorManifest) -> str | None:
        host = urlsplit(self.revoke_url or "").hostname
        return host if host in manifest.egress else None


def vault_prefix(connector_id: str, connection_id: str) -> str:
    return f"connector/{connector_id}/{connection_id}"


def vault_key(prefix: str, name: str) -> str:
    if name not in VAULT_FIELDS:
        raise ValueError("connector_vault_field_unknown")
    return f"{prefix}/{name}"


__all__ = ["ACCESS_TOKEN", "EVIDENCE_KEY", "PKCE_VERIFIER", "REFRESH_TOKEN", "VAULT_FIELDS", "ConnectorBinding", "ConnectorRefused",
           "ConnectorRequest", "ConnectorResponse", "ConnectorTransport", "OAuthEndpoints", "checked_url",
           "native_writes_enabled", "read_regular_manifest_bytes", "resolve_binding", "vault_key", "vault_prefix"]

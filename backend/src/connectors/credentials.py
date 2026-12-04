"""The provider-scoped credential handle (#1309, slice 2; design §1.2, §2.1, §2.2).

A provider never receives a vault key name or a token. It receives a
``CredentialHandle`` bound to one connection at one revision, and calls
``await handle.send(request)``. For each call, before any contact, the handle:

1. refuses a URL whose host is not an exact manifest ``egress`` host
   (``connector_egress_refused``) and a request that brings its own
   ``Authorization`` header (``connector_request_invalid``);
2. re-checks the connection (owner, connector, manifest digest, ``ready``,
   the expected revision) and reads the credential from the vault **in the
   same writer transaction** (``BEGIN IMMEDIATE``, ``VaultRepository.read_in``,
   which also records the vault access event). A row Disconnect moved to
   ``revoking``, or a missing key, refuses with ``connector_credential_revoked``;
   a changed revision with ``connector_connection_changed``;
3. only then signs the request and hands it to the transport, once.

So every page of a paginated read is admitted on its own: after Disconnect
commits, the next page makes zero contacts. A call admitted before the commit
finishes (it is one request already on its way).

Token refresh (design question 9): only when the provider's own ``expires_in``
for the current access token has passed (``access_expires_at``, read on the
clock seam), once, before contact. A refresh the provider refuses
(HTTP 400/401) sets ``needs_reconnect`` (revision + 1, audited); a transport
failure or other answer refuses the call with ``connector_refresh_failed`` and
changes nothing. If the refusal is only because another call refreshed first
(the credential fingerprint or expiry changed since this call read them, as a
rotating provider causes), nothing is marked and this call re-admits once from
the vault; it never asks the provider again. Seraph adds no timer, background refresh or expiry of its
own. The connectors seam is not asked here: a read is admitted once, at its
own admitting commit (slice 3); past it, only revocation stops it.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
import hashlib
from typing import Any

from .sdk import (ACCESS_TOKEN, REFRESH_TOKEN, ConnectorBinding, ConnectorRefused, ConnectorRequest,
                  ConnectorResponse, ConnectorTransport, OAuthEndpoints, checked_url, vault_key)
from .store import ConnectorOwner, add_audit, audit_details, aware, begin_write, load_row, now, owned

MAX_TOKEN = 8192


@dataclass(frozen=True)
class TokenGrant:
    """A parsed token endpoint answer; the token values never appear in ``repr``."""
    access_token: str
    refresh_token: str | None
    expires_in: int | None
    scopes: tuple[str, ...]

    def __repr__(self) -> str:
        return f"TokenGrant(expires_in={self.expires_in!r}, scopes={self.scopes!r})"


def _token(value: Any) -> str:
    if (type(value) is not str or not 1 <= len(value) <= MAX_TOKEN
            or any(ord(char) < 33 or ord(char) > 126 for char in value)):
        raise ConnectorRefused("connector_token_response_invalid")
    return value


def parse_token_response(response: Any) -> TokenGrant:
    """RFC 6749 §5.1: a 200 JSON object with a bearer ``access_token``; anything else is refused."""
    if not isinstance(response, ConnectorResponse) or response.status != 200 or type(response.body) is not dict:
        raise ConnectorRefused("connector_token_response_invalid")
    body = response.body
    token_type = body.get("token_type", "bearer")
    if type(token_type) is not str or token_type.lower() != "bearer":
        raise ConnectorRefused("connector_token_response_invalid")
    refresh = body.get("refresh_token")
    expires = body.get("expires_in")
    if expires is not None and (type(expires) is not int or not 1 <= expires <= 10 * 365 * 86400):
        raise ConnectorRefused("connector_token_response_invalid")
    scope = body.get("scope", "")
    if type(scope) is not str or len(scope) > 4096:
        raise ConnectorRefused("connector_token_response_invalid")
    return TokenGrant(_token(body.get("access_token")), None if refresh is None else _token(refresh), expires,
                      tuple(item for item in scope.replace(",", " ").split() if item))


def fingerprint(grant: TokenGrant) -> str:
    """An identity of the stored credential that reveals nothing about it."""
    return hashlib.sha256((grant.refresh_token or grant.access_token).encode()).hexdigest()[:32]


def expiry(grant: TokenGrant):
    return None if grant.expires_in is None else now() + timedelta(seconds=grant.expires_in)


def refusal_for(row: Any, owner: ConnectorOwner, binding: ConnectorBinding, expected_revision: int) -> str | None:
    """Why a connection does not admit a call now; None when it does."""
    if not owned(row, owner) or row.connector_id != binding.connector_id:
        return "connector_connection_not_found"
    if row.state in {"revoking", "revoked"}:
        return "connector_credential_revoked"
    if row.state == "needs_reconnect":
        return "connector_needs_reconnect"
    if row.state != "ready":
        return "connector_connection_not_ready"
    if row.revision != expected_revision:
        return "connector_connection_changed"
    if row.manifest_digest != binding.digest:
        return "connector_manifest_changed"
    return None


class CredentialHandle:
    """Signs and sends one connection's requests; never exposes a vault key or token to its caller."""

    def __init__(self, *, owner: ConnectorOwner, binding: ConnectorBinding, connection_id: str,
                 expected_revision: int, transport: ConnectorTransport, endpoints: OAuthEndpoints) -> None:
        self._owner = owner
        self._binding = binding
        self._connection_id = connection_id
        self._revision = expected_revision
        self._transport = transport
        self._endpoints = endpoints

    def __repr__(self) -> str:
        return f"<CredentialHandle {self._binding.connector_id} revision={self._revision}>"

    @property
    def connection_id(self) -> str:
        return self._connection_id

    @property
    def revision(self) -> int:
        return self._revision

    async def send(self, request: ConnectorRequest) -> ConnectorResponse:
        checked_url(request.url, self._binding.manifest.egress)
        if any(type(name) is not str or name.lower() == "authorization" for name in request.headers):
            raise ConnectorRefused("connector_request_invalid")
        token = await self._admit(allow_refresh=True)
        signed = replace(request, headers={**request.headers, "Authorization": f"Bearer {token}"})
        return await self._transport(signed)

    async def _admit(self, *, allow_refresh: bool) -> str:
        """Re-check the row and read the credential in one writer transaction; refresh first when the provider says.

        ``BEGIN IMMEDIATE`` makes the row check and the vault read one
        serialised unit: Disconnect's first transaction commits either before
        it (this call is refused) or after it (this call was admitted first),
        never between the two reads.
        """
        from src.db.engine import get_session
        from src.vault.repository import vault_repository
        async with get_session() as db:
            await begin_write(db)
            row = await load_row(db, self._connection_id)
            code = refusal_for(row, self._owner, self._binding, self._revision)
            if code is not None:
                raise ConnectorRefused(code)
            prefix = row.vault_secret_key
            access = await vault_repository.read_in(db, vault_key(prefix, ACCESS_TOKEN),
                                                    owner_principal_id=self._owner.principal_id)
            if access is None:
                raise ConnectorRefused("connector_credential_revoked")
            expires_at = aware(row.access_expires_at)
            due = expires_at is not None and now() >= expires_at
            seen = (row.credential_fingerprint, expires_at)
            refresh = None
            if due and allow_refresh:
                refresh = await vault_repository.read_in(db, vault_key(prefix, REFRESH_TOKEN),
                                                         owner_principal_id=self._owner.principal_id)
        if not due:
            return access
        if not allow_refresh:
            # Re-admitted after another call's refresh, and still due: refuse; never a second refresh.
            raise ConnectorRefused("connector_connection_changed")
        return await self._refresh(prefix, refresh, seen)

    async def _refresh(self, prefix: str, refresh_token: str | None, seen: tuple[Any, Any]) -> str:
        from src.vault.repository import vault_repository
        if refresh_token is None:
            if await self._needs_reconnect("no_refresh_token", seen):
                return await self._admit(allow_refresh=False)
            raise ConnectorRefused("connector_needs_reconnect")
        request = ConnectorRequest("POST", checked_url(self._endpoints.token_url, self._binding.manifest.egress),
                                   form={"grant_type": "refresh_token", "refresh_token": refresh_token,
                                         "client_id": self._endpoints.client_id})
        try:
            response = await self._transport(request)
        except Exception:  # noqa: BLE001 - an unclear answer changes nothing; the call is refused
            raise ConnectorRefused("connector_refresh_failed") from None
        if isinstance(response, ConnectorResponse) and response.status in {400, 401}:
            if await self._needs_reconnect("refresh_refused", seen):
                # Another call refreshed meanwhile (a rotating provider refuses the old refresh
                # token): this call reads the new credential from the vault. No provider retry.
                return await self._admit(allow_refresh=False)
            raise ConnectorRefused("connector_needs_reconnect")
        try:
            grant = parse_token_response(response)
        except ConnectorRefused:
            raise ConnectorRefused("connector_refresh_failed") from None
        owner = self._owner.principal_id
        await vault_repository.store(vault_key(prefix, ACCESS_TOKEN), grant.access_token, owner_principal_id=owner)
        if grant.refresh_token is not None:
            await vault_repository.store(vault_key(prefix, REFRESH_TOKEN), grant.refresh_token,
                                         owner_principal_id=owner)
        from src.db.engine import get_session
        async with get_session() as db:
            await begin_write(db)
            row = await load_row(db, self._connection_id)
            code = refusal_for(row, self._owner, self._binding, self._revision)
            if code is None:
                row.access_expires_at = expiry(grant)
                row.credential_fingerprint = fingerprint(grant)
                row.updated_at = now()
                return grant.access_token
        # Disconnected while refreshing: the keys this refresh wrote must not outlive the revocation.
        for name in (ACCESS_TOKEN, REFRESH_TOKEN):
            await vault_repository.delete(vault_key(prefix, name), owner_principal_id=owner)
        raise ConnectorRefused(code)

    async def _needs_reconnect(self, reason: str, seen: tuple[Any, Any]) -> bool:
        """Mark ``needs_reconnect`` unless the credential changed since this call read it.

        Returns True when another call refreshed the credential meanwhile (the
        connection is healthy; nothing is written), False when this call
        marked it or it was already not admitting.
        """
        from src.db.engine import get_session
        async with get_session() as db:
            await begin_write(db)
            row = await load_row(db, self._connection_id)
            if refusal_for(row, self._owner, self._binding, self._revision) is not None:
                return False
            if (row.credential_fingerprint, aware(row.access_expires_at)) != seen:
                return True
            old = row.revision
            row.state, row.revision, row.updated_at = "needs_reconnect", old + 1, now()
            add_audit(db, "connector_connection_needs_reconnect",
                      f"Connector {row.connector_id}: the provider stopped accepting Seraph's key",
                      audit_details(row, old_revision=old, new_revision=row.revision, reason=reason), actor="system")
            return False


__all__ = ["CredentialHandle", "TokenGrant", "expiry", "fingerprint", "parse_token_response", "refusal_for"]

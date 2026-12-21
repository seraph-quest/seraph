"""Connector connections: PKCE connect, audited Disconnect and the directory (#1309, slice 2).

Owned by ``seraph.connections.v1``; secrets by the pinned ``seraph.vault.v1``.
``ConnectorConnection`` holds references only (design §2.1).

**Connect** (design question 8): OAuth 2 authorization code with PKCE (S256)
through the cockpit's own callback.

* ``begin_connect`` writes a ``preparing`` row bound to the operator session,
  keeps only the sha256 of the one-time ``state`` value on it, stores the code
  verifier in the vault and returns the provider's authorize URL. It contacts
  nothing.
* ``finish_connect`` consumes the login once: in one writer transaction it
  finds the pending login by its ``state`` digest (same owner and session),
  reads the verifier, and, as the last step before that commit, asks the
  connectors seam (``connectors_seam``, never the registry). The finish must
  name the same callback (``redirect_uri``) the login started with. A refusal rolls
  back (the login stays pending, nothing is consumed or contacted) and is
  recorded as a ``capability_seam`` block under ``connector:<connector_id>``.
  After the commit it makes one token request; the tokens go only to the
  vault, and a second writer transaction re-checks the row and marks it
  ``ready`` (a cancelled login instead deletes the keys just written).
* ``cancel_connect`` cancels a pending login. The login has no timer: it ends
  only by use or by the operator.

**Disconnect** (design §2.2, questions 10 and 14):

1. one writer transaction: ``revoking``, revision + 1, every active read
   grant on it ``revoked`` (slice 3), every draft and unclaimed send on it
   ``cancelled`` with its approval denied unspent (slice 4), audit
   ``connector_connection_revoked``.
   From this commit every credential handle bound to the connection refuses
   its next call, and no read can be admitted or adopted;
2. every vault key under the connection is deleted;
3. evidence purge (question 14, slice 3): the text of every evidence row of
   the connection is dropped; provenance and digests stay;
4. one provider-side revoke call when the manifest says ``revoke.supported``
   and a revoke URL is given; a failure is reported in plain words;
5. ``revoked``, audit ``connector_connection_revoke_completed``.

A Disconnect interrupted after step 1 resumes from step 2 when called again.

**Adoption**: ``adopt_result`` writes a read's result only in a writer
transaction that re-checks the connection is still ``ready`` at the revision
the read was admitted at; otherwise the result is dropped and purged.

Nothing here starts a task, timer or thread. Importing creates nothing.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
import logging
import secrets
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import urlencode
import uuid

from .credentials import expiry, fingerprint, parse_token_response, refusal_for
from .sdk import (ACCESS_TOKEN, PKCE_VERIFIER, REFRESH_TOKEN, VAULT_FIELDS, ConnectorBinding, ConnectorRefused,
                  ConnectorRequest, ConnectorResponse, ConnectorTransport, OAuthEndpoints, checked_url, vault_key,
                  vault_prefix)
from .store import ConnectorOwner, add_audit, audit_details, begin_write, load_row, now, owned

logger = logging.getLogger(__name__)

T = TypeVar("T")
SEAM_STATUS_SOURCE = "capability_seam"
MAX_ACCOUNT_LABEL = 200


def status_key(connector_id: str) -> str:
    """The ``background_job_status`` key a refused connector admission is recorded under."""
    return f"connector:{connector_id}"


def _state_digest(state: Any) -> str:
    if type(state) is not str or not 32 <= len(state) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in state):
        raise ConnectorRefused("connector_login_unknown")
    return hashlib.sha256(state.encode()).hexdigest()


def _redirect_digest(redirect_uri: str) -> str:
    return hashlib.sha256(redirect_uri.encode()).hexdigest()


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _label(value: Any) -> str:
    if type(value) is not str:
        return ""
    cleaned = "".join(char for char in value if char.isprintable()).strip()
    return cleaned[:MAX_ACCOUNT_LABEL]


def project(row: Any) -> dict[str, Any]:
    """The only shape a connection leaves the backend in: no vault key, fingerprint or login digest."""
    return {"connection_id": row.connection_id, "connector_id": row.connector_id,
            "auth_method": row.auth_method, "account_label": row.account_label,
            "granted_scopes": json.loads(row.granted_scopes_json or "[]"), "state": row.state,
            "revision": row.revision, "manifest_digest": row.manifest_digest,
            "login_pending": row.login_state_digest is not None, "provider_revoke": row.provider_revoke or None}


# ------------------------------------------------- existing-row projection (#1553 M2)
#
# The pre-SDK connection rows are wrapped, not rewritten: the directory projects
# them into one list of connector, connection, account label, state and revision.
# Every projection names fixed fields only, so a vault key, credential fingerprint
# or binding column can never leave the backend through this seam.


def _existing_google(row: Any) -> dict[str, Any]:
    connector = "gmail" if row.service == "gmail_readonly" else "calendar"
    return {"connector": connector, "connection": row.connection_id, "account_label": row.label,
            "state": row.state, "revision": row.revision}


def _existing_github_followthrough(row: Any) -> dict[str, Any]:
    return {"connector": "github", "connection": row.id, "account_label": row.repository,
            "state": row.mode, "revision": row.revision}


def _existing_github_activity(row: Any) -> dict[str, Any]:
    return {"connector": "github", "connection": row.id, "account_label": row.identity_login,
            "state": row.state, "revision": row.revision}


def _existing_forgejo(row: Any) -> dict[str, Any]:
    return {"connector": "forgejo", "connection": row.id, "account_label": row.provider_login,
            "state": row.state, "revision": row.revision}


class ConnectionDirectory:
    """Read-only list of an owner's SDK connections, projected (design §4.3 M2 adds the existing rows)."""

    async def list_existing(self, owner: ConnectorOwner, *, github_identity_id: str | None = None) -> \
            list[dict[str, Any]]:
        """Project the existing (pre-SDK) connection rows and the GitHub activity source (#1553 M2).

        One list of connector, connection, account label, state and revision. The rows
        themselves are unchanged; this only wraps them. The GitHub activity source belongs
        to the operator identity (``owner_identity_id``), which survives logins, so it is
        projected only when the caller supplies that identity; the principal-owned rows are
        projected for the owner's principal. No vault key, credential fingerprint or binding
        column is ever surfaced.
        """
        from sqlalchemy import select
        from sqlmodel import col
        from src.db.engine import get_session
        from src.db.models import (ForgejoConnection, GitHubActivitySource, GitHubFollowthroughConnection,
                                   GoogleServiceConnection)
        async with get_session() as db:
            google = (await db.execute(select(GoogleServiceConnection).where(
                col(GoogleServiceConnection.owner_principal_id) == owner.principal_id).order_by(
                GoogleServiceConnection.connection_id))).scalars().all()
            followthrough = (await db.execute(select(GitHubFollowthroughConnection).where(
                col(GitHubFollowthroughConnection.owner_principal_id) == owner.principal_id).order_by(
                GitHubFollowthroughConnection.id))).scalars().all()
            forgejo = (await db.execute(select(ForgejoConnection).where(
                col(ForgejoConnection.owner_principal_id) == owner.principal_id).order_by(
                ForgejoConnection.id))).scalars().all()
            projected: list[dict[str, Any]] = [_existing_google(row) for row in google]
            projected += [_existing_github_followthrough(row) for row in followthrough]
            if github_identity_id is not None:
                activity = (await db.execute(select(GitHubActivitySource).where(
                    col(GitHubActivitySource.owner_identity_id) == github_identity_id).order_by(
                    GitHubActivitySource.id))).scalars().all()
                projected += [_existing_github_activity(row) for row in activity]
            projected += [_existing_forgejo(row) for row in forgejo]
            return projected

    async def list(self, owner: ConnectorOwner) -> list[dict[str, Any]]:
        from sqlalchemy import select
        from src.db.engine import get_session
        from src.db.models import ConnectorConnection
        async with get_session() as db:
            rows = (await db.execute(select(ConnectorConnection).where(
                ConnectorConnection.owner_principal_id == owner.principal_id).order_by(
                ConnectorConnection.created_at, ConnectorConnection.connection_id))).scalars().all()
            return [project(row) for row in rows]

    async def get(self, owner: ConnectorOwner, connection_id: str) -> dict[str, Any] | None:
        from src.db.engine import get_session
        async with get_session() as db:
            row = await load_row(db, connection_id)
            return project(row) if owned(row, owner) else None


# ------------------------------------------------------------------ connect

@dataclass(frozen=True)
class ConnectStart:
    connection_id: str
    revision: int
    authorize_url: str = field(repr=False)


def _method(binding: ConnectorBinding, auth_method_id: str, endpoints: OAuthEndpoints):
    method = binding.manifest.auth_method(auth_method_id)
    if method is None:
        raise ConnectorRefused("connector_auth_method_unknown")
    endpoints.checked(binding.manifest, method)
    return method


async def begin_connect(owner: ConnectorOwner, binding: ConnectorBinding, auth_method_id: str,
                        endpoints: OAuthEndpoints, *, replaces_connection_id: str | None = None) -> ConnectStart:
    """Start one PKCE login; contacts nothing. The ``state`` value exists only in the returned URL.

    ``replaces_connection_id`` (Reconnect, slice 5) names the owner's own
    connection of this connector that the finished sign-in replaces; any other
    id is refused (``connector_connection_not_found``) before anything is written.
    """
    from src.db.engine import get_session
    from src.db.models import ConnectorConnection
    from src.vault.repository import vault_repository
    method = _method(binding, auth_method_id, endpoints)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    connection_id = uuid.uuid4().hex
    prefix = vault_prefix(binding.connector_id, connection_id)
    async with get_session() as db:
        await begin_write(db)
        if replaces_connection_id is not None:
            replaced = await load_row(db, replaces_connection_id) if type(replaces_connection_id) is str else None
            if (not owned(replaced, owner) or replaced.connector_id != binding.connector_id
                    or replaced.state not in {"ready", "needs_reconnect"}):
                raise ConnectorRefused("connector_connection_not_found")
        row = ConnectorConnection(connection_id=connection_id, owner_principal_id=owner.principal_id,
                                  owner_session_id=owner.session_id, connector_id=binding.connector_id,
                                  manifest_digest=binding.digest, auth_method=method.method_id,
                                  vault_secret_key=prefix, state="preparing", revision=1,
                                  login_state_digest=_state_digest(state),
                                  redirect_uri_digest=_redirect_digest(endpoints.redirect_uri),
                                  replaces_connection_id=replaces_connection_id,
                                  created_at=now(), updated_at=now())
        db.add(row)
        add_audit(db, "connector_connect_started", f"Connector {binding.connector_id}: connect started",
                  audit_details(row, revision=1, auth_method=method.method_id), actor="operator", risk_level="low")
    from .sdk import native_writes_enabled

    await vault_repository.store(vault_key(prefix, PKCE_VERIFIER), verifier, owner_principal_id=owner.principal_id)
    if native_writes_enabled(binding.connector_id):
        requested_scopes = method.scopes
    else:
        read_scopes = {
            scope
            for cap in binding.manifest.capabilities
            if cap.auth_method == method.method_id and cap.kind == "read" and not cap.effect_readback
            for scope in cap.scopes
        }
        requested_scopes = tuple(scope for scope in method.scopes if scope in read_scopes)
    query = urlencode({"response_type": "code", "client_id": endpoints.client_id,
                       "redirect_uri": endpoints.redirect_uri, "scope": " ".join(requested_scopes), "state": state,
                       "code_challenge": _challenge(verifier), "code_challenge_method": "S256"})
    return ConnectStart(connection_id, 1, f"{endpoints.authorize_url}?{query}")


class _SeamRefused(Exception):
    def __init__(self, block: Any):
        super().__init__(block.reason)
        self.block = block


async def _record_seam(connector_id: str, block: Any) -> None:
    """Make a seam refusal visible (one Activity entry per transition into it); an admitted one clears it."""
    from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
    try:
        from src.scheduler import job_status
        if block is None:
            if connectors_seam.attached:
                await job_status.clear_source(status_key(connector_id), SEAM_STATUS_SOURCE)
            return
        if block.reason == "capability_not_activated" and connectors_seam.phase == "attaching":
            return  # the boot window: refused, not a fault worth recording
        state = await job_status.record_blocked(status_key(connector_id), UNAVAILABLE_CODE, block.recovery,
                                                source=SEAM_STATUS_SOURCE)
        if state["notify"]:
            from src.audit.runtime import log_scheduler_job_event
            await log_scheduler_job_event(job_name=status_key(connector_id), outcome="blocked", details={
                "reason": UNAVAILABLE_CODE, "domain": block.domain, "state": block.state,
                "recovery": block.recovery_action})
    except Exception:  # noqa: BLE001 - the refusal stands; capability_runtime still shows the seam block
        logger.warning("Could not record the connectors seam block for %s", connector_id, exc_info=True)


async def _delete_keys(owner: ConnectorOwner, prefix: str, names: tuple[str, ...] = VAULT_FIELDS) -> None:
    from src.vault.repository import vault_repository
    for name in names:
        await vault_repository.delete(vault_key(prefix, name), owner_principal_id=owner.principal_id)


async def _end_login(owner: ConnectorOwner, connection_id: str, revision: int, event: str, reason: str) -> None:
    """A login that cannot finish: ``revoked`` (revision + 1, audited) if it is still the one we started."""
    from src.db.engine import get_session
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        if owned(row, owner) and row.state == "preparing" and row.revision == revision:
            row.state, row.revision, row.login_state_digest, row.updated_at = "revoked", revision + 1, None, now()
            add_audit(db, event, f"Connector {row.connector_id}: connect did not finish",
                      audit_details(row, old_revision=revision, new_revision=row.revision, reason=reason),
                      actor="operator", risk_level="low")
            prefix = row.vault_secret_key
        else:
            prefix = None
    if prefix is not None:
        await _delete_keys(owner, prefix)


async def finish_connect(owner: ConnectorOwner, binding: ConnectorBinding, endpoints: OAuthEndpoints, *,
                         state: str, code: str, transport: ConnectorTransport,
                         account_label: Callable[[Any], Any] | None = None) -> dict[str, Any]:
    """Consume the login once, exchange the code (one contact) and keep the tokens only in the vault."""
    from src.db.engine import get_session
    from src.runtime_plugins.connectors_seam import UNAVAILABLE_CODE, connectors_seam
    from src.vault.repository import vault_repository
    digest = _state_digest(state)
    if type(code) is not str or not 1 <= len(code) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in code):
        raise ConnectorRefused("connector_login_code_invalid")
    try:
        async with get_session() as db:
            from sqlalchemy import select
            from src.db.models import ConnectorConnection
            await begin_write(db)
            row = (await db.execute(select(ConnectorConnection).where(
                ConnectorConnection.login_state_digest == digest))).scalars().first()
            if (not owned(row, owner) or row.owner_session_id != owner.session_id or row.state != "preparing"
                    or row.connector_id != binding.connector_id):
                raise ConnectorRefused("connector_login_unknown")
            if row.manifest_digest != binding.digest:
                raise ConnectorRefused("connector_manifest_changed")
            method = _method(binding, row.auth_method, endpoints)
            if row.redirect_uri_digest != _redirect_digest(endpoints.redirect_uri):
                # The code is exchanged only with the callback the login was started with.
                raise ConnectorRefused("connector_redirect_mismatch")
            verifier = await vault_repository.read_in(db, vault_key(row.vault_secret_key, PKCE_VERIFIER),
                                                      owner_principal_id=owner.principal_id)
            if verifier is None:
                raise ConnectorRefused("connector_login_unknown")
            # The admission check: the last step before the commit that consumes the login.
            block = connectors_seam.evaluate()
            if block is not None:
                raise _SeamRefused(block)
            row.login_state_digest, row.updated_at = None, now()
            connection_id, revision, prefix = row.connection_id, row.revision, row.vault_secret_key
            replaced_id = row.replaces_connection_id
    except _SeamRefused as refused:
        await _record_seam(binding.connector_id, refused.block)
        raise ConnectorRefused(UNAVAILABLE_CODE) from None
    await _record_seam(binding.connector_id, None)
    await _delete_keys(owner, prefix, (PKCE_VERIFIER,))
    request = ConnectorRequest("POST", checked_url(endpoints.token_url, binding.manifest.egress), form={
        "grant_type": "authorization_code", "code": code, "redirect_uri": endpoints.redirect_uri,
        "client_id": endpoints.client_id, "code_verifier": verifier})
    try:
        response = await transport(request)
        grant = parse_token_response(response)
    except Exception as exc:  # noqa: BLE001 - one exchange, never retried; the login ends
        reason = exc.code if isinstance(exc, ConnectorRefused) else "token_exchange_failed"
        await _end_login(owner, connection_id, revision, "connector_connect_failed", reason)
        raise ConnectorRefused("connector_connect_failed") from None
    label = ""
    if account_label is not None:
        try:
            label = _label(account_label(response.body))
        except Exception:  # noqa: BLE001 - a label is display only
            label = ""
    owner_id = owner.principal_id
    await vault_repository.store(vault_key(prefix, ACCESS_TOKEN), grant.access_token, owner_principal_id=owner_id)
    if grant.refresh_token is not None:
        await vault_repository.store(vault_key(prefix, REFRESH_TOKEN), grant.refresh_token,
                                     owner_principal_id=owner_id)
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        current = (owned(row, owner) and row.state == "preparing" and row.revision == revision
                   and row.login_state_digest is None)
        if current:
            row.state, row.revision = "ready", revision + 1
            row.account_label = label
            row.granted_scopes_json = json.dumps(sorted(set(grant.scopes)))
            row.credential_fingerprint = fingerprint(grant)
            row.access_expires_at = expiry(grant)
            row.updated_at = now()
            add_audit(db, "connector_connection_connected", f"Connector {row.connector_id}: connected",
                      audit_details(row, old_revision=revision, new_revision=row.revision,
                                    auth_method=method.method_id, granted_scopes=sorted(set(grant.scopes))),
                      actor="operator")
            projected = project(row)
    if not current:
        # Cancelled or disconnected while the code was being exchanged: nothing stays.
        await _delete_keys(owner, prefix)
        raise ConnectorRefused("connector_connection_changed")
    await _retire_replaced(owner, binding, replaced_id, transport=transport, endpoints=endpoints)
    return projected


async def _retire_replaced(owner: ConnectorOwner, binding: ConnectorBinding, replaced_id: str | None, *,
                           transport: ConnectorTransport, endpoints: OAuthEndpoints) -> str | None:
    """Reconnect (slice 5): the one connection the operator chose to replace goes through the full Disconnect.

    It is the connection named when the sign-in started (``begin_connect``'s
    ``replaces_connection_id``), and only while it is still the owner's
    ``ready`` or ``needs_reconnect`` connection of this connector: its grants
    are revoked, drafts and queued sends cancelled, vault keys (the evidence key
    too) deleted and evidence text purged. A plain Connect names nothing and
    retires nothing; nothing is ever matched by account label. A failure here
    never undoes the new connection; the old one keeps its own Disconnect.
    """
    from src.db.engine import get_session
    if replaced_id is None:
        return None
    async with get_session() as db:
        row = await load_row(db, replaced_id)
        if (not owned(row, owner) or row.connector_id != binding.connector_id
                or row.state not in {"ready", "needs_reconnect"}):
            return None
        revision = row.revision
    try:
        await disconnect(owner, binding, replaced_id, expected_revision=revision, transport=transport,
                         endpoints=endpoints, actor="operator_reconnect")
    except Exception:  # noqa: BLE001 - the new connection stands; the old one keeps its own Disconnect
        logger.warning("Could not retire the replaced connector connection %s", replaced_id, exc_info=True)
        return None
    return replaced_id


async def cancel_connect(owner: ConnectorOwner, connection_id: str) -> dict[str, Any]:
    """The operator cancels a pending login; the only other way it ends is by use."""
    from src.db.engine import get_session
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        if not owned(row, owner) or row.state != "preparing":
            raise ConnectorRefused("connector_login_unknown")
        old = row.revision
        row.state, row.revision, row.login_state_digest, row.updated_at = "revoked", old + 1, None, now()
        add_audit(db, "connector_connect_cancelled", f"Connector {row.connector_id}: connect cancelled",
                  audit_details(row, old_revision=old, new_revision=row.revision), actor="operator",
                  risk_level="low")
        prefix, projected = row.vault_secret_key, project(row)
    await _delete_keys(owner, prefix)
    return projected


# ------------------------------------------------------------------ disconnect

@dataclass(frozen=True)
class DisconnectReceipt:
    connection_id: str
    state: str
    revision: int
    # "revoked", "failed", "not_supported" or "not_attempted".
    provider_revoke: str
    message: str


def _disconnect_message(display_name: str, outcome: str, revoke_supported: bool) -> str:
    if outcome == "failed" or (outcome == "not_attempted" and revoke_supported):
        # Seraph's own cut is done, but it cannot say the provider dropped the app.
        return f"Seraph deleted its key. {display_name} may still list the app. Remove it in {display_name}."
    return "Disconnected. Seraph deleted its key."


async def disconnect(owner: ConnectorOwner, binding: ConnectorBinding | None, connection_id: str, *,
                     expected_revision: int, transport: ConnectorTransport,
                     endpoints: OAuthEndpoints | None = None, actor: str = "operator",
                     display_name: str | None = None) -> DisconnectReceipt:
    """Revoke one connection; effective at the first commit. Never gated by any seam.

    Every call, including one on an already ``revoked`` connection, deletes
    whatever vault keys still sit under it, so a key written by a refresh that
    raced a Disconnect cannot outlive it.

    The local cut (revoke grants, cancel drafts and queued sends, delete the
    vault keys including the evidence key, purge evidence text) needs no
    binding (slice 5): ``binding=None`` disconnects a connection whose
    connector is no longer composed or whose manifest changed. Only the
    provider-side revoke needs the binding; without it that step is skipped
    and the receipt says the provider may still list the app.
    """
    from src.db.engine import get_session
    from src.vault.repository import vault_repository
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        if not owned(row, owner) or (binding is not None and row.connector_id != binding.connector_id):
            raise ConnectorRefused("connector_connection_not_found")
        method = None if binding is None else binding.manifest.auth_method(row.auth_method)
        supported = method is not None and method.revoke_supported
        # Without a binding Seraph cannot tell whether the provider supports a revoke: say it may still list the app.
        unsure = binding is None
        shown_name = binding.manifest.display_name if binding is not None else (display_name or row.connector_id)
        prefix, revision = row.vault_secret_key, row.revision
        finished = row.state == "revoked"
        provider_token = None
        if not finished:
            if row.state != "revoking" and row.revision != expected_revision:
                raise ConnectorRefused("connector_connection_changed")
            # Read the credential for the provider-side revoke before the vault delete; a resumed
            # Disconnect reads it too while it still exists.
            if supported:
                for name in (REFRESH_TOKEN, ACCESS_TOKEN):
                    provider_token = provider_token or await vault_repository.read_in(
                        db, vault_key(prefix, name), owner_principal_id=owner.principal_id)
            if row.state != "revoking":
                from .grants import revoke_connection_grants_in
                old = row.revision
                row.state, row.revision, row.login_state_digest, row.updated_at = "revoking", old + 1, None, now()
                revoked_grants = await revoke_connection_grants_in(db, connection_id)
                from .sender import cancel_connection_sends_in
                # Drafts and unclaimed sends are cancelled and their approvals denied unspent (slice 4).
                cancelled_sends = await cancel_connection_sends_in(db, connection_id)
                add_audit(db, "connector_connection_revoked", f"Connector {row.connector_id}: disconnected",
                          audit_details(row, old_revision=old, new_revision=row.revision, actor=actor,
                                        grants_revoked=revoked_grants, sends_cancelled=cancelled_sends),
                          actor=actor)
            revision = row.revision
        recorded = row.provider_revoke or "not_attempted"
    from .evidence import purge_connection
    if finished:
        await _delete_keys(owner, prefix)
        await purge_connection(connection_id)
        return DisconnectReceipt(connection_id, "revoked", revision, recorded,
                                 _disconnect_message(shown_name, recorded, supported or unsure))
    # 2. The vault keys go before anything else can fail.
    await _delete_keys(owner, prefix)
    # 3. Evidence text goes; provenance and digests stay.
    purged = await purge_connection(connection_id)
    # 4. One provider-side revoke, when the manifest supports it.
    if unsure:
        outcome = "not_attempted"
    elif not supported:
        outcome = "not_supported"
    elif endpoints is None or endpoints.revoke_url is None or provider_token is None:
        outcome = "not_attempted"  # no revoke URL given, or a resumed Disconnect after its vault delete
    else:
        outcome = "failed"
        try:
            endpoints.checked(binding.manifest, method)
            response = await transport(ConnectorRequest(
                "POST", checked_url(endpoints.revoke_url, binding.manifest.egress),
                form={"token": provider_token, "client_id": endpoints.client_id}))
            if isinstance(response, ConnectorResponse) and 200 <= response.status < 300:
                outcome = "revoked"
        except Exception:  # noqa: BLE001 - one call; the local cut does not depend on it
            logger.info("Provider-side revoke for connector %s did not succeed", shown_name)
    provider_token = None
    # 5. Complete.
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        if row.state == "revoking":
            row.state, row.provider_revoke, row.updated_at = "revoked", outcome, now()
            add_audit(db, "connector_connection_revoke_completed",
                      f"Connector {row.connector_id}: disconnect completed",
                      audit_details(row, revision=row.revision, provider_revoke=outcome, actor=actor,
                                    evidence_purged=purged), actor=actor)
        revision, outcome = row.revision, row.provider_revoke or outcome
    return DisconnectReceipt(connection_id, "revoked", revision, outcome,
                             _disconnect_message(shown_name, outcome, supported or unsure))


# ------------------------------------------------------------------ adoption

@dataclass(frozen=True)
class AdoptOutcome:
    adopted: bool
    value: Any = None
    reason: str | None = None


async def adopt_result(owner: ConnectorOwner, binding: ConnectorBinding, connection_id: str, expected_revision: int,
                       persist: Callable[[Any], Awaitable[T]], *,
                       purge: Callable[[], Awaitable[None]] | None = None) -> AdoptOutcome:
    """Persist a read's result only while the connection is still ``ready`` at ``expected_revision``.

    ``persist`` runs inside the re-checking writer transaction. Otherwise the
    result is dropped: ``purge`` removes anything the read staged.
    """
    from src.db.engine import get_session
    async with get_session() as db:
        await begin_write(db)
        row = await load_row(db, connection_id)
        reason = refusal_for(row, owner, binding, expected_revision)
        if reason is None:
            value = await persist(db)
    if reason is None:
        return AdoptOutcome(True, value)
    if purge is not None:
        await purge()
    return AdoptOutcome(False, reason=reason)


__all__ = ["AdoptOutcome", "ConnectStart", "ConnectionDirectory", "DisconnectReceipt", "SEAM_STATUS_SOURCE",
           "adopt_result", "begin_connect", "cancel_connect", "disconnect",
           "finish_connect", "project", "status_key"]

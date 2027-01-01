"""Authenticated, owner-bound connector SDK routes (#1309, slice 5): ``/api/connectors/*``.

These routes are thin: every one derives the owner from the middleware's
authenticated operator (never from a body), calls one SDK function and maps
its typed refusal to an HTTP answer. They add no authority, check, timer or
retry of their own:

* connect, read, draft and send are admitted by the SDK inside their own
  admitting transaction, with the connectors seam as the last step there
  (``connections.finish_connect``, ``runner.run_read``, ``sender.create_draft``,
  ``sender.send_draft``); a refusal consumes nothing and is recorded;
* approving a send is the existing approval path
  (``POST /api/approvals/{id}/approve`` with the ``payload_digest`` of the
  payload ``GET /api/connectors/sends/{job_id}`` showed); this router has no
  approve route;
* Disconnect, grant revoke, cancel sign-in, discard draft, stop a read and the
  operator's verdict on an unknown send only withdraw or record; none is gated
  by a seam, and Disconnect and grant revoke are served whatever an interface
  domain says (``interfaces.is_consent_withdrawal``).

The connector list shows each reviewed connector's manifest in plain fields
(display name, each scope with its ``why`` line, data classes) and the
owner's connections, grants, reads and sends. It never shows a vault key,
credential fingerprint, login digest, token or payload; a payload is shown
only by ``GET /api/connectors/sends/{job_id}``, to its owner, for approval.

Importing this module creates nothing: no task, timer, session or file.
"""
from __future__ import annotations

import hashlib
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select

from src.connectors import connections as _connections
from src.connectors import grants as _grants
from src.connectors import manifest as _manifest
from src.connectors import runner as _runner
from src.connectors import runtime as _runtime
from src.connectors import sender as _sender
from src.connectors.sdk import ConnectorBinding, ConnectorRefused, resolve_binding
from src.connectors.store import ConnectorOwner

router = APIRouter()

CALLBACK_PATH = "/connectors/callback"
_NOT_FOUND = frozenset({"connector_connection_not_found", "connector_grant_not_found", "connector_send_not_found",
                        "connector_read_not_found", "connector_login_unknown", "connector_unknown"})
_UNAVAILABLE = frozenset({"connectors_capability_unavailable"})


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ConnectBody(_Strict):
    auth_method: str = Field(min_length=1, max_length=64)
    # Reconnect: the owner's own connection of this connector that this sign-in replaces.
    replaces_connection_id: str | None = Field(default=None, min_length=1, max_length=64)


class CallbackBody(_Strict):
    state: str = Field(min_length=1, max_length=256)
    code: str | None = Field(default=None, min_length=1, max_length=2048)
    # The provider sent the operator back without a code (they declined, or it failed).
    error: str | None = Field(default=None, min_length=1, max_length=256)


class RevisionBody(_Strict):
    expected_revision: int = Field(ge=1)


class GrantBody(_Strict):
    capability_id: str = Field(min_length=1, max_length=128)
    expected_connection_revision: int = Field(ge=1)
    selectors: dict[str, Any]
    model_egress_allowed: bool = False


class GrantChoice(_Strict):
    capability_id: str = Field(min_length=1, max_length=128)
    selectors: dict[str, Any]


class GrantReplaced(_Strict):
    grant_id: str = Field(min_length=1, max_length=128)
    expected_revision: int = Field(ge=1)


class ReplaceGrantsBody(_Strict):
    expected_connection_revision: int = Field(ge=1)
    grants: list[GrantChoice] = Field(max_length=16)
    replace: list[GrantReplaced] = Field(max_length=64)
    model_egress_allowed: bool = False


class ReadBody(_Strict):
    capability_id: str = Field(min_length=1, max_length=128)
    grant_id: str = Field(min_length=1, max_length=128)
    expected_connection_revision: int = Field(ge=1)
    expected_grant_revision: int = Field(ge=1)
    selectors: dict[str, Any]
    request_key: str = Field(min_length=1, max_length=128)


class DraftBody(_Strict):
    capability_id: str = Field(min_length=1, max_length=128)
    grant_id: str = Field(min_length=1, max_length=128)
    expected_connection_revision: int = Field(ge=1)
    expected_grant_revision: int = Field(ge=1)
    content: dict[str, Any]
    request_key: str = Field(min_length=1, max_length=128)


class CheckAgainBody(_Strict):
    request_key: str = Field(min_length=1, max_length=_sender.MAX_READBACK_KEY)


class VerdictBody(_Strict):
    verdict: Literal["sent", "not_sent"]
    expected_revision: int = Field(ge=1)


def _owner(request: Request) -> ConnectorOwner:
    from src.api.capabilities import _require_authenticated_capability_operator
    operator = _require_authenticated_capability_operator(request)
    return ConnectorOwner(operator.principal.principal_id, operator.session_id)


def _refused(refusal: ConnectorRefused) -> HTTPException:
    code = refusal.code
    status = 404 if code in _NOT_FOUND else 503 if code in _UNAVAILABLE else 409
    return HTTPException(status_code=status, detail={"code": code})


def _binding(connector_id: str, *, require_enabled: bool = True) -> ConnectorBinding:
    if connector_id not in _manifest.registered_connector_providers():
        raise ConnectorRefused("connector_unknown")
    return resolve_binding(connector_id, require_enabled=require_enabled)


def _redirect_uri(request: Request) -> str:
    """The cockpit's own callback: the request's Origin, which the auth boundary already allowed."""
    from config.settings import settings
    origin = (request.headers.get("origin") or "").rstrip("/")
    allowed = {item.strip().rstrip("/") for item in settings.operator_auth_allowed_origins.split(",") if item.strip()}
    if not origin or origin not in allowed:
        raise ConnectorRefused("connector_callback_origin_refused")
    return origin + CALLBACK_PATH


def _endpoints(connector_id: str, request: Request):
    return _runtime.runtime_for(connector_id).endpoints(_redirect_uri(request))


# ------------------------------------------------------------------ the list

def _enabled(connector_id: str) -> tuple[bool, str]:
    from src.runtime_plugins.profiles import booted_profile, connector_row_id
    row = connector_row_id(connector_id)
    providers = _manifest.registered_connector_providers()
    entry = providers[connector_id]
    if connector_id in _manifest.NATIVE_CONNECTOR_PROVIDERS and connector_id not in _manifest.CONNECTOR_PROVIDERS:
        from config.settings import settings
        booted = booted_profile()
        if booted is not None:
            set_by_patch, value = booted.value(row)
            if set_by_patch:
                return bool(value), row
        return bool(getattr(settings, f"{connector_id}_connector_enabled", entry.default_enabled)), row
    booted = booted_profile()
    if booted is None:
        return entry.default_enabled, row
    set_by_patch, value = booted.value(row)
    return (bool(value) if set_by_patch else entry.default_enabled), row


def _manifest_view(binding: ConnectorBinding) -> dict[str, Any]:
    from src.connectors.sdk import native_writes_enabled

    manifest = binding.manifest
    writes_on = native_writes_enabled(binding.connector_id)
    visible_capabilities = [
        item
        for item in manifest.capabilities
        if writes_on or (item.kind == "read" and not item.effect_readback)
    ]
    visible_scopes = {scope for item in visible_capabilities for scope in item.scopes}
    return {
        "display_name": manifest.display_name,
        "auth_methods": [{"id": method.method_id, "kind": method.kind, "revoke_supported": method.revoke_supported}
                         for method in manifest.auth_methods],
        "scopes": [{"scope": scope, "why": why} for method in manifest.auth_methods
                   for scope, why in zip(method.scopes, method.scope_whys)
                   if writes_on or scope in visible_scopes],
        "data_classes": list(manifest.data_classes),
        "capabilities": [{"id": item.capability_id, "kind": item.kind, "grant_selectors": list(item.grant_selectors),
                          "evidence": item.stores_evidence, "effect_readback": item.effect_readback,
                          "data_classes": list(item.data_classes), "drafts_for": item.drafts_for,
                          "readback": item.readback, "payload_fields": list(item.payload_fields),
                          "target_fields": list(item.target_fields)} for item in visible_capabilities],
    }


async def _connection_view(owner: ConnectorOwner, connection: dict[str, Any]) -> dict[str, Any]:
    connection_id = connection["connection_id"]
    return {**connection, "grants": await _grants.list_grants(owner, connection_id),
            "reads": await _runner.list_reads(owner, connection_id),
            "sends": await _sender.list_sends(owner, connection_id)}


@router.get("/connectors")
async def list_connectors(request: Request):
    owner = _owner(request)
    connections = await _connections.ConnectionDirectory().list(owner)
    items = []
    providers = _manifest.registered_connector_providers()
    for connector_id in sorted(providers):
        enabled, row = _enabled(connector_id)
        item: dict[str, Any] = {"connector_id": connector_id, "enabled": enabled, "profile_row": row,
                                "runtime": connector_id in _runtime.CONNECTOR_RUNTIMES, "available": True,
                                "unavailable_reason": None}
        try:
            item.update(_manifest_view(_binding(connector_id, require_enabled=False)))
        except ConnectorRefused as refused:
            item.update(available=False, unavailable_reason=refused.code, display_name=connector_id,
                        auth_methods=[], scopes=[], data_classes=[], capabilities=[])
        item["connections"] = [await _connection_view(owner, value) for value in connections
                               if value["connector_id"] == connector_id]
        items.append(item)
    # Connections of a connector that is no longer reviewed still show, so they can be disconnected.
    for connector_id in sorted({value["connector_id"] for value in connections} - set(providers)):
        items.append({"connector_id": connector_id, "enabled": False, "profile_row": None, "runtime": False,
                      "available": False, "unavailable_reason": "connector_provider_not_composed",
                      "display_name": connector_id, "auth_methods": [], "scopes": [], "data_classes": [],
                      "capabilities": [],
                      "connections": [await _connection_view(owner, value) for value in connections
                                      if value["connector_id"] == connector_id]})
    return {"connectors": items}


# ------------------------------------------------------------------ connect and disconnect

@router.post("/connectors/{connector_id}/connect")
async def connect(connector_id: str, body: ConnectBody, request: Request):
    owner = _owner(request)
    try:
        binding = _binding(connector_id)
        start = await _connections.begin_connect(owner, binding, body.auth_method, _endpoints(connector_id, request),
                                                 replaces_connection_id=body.replaces_connection_id)
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"connection_id": start.connection_id, "revision": start.revision, "authorize_url": start.authorize_url}


async def _pending_login(owner: ConnectorOwner, state: str) -> Any:
    """The owner's pending login for one ``state`` value (found by its digest only)."""
    from src.db.engine import get_session
    from src.db.models import ConnectorConnection
    if not 32 <= len(state) <= 256:
        raise ConnectorRefused("connector_login_unknown")
    digest = hashlib.sha256(state.encode()).hexdigest()
    async with get_session() as db:
        row = (await db.execute(select(ConnectorConnection).where(
            ConnectorConnection.login_state_digest == digest))).scalars().first()
        if (row is None or row.owner_principal_id != owner.principal_id or row.owner_session_id != owner.session_id
                or row.state != "preparing"):
            raise ConnectorRefused("connector_login_unknown")
        return row.connection_id, row.connector_id


@router.post("/connectors/callback")
async def callback(body: CallbackBody, request: Request):
    """The cockpit's callback page hands the provider's answer here; the login is used once."""
    owner = _owner(request)
    try:
        connection_id, connector_id = await _pending_login(owner, body.state)
        if body.code is None:
            # Declined or failed at the provider: end the login, nothing is exchanged.
            return {"connection": await _connections.cancel_connect(owner, connection_id), "finished": False}
        binding = _binding(connector_id)
        entry = _runtime.runtime_for(connector_id)
        connection = await _connections.finish_connect(
            owner, binding, entry.endpoints(_redirect_uri(request)), state=body.state, code=body.code,
            transport=entry.transport(), account_label=entry.account_label)
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"connection": connection, "finished": True}


@router.post("/connectors/connections/{connection_id}/cancel-connect")
async def cancel_connect(connection_id: str, request: Request):
    owner = _owner(request)
    try:
        return {"connection": await _connections.cancel_connect(owner, connection_id)}
    except ConnectorRefused as refused:
        raise _refused(refused) from None


async def _owned_connection(owner: ConnectorOwner, connection_id: str) -> dict[str, Any]:
    connection = await _connections.ConnectionDirectory().get(owner, connection_id)
    if connection is None:
        raise ConnectorRefused("connector_connection_not_found")
    return connection


@router.post("/connectors/connections/{connection_id}/disconnect")
async def disconnect(connection_id: str, body: RevisionBody, request: Request):
    """One click; never gated. A provider-side revoke happens only when a reviewed runtime gives its URL."""
    owner = _owner(request)
    try:
        connection = await _owned_connection(owner, connection_id)
        connector_id = connection["connector_id"]
        try:
            binding = _binding(connector_id, require_enabled=False)
        except ConnectorRefused:
            # The local cut needs no binding; only the provider-side revoke is skipped (and said so).
            binding = None
        entry = _runtime.CONNECTOR_RUNTIMES.get(connector_id) if binding is not None else None
        endpoints, transport = None, _runtime.no_transport
        if entry is not None:
            transport = entry.transport()
            try:
                endpoints = entry.endpoints(_redirect_uri(request))
            except ConnectorRefused:
                endpoints = None  # the local cut never depends on the provider-side revoke
        receipt = await _connections.disconnect(owner, binding, connection_id, expected_revision=body.expected_revision,
                                                transport=transport, endpoints=endpoints)
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"connection_id": receipt.connection_id, "state": receipt.state, "revision": receipt.revision,
            "provider_revoke": receipt.provider_revoke, "message": receipt.message}


# ------------------------------------------------------------------ grants and reads

@router.post("/connectors/connections/{connection_id}/grants")
async def create_grant(connection_id: str, body: GrantBody, request: Request):
    owner = _owner(request)
    try:
        connection = await _owned_connection(owner, connection_id)
        binding = _binding(connection["connector_id"])
        return {"grant": await _grants.create_grant(
            owner, binding, connection_id, expected_connection_revision=body.expected_connection_revision,
            capability_id=body.capability_id, selectors=body.selectors,
            model_egress_allowed=body.model_egress_allowed)}
    except ConnectorRefused as refused:
        raise _refused(refused) from None


@router.post("/connectors/connections/{connection_id}/grants/replace")
async def replace_grants(connection_id: str, body: ReplaceGrantsBody, request: Request):
    """Change what Seraph may read in one transaction: the old grants end and the new ones start together."""
    owner = _owner(request)
    try:
        connection = await _owned_connection(owner, connection_id)
        binding = _binding(connection["connector_id"])
        grants = await _grants.replace_grants(
            owner, binding, connection_id, expected_connection_revision=body.expected_connection_revision,
            grants=[item.model_dump() for item in body.grants], replace=[item.model_dump() for item in body.replace],
            model_egress_allowed=body.model_egress_allowed)
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"grants": grants}


@router.post("/connectors/grants/{grant_id}/revoke")
async def revoke_grant(grant_id: str, body: RevisionBody, request: Request):
    owner = _owner(request)
    try:
        return {"grant": await _grants.revoke_grant(owner, grant_id, expected_revision=body.expected_revision)}
    except ConnectorRefused as refused:
        raise _refused(refused) from None


@router.post("/connectors/connections/{connection_id}/reads")
async def run_read(connection_id: str, body: ReadBody, request: Request):
    """One admitted read, run to its end in this request; ``POST /connectors/reads/{job_id}/cancel`` stops it."""
    owner = _owner(request)
    try:
        connection = await _owned_connection(owner, connection_id)
        connector_id = connection["connector_id"]
        entry = _runtime.runtime_for(connector_id)
        read = _runner.ReadRequest(connection_id=connection_id, capability_id=body.capability_id,
                                   grant_id=body.grant_id, expected_connection_revision=body.expected_connection_revision,
                                   expected_grant_revision=body.expected_grant_revision, selectors=body.selectors,
                                   request_key=body.request_key)
        outcome = await _runner.run_read(owner, connector_id, read, provider=entry.provider(),
                                         transport=entry.transport(), endpoints=_endpoints(connector_id, request))
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"job_id": outcome.job_id, "status": outcome.status, "replayed": outcome.replayed,
            "evidence_ids": list(outcome.evidence_ids), "deduped": outcome.deduped,
            "items": [{"provenance": dict(item.provenance), "data_class": item.data_class, "text": item.text}
                      for item in outcome.items]}


@router.post("/connectors/reads/{job_id}/cancel")
async def cancel_read(job_id: str, request: Request):
    owner = _owner(request)
    try:
        return {"read": await _runner.cancel_read(owner, job_id)}
    except ConnectorRefused as refused:
        raise _refused(refused) from None


# ------------------------------------------------------------------ drafts and sends

@router.post("/connectors/connections/{connection_id}/drafts")
async def create_draft(connection_id: str, body: DraftBody, request: Request):
    owner = _owner(request)
    try:
        connection = await _owned_connection(owner, connection_id)
        connector_id = connection["connector_id"]
        entry = _runtime.runtime_for(connector_id)
        draft = _sender.DraftRequest(connection_id=connection_id, capability_id=body.capability_id,
                                     grant_id=body.grant_id,
                                     expected_connection_revision=body.expected_connection_revision,
                                     expected_grant_revision=body.expected_grant_revision, content=body.content,
                                     request_key=body.request_key)
        outcome = await _sender.create_draft(owner, connector_id, draft, provider=entry.provider())
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"job_id": outcome.job_id, "approval_id": outcome.approval_id, "payload_digest": outcome.payload_digest,
            "status": outcome.status, "replayed": outcome.replayed}


@router.get("/connectors/sends/{job_id}")
async def get_send(job_id: str, request: Request):
    """The approve surface: the send's state and, while it waits for a decision, its exact payload and digest.

    Approving passes ``payload_digest`` back to ``POST /api/approvals/{approval_id}/approve``,
    so the approval binds to exactly what was shown.
    """
    owner = _owner(request)
    try:
        send = await _sender.send_status(owner, job_id)
        view = None
        if send["status"] == "accepted" and send["approval_status"] == "pending":
            try:
                # Approving stays with the session that drafted it; another session sees the state only.
                shown = await _sender.draft_payload(owner, job_id)
                view = {"payload": dict(shown.payload), "payload_digest": shown.payload_digest}
            except ConnectorRefused as refused:
                if refused.code != "connector_send_not_found":
                    raise
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"send": send, "review": view}


@router.post("/connectors/sends/{job_id}/send")
async def send(job_id: str, request: Request):
    owner = _owner(request)
    try:
        status = await _sender.send_status(owner, job_id)
        connector_id = status["connector_id"]
        entry = _runtime.runtime_for(connector_id)
        outcome = await _sender.send_draft(owner, connector_id, job_id, provider=entry.provider(),
                                           transport=entry.transport(), endpoints=_endpoints(connector_id, request))
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"outcome": _outcome(outcome), "send": await _sender.send_status(owner, job_id)}


def _outcome(outcome: Any) -> dict[str, Any]:
    return {"job_id": outcome.job_id, "status": outcome.status, "effect": outcome.effect,
            "replayed": outcome.replayed, "readback": outcome.readback}


@router.post("/connectors/sends/{job_id}/discard")
async def discard(job_id: str, request: Request):
    owner = _owner(request)
    try:
        await _sender.discard_draft(owner, job_id)
        return {"send": await _sender.send_status(owner, job_id)}
    except ConnectorRefused as refused:
        raise _refused(refused) from None


@router.post("/connectors/sends/{job_id}/check-again")
async def check_again(job_id: str, body: CheckAgainBody, request: Request):
    """A fresh readback of a send whose outcome is unknown; it only reads, never sends."""
    owner = _owner(request)
    try:
        status = await _sender.send_status(owner, job_id)
        connector_id = status["connector_id"]
        entry = _runtime.runtime_for(connector_id)
        outcome = await _sender.readback_send(owner, connector_id, job_id, provider=entry.provider(),
                                              transport=entry.transport(),
                                              endpoints=_endpoints(connector_id, request),
                                              readback_key=body.request_key)
    except ConnectorRefused as refused:
        raise _refused(refused) from None
    return {"outcome": _outcome(outcome), "send": await _sender.send_status(owner, job_id)}


@router.post("/connectors/sends/{job_id}/verdict")
async def verdict(job_id: str, body: VerdictBody, request: Request):
    """The operator says what happened to a send whose outcome is unknown; recorded, never sent."""
    owner = _owner(request)
    try:
        await _sender.record_send_verdict(owner, job_id, body.verdict, expected_revision=body.expected_revision)
        return {"send": await _sender.send_status(owner, job_id)}
    except ConnectorRefused as refused:
        raise _refused(refused) from None


# ------------------------------------------------------------------ MCP-backed connector cards (slice 6)
#
# A card is a view of an installed MCP server (``src.connectors.mcp_cards``),
# never a new path: every call stays on the external-adapters seam with its
# endpoint policy, approvals and audit. Installing writes the server entry only
# (off, no tool allowed): no grant, approval or vault row and no connection.
# Turning it on connects through ``MCPManager.connect`` (its own seam admission)
# and allows nothing; choosing tools writes the allow list. A server a package
# manages is changed through its package, as on ``/api/mcp/servers``.

_MCP_SERVER_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"


class McpInstallBody(_Strict):
    name: str = Field(pattern=_MCP_SERVER_NAME)
    url: str = Field(min_length=1, max_length=2048)
    description: str = Field(default="", max_length=500)


class McpToolsBody(_Strict):
    allowed: list[str] = Field(max_length=256)


class McpCredentialBody(_Strict):
    token: SecretStr = Field(min_length=1, max_length=4096, repr=False)


class McpReadPinBody(_Strict):
    tool_name: str = Field(min_length=1, max_length=128)
    expected_schema_digest: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")


def _mcp_operator_context(request: Request):
    """The authenticated operator bound as the runtime principal, as the ``/api/mcp`` routes bind it."""
    from contextlib import contextmanager

    from src.api.capabilities import _require_authenticated_capability_operator
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.auth.service import bind_operator_principal
    from src.observer.manager import context_manager

    operator = _require_authenticated_capability_operator(request)

    @contextmanager
    def bound():
        tokens = set_runtime_context(operator.session_id, context_manager.get_context().approval_mode,
                                     trust_principal=bind_operator_principal(operator, operator.session_id))
        try:
            yield
        finally:
            reset_runtime_context(tokens)
    return bound()


def _mcp_manager():
    from src.tools.mcp_manager import mcp_manager
    return mcp_manager


def _mcp_card(name: str) -> dict[str, Any]:
    from src.connectors.mcp_cards import build_card
    return build_card(name, _mcp_manager())


def _mcp_server_for_change(name: str) -> dict[str, Any]:
    from src.connectors.mcp_classification import McpStoreSource, resolve_mcp_store_source

    config = _mcp_manager().server_config(name)
    if config is None:
        raise HTTPException(status_code=404, detail={"code": "mcp_server_not_found"})
    if config.get("source") == "extension":
        raise HTTPException(status_code=409, detail={"code": "mcp_server_packaged"})
    if config.get("source") == "seraph_mcp_host":
        raise HTTPException(status_code=409, detail={"code": "mcp_server_managed_by_plugins_yaml"})
    if resolve_mcp_store_source(config) is not McpStoreSource.OPERATOR_JSON:
        raise HTTPException(status_code=409, detail={"code": "mcp_server_source_unknown"})
    return config


async def _mcp_event(name: str, outcome: str, details: dict[str, Any]) -> None:
    from src.audit.runtime import log_integration_event
    await log_integration_event(integration_type="mcp_connector_card", name=name, outcome=outcome, details=details)


@router.get("/connectors/mcp")
async def list_mcp_cards(request: Request):
    _owner(request)
    from src.connectors.mcp_cards import list_cards
    return {"cards": list_cards(_mcp_manager())}


@router.post("/connectors/mcp")
async def install_mcp_card(body: McpInstallBody, request: Request):
    """Install an MCP server as a card: off, no tool allowed, no credential, no contact."""
    from src.api.mcp import _validate_mcp_endpoint_url
    manager = _mcp_manager()
    with _mcp_operator_context(request):
        if manager.server_config(body.name) is not None:
            raise HTTPException(status_code=409, detail={"code": "mcp_server_exists"})
        issues = _validate_mcp_endpoint_url(body.url)
        if issues:
            raise HTTPException(status_code=400, detail={"code": "mcp_endpoint_refused", "issues": issues})
        manager.add_server(name=body.name, url=body.url, description=body.description, enabled=False,
                           allowed_tools=[])
        await _mcp_event(body.name, "installed", {"enabled": False, "allowed_tools": 0})
        return {"card": _mcp_card(body.name)}


@router.post("/connectors/mcp/{name}/turn-on")
async def turn_on_mcp_card(name: str, request: Request):
    """Turn the server on with no tool allowed; the connection goes through ``MCPManager.connect``'s admission."""
    manager = _mcp_manager()
    with _mcp_operator_context(request):
        config = _mcp_server_for_change(name)
        if manager.allowed_tool_names(name) is None:
            # Taking a server into the card starts it with nothing allowed.
            manager.set_allowed_tools(name, [])
        if not config.get("enabled", True):
            manager.update_server(name, enabled=True)
        await _mcp_event(name, "turned_on", {"connected": manager.is_connected(name)})
        return {"card": _mcp_card(name)}


@router.post("/connectors/mcp/{name}/tools")
async def choose_mcp_tools(name: str, body: McpToolsBody, request: Request):
    """Replace the allow list with tools the connected server listed; sends among them ask every time."""
    manager = _mcp_manager()
    with _mcp_operator_context(request):
        _mcp_server_for_change(name)
        # Only tools the card shows (a name it cannot show plainly is left off it) may be allowed.
        listed = {tool["name"] for tool in _mcp_card(name)["tools"]}
        if not set(body.allowed) <= listed:
            raise HTTPException(status_code=409, detail={"code": "mcp_tool_not_listed"})
        from src.tools.mcp_manager import MCPToolReallowConflict

        try:
            manager.set_allowed_tools(name, list(body.allowed))
        except MCPToolReallowConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": exc.code,
                    "server": exc.server_name,
                    "tool_name": exc.tool_name,
                    "current_digest": exc.current_digest,
                    "message": str(exc),
                },
            ) from exc
        await _mcp_event(name, "tools_chosen", {"allowed_tools": sorted(set(body.allowed))})
        return {"card": _mcp_card(name)}


@router.post("/connectors/mcp/{name}/credential")
async def set_mcp_card_credential(name: str, body: McpCredentialBody, request: Request, response: Response):
    """Store a write-only bearer token in Vault for an operator-owned MCP server card."""
    no_store_headers = {"Cache-Control": "no-store"}
    response.headers["Cache-Control"] = "no-store"
    manager = _mcp_manager()
    try:
        with _mcp_operator_context(request):
            _mcp_server_for_change(name)
            raw_value = body.token.get_secret_value()
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_value):
                raise HTTPException(
                    status_code=422,
                    detail={"code": "mcp_credential_invalid"},
                    headers=no_store_headers,
                )
            secret_value = raw_value.strip()
            if not secret_value:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "mcp_credential_invalid"},
                    headers=no_store_headers,
                )
            if not manager.set_token(name, secret_value):
                raise HTTPException(
                    status_code=404,
                    detail={"code": "mcp_server_not_found"},
                    headers=no_store_headers,
                )
            await _mcp_event(
                name,
                "credential_updated",
                {"credential_source": "vault", "header_name": "Authorization"},
            )
            return {"card": _mcp_card(name), "credential_configured": True}
    except HTTPException as exc:
        merged = {**(exc.headers or {}), **no_store_headers}
        raise HTTPException(status_code=exc.status_code, detail=exc.detail, headers=merged) from None


@router.post("/connectors/mcp/{name}/check-again")
async def check_mcp_card_again(name: str, request: Request):
    """Reconnect a turned-on server through ``MCPManager.connect``'s admission; nothing is called or sent."""
    manager = _mcp_manager()
    with _mcp_operator_context(request):
        config = _mcp_server_for_change(name)
        if config.get("enabled", True):
            manager.disconnect(name)
            manager.connect(name, config["url"], headers=config.get("headers"))
        await _mcp_event(name, "checked_again", {"connected": manager.is_connected(name)})
        return {"card": _mcp_card(name)}


@router.post("/connectors/mcp/{server}/read-pins")
async def pin_mcp_tool_read_only(server: str, body: McpReadPinBody, request: Request):
    """Explicitly pin a discovered tool on an operator-owned MCP server as read-only by exact schema + URL digest."""
    from src.audit.runtime import log_integration_event
    from src.tools.mcp_manager import MCPToolReallowConflict

    owner = _owner(request)
    manager = _mcp_manager()
    with _mcp_operator_context(request):
        _mcp_server_for_change(server)
        try:
            pin = manager.pin_tool_read_only(
                server,
                body.tool_name,
                expected_schema_digest=body.expected_schema_digest,
            )
        except MCPToolReallowConflict as exc:
            status = 404 if exc.code == "mcp_server_not_found" else 409
            raise HTTPException(
                status_code=status,
                detail={
                    "code": exc.code,
                    "server": exc.server_name,
                    "tool_name": exc.tool_name,
                    "current_digest": exc.current_digest,
                    "message": str(exc),
                },
            ) from exc
        await log_integration_event(
            integration_type="mcp_read_pin",
            name=f"{server}:{body.tool_name}",
            outcome="pinned",
            actor=owner.principal_id,
            principal_id=owner.principal_id,
            session_id=owner.session_id,
            details={
                "server": server,
                "tool_name": body.tool_name,
                "schema_digest": pin["schema_digest"],
                "server_url_digest": pin["server_url_digest"],
            },
        )
        return {"pin": pin, "card": _mcp_card(server)}


@router.delete("/connectors/mcp/{server}/read-pins/{tool}")
async def unpin_mcp_tool_read_only(server: str, tool: str, request: Request):
    """Remove an operator read-only pin for one MCP tool, restoring fail-closed send classification."""
    from src.audit.runtime import log_integration_event
    from src.tools.mcp_manager import MCPToolReallowConflict

    owner = _owner(request)
    manager = _mcp_manager()
    with _mcp_operator_context(request):
        _mcp_server_for_change(server)
        try:
            result = manager.unpin_tool_read_only(server, tool)
        except MCPToolReallowConflict as exc:
            status = 404 if exc.code == "mcp_server_not_found" else 409
            raise HTTPException(
                status_code=status,
                detail={"code": exc.code, "server": exc.server_name, "tool_name": exc.tool_name},
            ) from exc
        if not result["removed"]:
            raise HTTPException(status_code=404, detail={"code": "mcp_read_pin_not_found"})
        await log_integration_event(
            integration_type="mcp_read_pin",
            name=f"{server}:{tool}",
            outcome="unpinned",
            actor=owner.principal_id,
            principal_id=owner.principal_id,
            session_id=owner.session_id,
            details={
                "server": server,
                "tool_name": tool,
                "previous_digest": result["previous_digest"],
            },
        )
        return {"unpinned": result, "card": _mcp_card(server)}

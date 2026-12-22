"""Unified Connections projection and seam-preserving test dispatch (#1740, Slice 2).

Projects three existing connection families behind one typed read model:
* Native Connector SDK providers (``slack``, ``m365``),
* Legacy operator connectors (``gmail``, ``google_calendar``, ``github``, ``forgejo``, ``telegram``),
* Installed MCP servers (``operator_json``, ``pack_managed``, ``seraph_mcp_host``).

Never exposes vault keys, tokens, bearer headers, fingerprints, login digests,
or raw credentials. ``POST /api/connections/{connection_id}/test`` verifies
local configuration, seam availability, and readiness state without performing
live external network calls.
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import col, select

from src.connectors import connections as _sdk_connections
from src.connectors import manifest as _manifest
from src.connectors import runtime as _runtime
from src.connectors.mcp_cards import build_card
from src.connectors.mcp_classification import McpStoreSource, McpToolKind, resolve_mcp_store_source
from src.connectors.sdk import ConnectorRefused, resolve_binding
from src.connectors.store import ConnectorOwner
from src.utils.clock import get_clock

router = APIRouter()


class ConnectionKind(str, Enum):
    NATIVE_SDK = "native_sdk"
    LEGACY = "legacy"
    MCP = "mcp"


class ConnectionState(str, Enum):
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    DISABLED = "disabled"
    PREPARING = "preparing"
    AUTH_REQUIRED = "auth_required"
    DEGRADED = "degraded"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"


class ConnectionStoreSource(str, Enum):
    CONNECTOR_SDK = "connector_sdk"
    LEGACY_DB = "legacy_db"
    OPERATOR_JSON = "operator_json"
    PACK_MANAGED = "pack_managed"
    SERAPH_MCP_HOST = "seraph_mcp_host"
    UNKNOWN = "unknown"


class ConnectionFieldType(str, Enum):
    STRING = "string"
    BOOLEAN = "boolean"
    INTEGER = "integer"
    SECRET_REF = "secret_ref"
    URL = "url"
    ENUM = "enum"
    LIST = "list"


class ConnectionFieldDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    label: str
    field_type: ConnectionFieldType
    required: bool = False
    secret: bool = False
    description: str = ""


class ConnectionSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str
    provider_id: str
    display_name: str
    kind: ConnectionKind
    state: ConnectionState
    store_source: ConnectionStoreSource
    enabled: bool
    editable: bool
    override_options_only: bool = False
    account_label: str | None = None
    status_message: str | None = None
    data: list[ConnectionFieldDescriptor] = Field(default_factory=list)
    options: list[ConnectionFieldDescriptor] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ConnectionsProjectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connections: list[ConnectionSummary]
    counts: dict[str, int]


class ConnectionTestReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str
    provider_id: str
    kind: ConnectionKind
    ok: bool
    message: str
    latency_ms: int
    checked_at: str


_MCP_STORE_TO_CONNECTION_STORE: dict[McpStoreSource, ConnectionStoreSource] = {
    McpStoreSource.OPERATOR_JSON: ConnectionStoreSource.OPERATOR_JSON,
    McpStoreSource.PACK_MANAGED: ConnectionStoreSource.PACK_MANAGED,
    McpStoreSource.SERAPH_MCP_HOST: ConnectionStoreSource.SERAPH_MCP_HOST,
    McpStoreSource.UNKNOWN: ConnectionStoreSource.UNKNOWN,
}

_MCP_SAFE_STATUS_MESSAGES: dict[str, str | None] = {
    "connected": None,
    "disconnected": None,
    "auth_required": "Authentication required",
    "blocked": "Blocked by endpoint policy or seam",
    "error": "Connection error",
}

_NATIVE_DATA_FIELDS: list[ConnectionFieldDescriptor] = [
    ConnectionFieldDescriptor(
        name="auth_method",
        label="Auth Method",
        field_type=ConnectionFieldType.ENUM,
        required=True,
        description="Reviewed OAuth or token authentication method declared by the connector manifest.",
    ),
    ConnectionFieldDescriptor(
        name="account_label",
        label="Account",
        field_type=ConnectionFieldType.STRING,
        required=False,
        description="Non-secret display label returned during sign-in.",
    ),
]

_NATIVE_OPTION_FIELDS: list[ConnectionFieldDescriptor] = [
    ConnectionFieldDescriptor(
        name="enabled",
        label="Enabled",
        field_type=ConnectionFieldType.BOOLEAN,
        description="Whether this connector provider is enabled in the operator profile.",
    ),
    ConnectionFieldDescriptor(
        name="model_egress_allowed",
        label="Allow Model Egress",
        field_type=ConnectionFieldType.BOOLEAN,
        description="Explicit grant-level permission to include read data in model context.",
    ),
]

_LEGACY_SCHEMAS: dict[str, tuple[str, list[ConnectionFieldDescriptor], list[ConnectionFieldDescriptor]]] = {
    "gmail": (
        "Gmail",
        [
            ConnectionFieldDescriptor(
                name="label",
                label="Account Label",
                field_type=ConnectionFieldType.STRING,
                required=True,
                description="Operator-chosen label for the Gmail connection.",
            ),
            ConnectionFieldDescriptor(
                name="oauth_credential",
                label="OAuth Credential",
                field_type=ConnectionFieldType.SECRET_REF,
                required=True,
                secret=True,
                description="Vault-backed OAuth credential (never returned by API).",
            ),
        ],
        [
            ConnectionFieldDescriptor(
                name="source_read_allowed",
                label="Read Consent",
                field_type=ConnectionFieldType.BOOLEAN,
                description="Whether bounded Gmail reads are consented.",
            ),
        ],
    ),
    "google_calendar": (
        "Google Calendar",
        [
            ConnectionFieldDescriptor(
                name="label",
                label="Calendar Account Label",
                field_type=ConnectionFieldType.STRING,
                required=True,
                description="Operator-chosen label for the Google Calendar connection.",
            ),
            ConnectionFieldDescriptor(
                name="oauth_credential",
                label="OAuth Credential",
                field_type=ConnectionFieldType.SECRET_REF,
                required=True,
                secret=True,
                description="Vault-backed OAuth credential (never returned by API).",
            ),
        ],
        [
            ConnectionFieldDescriptor(
                name="allow_remote_model",
                label="Allow Remote Model",
                field_type=ConnectionFieldType.BOOLEAN,
                description="Whether calendar read outputs may enter remote model context.",
            ),
        ],
    ),
    "github": (
        "GitHub",
        [
            ConnectionFieldDescriptor(
                name="repository",
                label="Repository",
                field_type=ConnectionFieldType.STRING,
                required=True,
                description="Target owner/repo binding for bounded GitHub follow-through.",
            ),
            ConnectionFieldDescriptor(
                name="token_ref",
                label="Token Reference",
                field_type=ConnectionFieldType.SECRET_REF,
                required=True,
                secret=True,
                description="Vault-backed GitHub token reference (never returned by API).",
            ),
        ],
        [
            ConnectionFieldDescriptor(
                name="mode",
                label="Mode",
                field_type=ConnectionFieldType.ENUM,
                description="Configured follow-through mode.",
            ),
        ],
    ),
    "forgejo": (
        "Forgejo",
        [
            ConnectionFieldDescriptor(
                name="site_profile",
                label="Site Profile",
                field_type=ConnectionFieldType.STRING,
                required=True,
                description="Reviewed Forgejo site profile identifier.",
            ),
            ConnectionFieldDescriptor(
                name="credential_ref",
                label="Credential Reference",
                field_type=ConnectionFieldType.SECRET_REF,
                required=True,
                secret=True,
                description="Vault-backed Forgejo credential reference (never returned by API).",
            ),
        ],
        [
            ConnectionFieldDescriptor(
                name="read_consent",
                label="Read Consent",
                field_type=ConnectionFieldType.BOOLEAN,
                description="Whether Forgejo read consent is currently granted.",
            ),
        ],
    ),
    "telegram": (
        "Telegram",
        [
            ConnectionFieldDescriptor(
                name="bot_token",
                label="Bot Token",
                field_type=ConnectionFieldType.SECRET_REF,
                required=True,
                secret=True,
                description="Write-only Telegram bot token stored in the vault.",
            ),
            ConnectionFieldDescriptor(
                name="chat_id",
                label="Paired Chat ID",
                field_type=ConnectionFieldType.INTEGER,
                required=False,
                description="Paired operator Telegram chat identifier.",
            ),
        ],
        [
            ConnectionFieldDescriptor(
                name="briefing_route_enabled",
                label="Briefing Route Enabled",
                field_type=ConnectionFieldType.BOOLEAN,
                description="Whether scheduled briefings route to Telegram.",
            ),
        ],
    ),
}

_MCP_DATA_FIELDS: list[ConnectionFieldDescriptor] = [
    ConnectionFieldDescriptor(
        name="name",
        label="Server Name",
        field_type=ConnectionFieldType.STRING,
        required=True,
        description="Unique identifier of the configured MCP server.",
    ),
    ConnectionFieldDescriptor(
        name="url",
        label="Endpoint URL",
        field_type=ConnectionFieldType.URL,
        required=True,
        description="HTTP/HTTPS endpoint governed by site policy.",
    ),
    ConnectionFieldDescriptor(
        name="auth_token",
        label="Auth Token",
        field_type=ConnectionFieldType.SECRET_REF,
        required=False,
        secret=True,
        description="Optional vault-backed bearer token (never returned by API).",
    ),
]

_MCP_OPTION_FIELDS: list[ConnectionFieldDescriptor] = [
    ConnectionFieldDescriptor(
        name="enabled",
        label="Enabled",
        field_type=ConnectionFieldType.BOOLEAN,
        description="Whether this MCP server connects on startup and reload.",
    ),
    ConnectionFieldDescriptor(
        name="allowed_tools",
        label="Allowed Tools",
        field_type=ConnectionFieldType.LIST,
        description="Card-managed allow list of discovered tools.",
    ),
    ConnectionFieldDescriptor(
        name="operator_read_pins",
        label="Operator Read-Only Pins",
        field_type=ConnectionFieldType.LIST,
        description="Exact SHA-256 schema + URL pinned read-only tool overrides.",
    ),
]


def _owner(request: Request) -> ConnectorOwner:
    from src.api.capabilities import _require_authenticated_capability_operator

    operator = _require_authenticated_capability_operator(request)
    return ConnectorOwner(operator.principal.principal_id, operator.session_id)


def _now_iso() -> str:
    return datetime.fromtimestamp(get_clock().time(), tz=timezone.utc).isoformat()


def _safe_message(text: str | None) -> str | None:
    if not text:
        return None
    from src.tools.plugins_config import scrub_secret_text

    return scrub_secret_text(str(text))[:240]


def _map_sdk_state(raw_state: str | None, *, enabled: bool) -> ConnectionState:
    if not enabled:
        return ConnectionState.DISABLED
    if raw_state == "connected":
        return ConnectionState.CONNECTED
    if raw_state == "preparing":
        return ConnectionState.PREPARING
    if raw_state in {"auth_required", "expired"}:
        return ConnectionState.AUTH_REQUIRED
    if raw_state in {"revoked", "disconnected", None}:
        return ConnectionState.DISCONNECTED
    return ConnectionState.DEGRADED


def _map_mcp_card_state(card: dict[str, Any], status_entry: dict[str, Any]) -> ConnectionState:
    if not card.get("enabled", True):
        return ConnectionState.DISABLED
    if card.get("state") == "off_in_setup":
        return ConnectionState.BLOCKED
    raw_status = str(status_entry.get("status") or "")
    if raw_status == "auth_required":
        return ConnectionState.AUTH_REQUIRED
    if raw_status == "blocked":
        return ConnectionState.BLOCKED
    if card.get("connected"):
        if card.get("drifted_tools"):
            return ConnectionState.DEGRADED
        return ConnectionState.CONNECTED
    if raw_status == "error":
        return ConnectionState.DEGRADED
    return ConnectionState.DISCONNECTED


def _mcp_safe_status_message(card: dict[str, Any], status_entry: dict[str, Any]) -> str | None:
    """Return a closed, secret-free status label — never forward raw error/vault-key text."""
    if not card.get("enabled", True):
        return None
    if card.get("state") == "off_in_setup":
        return "Deferred by external-adapters seam"
    if card.get("connected") and card.get("drifted_tools"):
        return "Tool schema drift detected; review required"
    raw_status = str(status_entry.get("status") or "")
    return _MCP_SAFE_STATUS_MESSAGES.get(raw_status)


async def _project_native_sdk(owner: ConnectorOwner) -> list[ConnectionSummary]:
    from src.api.connectors import _enabled

    summaries: list[ConnectionSummary] = []
    directory_failed = False
    try:
        rows = await _sdk_connections.ConnectionDirectory().list(owner)
    except Exception:
        rows = []
        directory_failed = True

    for connector_id in sorted(_manifest.NATIVE_CONNECTOR_PROVIDERS):
        try:
            enabled, profile_row = _enabled(connector_id)
            runtime_available = connector_id in _runtime.CONNECTOR_RUNTIMES
            display_name = connector_id.upper() if connector_id == "m365" else connector_id.capitalize()
            capabilities: list[str] = []
            unavailable_reason: str | None = None
            try:
                binding = resolve_binding(connector_id, require_enabled=False)
                display_name = binding.manifest.display_name
                capabilities = [cap.capability_id for cap in binding.manifest.capabilities]
            except ConnectorRefused as refused:
                unavailable_reason = refused.code

            matching = [row for row in rows if row.get("connector_id") == connector_id]
            active_row = next((row for row in matching if row.get("state") == "connected"), None)
            primary_row = active_row or (matching[0] if matching else None)
            if directory_failed:
                state = ConnectionState.UNAVAILABLE
                status_message: str | None = "Connection directory unavailable"
            elif unavailable_reason is not None and not enabled:
                state = ConnectionState.UNAVAILABLE
                status_message = _safe_message(unavailable_reason)
            else:
                state = _map_sdk_state(primary_row.get("state") if primary_row else None, enabled=enabled)
                status_message = _safe_message(unavailable_reason)
            account_label = primary_row.get("account_label") if isinstance(primary_row, dict) else None
            summaries.append(
                ConnectionSummary(
                    connection_id=f"native:{connector_id}",
                    provider_id=connector_id,
                    display_name=display_name,
                    kind=ConnectionKind.NATIVE_SDK,
                    state=state,
                    store_source=ConnectionStoreSource.CONNECTOR_SDK,
                    enabled=enabled,
                    editable=True,
                    override_options_only=False,
                    account_label=str(account_label) if isinstance(account_label, str) and account_label else None,
                    status_message=status_message,
                    data=list(_NATIVE_DATA_FIELDS),
                    options=list(_NATIVE_OPTION_FIELDS),
                    capabilities=capabilities,
                    metadata={
                        "profile_row": profile_row,
                        "runtime_available": runtime_available,
                        "connection_count": len(matching),
                    },
                )
            )
        except Exception as exc:
            summaries.append(
                ConnectionSummary(
                    connection_id=f"native:{connector_id}",
                    provider_id=connector_id,
                    display_name=connector_id,
                    kind=ConnectionKind.NATIVE_SDK,
                    state=ConnectionState.UNAVAILABLE,
                    store_source=ConnectionStoreSource.CONNECTOR_SDK,
                    enabled=False,
                    editable=True,
                    status_message=_safe_message(f"projection_error:{type(exc).__name__}"),
                    data=list(_NATIVE_DATA_FIELDS),
                    options=list(_NATIVE_OPTION_FIELDS),
                )
            )
    return summaries


async def _project_legacy_google(
    owner: ConnectorOwner,
    *,
    provider_id: str,
    services: tuple[str, ...],
) -> ConnectionSummary:
    from src.db.engine import get_session
    from src.db.models import GoogleServiceConnection

    display_name, data_fields, option_fields = _LEGACY_SCHEMAS[provider_id]
    try:
        async with get_session() as db:
            rows = (
                await db.execute(
                    select(GoogleServiceConnection).where(
                        col(GoogleServiceConnection.owner_principal_id) == owner.principal_id,
                        col(GoogleServiceConnection.owner_session_id) == owner.session_id,
                        col(GoogleServiceConnection.service).in_(services),
                    )
                )
            ).scalars().all()
        active = next((row for row in rows if row.state in {"active", "connected", "verified"}), None)
        primary = active or (rows[0] if rows else None)
        if primary is None:
            state = ConnectionState.DISCONNECTED
            account_label = None
            status_message = None
        else:
            account_label = primary.label or None
            if primary.state in {"active", "connected", "verified"}:
                state = ConnectionState.CONNECTED
                status_message = None
            elif primary.state == "preparing":
                state = ConnectionState.PREPARING
                status_message = "Setup in progress"
            elif primary.state == "revoked":
                state = ConnectionState.DISCONNECTED
                status_message = "Revoked"
            else:
                state = ConnectionState.DEGRADED
                status_message = f"state:{primary.state}"
        return ConnectionSummary(
            connection_id=f"legacy:{provider_id}",
            provider_id=provider_id,
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=state,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=True,
            editable=True,
            account_label=account_label,
            status_message=_safe_message(status_message),
            data=list(data_fields),
            options=list(option_fields),
            metadata={"connection_count": len(rows)},
        )
    except Exception as exc:
        return ConnectionSummary(
            connection_id=f"legacy:{provider_id}",
            provider_id=provider_id,
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=ConnectionState.UNAVAILABLE,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=True,
            editable=True,
            status_message=_safe_message(f"projection_error:{type(exc).__name__}"),
            data=list(data_fields),
            options=list(option_fields),
        )


async def _project_legacy_github(owner: ConnectorOwner) -> ConnectionSummary:
    from src.db.engine import get_session
    from src.db.models import GitHubFollowthroughConnection

    display_name, data_fields, option_fields = _LEGACY_SCHEMAS["github"]
    try:
        async with get_session() as db:
            row = (
                await db.execute(
                    select(GitHubFollowthroughConnection).where(
                        col(GitHubFollowthroughConnection.owner_principal_id) == owner.principal_id,
                    )
                )
            ).scalars().first()
        if row is None:
            return ConnectionSummary(
                connection_id="legacy:github",
                provider_id="github",
                display_name=display_name,
                kind=ConnectionKind.LEGACY,
                state=ConnectionState.DISCONNECTED,
                store_source=ConnectionStoreSource.LEGACY_DB,
                enabled=True,
                editable=True,
                data=list(data_fields),
                options=list(option_fields),
                metadata={"configured": False},
            )
        enabled = row.mode != "disabled"
        has_consent = row.consent_issued_at is not None and row.consent_revoked_at is None
        if not enabled:
            state = ConnectionState.DISABLED
        elif row.repository and has_consent:
            state = ConnectionState.CONNECTED
        elif row.repository:
            state = ConnectionState.AUTH_REQUIRED
        else:
            state = ConnectionState.DISCONNECTED
        return ConnectionSummary(
            connection_id="legacy:github",
            provider_id="github",
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=state,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=enabled,
            editable=True,
            account_label=row.repository or None,
            data=list(data_fields),
            options=list(option_fields),
            metadata={"configured": bool(row.repository), "mode": row.mode, "has_consent": has_consent},
        )
    except Exception as exc:
        return ConnectionSummary(
            connection_id="legacy:github",
            provider_id="github",
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=ConnectionState.UNAVAILABLE,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=True,
            editable=True,
            status_message=_safe_message(f"projection_error:{type(exc).__name__}"),
            data=list(data_fields),
            options=list(option_fields),
        )


async def _project_legacy_forgejo(owner: ConnectorOwner) -> ConnectionSummary:
    from src.db.engine import get_session
    from src.db.models import ForgejoConnection

    display_name, data_fields, option_fields = _LEGACY_SCHEMAS["forgejo"]
    try:
        async with get_session() as db:
            row = (
                await db.execute(
                    select(ForgejoConnection).where(
                        col(ForgejoConnection.owner_principal_id) == owner.principal_id,
                    )
                )
            ).scalars().first()
        if row is None:
            return ConnectionSummary(
                connection_id="legacy:forgejo",
                provider_id="forgejo",
                display_name=display_name,
                kind=ConnectionKind.LEGACY,
                state=ConnectionState.DISCONNECTED,
                store_source=ConnectionStoreSource.LEGACY_DB,
                enabled=True,
                editable=True,
                data=list(data_fields),
                options=list(option_fields),
                metadata={"configured": False},
            )
        if row.state == "revoked":
            state = ConnectionState.DISCONNECTED
        elif row.state == "active":
            state = ConnectionState.CONNECTED
        elif row.state == "configured":
            state = ConnectionState.PREPARING
        else:
            state = ConnectionState.DEGRADED
        return ConnectionSummary(
            connection_id="legacy:forgejo",
            provider_id="forgejo",
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=state,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=row.state != "revoked",
            editable=True,
            account_label=row.provider_login or None,
            data=list(data_fields),
            options=list(option_fields),
            metadata={
                "configured": True,
                "site_profile": row.site_profile,
                "read_consent_active": row.state != "revoked" and row.read_consent_granted_at is not None,
            },
        )
    except Exception as exc:
        return ConnectionSummary(
            connection_id="legacy:forgejo",
            provider_id="forgejo",
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=ConnectionState.UNAVAILABLE,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=True,
            editable=True,
            status_message=_safe_message(f"projection_error:{type(exc).__name__}"),
            data=list(data_fields),
            options=list(option_fields),
        )


async def _project_legacy_telegram(owner: ConnectorOwner) -> ConnectionSummary:
    from src.extensions.telegram_transport import default_telegram_transport

    display_name, data_fields, option_fields = _LEGACY_SCHEMAS["telegram"]
    try:
        payload = await default_telegram_transport.status(
            owner_principal_id=owner.principal_id,
            operator_session_id=owner.session_id,
        )
        pairing_state = str(payload.get("pairing_state") or "")
        configured = bool(payload.get("configured"))
        token_configured = bool(payload.get("token_configured"))
        paired = pairing_state == "active" or configured
        if paired:
            state = ConnectionState.CONNECTED
        elif token_configured:
            state = ConnectionState.PREPARING
        else:
            state = ConnectionState.DISCONNECTED
        chat_id = payload.get("chat_id")
        return ConnectionSummary(
            connection_id="legacy:telegram",
            provider_id="telegram",
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=state,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=True,
            editable=True,
            account_label=f"chat:{chat_id}" if isinstance(chat_id, int) else None,
            data=list(data_fields),
            options=list(option_fields),
            metadata={"paired": paired, "token_configured": token_configured, "pairing_state": pairing_state},
        )
    except Exception as exc:
        return ConnectionSummary(
            connection_id="legacy:telegram",
            provider_id="telegram",
            display_name=display_name,
            kind=ConnectionKind.LEGACY,
            state=ConnectionState.UNAVAILABLE,
            store_source=ConnectionStoreSource.LEGACY_DB,
            enabled=True,
            editable=True,
            status_message=_safe_message(f"projection_error:{type(exc).__name__}"),
            data=list(data_fields),
            options=list(option_fields),
        )


def _project_mcp_servers() -> list[ConnectionSummary]:
    from src.tools.mcp_manager import mcp_manager

    summaries: list[ConnectionSummary] = []
    config_index = {entry["name"]: entry for entry in mcp_manager.get_config()}
    for server_name in sorted(mcp_manager.get_server_names()):
        try:
            config = mcp_manager.server_config(server_name) or {}
            card = build_card(server_name, mcp_manager)
            status_entry = config_index.get(server_name, {})
            mcp_store = resolve_mcp_store_source(config)
            read_only_count = sum(1 for tool in card["tools"] if tool.get("kind") == McpToolKind.READ.value)
            summaries.append(
                ConnectionSummary(
                    connection_id=f"mcp:{server_name}",
                    provider_id=server_name,
                    display_name=str(card.get("display_name") or server_name),
                    kind=ConnectionKind.MCP,
                    state=_map_mcp_card_state(card, status_entry),
                    store_source=_MCP_STORE_TO_CONNECTION_STORE[mcp_store],
                    enabled=bool(card.get("enabled", True)),
                    editable=bool(card.get("editable", False)),
                    override_options_only=bool(card.get("override_options_only", False)),
                    account_label=None,
                    status_message=_mcp_safe_status_message(card, status_entry),
                    data=list(_MCP_DATA_FIELDS),
                    options=list(_MCP_OPTION_FIELDS),
                    capabilities=[str(tool["name"]) for tool in card.get("tools", []) if isinstance(tool, dict)],
                    metadata={
                        "card_managed": bool(card.get("card_managed")),
                        "tool_count": len(card.get("tools", [])),
                        "allowed_count": int(card.get("allowed_count", 0)),
                        "read_only_tool_count": read_only_count,
                        "drifted_tool_count": len(card.get("drifted_tools", [])),
                        "has_headers": bool(status_entry.get("has_headers", False)),
                        "location": str(status_entry.get("location") or "core"),
                    },
                )
            )
        except Exception as exc:
            summaries.append(
                ConnectionSummary(
                    connection_id=f"mcp:{server_name}",
                    provider_id=server_name,
                    display_name=server_name,
                    kind=ConnectionKind.MCP,
                    state=ConnectionState.UNAVAILABLE,
                    store_source=ConnectionStoreSource.OPERATOR_JSON,
                    enabled=False,
                    editable=False,
                    status_message=_safe_message(f"projection_error:{type(exc).__name__}"),
                    data=list(_MCP_DATA_FIELDS),
                    options=list(_MCP_OPTION_FIELDS),
                )
            )
    return summaries


@router.get("/connections", response_model=ConnectionsProjectionResponse)
async def list_connections(request: Request) -> ConnectionsProjectionResponse:
    """Unified read-only projection of native SDK, legacy, and MCP connections."""
    owner = _owner(request)
    native_items = await _project_native_sdk(owner)
    legacy_items = [
        await _project_legacy_google(owner, provider_id="gmail", services=("gmail_readonly", "gmail_send")),
        await _project_legacy_google(owner, provider_id="google_calendar", services=("calendar_readonly",)),
        await _project_legacy_github(owner),
        await _project_legacy_forgejo(owner),
        await _project_legacy_telegram(owner),
    ]
    mcp_items = _project_mcp_servers()
    all_items = [*native_items, *legacy_items, *mcp_items]
    counts = {
        "total": len(all_items),
        ConnectionKind.NATIVE_SDK.value: len(native_items),
        ConnectionKind.LEGACY.value: len(legacy_items),
        ConnectionKind.MCP.value: len(mcp_items),
        ConnectionState.CONNECTED.value: sum(1 for item in all_items if item.state is ConnectionState.CONNECTED),
    }
    return ConnectionsProjectionResponse(connections=all_items, counts=counts)


async def _test_native_connection(owner: ConnectorOwner, connector_id: str) -> tuple[bool, str]:
    from src.api.connectors import _enabled

    if connector_id not in _manifest.NATIVE_CONNECTOR_PROVIDERS:
        raise HTTPException(status_code=404, detail={"code": "connection_not_found"})
    enabled, _row = _enabled(connector_id)
    if not enabled:
        return False, f"Connector '{connector_id}' is disabled in the current profile."
    if connector_id not in _runtime.CONNECTOR_RUNTIMES:
        return False, f"Connector '{connector_id}' has no reviewed runtime registered."
    try:
        resolve_binding(connector_id, require_enabled=True)
    except ConnectorRefused as refused:
        return False, f"Connector '{connector_id}' refused by binding/seam ({refused.code})."
    rows = await _sdk_connections.ConnectionDirectory().list(owner)
    connected = any(row.get("connector_id") == connector_id and row.get("state") == "connected" for row in rows)
    if not connected:
        return False, f"No active '{connector_id}' connection is configured for this operator."
    return True, f"Connector '{connector_id}' is enabled, bound, and ready."


async def _test_legacy_connection(owner: ConnectorOwner, provider_id: str) -> tuple[bool, str]:
    if provider_id not in _LEGACY_SCHEMAS:
        raise HTTPException(status_code=404, detail={"code": "connection_not_found"})
    if provider_id == "gmail":
        summary = await _project_legacy_google(owner, provider_id="gmail", services=("gmail_readonly", "gmail_send"))
    elif provider_id == "google_calendar":
        summary = await _project_legacy_google(owner, provider_id="google_calendar", services=("calendar_readonly",))
    elif provider_id == "github":
        summary = await _project_legacy_github(owner)
    elif provider_id == "forgejo":
        summary = await _project_legacy_forgejo(owner)
    else:
        summary = await _project_legacy_telegram(owner)

    if summary.state is ConnectionState.CONNECTED:
        return True, f"Legacy connector '{provider_id}' is configured and ready."
    if summary.state is ConnectionState.DISABLED:
        return False, f"Legacy connector '{provider_id}' is disabled."
    if summary.state is ConnectionState.AUTH_REQUIRED:
        return False, f"Legacy connector '{provider_id}' requires operator consent or authorization."
    if summary.state is ConnectionState.PREPARING:
        return False, f"Legacy connector '{provider_id}' setup is incomplete."
    if summary.state is ConnectionState.UNAVAILABLE:
        return False, f"Legacy connector '{provider_id}' is currently unavailable."
    return False, f"Legacy connector '{provider_id}' is not connected."


def _test_mcp_connection(server_name: str) -> tuple[bool, str]:
    from src.tools.mcp_manager import mcp_manager

    config = mcp_manager.server_config(server_name)
    if config is None:
        raise HTTPException(status_code=404, detail={"code": "connection_not_found"})
    if not config.get("enabled", True):
        return False, f"MCP server '{server_name}' is disabled."
    if mcp_manager.is_seam_deferred(server_name):
        return False, f"MCP server '{server_name}' is deferred by the external-adapters seam."
    url = str(config.get("url") or "")
    if url.startswith(("http://", "https://")):
        issues = mcp_manager.endpoint_policy_issues(url, resolve_dns=False)
        if issues:
            return False, f"MCP server '{server_name}' is blocked by endpoint policy."
    if not mcp_manager.is_connected(server_name):
        return False, f"MCP server '{server_name}' is not connected."
    drifts = mcp_manager.detect_tool_schema_drift(server_name)
    if drifts:
        return False, f"MCP server '{server_name}' is connected with {len(drifts)} drifted tool(s) requiring review."
    return True, f"MCP server '{server_name}' is connected and ready."


@router.post("/connections/{connection_id}/test", response_model=ConnectionTestReceipt)
async def test_connection(connection_id: str, request: Request) -> ConnectionTestReceipt:
    """Seam-preserving local readiness test for one projected connection (zero live external network calls)."""
    owner = _owner(request)
    clock = get_clock()
    started = clock.monotonic()

    if ":" not in connection_id:
        raise HTTPException(status_code=404, detail={"code": "connection_not_found"})
    prefix, target = connection_id.split(":", 1)
    if not target:
        raise HTTPException(status_code=404, detail={"code": "connection_not_found"})

    if prefix == "native":
        kind = ConnectionKind.NATIVE_SDK
        ok, message = await _test_native_connection(owner, target)
    elif prefix == "legacy":
        kind = ConnectionKind.LEGACY
        ok, message = await _test_legacy_connection(owner, target)
    elif prefix == "mcp":
        kind = ConnectionKind.MCP
        ok, message = _test_mcp_connection(target)
    else:
        raise HTTPException(status_code=404, detail={"code": "connection_not_found"})

    elapsed_ms = max(0, int(round((clock.monotonic() - started) * 1000)))
    return ConnectionTestReceipt(
        connection_id=connection_id,
        provider_id=target,
        kind=kind,
        ok=ok,
        message=_safe_message(message) or "",
        latency_ms=elapsed_ms,
        checked_at=_now_iso(),
    )

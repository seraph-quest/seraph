"""Operator-authenticated read-only readiness endpoint for Live Agency & Proactive Research (#1786).

Aggregates honest live state from existing backend owners without duplicating state,
making zero LLM calls, zero external network calls, and using zero ambient credentials.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import col, select

from config.settings import settings
from src.api.capabilities import _require_authenticated_capability_operator
from src.api.catalog import _CATALOG_EXTENSION_ROOT
from src.api.connections import (
    ConnectionState,
    ConnectionSummary,
    _project_legacy_github,
    _project_legacy_google,
)
from src.audit.repository import audit_repository
from src.auth.service import AuthenticatedOperator
from src.connectors.connections import ConnectionDirectory
from src.connectors.store import ConnectorOwner
from src.db.engine import get_session
from src.db.models import (
    CalendarReadConsent,
    ConnectorGrant,
    GitHubActivitySource,
    GoogleServiceConnection,
    MailReadConsent,
    OperatorSession,
)
from src.extensions.connectors import load_managed_connector_definition
from src.extensions.registry import (
    ExtensionRegistry,
    ExtensionRegistrySnapshot,
    default_manifest_roots_for_workspace,
)
from src.extensions.state import (
    connector_enabled_override,
    extension_state_entry,
    load_extension_state_payload,
)
from src.extensions.telegram_transport import TelegramTransportError, default_telegram_transport
from src.nodes.mesh import (
    MeshNodeKind,
    MeshNodeStatus,
    MeshNodeSummary,
    NodeCapabilityKind,
    NodeCapabilityState,
    build_device_mesh,
)
from src.scheduler.engine import get_scheduler
from src.scheduler.jobs.research_dossier_daily import (
    ALLOWED_DOSSIER_CONNECTORS,
    register_dossier_schedule_grant,
    resolve_active_dossier_schedule_grant,
    revoke_dossier_schedule_grant,
)
from src.utils.background import run_in_tracked_thread
from src.utils.clock import get_clock
from src.workflows.blueprint_engine import BlueprintEngineError
from src.workflows.morning_brief import MorningBrief, generate_morning_sovereign_brief
from src.workflows.proactive_research import (
    ProactiveResearchError,
    build_research_blueprint_engine,
    list_persisted_dossiers,
)

router = APIRouter()

BROWSER_COMPANION_PACK_ID = "seraph.browser-companion-pack"
BROWSER_COMPANION_PACK_DISPLAY_NAME = "Browser Companion Pack (dsh-browser-agent)"
BROWSER_COMPANION_CONNECTOR_REF = "connectors/managed/browser-companion.yaml"
BROWSER_COMPANION_FOCUS_TARGET = f"pack:{BROWSER_COMPANION_PACK_ID}"
RESEARCH_DOSSIER_DAILY_JOB_ID = "research_dossier_daily"
DAILY_BRIEFING_JOB_ID = "daily_briefing"

_GMAIL_SERVICES: tuple[str, ...] = ("gmail_readonly", "gmail_send")
_GOOGLE_CALENDAR_SERVICES: tuple[str, ...] = ("calendar_readonly",)
_CONNECTOR_READ_CAPABILITIES: dict[str, frozenset[str]] = {
    "slack": frozenset({"slack.channels.list", "slack.messages.read"}),
    "m365": frozenset({"m365.mail.read", "m365.calendar.read"}),
    "gmail": frozenset({"gmail.messages.read", "gmail.read", "mail.read"}),
    "google_calendar": frozenset({"calendar.events.read", "calendar.read"}),
}


class ReadinessState(str, Enum):
    READY = "ready"
    NEEDS_SETUP = "needs_setup"
    OFFLINE = "offline"


class SourceReadinessStatus(str, Enum):
    """Honest granular readiness classification (never fake-green)."""

    READY = "ready"
    CONFIGURED = "configured"
    CONSENT_REQUIRED = "consent_required"
    DISCONNECTED = "disconnected"
    DEGRADED = "degraded"
    UNCONFIGURED = "unconfigured"


class DossierScheduleGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_connectors: list[str] | None = Field(default=None, max_length=16)
    expires_at: datetime | None = None


class DossierScheduleGrantResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: bool
    owner_principal_id: str
    operator_session_id: str | None = None
    granted_at: str | None = None
    expires_at: str | None = None
    allowed_connectors: list[str] = Field(default_factory=list)
    revoked: bool = False


class MorningBriefRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    brief_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    lookback_hours: int = Field(default=24, ge=1, le=168)
    limit_per_section: int = Field(default=10, ge=1, le=50)
    allow_model_inference: bool = False
    synthesis_consent_granted: bool = False


class PairedEdgeNodesReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ReadinessState
    source_status: SourceReadinessStatus = SourceReadinessStatus.UNCONFIGURED
    paired_node_count: int = Field(ge=0)
    online_node_count: int = Field(ge=0)
    browser_relay_ready: bool
    detail: str
    action_reason: str | None = None
    target_section: str = "devices"
    focus_target: str | None = None


class BrowserCompanionPackReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pack_id: str = BROWSER_COMPANION_PACK_ID
    display_name: str = BROWSER_COMPANION_PACK_DISPLAY_NAME
    status: ReadinessState
    source_status: SourceReadinessStatus = SourceReadinessStatus.UNCONFIGURED
    catalog_available: bool
    installed: bool
    enabled: bool
    detail: str
    action_reason: str | None = None
    target_section: str = "extensions"
    focus_target: str = BROWSER_COMPANION_FOCUS_TARGET


class ConnectorReadinessItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    status: ReadinessState
    source_status: SourceReadinessStatus = SourceReadinessStatus.UNCONFIGURED
    detail: str
    action_reason: str | None = None
    target_section: str = "connectors"
    focus_target: str | None = None


class ProactiveDailyLoopReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ReadinessState
    source_status: SourceReadinessStatus = SourceReadinessStatus.UNCONFIGURED
    configured_instance_count: int = Field(ge=0)
    enabled_instance_count: int = Field(ge=0)
    dossier_scheduler_ready: bool
    dossier_schedule_grant_active: bool = False
    morning_briefing_scheduler_ready: bool
    last_dossier_at: str | None = None
    last_dossier_date: str | None = None
    detail: str
    action_reason: str | None = None


class ProactiveResearchReadinessResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overall_status: ReadinessState
    paired_edge_nodes: PairedEdgeNodesReadiness
    browser_companion_pack: BrowserCompanionPackReadiness
    connectors: list[ConnectorReadinessItem]
    daily_loop: ProactiveDailyLoopReadiness


def _node_advertises_browser_or_mcp(node: MeshNodeSummary) -> bool:
    if node.mcp_servers:
        return True
    return any(
        cap.kind in {NodeCapabilityKind.BROWSER, NodeCapabilityKind.MCP_SERVER}
        and cap.state is NodeCapabilityState.READY
        for cap in node.typed_capabilities
    )


def _assess_paired_edge_nodes(operator: AuthenticatedOperator) -> PairedEdgeNodesReadiness:
    try:
        snapshot = build_device_mesh(operator)
    except (OSError, ValueError, TypeError, KeyError, ValidationError, RuntimeError):
        return PairedEdgeNodesReadiness(
            status=ReadinessState.OFFLINE,
            source_status=SourceReadinessStatus.DEGRADED,
            paired_node_count=0,
            online_node_count=0,
            browser_relay_ready=False,
            detail="Edge node status is currently unavailable.",
            action_reason="Check edge node service health and retry.",
        )

    edge_nodes = [
        node
        for node in snapshot.nodes
        if node.kind in {MeshNodeKind.DESKTOP_DAEMON, MeshNodeKind.NODE_ADAPTER}
        and node.paired
        and not node.revoked
    ]
    paired_count = len(edge_nodes)
    online_nodes = [node for node in edge_nodes if node.status is MeshNodeStatus.ONLINE]
    online_count = len(online_nodes)
    browser_relay_ready = any(_node_advertises_browser_or_mcp(node) for node in online_nodes)

    if paired_count == 0:
        return PairedEdgeNodesReadiness(
            status=ReadinessState.NEEDS_SETUP,
            source_status=SourceReadinessStatus.UNCONFIGURED,
            paired_node_count=0,
            online_node_count=0,
            browser_relay_ready=False,
            detail="No paired Mac or desktop edge node yet.",
            action_reason="Pair a desktop edge node in Devices to enable browser/MCP relay.",
        )
    if online_count == 0:
        return PairedEdgeNodesReadiness(
            status=ReadinessState.OFFLINE,
            source_status=SourceReadinessStatus.DISCONNECTED,
            paired_node_count=paired_count,
            online_node_count=0,
            browser_relay_ready=False,
            detail=f"{paired_count} paired edge node(s), none currently online.",
            action_reason="Bring a paired edge node online to restore relay readiness.",
        )
    if browser_relay_ready:
        return PairedEdgeNodesReadiness(
            status=ReadinessState.READY,
            source_status=SourceReadinessStatus.READY,
            paired_node_count=paired_count,
            online_node_count=online_count,
            browser_relay_ready=True,
            detail=f"{online_count} online edge node(s) with browser/MCP relay ready.",
        )
    return PairedEdgeNodesReadiness(
        status=ReadinessState.NEEDS_SETUP,
        source_status=SourceReadinessStatus.CONFIGURED,
        paired_node_count=paired_count,
        online_node_count=online_count,
        browser_relay_ready=False,
        detail=f"{online_count} online edge node(s), but browser/MCP relay is not advertised yet.",
        action_reason="Enable browser or MCP relay capability on an online edge node.",
    )


def _declared_companion_connector_enabled(root_path: str | None) -> bool:
    if not root_path:
        return False
    connector_path = Path(root_path) / BROWSER_COMPANION_CONNECTOR_REF
    if not connector_path.is_file():
        return False
    try:
        definition = load_managed_connector_definition(connector_path)
    except (OSError, ValueError, TypeError, KeyError, ValidationError):
        return False
    return bool(definition.enabled)


def _assess_browser_companion_pack(
    *,
    runtime_snapshot: ExtensionRegistrySnapshot | None,
    state_payload: dict[str, Any] | None,
    browser_relay_ready: bool,
) -> BrowserCompanionPackReadiness:
    try:
        catalog_available = False
        if os.path.isdir(_CATALOG_EXTENSION_ROOT):
            catalog_snapshot = ExtensionRegistry(
                manifest_roots=[_CATALOG_EXTENSION_ROOT],
                skill_dirs=[],
                workflow_dirs=[],
                mcp_runtime=None,
            ).snapshot()
            catalog_available = any(
                ext.manifest is not None and ext.manifest.id == BROWSER_COMPANION_PACK_ID
                for ext in catalog_snapshot.extensions
            )

        if runtime_snapshot is None:
            return BrowserCompanionPackReadiness(
                status=ReadinessState.OFFLINE,
                source_status=SourceReadinessStatus.DEGRADED,
                catalog_available=catalog_available,
                installed=False,
                enabled=False,
                detail="Browser Companion Pack status is currently unavailable.",
                action_reason="Check extension registry health and retry.",
            )

        installed_ext = next(
            (
                ext
                for ext in runtime_snapshot.extensions
                if ext.manifest is not None and ext.manifest.id == BROWSER_COMPANION_PACK_ID
            ),
            None,
        )
        installed = installed_ext is not None

        enabled = False
        if installed and installed_ext is not None:
            state_entry = (
                extension_state_entry(state_payload, BROWSER_COMPANION_PACK_ID)
                if isinstance(state_payload, dict)
                else None
            )
            top_level_disabled = (
                isinstance(state_entry, dict) and state_entry.get("enabled") is False
            )
            declared_enabled = _declared_companion_connector_enabled(installed_ext.root_path)
            override = connector_enabled_override(state_entry, BROWSER_COMPANION_CONNECTOR_REF)
            connector_enabled = override if override is not None else declared_enabled
            enabled = (not top_level_disabled) and connector_enabled

        if installed and enabled and browser_relay_ready:
            status = ReadinessState.READY
            source_status = SourceReadinessStatus.READY
            detail = "Installed, enabled, and online browser relay is ready."
            action_reason = None
        elif installed and enabled:
            status = ReadinessState.NEEDS_SETUP
            source_status = SourceReadinessStatus.CONFIGURED
            detail = "Installed and enabled, awaiting an online edge node browser relay."
            action_reason = "Bring an online edge node with browser relay enabled."
        elif installed:
            status = ReadinessState.NEEDS_SETUP
            source_status = SourceReadinessStatus.CONFIGURED
            detail = "Installed in workspace; browser companion connector is currently disabled."
            action_reason = "Enable the browser companion connector in Extensions."
        elif catalog_available:
            status = ReadinessState.NEEDS_SETUP
            source_status = SourceReadinessStatus.UNCONFIGURED
            detail = "Available in catalog; install from Extensions to configure browser relay."
            action_reason = "Install Browser Companion Pack from Extensions."
        else:
            status = ReadinessState.NEEDS_SETUP
            source_status = SourceReadinessStatus.UNCONFIGURED
            detail = "Browser Companion Pack is not installed yet."
            action_reason = "Install Browser Companion Pack to enable browser relay."

        return BrowserCompanionPackReadiness(
            status=status,
            source_status=source_status,
            catalog_available=catalog_available,
            installed=installed,
            enabled=enabled,
            detail=detail,
            action_reason=action_reason,
        )
    except (OSError, ValueError, TypeError, KeyError, ValidationError, RuntimeError):
        return BrowserCompanionPackReadiness(
            status=ReadinessState.OFFLINE,
            source_status=SourceReadinessStatus.DEGRADED,
            catalog_available=False,
            installed=False,
            enabled=False,
            detail="Browser Companion Pack status is currently unavailable.",
            action_reason="Check workspace extension manifests and retry.",
        )


def _combine_connector_status(
    *,
    sdk_entries: list[dict[str, Any]],
    legacy_summary: ConnectionSummary | None,
    extra_active: bool = False,
    extra_offline: bool = False,
    extra_unavailable: bool = False,
) -> tuple[ReadinessState, str]:
    sdk_ready = any(entry.get("state") == "ready" for entry in sdk_entries)
    sdk_offline = any(entry.get("state") == "needs_reconnect" for entry in sdk_entries)

    legacy_state = legacy_summary.state if legacy_summary is not None else None
    legacy_ready = legacy_state is ConnectionState.CONNECTED
    legacy_offline = legacy_state in {
        ConnectionState.DEGRADED,
        ConnectionState.UNAVAILABLE,
        ConnectionState.AUTH_REQUIRED,
        ConnectionState.DISABLED,
    }

    if sdk_ready or legacy_ready or extra_active:
        return ReadinessState.READY, "Connected and ready."
    if sdk_offline or legacy_offline or extra_offline or extra_unavailable:
        if legacy_state is ConnectionState.AUTH_REQUIRED:
            return ReadinessState.OFFLINE, "Connection requires authorization or consent."
        if legacy_state is ConnectionState.DISABLED:
            return ReadinessState.OFFLINE, "Connection is disabled."
        if legacy_state is ConnectionState.UNAVAILABLE:
            return ReadinessState.OFFLINE, "Connection status is currently unavailable."
        if extra_unavailable and not sdk_offline and not legacy_offline and not extra_offline:
            return ReadinessState.OFFLINE, "Connection status is currently unavailable."
        return ReadinessState.OFFLINE, "Connection needs reconnect."
    if legacy_state is ConnectionState.PREPARING:
        return ReadinessState.NEEDS_SETUP, "Connection setup in progress."
    return ReadinessState.NEEDS_SETUP, "Not connected yet."


async def _assess_github_activity_source(operator: AuthenticatedOperator) -> tuple[bool, bool, bool]:
    """Check owner's GitHubActivitySource (local gh CLI opt-in) without external calls.

    Returns ``(active, stopped, unavailable)``.
    """
    identity_id = getattr(operator, "operator_identity_id", None)
    if not isinstance(identity_id, str) or not identity_id.strip():
        return False, False, False
    try:
        async with get_session() as db:
            rows = (
                await db.execute(
                    select(GitHubActivitySource).where(
                        col(GitHubActivitySource.owner_identity_id) == identity_id
                    )
                )
            ).scalars().all()
    except (SQLAlchemyError, OSError, ValueError, RuntimeError):
        return False, False, True
    if any(row.state == "active" and row.revoked_at is None for row in rows):
        return True, False, False
    if any(row.state in {"stopped", "revoked"} or row.revoked_at is not None for row in rows):
        return False, True, False
    return False, False, False


async def _has_active_google_read_consent(
    operator: AuthenticatedOperator,
    *,
    connector_id: str,
    services: tuple[str, ...],
) -> bool | None:
    """Return True if an active unexpired read consent backs an active Google connection.

    Returns ``False`` when connected without consent, and ``None`` when no active
    GoogleServiceConnection exists for the owner.
    """
    now_raw = get_clock().now(timezone.utc)
    now_utc = (
        now_raw.astimezone(timezone.utc)
        if now_raw.tzinfo is not None
        else now_raw.replace(tzinfo=timezone.utc)
    )
    async with get_session() as db:
        conns = (
            await db.execute(
                select(GoogleServiceConnection).where(
                    col(GoogleServiceConnection.owner_principal_id) == operator.principal.principal_id,
                    col(GoogleServiceConnection.owner_session_id) == operator.session_id,
                    col(GoogleServiceConnection.service).in_(services),
                    col(GoogleServiceConnection.state) == "active",
                )
            )
        ).scalars().all()
        if not conns:
            return None
        revisions = {c.connection_id: int(c.revision) for c in conns}
        conn_ids = set(revisions.keys())
        if connector_id == "gmail":
            consents = (
                await db.execute(
                    select(MailReadConsent).where(
                        col(MailReadConsent.owner_principal_id) == operator.principal.principal_id,
                        col(MailReadConsent.owner_session_id) == operator.session_id,
                        col(MailReadConsent.connection_id).in_(conn_ids),
                        col(MailReadConsent.state) == "active",
                        col(MailReadConsent.source_read_allowed) == True,  # noqa: E712
                    )
                )
            ).scalars().all()
            return any(
                int(c.connection_revision) == revisions.get(c.connection_id)
                and c.expires_at is not None
                and (c.expires_at if c.expires_at.tzinfo is not None else c.expires_at.replace(tzinfo=timezone.utc)) > now_utc
                for c in consents
            )
        cal_consents = (
            await db.execute(
                select(CalendarReadConsent).where(
                    col(CalendarReadConsent.owner_principal_id) == operator.principal.principal_id,
                    col(CalendarReadConsent.owner_session_id) == operator.session_id,
                    col(CalendarReadConsent.connection_id).in_(conn_ids),
                    col(CalendarReadConsent.state) == "active",
                )
            )
        ).scalars().all()
        return any(
            int(c.connection_revision) == revisions.get(c.connection_id)
            and c.expires_at is not None
            and (c.expires_at if c.expires_at.tzinfo is not None else c.expires_at.replace(tzinfo=timezone.utc)) > now_utc
            for c in cal_consents
        )


async def _has_active_sdk_read_grant(
    operator: AuthenticatedOperator,
    *,
    connector_id: str,
    sdk_entries: list[dict[str, Any]],
) -> bool:
    read_caps = _CONNECTOR_READ_CAPABILITIES.get(connector_id, frozenset())
    if not read_caps:
        return False
    ready_revs = {
        str(entry.get("connection_id") or ""): int(entry.get("revision") or 0)
        for entry in sdk_entries
        if entry.get("state") == "ready" and entry.get("connection_id")
    }
    if not ready_revs:
        return False
    async with get_session() as db:
        grants = (
            await db.execute(
                select(ConnectorGrant).where(
                    col(ConnectorGrant.owner_principal_id) == operator.principal.principal_id,
                    col(ConnectorGrant.connector_id) == connector_id,
                    col(ConnectorGrant.connection_id).in_(set(ready_revs.keys())),
                    col(ConnectorGrant.capability_id).in_(read_caps),
                    col(ConnectorGrant.state) == "active",
                )
            )
        ).scalars().all()
    return any(int(g.connection_revision) == ready_revs.get(g.connection_id) for g in grants)


def _source_status_for_readiness(status: ReadinessState, detail: str) -> tuple[SourceReadinessStatus, str | None]:
    if status is ReadinessState.READY:
        return SourceReadinessStatus.READY, None
    lowered = detail.lower()
    if "consent" in lowered or "authorization" in lowered:
        return SourceReadinessStatus.CONSENT_REQUIRED, detail
    if "unavailable" in lowered:
        return SourceReadinessStatus.DEGRADED, detail
    if status is ReadinessState.OFFLINE:
        return SourceReadinessStatus.DISCONNECTED, detail
    if "configured" in lowered or "progress" in lowered:
        return SourceReadinessStatus.CONFIGURED, detail
    return SourceReadinessStatus.UNCONFIGURED, detail


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _assess_telegram_payload(payload: dict[str, Any]) -> tuple[ReadinessState, str]:
    pairing_state = str(payload.get("pairing_state") or "unpaired").strip().lower()
    if pairing_state == "awaiting_start":
        return ReadinessState.NEEDS_SETUP, "Bot configured; awaiting /start pairing."
    if pairing_state in {"paused", "expired", "revoked"}:
        return ReadinessState.OFFLINE, f"Telegram pairing is {pairing_state}."
    if not bool(payload.get("configured")) or pairing_state != "active":
        return ReadinessState.NEEDS_SETUP, "Not paired yet."

    if payload.get("revoked_at") is not None:
        return ReadinessState.OFFLINE, "Telegram pairing has been revoked."

    if not payload.get("chat_id"):
        return ReadinessState.NEEDS_SETUP, "Bot configured, but no operator chat is paired yet."

    raw_expires = payload.get("pairing_expires_at")
    if raw_expires is not None and (not isinstance(raw_expires, str) or raw_expires.strip()):
        expires_at = _parse_iso_utc(raw_expires)
        if expires_at is None:
            return ReadinessState.OFFLINE, "Telegram pairing expiry metadata is invalid."
        now_raw = get_clock().now(timezone.utc)
        now_utc = (
            now_raw.astimezone(timezone.utc)
            if now_raw.tzinfo is not None
            else now_raw.replace(tzinfo=timezone.utc)
        )
        if expires_at.astimezone(timezone.utc) <= now_utc:
            return ReadinessState.OFFLINE, "Telegram pairing has expired; re-pair to resume delivery."

    consent_map = payload.get("consent")
    transit = consent_map.get("telegram_transit") if isinstance(consent_map, dict) else None
    transit_configured = isinstance(transit, dict) and bool(transit.get("configured"))
    transit_state = str(transit.get("state") or "missing").strip().lower() if isinstance(transit, dict) else "missing"
    if not transit_configured:
        if transit_state == "expired":
            return ReadinessState.OFFLINE, "Telegram transit consent has expired."
        return ReadinessState.NEEDS_SETUP, "Telegram paired, but transit consent is not granted yet."

    return ReadinessState.READY, "Paired with active transit consent for daily summaries."


async def _assess_personal_connectors(operator: AuthenticatedOperator) -> list[ConnectorReadinessItem]:
    owner = ConnectorOwner(operator.principal.principal_id, operator.session_id)

    sdk_by_connector: dict[str, list[dict[str, Any]]] = {}
    sdk_failed = False
    try:
        connections = await ConnectionDirectory().list(owner)
        for conn in connections:
            cid = str(conn.get("connector_id") or "").strip()
            if cid:
                sdk_by_connector.setdefault(cid, []).append(conn)
    except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
        sdk_failed = True

    items: list[ConnectorReadinessItem] = []

    # 1. GitHub (legacy GitHubFollowthroughConnection + GitHubActivitySource + SDK)
    try:
        legacy_github = await _project_legacy_github(owner)
        gh_activity_active, gh_activity_stopped, gh_activity_unavailable = (
            await _assess_github_activity_source(operator)
        )
        gh_status, gh_detail = _combine_connector_status(
            sdk_entries=sdk_by_connector.get("github", []),
            legacy_summary=legacy_github,
            extra_active=gh_activity_active,
            extra_offline=gh_activity_stopped,
            extra_unavailable=gh_activity_unavailable or sdk_failed,
        )
        gh_source_status, gh_action_reason = _source_status_for_readiness(gh_status, gh_detail)
    except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
        gh_status, gh_detail = ReadinessState.OFFLINE, "GitHub status is currently unavailable."
        gh_source_status, gh_action_reason = SourceReadinessStatus.DEGRADED, gh_detail
    items.append(
        ConnectorReadinessItem(
            id="github",
            label="GitHub",
            status=gh_status,
            source_status=gh_source_status,
            detail=gh_detail,
            action_reason=gh_action_reason,
            target_section="connectors",
            focus_target="github",
        )
    )

    # 2. Gmail & Google Calendar (legacy GoogleServiceConnection + read consent + SDK)
    for connector_id, label, services in (
        ("gmail", "Gmail", _GMAIL_SERVICES),
        ("google_calendar", "Google Calendar", _GOOGLE_CALENDAR_SERVICES),
    ):
        try:
            legacy_google = await _project_legacy_google(
                owner,
                provider_id=connector_id,
                services=services,
            )
            status, detail = _combine_connector_status(
                sdk_entries=sdk_by_connector.get(connector_id, []),
                legacy_summary=legacy_google,
                extra_unavailable=sdk_failed,
            )
            if status is ReadinessState.READY:
                legacy_consented = False
                if legacy_google is not None and legacy_google.state is ConnectionState.CONNECTED:
                    consent_ok = await _has_active_google_read_consent(
                        operator,
                        connector_id=connector_id,
                        services=services,
                    )
                    legacy_consented = consent_ok is True
                sdk_consented = await _has_active_sdk_read_grant(
                    operator,
                    connector_id=connector_id,
                    sdk_entries=sdk_by_connector.get(connector_id, []),
                )
                if not (legacy_consented or sdk_consented):
                    status = ReadinessState.NEEDS_SETUP
                    detail = f"{label} is connected, but active read consent is required."
            c_source_status, c_action_reason = _source_status_for_readiness(status, detail)
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
            status, detail = ReadinessState.OFFLINE, f"{label} status is currently unavailable."
            c_source_status, c_action_reason = SourceReadinessStatus.DEGRADED, detail
        items.append(
            ConnectorReadinessItem(
                id=connector_id,
                label=label,
                status=status,
                source_status=c_source_status,
                detail=detail,
                action_reason=c_action_reason,
                target_section="connectors",
                focus_target=connector_id,
            )
        )

    # 3. Native Python SDK connectors (Slack & M365; honestly gated on OAuth client ID, enabled flag & grants)
    for connector_id, label, client_id_attr, enabled_attr in (
        ("slack", "Slack", "slack_oauth_client_id", "slack_connector_enabled"),
        ("m365", "Microsoft 365", "m365_oauth_client_id", "m365_connector_enabled"),
    ):
        sdk_entries = sdk_by_connector.get(connector_id, [])
        enabled = bool(getattr(settings, enabled_attr, False))
        client_id = str(getattr(settings, client_id_attr, "") or "").strip()
        if sdk_failed:
            c_status, c_detail = ReadinessState.OFFLINE, f"{label} status is currently unavailable."
            c_source_status, c_action_reason = SourceReadinessStatus.DEGRADED, c_detail
        elif not enabled:
            c_status, c_detail = ReadinessState.NEEDS_SETUP, f"{label} connector is disabled until enabled in settings."
            c_source_status, c_action_reason = SourceReadinessStatus.UNCONFIGURED, c_detail
        elif not client_id:
            c_status, c_detail = ReadinessState.NEEDS_SETUP, f"{label} OAuth client ID is not configured yet."
            c_source_status, c_action_reason = SourceReadinessStatus.UNCONFIGURED, c_detail
        else:
            c_status, c_detail = _combine_connector_status(
                sdk_entries=sdk_entries,
                legacy_summary=None,
            )
            if c_status is ReadinessState.READY and not await _has_active_sdk_read_grant(
                operator,
                connector_id=connector_id,
                sdk_entries=sdk_entries,
            ):
                c_status = ReadinessState.NEEDS_SETUP
                c_detail = f"{label} is connected, but an active read grant consent is required."
            c_source_status, c_action_reason = _source_status_for_readiness(c_status, c_detail)
        items.append(
            ConnectorReadinessItem(
                id=connector_id,
                label=label,
                status=c_status,
                source_status=c_source_status,
                detail=c_detail,
                action_reason=c_action_reason,
                target_section="connectors",
                focus_target=connector_id,
            )
        )

    # 4. Telegram transport readiness (pure DB read, zero external calls)
    try:
        tg_payload = await default_telegram_transport.status(
            owner_principal_id=operator.principal.principal_id,
            operator_session_id=operator.session_id,
        )
        tg_status, tg_detail = _assess_telegram_payload(tg_payload)
        tg_source_status, tg_action_reason = _source_status_for_readiness(tg_status, tg_detail)
    except TelegramTransportError:
        tg_status = ReadinessState.OFFLINE
        tg_detail = "Telegram pairing belongs to another session or is unavailable."
        tg_source_status, tg_action_reason = SourceReadinessStatus.DISCONNECTED, tg_detail
    except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
        tg_status = ReadinessState.OFFLINE
        tg_detail = "Telegram status is currently unavailable."
        tg_source_status, tg_action_reason = SourceReadinessStatus.DEGRADED, tg_detail

    items.append(
        ConnectorReadinessItem(
            id="telegram",
            label="Telegram",
            status=tg_status,
            source_status=tg_source_status,
            detail=tg_detail,
            action_reason=tg_action_reason,
            target_section="connectors",
            focus_target="telegram",
        )
    )
    return items


def _assess_daily_loop(*, dossier_schedule_grant_active: bool) -> ProactiveDailyLoopReadiness:
    try:
        engine = build_research_blueprint_engine(workspace_dir=settings.workspace_dir)
        instances = engine.list_instances()
        configured_count = len(instances)
        enabled_count = sum(1 for inst in instances if inst.enabled)

        scheduler = get_scheduler()
        dossier_scheduler_ready = (
            scheduler is not None and scheduler.get_job(RESEARCH_DOSSIER_DAILY_JOB_ID) is not None
        )
        morning_briefing_ready = (
            scheduler is not None and scheduler.get_job(DAILY_BRIEFING_JOB_ID) is not None
        )

        last_dossier_at: str | None = None
        last_dossier_date: str | None = None
        recent = list_persisted_dossiers(workspace_dir=settings.workspace_dir, limit=1)
        if recent:
            last_dossier_at = recent[0].generated_at
            last_dossier_date = recent[0].dossier_date
    except (BlueprintEngineError, ProactiveResearchError, OSError, ValueError, TypeError, ValidationError, RuntimeError):
        return ProactiveDailyLoopReadiness(
            status=ReadinessState.OFFLINE,
            source_status=SourceReadinessStatus.DEGRADED,
            configured_instance_count=0,
            enabled_instance_count=0,
            dossier_scheduler_ready=False,
            dossier_schedule_grant_active=dossier_schedule_grant_active,
            morning_briefing_scheduler_ready=False,
            last_dossier_at=None,
            last_dossier_date=None,
            detail="Proactive daily loop status is currently unavailable.",
            action_reason="Check blueprint store and scheduler health.",
        )

    if enabled_count > 0 and dossier_scheduler_ready and dossier_schedule_grant_active:
        status = ReadinessState.READY
        source_status = SourceReadinessStatus.READY
        detail = f"{enabled_count} enabled blueprint(s); daily dossier scheduler and owner grant active."
        action_reason = None
    elif enabled_count > 0 and dossier_scheduler_ready and not dossier_schedule_grant_active:
        status = ReadinessState.NEEDS_SETUP
        source_status = SourceReadinessStatus.CONSENT_REQUIRED
        detail = f"{enabled_count} enabled blueprint(s), but scheduled dossier opt-in grant is not active for this operator."
        action_reason = "Opt in to the daily dossier schedule grant to enable unattended runs."
    elif configured_count > 0 and enabled_count == 0:
        status = ReadinessState.OFFLINE
        source_status = SourceReadinessStatus.DISCONNECTED
        detail = f"{configured_count} blueprint(s) configured, all paused."
        action_reason = "Enable at least one research blueprint."
    elif enabled_count > 0 and not dossier_scheduler_ready:
        status = ReadinessState.OFFLINE
        source_status = SourceReadinessStatus.DISCONNECTED
        detail = f"{enabled_count} enabled blueprint(s), but daily scheduler job is not active."
        action_reason = "Start or verify the scheduler service."
    else:
        status = ReadinessState.NEEDS_SETUP
        source_status = SourceReadinessStatus.UNCONFIGURED
        detail = "No research blueprints configured yet; you can still run a dossier now."
        action_reason = "Configure at least one research blueprint."

    return ProactiveDailyLoopReadiness(
        status=status,
        source_status=source_status,
        configured_instance_count=configured_count,
        enabled_instance_count=enabled_count,
        dossier_scheduler_ready=dossier_scheduler_ready,
        dossier_schedule_grant_active=dossier_schedule_grant_active,
        morning_briefing_scheduler_ready=morning_briefing_ready,
        last_dossier_at=last_dossier_at,
        last_dossier_date=last_dossier_date,
        detail=detail,
        action_reason=action_reason,
    )


def _assess_sync_pillars(
    operator: AuthenticatedOperator,
    dossier_schedule_grant_active: bool = False,
) -> tuple[PairedEdgeNodesReadiness, BrowserCompanionPackReadiness, ProactiveDailyLoopReadiness]:
    """Run synchronous disk/YAML/registry assessments off the event loop, loading state once."""
    state_payload: dict[str, Any] | None = None
    try:
        loaded = load_extension_state_payload()
        if isinstance(loaded, dict):
            state_payload = loaded
    except (OSError, ValueError, TypeError, RuntimeError):
        state_payload = None

    runtime_snapshot: ExtensionRegistrySnapshot | None = None
    try:
        runtime_snapshot = ExtensionRegistry(
            manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
            skill_dirs=[],
            workflow_dirs=[],
            mcp_runtime=None,
        ).snapshot()
    except (OSError, ValueError, TypeError, ValidationError, RuntimeError):
        runtime_snapshot = None

    edge = _assess_paired_edge_nodes(operator)
    pack = _assess_browser_companion_pack(
        runtime_snapshot=runtime_snapshot,
        state_payload=state_payload,
        browser_relay_ready=edge.browser_relay_ready,
    )
    daily_loop = _assess_daily_loop(dossier_schedule_grant_active=dossier_schedule_grant_active)
    return edge, pack, daily_loop


def _compute_overall_status(
    *,
    edge: PairedEdgeNodesReadiness,
    pack: BrowserCompanionPackReadiness,
    connectors: list[ConnectorReadinessItem],
    daily_loop: ProactiveDailyLoopReadiness,
) -> ReadinessState:
    any_connector_ready = any(item.status is ReadinessState.READY for item in connectors)
    if daily_loop.status is ReadinessState.READY and any_connector_ready:
        return ReadinessState.READY
    pillar_states = (daily_loop.status, edge.status, pack.status)
    if (
        ReadinessState.OFFLINE in pillar_states
        and ReadinessState.NEEDS_SETUP not in pillar_states
    ):
        return ReadinessState.OFFLINE
    return ReadinessState.NEEDS_SETUP


@router.get("/proactive-research/readiness", response_model=ProactiveResearchReadinessResponse)
async def get_proactive_research_readiness(
    request: Request,
    response: Response,
) -> ProactiveResearchReadinessResponse:
    """Return honest, read-only Live Agency & Proactive Research readiness status."""
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"

    now = get_clock().now(timezone.utc)
    active_grant = await resolve_active_dossier_schedule_grant(
        now,
        owner_principal_id=operator.principal.principal_id,
    )
    edge, pack, daily_loop = await run_in_tracked_thread(
        _assess_sync_pillars,
        operator,
        active_grant is not None,
        name="proactive-research-readiness",
    )
    connectors = await _assess_personal_connectors(operator)
    overall = _compute_overall_status(
        edge=edge,
        pack=pack,
        connectors=connectors,
        daily_loop=daily_loop,
    )
    return ProactiveResearchReadinessResponse(
        overall_status=overall,
        paired_edge_nodes=edge,
        browser_companion_pack=pack,
        connectors=connectors,
        daily_loop=daily_loop,
    )


def _grant_response_for_owner(
    owner_principal_id: str,
    grant: Any | None,
    *,
    revoked: bool = False,
) -> DossierScheduleGrantResponse:
    if grant is None:
        return DossierScheduleGrantResponse(
            active=False,
            owner_principal_id=owner_principal_id,
            revoked=revoked,
        )
    return DossierScheduleGrantResponse(
        active=True,
        owner_principal_id=grant.owner_principal_id,
        operator_session_id=grant.operator_session_id,
        granted_at=grant.granted_at.isoformat(),
        expires_at=grant.expires_at.isoformat() if grant.expires_at is not None else None,
        allowed_connectors=sorted(grant.allowed_connectors),
        revoked=False,
    )


@router.get("/proactive-research/dossier-schedule-grant", response_model=DossierScheduleGrantResponse)
async def get_dossier_schedule_grant_status(
    request: Request,
    response: Response,
) -> DossierScheduleGrantResponse:
    """Inspect only the authenticated operator's scheduled dossier opt-in grant."""
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    now = get_clock().now(timezone.utc)
    grant = await resolve_active_dossier_schedule_grant(
        now,
        owner_principal_id=operator.principal.principal_id,
    )
    return _grant_response_for_owner(operator.principal.principal_id, grant)


@router.post("/proactive-research/dossier-schedule-grant", response_model=DossierScheduleGrantResponse)
async def opt_in_dossier_schedule_grant(
    req: DossierScheduleGrantRequest,
    request: Request,
    response: Response,
) -> DossierScheduleGrantResponse:
    """Opt the authenticated operator into per-owner scheduled daily dossier runs."""
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    now = get_clock().now(timezone.utc)

    if req.expires_at is not None:
        if req.expires_at.tzinfo is None:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_expires_at", "message": "expires_at must include a timezone offset."},
            )
        if req.expires_at.astimezone(timezone.utc) <= now:
            raise HTTPException(
                status_code=422,
                detail={"code": "expires_at_in_past", "message": "expires_at must be in the future."},
            )

    allowed_connectors: frozenset[str] | None = None
    if req.allowed_connectors is not None:
        normalized = frozenset(c.strip().lower() for c in req.allowed_connectors if c.strip())
        if not normalized:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_connectors", "message": "allowed_connectors must not be empty."},
            )
        if len(normalized) > len(ALLOWED_DOSSIER_CONNECTORS):
            raise HTTPException(
                status_code=422,
                detail={"code": "too_many_connectors", "message": "Too many unique connectors requested."},
            )
        unknown = sorted(normalized - ALLOWED_DOSSIER_CONNECTORS)
        if unknown:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "unsupported_connectors",
                    "message": f"Unsupported connector(s): {', '.join(unknown)}.",
                },
            )
        allowed_connectors = normalized

    grant = register_dossier_schedule_grant(
        owner_principal_id=operator.principal.principal_id,
        operator_session_id=operator.session_id,
        expires_at=req.expires_at.astimezone(timezone.utc) if req.expires_at is not None else None,
        allowed_connectors=allowed_connectors,
    )
    await audit_repository.log_event(
        event_type="dossier_schedule_grant_registered",
        actor="operator",
        session_id=operator.session_id,
        tool_name="dossier_schedule_grant",
        risk_level="low",
        summary="Operator opted into daily scheduled research dossier runs.",
        details={
            "owner_principal_id": grant.owner_principal_id,
            "allowed_connectors": sorted(grant.allowed_connectors),
            "expires_at": grant.expires_at.isoformat() if grant.expires_at is not None else None,
        },
    )
    return _grant_response_for_owner(operator.principal.principal_id, grant)


@router.delete("/proactive-research/dossier-schedule-grant", response_model=DossierScheduleGrantResponse)
async def revoke_operator_dossier_schedule_grant(
    request: Request,
    response: Response,
) -> DossierScheduleGrantResponse:
    """Revoke only the authenticated operator's scheduled dossier opt-in grant."""
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    revoked = revoke_dossier_schedule_grant(operator.principal.principal_id)
    await audit_repository.log_event(
        event_type="dossier_schedule_grant_revoked",
        actor="operator",
        session_id=operator.session_id,
        tool_name="dossier_schedule_grant",
        risk_level="low",
        summary="Operator revoked daily scheduled research dossier grant.",
        details={
            "owner_principal_id": operator.principal.principal_id,
            "revoked": revoked,
        },
    )
    return _grant_response_for_owner(operator.principal.principal_id, None, revoked=revoked)


async def _resolve_operator_identity_id(operator: AuthenticatedOperator) -> str | None:
    identity_id = getattr(operator, "operator_identity_id", None)
    if isinstance(identity_id, str) and identity_id.strip():
        return identity_id.strip()
    try:
        async with get_session() as db:
            sess = await db.get(OperatorSession, operator.session_id)
            if sess is not None and sess.principal_id == operator.principal.principal_id and sess.operator_identity_id:
                return str(sess.operator_identity_id)
    except (SQLAlchemyError, OSError, RuntimeError, ValueError):
        return None
    return None


@router.get("/proactive-research/morning-brief", response_model=MorningBrief)
async def get_morning_sovereign_brief(
    request: Request,
    response: Response,
    brief_date: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
    lookback_hours: int = Query(default=24, ge=1, le=168),
    limit_per_section: int = Query(default=10, ge=1, le=50),
) -> MorningBrief:
    """Return a deterministic zero-inference Morning Sovereign Brief for the operator."""
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    owner_identity_id = await _resolve_operator_identity_id(operator)
    try:
        return await generate_morning_sovereign_brief(
            principal=operator.principal,
            owner_identity_id=owner_identity_id,
            workspace_dir=settings.workspace_dir,
            brief_date=brief_date,
            lookback_hours=lookback_hours,
            limit_per_section=limit_per_section,
            allow_model_inference=False,
            synthesis_consent_granted=False,
            synthesizer=None,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_morning_brief_request", "message": str(exc)},
        ) from exc


@router.post("/proactive-research/morning-brief", response_model=MorningBrief)
async def generate_morning_sovereign_brief_endpoint(
    req: MorningBriefRequest,
    request: Request,
    response: Response,
) -> MorningBrief:
    """Generate a Morning Sovereign Brief (deterministic zero-inference by default)."""
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    owner_identity_id = await _resolve_operator_identity_id(operator)
    try:
        return await generate_morning_sovereign_brief(
            principal=operator.principal,
            owner_identity_id=owner_identity_id,
            workspace_dir=settings.workspace_dir,
            brief_date=req.brief_date,
            lookback_hours=req.lookback_hours,
            limit_per_section=req.limit_per_section,
            allow_model_inference=req.allow_model_inference,
            synthesis_consent_granted=req.synthesis_consent_granted,
            synthesizer=None,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_morning_brief_request", "message": str(exc)},
        ) from exc


__all__ = [
    "BROWSER_COMPANION_CONNECTOR_REF",
    "BROWSER_COMPANION_FOCUS_TARGET",
    "BROWSER_COMPANION_PACK_DISPLAY_NAME",
    "BROWSER_COMPANION_PACK_ID",
    "BrowserCompanionPackReadiness",
    "ConnectorReadinessItem",
    "DAILY_BRIEFING_JOB_ID",
    "DossierScheduleGrantRequest",
    "DossierScheduleGrantResponse",
    "MorningBriefRequest",
    "PairedEdgeNodesReadiness",
    "ProactiveDailyLoopReadiness",
    "ProactiveResearchReadinessResponse",
    "RESEARCH_DOSSIER_DAILY_JOB_ID",
    "ReadinessState",
    "SourceReadinessStatus",
    "generate_morning_sovereign_brief_endpoint",
    "get_dossier_schedule_grant_status",
    "get_morning_sovereign_brief",
    "get_proactive_research_readiness",
    "opt_in_dossier_schedule_grant",
    "revoke_operator_dossier_schedule_grant",
    "router",
]

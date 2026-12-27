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

from fastapi import APIRouter, Request, Response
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
from src.auth.service import AuthenticatedOperator
from src.connectors.connections import ConnectionDirectory
from src.connectors.store import ConnectorOwner
from src.db.engine import get_session
from src.db.models import GitHubActivitySource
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
from src.utils.background import run_in_tracked_thread
from src.utils.clock import get_clock
from src.workflows.blueprint_engine import BlueprintEngineError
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


class ReadinessState(str, Enum):
    READY = "ready"
    NEEDS_SETUP = "needs_setup"
    OFFLINE = "offline"


class PairedEdgeNodesReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ReadinessState
    paired_node_count: int = Field(ge=0)
    online_node_count: int = Field(ge=0)
    browser_relay_ready: bool
    detail: str
    target_section: str = "devices"
    focus_target: str | None = None


class BrowserCompanionPackReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pack_id: str = BROWSER_COMPANION_PACK_ID
    display_name: str = BROWSER_COMPANION_PACK_DISPLAY_NAME
    status: ReadinessState
    catalog_available: bool
    installed: bool
    enabled: bool
    detail: str
    target_section: str = "extensions"
    focus_target: str = BROWSER_COMPANION_FOCUS_TARGET


class ConnectorReadinessItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    status: ReadinessState
    detail: str
    target_section: str = "connectors"
    focus_target: str | None = None


class ProactiveDailyLoopReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ReadinessState
    configured_instance_count: int = Field(ge=0)
    enabled_instance_count: int = Field(ge=0)
    dossier_scheduler_ready: bool
    morning_briefing_scheduler_ready: bool
    last_dossier_at: str | None = None
    last_dossier_date: str | None = None
    detail: str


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
            paired_node_count=0,
            online_node_count=0,
            browser_relay_ready=False,
            detail="Edge node status is currently unavailable.",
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
            paired_node_count=0,
            online_node_count=0,
            browser_relay_ready=False,
            detail="No paired Mac or desktop edge node yet.",
        )
    if online_count == 0:
        return PairedEdgeNodesReadiness(
            status=ReadinessState.OFFLINE,
            paired_node_count=paired_count,
            online_node_count=0,
            browser_relay_ready=False,
            detail=f"{paired_count} paired edge node(s), none currently online.",
        )
    if browser_relay_ready:
        return PairedEdgeNodesReadiness(
            status=ReadinessState.READY,
            paired_node_count=paired_count,
            online_node_count=online_count,
            browser_relay_ready=True,
            detail=f"{online_count} online edge node(s) with browser/MCP relay ready.",
        )
    return PairedEdgeNodesReadiness(
        status=ReadinessState.NEEDS_SETUP,
        paired_node_count=paired_count,
        online_node_count=online_count,
        browser_relay_ready=False,
        detail=f"{online_count} online edge node(s), but browser/MCP relay is not advertised yet.",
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
                catalog_available=catalog_available,
                installed=False,
                enabled=False,
                detail="Browser Companion Pack status is currently unavailable.",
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
            detail = "Installed, enabled, and online browser relay is ready."
        elif installed and enabled:
            status = ReadinessState.NEEDS_SETUP
            detail = "Installed and enabled, awaiting an online edge node browser relay."
        elif installed:
            status = ReadinessState.NEEDS_SETUP
            detail = "Installed in workspace; browser companion connector is currently disabled."
        elif catalog_available:
            status = ReadinessState.NEEDS_SETUP
            detail = "Available in catalog; install from Extensions to configure browser relay."
        else:
            status = ReadinessState.NEEDS_SETUP
            detail = "Browser Companion Pack is not installed yet."

        return BrowserCompanionPackReadiness(
            status=status,
            catalog_available=catalog_available,
            installed=installed,
            enabled=enabled,
            detail=detail,
        )
    except (OSError, ValueError, TypeError, KeyError, ValidationError, RuntimeError):
        return BrowserCompanionPackReadiness(
            status=ReadinessState.OFFLINE,
            catalog_available=False,
            installed=False,
            enabled=False,
            detail="Browser Companion Pack status is currently unavailable.",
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
    if any(row.state == "active" for row in rows):
        return True, False, False
    if any(row.state == "stopped" for row in rows):
        return False, True, False
    return False, False, False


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
    except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
        gh_status, gh_detail = ReadinessState.OFFLINE, "GitHub status is currently unavailable."
    items.append(
        ConnectorReadinessItem(
            id="github",
            label="GitHub",
            status=gh_status,
            detail=gh_detail,
            target_section="connectors",
            focus_target="github",
        )
    )

    # 2. Gmail & Google Calendar (legacy GoogleServiceConnection + SDK)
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
        except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
            status, detail = ReadinessState.OFFLINE, f"{label} status is currently unavailable."
        items.append(
            ConnectorReadinessItem(
                id=connector_id,
                label=label,
                status=status,
                detail=detail,
                target_section="connectors",
                focus_target=connector_id,
            )
        )

    # 3. Native Python SDK connectors (Slack & M365; honestly gated on OAuth client ID & enabled flag)
    for connector_id, label, client_id_attr, enabled_attr in (
        ("slack", "Slack", "slack_oauth_client_id", "slack_connector_enabled"),
        ("m365", "Microsoft 365", "m365_oauth_client_id", "m365_connector_enabled"),
    ):
        sdk_entries = sdk_by_connector.get(connector_id, [])
        enabled = bool(getattr(settings, enabled_attr, False))
        client_id = str(getattr(settings, client_id_attr, "") or "").strip()
        if sdk_failed:
            c_status, c_detail = ReadinessState.OFFLINE, f"{label} status is currently unavailable."
        elif not enabled:
            c_status, c_detail = ReadinessState.NEEDS_SETUP, f"{label} connector is disabled until enabled in settings."
        elif not client_id:
            c_status, c_detail = ReadinessState.NEEDS_SETUP, f"{label} OAuth client ID is not configured yet."
        else:
            c_status, c_detail = _combine_connector_status(
                sdk_entries=sdk_entries,
                legacy_summary=None,
            )
        items.append(
            ConnectorReadinessItem(
                id=connector_id,
                label=label,
                status=c_status,
                detail=c_detail,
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
    except TelegramTransportError:
        tg_status = ReadinessState.OFFLINE
        tg_detail = "Telegram pairing belongs to another session or is unavailable."
    except (SQLAlchemyError, OSError, ValueError, TypeError, RuntimeError):
        tg_status = ReadinessState.OFFLINE
        tg_detail = "Telegram status is currently unavailable."

    items.append(
        ConnectorReadinessItem(
            id="telegram",
            label="Telegram",
            status=tg_status,
            detail=tg_detail,
            target_section="connectors",
            focus_target="telegram",
        )
    )
    return items


def _assess_daily_loop() -> ProactiveDailyLoopReadiness:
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
            configured_instance_count=0,
            enabled_instance_count=0,
            dossier_scheduler_ready=False,
            morning_briefing_scheduler_ready=False,
            last_dossier_at=None,
            last_dossier_date=None,
            detail="Proactive daily loop status is currently unavailable.",
        )

    if enabled_count > 0 and dossier_scheduler_ready:
        status = ReadinessState.READY
        detail = f"{enabled_count} enabled blueprint(s); daily dossier scheduler active."
    elif configured_count > 0 and enabled_count == 0:
        status = ReadinessState.OFFLINE
        detail = f"{configured_count} blueprint(s) configured, all paused."
    elif enabled_count > 0 and not dossier_scheduler_ready:
        status = ReadinessState.OFFLINE
        detail = f"{enabled_count} enabled blueprint(s), but daily scheduler job is not active."
    else:
        status = ReadinessState.NEEDS_SETUP
        detail = "No research blueprints configured yet; you can still run a dossier now."

    return ProactiveDailyLoopReadiness(
        status=status,
        configured_instance_count=configured_count,
        enabled_instance_count=enabled_count,
        dossier_scheduler_ready=dossier_scheduler_ready,
        morning_briefing_scheduler_ready=morning_briefing_ready,
        last_dossier_at=last_dossier_at,
        last_dossier_date=last_dossier_date,
        detail=detail,
    )


def _assess_sync_pillars(
    operator: AuthenticatedOperator,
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
    daily_loop = _assess_daily_loop()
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

    edge, pack, daily_loop = await run_in_tracked_thread(
        _assess_sync_pillars,
        operator,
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


__all__ = [
    "BROWSER_COMPANION_CONNECTOR_REF",
    "BROWSER_COMPANION_FOCUS_TARGET",
    "BROWSER_COMPANION_PACK_DISPLAY_NAME",
    "BROWSER_COMPANION_PACK_ID",
    "BrowserCompanionPackReadiness",
    "ConnectorReadinessItem",
    "DAILY_BRIEFING_JOB_ID",
    "PairedEdgeNodesReadiness",
    "ProactiveDailyLoopReadiness",
    "ProactiveResearchReadinessResponse",
    "RESEARCH_DOSSIER_DAILY_JOB_ID",
    "ReadinessState",
    "get_proactive_research_readiness",
    "router",
]

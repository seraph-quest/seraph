"""Operator-authenticated read-only readiness endpoint for Live Agency & Proactive Research (#1786).

Aggregates honest live state from existing backend owners without duplicating state,
making zero LLM calls, zero external network calls, and using zero ambient credentials.
"""

from __future__ import annotations

from enum import Enum
import os
from typing import Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.api.capabilities import _require_authenticated_capability_operator
from src.api.catalog import _CATALOG_EXTENSION_ROOT
from src.auth.service import AuthenticatedOperator
from src.connectors.connections import ConnectionDirectory
from src.connectors.store import ConnectorOwner
from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
from src.extensions.state import extension_state_entry, load_extension_state_payload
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
from src.workflows.blueprint_engine import BlueprintEngineError
from src.workflows.proactive_research import (
    ProactiveResearchError,
    build_research_blueprint_engine,
    list_persisted_dossiers,
)

router = APIRouter()

BROWSER_COMPANION_PACK_ID = "seraph.browser-companion-pack"
BROWSER_COMPANION_PACK_DISPLAY_NAME = "Browser Companion Pack (dsh-browser-agent)"
BROWSER_COMPANION_FOCUS_TARGET = f"pack:{BROWSER_COMPANION_PACK_ID}"
RESEARCH_DOSSIER_DAILY_JOB_ID = "research_dossier_daily"
DAILY_BRIEFING_JOB_ID = "daily_briefing"

_PERSONAL_CONNECTORS: tuple[tuple[str, str], ...] = (
    ("github", "GitHub"),
    ("gmail", "Gmail"),
    ("google_calendar", "Google Calendar"),
)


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
    snapshot = build_device_mesh(operator)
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


def _assess_browser_companion_pack() -> BrowserCompanionPackReadiness:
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

    runtime_snapshot = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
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
    if installed:
        state_payload = load_extension_state_payload()
        state_entry = extension_state_entry(state_payload, BROWSER_COMPANION_PACK_ID)
        enabled = bool(state_entry.get("enabled", True)) if isinstance(state_entry, dict) else True

    if installed and enabled:
        status = ReadinessState.READY
        detail = "Installed and enabled in workspace."
    elif installed and not enabled:
        status = ReadinessState.OFFLINE
        detail = "Installed in workspace but currently disabled."
    elif catalog_available:
        status = ReadinessState.NEEDS_SETUP
        detail = "Available in catalog; install from Extensions to enable browser relay."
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


async def _assess_personal_connectors(operator: AuthenticatedOperator) -> list[ConnectorReadinessItem]:
    owner = ConnectorOwner(operator.principal.principal_id, operator.session_id)
    connections = await ConnectionDirectory().list(owner)
    by_connector: dict[str, list[dict[str, Any]]] = {}
    for conn in connections:
        cid = str(conn.get("connector_id") or "").strip()
        if cid:
            by_connector.setdefault(cid, []).append(conn)

    items: list[ConnectorReadinessItem] = []
    for connector_id, label in _PERSONAL_CONNECTORS:
        entries = by_connector.get(connector_id, [])
        if any(entry.get("state") == "ready" for entry in entries):
            status = ReadinessState.READY
            detail = "Connected and ready."
        elif any(entry.get("state") == "needs_reconnect" for entry in entries):
            status = ReadinessState.OFFLINE
            detail = "Connection needs reconnect."
        else:
            status = ReadinessState.NEEDS_SETUP
            detail = "Not connected yet."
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

    # Telegram transport readiness (pure DB read, zero external calls)
    tg_status = ReadinessState.NEEDS_SETUP
    tg_detail = "Not paired yet."
    try:
        tg_payload = await default_telegram_transport.status(
            owner_principal_id=operator.principal.principal_id,
            operator_session_id=operator.session_id,
        )
        pairing_state = str(tg_payload.get("pairing_state") or "unpaired").strip().lower()
        if bool(tg_payload.get("configured")):
            tg_status = ReadinessState.READY
            tg_detail = "Paired and active for daily summaries."
        elif pairing_state == "awaiting_start":
            tg_status = ReadinessState.NEEDS_SETUP
            tg_detail = "Bot configured; awaiting /start pairing."
        elif pairing_state in {"paused", "expired", "revoked"}:
            tg_status = ReadinessState.OFFLINE
            tg_detail = f"Telegram pairing is {pairing_state}."
    except TelegramTransportError:
        tg_status = ReadinessState.OFFLINE
        tg_detail = "Telegram pairing belongs to another session or is unavailable."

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
    configured_count = 0
    enabled_count = 0
    try:
        engine = build_research_blueprint_engine(workspace_dir=settings.workspace_dir)
        instances = engine.list_instances()
        configured_count = len(instances)
        enabled_count = sum(1 for inst in instances if inst.enabled)
    except BlueprintEngineError:
        configured_count = 0
        enabled_count = 0

    scheduler = get_scheduler()
    dossier_scheduler_ready = (
        scheduler is not None and scheduler.get_job(RESEARCH_DOSSIER_DAILY_JOB_ID) is not None
    )
    morning_briefing_ready = (
        scheduler is not None and scheduler.get_job(DAILY_BRIEFING_JOB_ID) is not None
    )

    last_dossier_at: str | None = None
    last_dossier_date: str | None = None
    try:
        recent = list_persisted_dossiers(workspace_dir=settings.workspace_dir, limit=1)
        if recent:
            last_dossier_at = recent[0].generated_at
            last_dossier_date = recent[0].dossier_date
    except ProactiveResearchError:
        last_dossier_at = None
        last_dossier_date = None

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


def _compute_overall_status(
    *,
    edge: PairedEdgeNodesReadiness,
    pack: BrowserCompanionPackReadiness,
    connectors: list[ConnectorReadinessItem],
    daily_loop: ProactiveDailyLoopReadiness,
) -> ReadinessState:
    any_connector_ready = any(item.status is ReadinessState.READY for item in connectors)
    if (
        edge.status is ReadinessState.READY
        and pack.status is ReadinessState.READY
        and daily_loop.status is ReadinessState.READY
        and any_connector_ready
    ):
        return ReadinessState.READY
    pillar_states = (edge.status, pack.status, daily_loop.status)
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

    edge = _assess_paired_edge_nodes(operator)
    pack = _assess_browser_companion_pack()
    connectors = await _assess_personal_connectors(operator)
    daily_loop = _assess_daily_loop()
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

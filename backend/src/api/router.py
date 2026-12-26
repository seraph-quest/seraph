from fastapi import APIRouter

from src.api.activity import router as activity_router
from src.api.auth import router as auth_router
from src.api.audit import router as audit_router
from src.api.approvals import router as approvals_router
from src.api.automation import router as automation_router
from src.api.blueprints import router as blueprints_router
from src.api.browser import router as browser_router
from src.api.calendar import router as calendar_router
from src.api.mail import router as mail_router
from src.api.connections import router as connections_router
from src.api.connectors import router as connectors_router
from src.api.canvas import router as canvas_router
from src.api.catalog import router as catalog_router
from src.api.capabilities import router as capabilities_router
from src.api.capability_packs import router as capability_packs_router
from src.api.chat import router as chat_router
from src.api.coach import router as coach_router
from src.api.desktop_control import router as desktop_control_router
from src.api.extensions import router as extensions_router
from src.api.evolution import router as evolution_router
from src.api.goals import router as goals_router
from src.api.guardian_inbox import router as guardian_inbox_router
from src.api.local_drafts import router as local_drafts_router
from src.api.local_model_pack import router as local_model_pack_router
from src.api.mcp import router as mcp_router
from src.api.memory import router as memory_router
from src.api.moltbook import router as moltbook_router
from src.api.forgejo import router as forgejo_router
from src.api.task_evidence import router as task_evidence_router
from src.api.documents import router as documents_router
from src.api.model_fabric_settings import router as model_fabric_settings_router
from src.api.nodes import router as nodes_router
from src.api.operator import router as operator_router
from src.api.proactive_research import router as proactive_research_router
from src.api.profile import router as profile_router
from src.api.reports import router as reports_router
from src.api.sessions import router as sessions_router
from src.api.selected_context import router as selected_context_router
from src.api.observer import router as observer_router
from src.api.settings import router as settings_router
from src.api.signals import router as signals_router
from src.api.skills import router as skills_router
from src.api.teams import router as teams_router
from src.api.tools import router as tools_router
from src.api.voice import router as voice_router, ws_router as voice_ws_router
from src.api.telegram import router as telegram_router
from src.api.vault import router as vault_router
from src.api.work_board import router as work_board_router
from src.api.workflows import router as workflows_router
from src.api.ws import router as ws_router
from src.api.runtime_composition import router as runtime_composition_router

api_router = APIRouter()

api_router.include_router(auth_router, prefix="/api/auth", tags=["auth"])

api_router.include_router(activity_router, prefix="/api", tags=["activity"])
api_router.include_router(audit_router, prefix="/api", tags=["audit"])
api_router.include_router(approvals_router, prefix="/api", tags=["approvals"])
api_router.include_router(automation_router, prefix="/api", tags=["automation"])
api_router.include_router(blueprints_router, prefix="/api", tags=["blueprints"])
api_router.include_router(browser_router, prefix="/api", tags=["browser"])
api_router.include_router(calendar_router, prefix="/api", tags=["calendar"])
api_router.include_router(mail_router, prefix="/api", tags=["mail"])
api_router.include_router(connections_router, prefix="/api", tags=["connections"])
api_router.include_router(connectors_router, prefix="/api", tags=["connectors"])
api_router.include_router(canvas_router, prefix="/api", tags=["canvas"])
api_router.include_router(catalog_router, prefix="/api", tags=["catalog"])
api_router.include_router(capabilities_router, prefix="/api", tags=["capabilities"])
api_router.include_router(capability_packs_router, prefix="/api", tags=["capability-packs"])
api_router.include_router(chat_router, prefix="/api", tags=["chat"])
api_router.include_router(coach_router, prefix="/api", tags=["coach"])
api_router.include_router(desktop_control_router, prefix="/api", tags=["desktop-control"])
api_router.include_router(extensions_router, prefix="/api", tags=["extensions"])
api_router.include_router(evolution_router, prefix="/api", tags=["evolution"])
api_router.include_router(sessions_router, prefix="/api", tags=["sessions"])
api_router.include_router(selected_context_router, prefix="/api", tags=["selected-context"])
api_router.include_router(goals_router, prefix="/api", tags=["goals"])
api_router.include_router(guardian_inbox_router, prefix="/api", tags=["guardian-inbox"])
api_router.include_router(local_drafts_router, prefix="/api", tags=["drafts"])
api_router.include_router(profile_router, prefix="/api", tags=["profile"])
api_router.include_router(reports_router, prefix="/api", tags=["reports"])
api_router.include_router(tools_router, prefix="/api", tags=["tools"])
api_router.include_router(voice_router, prefix="/api", tags=["voice"])
api_router.include_router(telegram_router, prefix="/api", tags=["telegram"])
api_router.include_router(mcp_router, prefix="/api", tags=["mcp"])
api_router.include_router(memory_router, prefix="/api", tags=["memory"])
api_router.include_router(moltbook_router, prefix="/api", tags=["moltbook"])
api_router.include_router(forgejo_router, prefix="/api", tags=["forgejo"])
api_router.include_router(task_evidence_router, prefix="/api", tags=["task-evidence"])
api_router.include_router(documents_router, prefix="/api", tags=["documents"])
api_router.include_router(model_fabric_settings_router, prefix="/api", tags=["settings"])
api_router.include_router(local_model_pack_router, prefix="/api", tags=["model-fabric"])
api_router.include_router(nodes_router, prefix="/api", tags=["nodes"])
api_router.include_router(operator_router, prefix="/api", tags=["operator"])
api_router.include_router(proactive_research_router, prefix="/api", tags=["proactive-research"])
api_router.include_router(skills_router, prefix="/api", tags=["skills"])
api_router.include_router(teams_router, prefix="/api", tags=["teams"])
api_router.include_router(workflows_router, prefix="/api", tags=["workflows"])
api_router.include_router(observer_router, prefix="/api", tags=["observer"])
api_router.include_router(settings_router, prefix="/api", tags=["settings"])
api_router.include_router(signals_router, prefix="/api", tags=["signals"])
api_router.include_router(vault_router, prefix="/api", tags=["vault"])
api_router.include_router(work_board_router, prefix="/api", tags=["work-board"])
api_router.include_router(ws_router, prefix="/ws", tags=["websocket"])
api_router.include_router(voice_ws_router, prefix="/ws", tags=["voice"])
api_router.include_router(runtime_composition_router, prefix="/api", tags=["runtime"])

"""Specialist agent factories for recursive delegation architecture.

When delegation mode is enabled, the root orchestrator delegates to domain-specific
specialist agents rather than calling tools directly. Each specialist has a focused
tool set and tuned temperature for its domain.

Tier 1 (built-in): memory_keeper, vault_keeper, goal_planner, web_researcher,
file_worker
Tier 2 (dynamic): one specialist per connected MCP server
"""

import re
from typing import Any

from config.settings import settings
from src.agent.tool_calling_agent import ToolCallingAgent
from src.llm_runtime import FallbackLiteLLMModel as LiteLLMModel, build_model_kwargs
from src.native_tools.loader import discover_tools
from src.skills.manager import skill_manager
from src.tools.approval import wrap_tools_for_approval, wrap_tools_with_forced_approval
from src.tools.audit import wrap_tools_for_audit
from src.tools.mcp_manager import mcp_manager
from src.tools.policy import filter_tools, get_current_mcp_policy_mode, get_current_tool_policy_mode
from src.tools.secret_ref_tools import wrap_tools_for_secret_refs
from src.workflows.manager import workflow_manager

# --- Tool → domain mapping ---

TOOL_DOMAINS: dict[str, str] = {
    "view_soul": "memory",
    "update_soul": "memory",
    "store_secret": "vault",
    "get_secret": "vault",
    "get_secret_ref": "vault",
    "list_secrets": "vault",
    "delete_secret": "vault",
    "create_goal": "goals",
    "update_goal": "goals",
    "get_goals": "goals",
    "get_goal_progress": "goals",
    "web_search": "research",
    "browse_webpage": "research",
    "browser_session": "research",
    "read_file": "files",
    "write_file": "files",
    "preview_workspace_patch": "files",
    "apply_workspace_patch": "files",
    "fill_template": "files",
    "execute_code": "files",
}

# Reverse index: domain → list of tool names
DOMAIN_TOOLS: dict[str, list[str]] = {}
for _tool, _domain in TOOL_DOMAINS.items():
    DOMAIN_TOOLS.setdefault(_domain, []).append(_tool)


def durable_specialist_tools(role, descriptors, allowed_tool_ids):
    """Intersect a fixed specialist role with the original registered grant.

    This selects data contracts only. It does not construct smolagents models,
    add tools, or confer permission to execute a selected descriptor.
    """
    from src.work_board.repository import BoardError
    domains = {"research": {"web_search", "browse_webpage"},
        "files": {"read_file", "write_file", "document_prepare"},
        "engineering": {"read_file", "write_file"}}
    selected = [item for item in descriptors if item.tool_id in allowed_tool_ids]
    accepted = (all(item.tool_id.startswith("mcp:") for item in selected)
        if role == "connected_work" else all(item.tool_id in domains.get(role, set()) for item in selected))
    if (not accepted or len(selected) != len(allowed_tool_ids)
        or any(item.tool_id == "delegate_task" for item in selected)):
        raise BoardError("specialist_role_scope_denied", "Tools exceed the fixed specialist role", status_code=409)
    return selected

# --- Specialist configurations ---

SPECIALIST_CONFIGS: dict[str, dict] = {
    "memory_keeper": {
        "domain": "memory",
        "description": (
            "Manages the user's identity record. Can view and update "
            "the guardian record sections (identity, values, priorities, preferences)."
        ),
        "temperature": 0.5,
        "max_steps": 3,
    },
    "vault_keeper": {
        "domain": "vault",
        "description": (
            "Handles privileged secret and credential operations. Use for storing, "
            "listing, deleting, or issuing opaque references for vault-managed secrets."
        ),
        "temperature": 0.2,
        "max_steps": 3,
    },
    "goal_planner": {
        "domain": "goals",
        "description": (
            "Manages the user's goals and priorities. Can create, update, list goals "
            "and check progress across all domains."
        ),
        "temperature": 0.4,
        "max_steps": 5,
    },
    "web_researcher": {
        "domain": "research",
        "description": (
            "Searches the web and browses webpages for information. "
            "Use for any research, fact-finding, or web content retrieval."
        ),
        "temperature": 0.3,
        "max_steps": 8,
    },
    "file_worker": {
        "domain": "files",
        "description": (
            "Reads, writes, and manages files in the workspace. "
            "Can also execute code in a sandboxed environment and fill templates."
        ),
        "temperature": 0.3,
        "max_steps": 6,
    },
}

WORKFLOW_RUNNER_CONFIG = {
    "description": (
        "Executes reusable multi-step workflows that chain tools, skills, "
        "and connected MCP capabilities for repeatable outcomes."
    ),
    "temperature": 0.2,
    "max_steps": 6,
}


def _sanitize_agent_name(name: str) -> str:
    """Convert a string to a valid Python identifier for use as agent name."""
    # Replace hyphens and other non-alphanumeric chars with underscores
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    # Collapse multiple underscores
    sanitized = re.sub(r"_+", "_", sanitized).strip("_")
    # Prefix with mcp_ if starts with a digit
    if sanitized and sanitized[0].isdigit():
        sanitized = f"mcp_{sanitized}"
    return sanitized or "unnamed_agent"


def mcp_specialist_runtime_path(server_name: str) -> str:
    """Return the runtime path/name used for a connected MCP specialist."""
    return _sanitize_agent_name(f"mcp_{server_name}")


def _create_model(temperature: float, runtime_path: str, *, max_tokens: int | None = None) -> LiteLLMModel:
    """Create a LiteLLMModel with specialist-specific temperature."""
    return LiteLLMModel(**build_model_kwargs(
        temperature=temperature,
        max_tokens=settings.model_max_tokens if max_tokens is None else max_tokens,
        runtime_path=runtime_path,
    ))


def create_specialist(
    name: str,
    description: str,
    tools: list,
    temperature: float,
    max_steps: int,
    *,
    runtime_path: str | None = None,
    max_tokens: int | None = None,
    model: Any = None,
) -> ToolCallingAgent:
    """Create a specialist agent with the given tools and settings."""
    effective_model = (
        model
        if model is not None
        else _create_model(temperature, runtime_path=runtime_path or name, max_tokens=max_tokens)
    )
    return ToolCallingAgent(
        tools=tools,
        model=effective_model,
        name=name,
        description=description,
        max_steps=max_steps,
    )


# --- Named factories for built-in specialists ---

def create_memory_keeper(tools_by_name: dict) -> ToolCallingAgent | None:
    cfg = SPECIALIST_CONFIGS["memory_keeper"]
    tools = [tools_by_name[n] for n in DOMAIN_TOOLS["memory"] if n in tools_by_name]
    if not tools:
        return None
    return create_specialist("memory_keeper", cfg["description"], tools, cfg["temperature"], cfg["max_steps"])


def create_vault_keeper(tools_by_name: dict) -> ToolCallingAgent | None:
    cfg = SPECIALIST_CONFIGS["vault_keeper"]
    tools = [tools_by_name[n] for n in DOMAIN_TOOLS["vault"] if n in tools_by_name]
    if not tools:
        return None
    return create_specialist("vault_keeper", cfg["description"], tools, cfg["temperature"], cfg["max_steps"])


def create_goal_planner(tools_by_name: dict) -> ToolCallingAgent | None:
    cfg = SPECIALIST_CONFIGS["goal_planner"]
    tools = [tools_by_name[n] for n in DOMAIN_TOOLS["goals"] if n in tools_by_name]
    if not tools:
        return None
    return create_specialist("goal_planner", cfg["description"], tools, cfg["temperature"], cfg["max_steps"])


def create_web_researcher(tools_by_name: dict) -> ToolCallingAgent | None:
    cfg = SPECIALIST_CONFIGS["web_researcher"]
    tools = [tools_by_name[n] for n in DOMAIN_TOOLS["research"] if n in tools_by_name]
    if not tools:
        return None
    return create_specialist("web_researcher", cfg["description"], tools, cfg["temperature"], cfg["max_steps"])


def create_file_worker(tools_by_name: dict) -> ToolCallingAgent | None:
    cfg = SPECIALIST_CONFIGS["file_worker"]
    tools = [tools_by_name[n] for n in DOMAIN_TOOLS["files"] if n in tools_by_name]
    if not tools:
        return None
    return create_specialist("file_worker", cfg["description"], tools, cfg["temperature"], cfg["max_steps"])


# --- MCP specialist factory ---

def create_mcp_specialist(
    server_name: str,
    tools: list,
    description: str = "",
) -> ToolCallingAgent:
    """Create a specialist agent for a single MCP server's tools."""
    name = mcp_specialist_runtime_path(server_name)
    if not description:
        tool_names = [getattr(t, "name", str(t)) for t in tools]
        description = f"MCP server '{server_name}' with tools: {', '.join(tool_names)}"
    agent = create_specialist(name, description, tools, temperature=0.3, max_steps=6)
    # The exact server identity, for the Cordis rule preset (#1020): sanitized names can collide.
    agent.seraph_mcp_server = server_name
    return agent


def list_specialist_descriptors(
    available_tools: list,
    *,
    tool_mode: str | None = None,
    mcp_mode: str | None = None,
) -> list[dict[str, str]]:
    """Return lightweight specialist metadata without instantiating agents/models."""
    mode = tool_mode or get_current_tool_policy_mode()
    effective_mcp_mode = mcp_mode or get_current_mcp_policy_mode()
    available_tool_names = {getattr(tool, "name", "") for tool in available_tools}

    descriptors: list[dict[str, str]] = []
    for specialist_name in (
        "memory_keeper",
        "vault_keeper",
        "goal_planner",
        "web_researcher",
        "file_worker",
    ):
        domain = SPECIALIST_CONFIGS[specialist_name]["domain"]
        if any(tool_name in available_tool_names for tool_name in DOMAIN_TOOLS.get(domain, [])):
            descriptors.append(
                {
                    "name": specialist_name,
                    "description": SPECIALIST_CONFIGS[specialist_name]["description"],
                }
            )

    # #1331: while the MCP external-adapter seam is not active no MCP specialist is offered.
    from src.runtime_plugins.external_adapters import agent_tools_available
    server_configs = mcp_manager.get_config() if agent_tools_available() else []
    for server_info in server_configs:
        name = str(server_info.get("name") or "")
        if not name or not mcp_manager.is_connected(name):
            continue
        filtered_server_tools = filter_tools(
            mcp_manager.get_server_tools(name),
            mode,
            is_mcp=True,
            mcp_mode=effective_mcp_mode,
        )
        if not filtered_server_tools:
            continue
        description = str(server_info.get("description") or "").strip()
        if not description:
            tool_names = [getattr(tool, "name", str(tool)) for tool in filtered_server_tools]
            description = f"MCP server '{name}' with tools: {', '.join(tool_names)}"
        descriptors.append(
            {
                "name": mcp_specialist_runtime_path(name),
                "description": description,
            }
        )

    if any(name.startswith("workflow_") for name in available_tool_names):
        descriptors.append(
            {
                "name": "workflow_runner",
                "description": WORKFLOW_RUNNER_CONFIG["description"],
            }
        )
    return descriptors


# --- Build all specialists ---

def build_all_specialists() -> list[ToolCallingAgent]:
    """Assemble the full list of specialist agents (built-in + MCP)."""
    # Build tools_by_name from discovered tools
    mode = get_current_tool_policy_mode()
    mcp_mode = get_current_mcp_policy_mode()
    all_tools = wrap_tools_for_approval(
        wrap_tools_for_audit(
            wrap_tools_for_secret_refs(filter_tools(discover_tools(), mode))
        )
    )
    all_tools = [tool for tool in all_tools if tool.name != "delegate_task"]
    # #1329: while the sandbox seam is down the registry withholds the process-starting tools.
    from src.runtime_plugins.sandbox_seam import withhold_spawning_tools
    all_tools = withhold_spawning_tools(all_tools)
    tools_by_name = {t.name: t for t in all_tools}

    specialists: list[ToolCallingAgent] = []
    executable_tools: list = list(all_tools)

    # Tier 1: built-in specialists
    for factory in (
        create_memory_keeper,
        create_vault_keeper,
        create_goal_planner,
        create_web_researcher,
        create_file_worker,
    ):
        agent = factory(tools_by_name)
        if agent is not None:
            specialists.append(agent)

    # Tier 2: one specialist per connected MCP server
    # #1331: while the MCP external-adapter seam is not active no MCP specialist is offered.
    from src.runtime_plugins.external_adapters import agent_tools_available
    server_configs = mcp_manager.get_config() if agent_tools_available() else []
    for server_info in server_configs:
        name = server_info["name"]
        if not mcp_manager.is_connected(name):
            continue
        filtered_server_tools = filter_tools(
            mcp_manager.get_server_tools(name),
            mode,
            is_mcp=True,
            mcp_mode=mcp_mode,
        )
        if mcp_mode == "approval":
            server_tools = wrap_tools_with_forced_approval(
                wrap_tools_for_audit(
                    wrap_tools_for_secret_refs(filtered_server_tools),
                    treat_all_as_mcp=True,
                ),
                treat_all_as_mcp=True,
            )
        else:
            server_tools = wrap_tools_for_approval(
                wrap_tools_for_audit(
                    wrap_tools_for_secret_refs(filtered_server_tools),
                    treat_all_as_mcp=True,
                ),
                treat_all_as_mcp=True,
            )
        if not server_tools:
            continue
        desc = server_info.get("description", "")
        executable_tools.extend(server_tools)
        specialists.append(create_mcp_specialist(name, server_tools, desc))

    active_skill_names = [
        skill.name
        for skill in skill_manager.get_active_skills([tool.name for tool in executable_tools])
    ]
    workflow_tools = workflow_manager.build_workflow_tools(
        executable_tools,
        active_skill_names,
    )
    forced_approval_workflows: list = []
    normal_workflows: list = []
    workflow_risk_overrides: dict[str, str] = {}
    for tool in workflow_tools:
        metadata = workflow_manager.get_tool_metadata(tool.name) or {}
        boundaries = metadata.get("execution_boundaries", [])
        risk_level = metadata.get("risk_level")
        if isinstance(risk_level, str):
            workflow_risk_overrides[tool.name] = risk_level
        if mcp_mode == "approval" and "external_mcp" in boundaries:
            forced_approval_workflows.append(tool)
        else:
            normal_workflows.append(tool)
    workflow_tools = wrap_tools_for_approval(
        normal_workflows,
        risk_overrides=workflow_risk_overrides,
    )
    if forced_approval_workflows:
        workflow_tools += wrap_tools_with_forced_approval(
            forced_approval_workflows,
            risk_overrides=workflow_risk_overrides,
        )
    if workflow_tools:
        specialists.append(
            create_specialist(
                "workflow_runner",
                WORKFLOW_RUNNER_CONFIG["description"],
                workflow_tools,
                WORKFLOW_RUNNER_CONFIG["temperature"],
                WORKFLOW_RUNNER_CONFIG["max_steps"],
            )
        )

    return specialists

"""Unified capability and settings search index for ``GET /api/catalog/search``.

Aggregates Connections, Skills, Extension Packs, Blueprints/Routines, Native Tools,
and declarative Settings fields into a single typed, secret-free search response
for the ``Cmd+K`` / mobile universal search modal.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
import logging
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.extensions.connectors import ConnectorFieldGroup
from src.skills.manager import skill_manager
from src.tools.mcp_manager import mcp_manager

logger = logging.getLogger(__name__)


class CatalogSearchKind(str, Enum):
    CONNECTION = "connection"
    SKILL = "skill"
    PACK = "pack"
    BLUEPRINT = "blueprint"
    ROUTINE = "routine"
    TOOL = "tool"
    SETTING = "setting"


SettingFieldGroup = ConnectorFieldGroup


class SettingFieldDescriptor(BaseModel):
    """Declarative metadata for a searchable Seraph setting."""

    model_config = ConfigDict(frozen=True)

    key: str
    title: str
    description: str
    section: str
    focus_target: str | None = None
    group: SettingFieldGroup = SettingFieldGroup.OPTIONS
    input: str = "select"
    sensitive: bool = False
    help_md: str = ""
    keywords: tuple[str, ...] = ()


class CatalogSearchEntry(BaseModel):
    """Single item returned by ``GET /api/catalog/search``."""

    model_config = ConfigDict(frozen=True)

    id: str
    kind: CatalogSearchKind
    title: str
    subtitle: str = ""
    description: str = ""
    status: str = ""
    installed: bool | None = None
    target_view: str | None = None
    target_section: str | None = None
    focus_target: str | None = None
    group: SettingFieldGroup | None = None
    help_md: str = ""
    tags: list[str] = Field(default_factory=list)


class CatalogSearchResponse(BaseModel):
    """Typed payload for ``GET /api/catalog/search``."""

    query: str
    kind: CatalogSearchKind | None = None
    total: int
    items: list[CatalogSearchEntry]


SETTINGS_SCHEMA_REGISTRY: tuple[SettingFieldDescriptor, ...] = (
    SettingFieldDescriptor(
        key="setting.interruption_mode",
        title="Interruption Mode",
        description="Control how proactively Seraph interrupts during focus sessions (balanced, quiet, proactive).",
        section="general",
        group=SettingFieldGroup.OPTIONS,
        input="select",
        help_md="Choose **Quiet** during deep work or **Balanced** for normal check-ins.",
        keywords=("notifications", "focus", "quiet", "proactive", "general"),
    ),
    SettingFieldDescriptor(
        key="setting.tool_policy_mode",
        title="Tool Policy Mode",
        description="Set default tool execution safety posture (strict, balanced, permissive).",
        section="general",
        group=SettingFieldGroup.OPTIONS,
        input="select",
        help_md="Controls how strictly Seraph gates non-destructive tool calls.",
        keywords=("tools", "policy", "safety", "permissions"),
    ),
    SettingFieldDescriptor(
        key="setting.approval_mode",
        title="Approval Mode",
        description="Configure when operator confirmation is required for writes and external actions.",
        section="general",
        group=SettingFieldGroup.OPTIONS,
        input="select",
        help_md="High-risk writes, sends, and deletes always require exact-digest approval.",
        keywords=("approvals", "consent", "writes", "security"),
    ),
    SettingFieldDescriptor(
        key="setting.mcp_policy_mode",
        title="MCP Policy Mode",
        description="Control approval and sandboxing policy for connected MCP server tools.",
        section="general",
        group=SettingFieldGroup.OPTIONS,
        input="select",
        help_md="Unclassified MCP tools default to ask-every-time.",
        keywords=("mcp", "plugins", "tools", "policy"),
    ),
    SettingFieldDescriptor(
        key="setting.model_slots",
        title="Model Routing & Inference Slots",
        description="Inspect active NEAR TEE or operator-owned server routing and readiness.",
        section="model",
        group=SettingFieldGroup.DATA,
        input="text",
        help_md="Seraph routes inference only to NEAR TEE allowlisted models or your own server.",
        keywords=("llm", "model", "near", "tee", "hangar", "inference", "gpu"),
    ),
    SettingFieldDescriptor(
        key="setting.vault_keys",
        title="Secret Vault Keys",
        description="View and delete encrypted credentials stored in the local Seraph vault.",
        section="security",
        group=SettingFieldGroup.DATA,
        input="password",
        sensitive=True,
        help_md="Vault secrets are never returned in plaintext or search responses.",
        keywords=("secrets", "tokens", "api key", "credentials", "vault"),
    ),
    SettingFieldDescriptor(
        key="setting.dedicated_browser_profile",
        title="Dedicated Browser Profile",
        description="Configure Seraph's isolated Playwright browser profile for web agency.",
        section="security",
        group=SettingFieldGroup.OPTIONS,
        input="text",
        help_md="Uses an isolated profile separate from your personal browser.",
        keywords=("browser", "playwright", "web", "profile"),
    ),
    SettingFieldDescriptor(
        key="setting.desktop_control_lane",
        title="Desktop Control Lane",
        description="Manage paired Mac desktop control permissions and status.",
        section="security",
        group=SettingFieldGroup.OPTIONS,
        input="text",
        keywords=("desktop", "mac", "daemon", "screen", "control"),
    ),
    SettingFieldDescriptor(
        key="setting.audit_log",
        title="Audit Log",
        description="Review recent tool executions, approvals, and security events.",
        section="audit",
        group=SettingFieldGroup.OPTIONS,
        input="text",
        keywords=("audit", "history", "events", "security", "receipts"),
    ),
    SettingFieldDescriptor(
        key="setting.effective_grants",
        title="Effective Grants & Read Scopes",
        description="Inspect and revoke active connector, session, and capability grants.",
        section="grants",
        group=SettingFieldGroup.OPTIONS,
        input="text",
        keywords=("grants", "revoke", "scopes", "permissions", "consent"),
    ),
    SettingFieldDescriptor(
        key="setting.device_mesh",
        title="Paired Devices & Mobile Mesh",
        description="Pair iPhone/macOS companions and manage Tailscale device trust.",
        section="devices",
        group=SettingFieldGroup.DATA,
        input="text",
        keywords=("devices", "iphone", "ios", "mac", "pairing", "qr", "tailscale"),
    ),
    SettingFieldDescriptor(
        key="setting.system_checkup",
        title="System Checkup & Diagnostics",
        description="Run readiness diagnostics across inference, connectors, sandbox, and storage.",
        section="checkup",
        group=SettingFieldGroup.OPTIONS,
        input="text",
        keywords=("checkup", "health", "diagnostics", "doctor", "preflight"),
    ),
)

_BUILTIN_CONNECTIONS: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    ("gmail", "Gmail", "Personal email OAuth connection and read consents.", "gmail", ("email", "mail", "google")),
    ("google_calendar", "Google Calendar", "Google Calendar OAuth connection and event sync.", "calendar", ("calendar", "events", "google")),
    ("github", "GitHub", "GitHub repositories, issues, and activity tracking.", "github", ("git", "repos", "code", "pr")),
    ("forgejo", "Forgejo", "Self-hosted Forgejo issue forms and repository connection.", "forgejo", ("git", "issues", "self-hosted")),
    ("telegram", "Telegram", "Telegram bot pairing and daily briefing delivery.", "telegram", ("bot", "chat", "briefing", "notifications")),
)


def _score_entry(entry: CatalogSearchEntry, query_lower: str, tokens: list[str], extra_keywords: tuple[str, ...] = ()) -> int:
    if not query_lower:
        return 1
    title_l = entry.title.lower()
    id_l = entry.id.lower()
    sub_l = entry.subtitle.lower()
    desc_l = entry.description.lower()
    tags_l = " ".join(entry.tags).lower()
    kw_l = " ".join(extra_keywords).lower()
    haystack = f"{id_l} {title_l} {sub_l} {desc_l} {tags_l} {kw_l}"

    if not all(tok in haystack for tok in tokens):
        return 0

    score = 10
    if id_l == query_lower or title_l == query_lower:
        score += 100
    elif title_l.startswith(query_lower) or id_l.startswith(query_lower):
        score += 60
    elif query_lower in title_l or query_lower in id_l:
        score += 40
    elif query_lower in tags_l or query_lower in kw_l:
        score += 25
    elif query_lower in desc_l or query_lower in sub_l:
        score += 15
    return score


def _collect_connection_entries() -> list[tuple[CatalogSearchEntry, tuple[str, ...]]]:
    entries: list[tuple[CatalogSearchEntry, tuple[str, ...]]] = []
    seen_ids: set[str] = set()

    for conn_id, title, desc, focus_key, keywords in _BUILTIN_CONNECTIONS:
        seen_ids.add(conn_id)
        entries.append((
            CatalogSearchEntry(
                id=f"connection:{conn_id}",
                kind=CatalogSearchKind.CONNECTION,
                title=title,
                subtitle="Built-in Connection",
                description=desc,
                target_section="connectors",
                focus_target=f"connector:{focus_key}",
                tags=["connection", conn_id, *keywords],
            ),
            keywords,
        ))

    # Reviewed SDK connectors (read-only metadata only, no credentials)
    try:
        from src.connectors.manifest import registered_connector_providers

        for cid in sorted(registered_connector_providers().keys()):
            if not cid or cid.lower() in seen_ids:
                continue
            seen_ids.add(cid.lower())
            display = cid.replace("_", " ").title()
            entries.append((
                CatalogSearchEntry(
                    id=f"connection:{cid}",
                    kind=CatalogSearchKind.CONNECTION,
                    title=display,
                    subtitle="Reviewed Connector",
                    description=f"Reviewed connector '{display}'.",
                    target_section="connectors",
                    focus_target=f"connector:{cid.lower()}",
                    tags=["connection", "reviewed", cid.lower()],
                ),
                (cid.lower(), display.lower()),
            ))
    except Exception:
        logger.debug("Skipping reviewed connectors in catalog search", exc_info=True)

    # Configured MCP servers — expose only name, description, enabled flag (never headers/env/tokens/url)
    try:
        config_map = getattr(mcp_manager, "_config", None)
        if isinstance(config_map, dict):
            for server_name, raw_cfg in sorted(config_map.items()):
                if not isinstance(server_name, str) or not server_name.strip():
                    continue
                cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
                raw_desc = cfg.get("description")
                desc = raw_desc.strip() if isinstance(raw_desc, str) and raw_desc.strip() else "Configured MCP server."
                enabled = bool(cfg.get("enabled", False))
                entries.append((
                    CatalogSearchEntry(
                        id=f"mcp:{server_name}",
                        kind=CatalogSearchKind.CONNECTION,
                        title=server_name,
                        subtitle="MCP Server",
                        description=desc,
                        status="enabled" if enabled else "disabled",
                        installed=True,
                        target_section="connectors",
                        focus_target=f"mcp:{server_name}",
                        tags=["connection", "mcp", server_name.lower()],
                    ),
                    ("mcp", "server", server_name.lower()),
                ))
    except Exception:
        logger.debug("Skipping MCP servers in catalog search", exc_info=True)

    return entries


def _collect_skill_and_pack_entries(
    catalog_items: dict[str, list[dict[str, Any]]],
    installed_skill_names: set[str],
) -> list[tuple[CatalogSearchEntry, tuple[str, ...]]]:
    entries: list[tuple[CatalogSearchEntry, tuple[str, ...]]] = []
    seen_skills: set[str] = set()

    # Installed skills (skill_manager.list_skills() returns list[dict])
    try:
        for skill in skill_manager.list_skills():
            if isinstance(skill, Mapping):
                raw_name = skill.get("name")
                raw_desc = skill.get("description")
                enabled = bool(skill.get("enabled", True))
            else:
                raw_name = getattr(skill, "name", "")
                raw_desc = getattr(skill, "description", "")
                enabled = bool(getattr(skill, "enabled", True))
            name = raw_name.strip() if isinstance(raw_name, str) else ""
            if not name:
                continue
            seen_skills.add(name)
            desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
            entries.append((
                CatalogSearchEntry(
                    id=f"skill:{name}",
                    kind=CatalogSearchKind.SKILL,
                    title=name,
                    subtitle="Installed Skill",
                    description=desc,
                    status="enabled" if enabled else "disabled",
                    installed=True,
                    target_section="extensions",
                    focus_target=f"skill:{name}",
                    tags=["skill", "installed", name.lower()],
                ),
                ("skill", name.lower()),
            ))
    except Exception:
        logger.debug("Skipping loaded skills in catalog search", exc_info=True)

    # Catalog skills
    for raw_skill in catalog_items.get("skills", []):
        if not isinstance(raw_skill, Mapping):
            continue
        raw_name = raw_skill.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not name or name in seen_skills:
            continue
        seen_skills.add(name)
        is_inst = name in installed_skill_names
        raw_cat = raw_skill.get("category")
        cat = raw_cat.strip() if isinstance(raw_cat, str) else ""
        raw_desc = raw_skill.get("description")
        desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
        entries.append((
            CatalogSearchEntry(
                id=f"skill:{name}",
                kind=CatalogSearchKind.SKILL,
                title=name,
                subtitle=f"Catalog Skill · {cat}" if cat else "Catalog Skill",
                description=desc,
                status="installed" if is_inst else "available",
                installed=is_inst,
                target_section="extensions",
                focus_target=f"skill:{name}",
                tags=["skill", "catalog", *(t for t in [cat.lower()] if t)],
            ),
            ("skill", "catalog", name.lower(), cat.lower()),
        ))

    # Catalog extension packs
    for raw_pack in catalog_items.get("extension_packages", []):
        if not isinstance(raw_pack, Mapping):
            continue
        raw_id = raw_pack.get("catalog_id") or raw_pack.get("name")
        pack_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not pack_id:
            continue
        raw_title = raw_pack.get("display_name") or raw_pack.get("name") or pack_id
        title = raw_title.strip() if isinstance(raw_title, str) else pack_id
        is_inst = bool(raw_pack.get("installed", False))
        raw_desc = raw_pack.get("description")
        desc = raw_desc.strip() if isinstance(raw_desc, str) else ""
        entries.append((
            CatalogSearchEntry(
                id=f"pack:{pack_id}",
                kind=CatalogSearchKind.PACK,
                title=title,
                subtitle="Extension Pack",
                description=desc,
                status="installed" if is_inst else "available",
                installed=is_inst,
                target_section="extensions",
                focus_target=f"pack:{pack_id}",
                tags=["pack", "extension", "plugin", pack_id.lower()],
            ),
            ("pack", "extension", "plugin", pack_id.lower(), title.lower()),
        ))

    return entries


def _collect_tool_entries() -> list[tuple[CatalogSearchEntry, tuple[str, ...]]]:
    entries: list[tuple[CatalogSearchEntry, tuple[str, ...]]] = []
    try:
        from src.native_tools.registry import TOOL_METADATA

        for tool_name, meta in sorted(TOOL_METADATA.items()):
            desc = ""
            category = ""
            if isinstance(meta, dict):
                desc = str(meta.get("description") or "").strip()
                category = str(meta.get("category") or "").strip()
            else:
                desc = str(getattr(meta, "description", "") or "").strip()
                category = str(getattr(meta, "category", "") or "").strip()
            entries.append((
                CatalogSearchEntry(
                    id=f"tool:{tool_name}",
                    kind=CatalogSearchKind.TOOL,
                    title=tool_name,
                    subtitle=f"Native Tool · {category}" if category else "Native Tool",
                    description=desc or f"Built-in Seraph tool '{tool_name}'.",
                    installed=True,
                    target_view="armory",
                    focus_target=f"tool:{tool_name}",
                    tags=["tool", *(t for t in [category.lower()] if t)],
                ),
                ("tool", tool_name.lower(), category.lower()),
            ))
    except Exception:
        logger.debug("Skipping native tools in catalog search", exc_info=True)
    return entries


def _collect_routine_entries() -> list[tuple[CatalogSearchEntry, tuple[str, ...]]]:
    entries: list[tuple[CatalogSearchEntry, tuple[str, ...]]] = [
        (
            CatalogSearchEntry(
                id="routine:daily_briefing",
                kind=CatalogSearchKind.ROUTINE,
                title="Daily Briefing",
                subtitle="Proactive Routine",
                description="Morning and end-of-day guardian summary across goals, tasks, and inbox.",
                target_view="quest_log",
                focus_target="routine:daily_briefing",
                tags=["routine", "briefing", "daily", "proactive", "morning", "evening", "schedule"],
            ),
            ("routine", "briefing", "daily", "morning", "evening", "schedule"),
        ),
        (
            CatalogSearchEntry(
                id="routine:source_watches",
                kind=CatalogSearchKind.ROUTINE,
                title="Source Watches & Feeds",
                subtitle="Proactive Routine",
                description="Scheduled read-only monitoring of pinned feeds and project sources.",
                target_view="quest_log",
                focus_target="routine:source_watches",
                tags=["routine", "watch", "source", "feeds", "feed", "monitor", "research"],
            ),
            ("routine", "watch", "source", "feed", "monitor", "research"),
        ),
    ]
    return entries


def _collect_setting_entries() -> list[tuple[CatalogSearchEntry, tuple[str, ...]]]:
    entries: list[tuple[CatalogSearchEntry, tuple[str, ...]]] = []
    for desc in SETTINGS_SCHEMA_REGISTRY:
        entries.append((
            CatalogSearchEntry(
                id=desc.key,
                kind=CatalogSearchKind.SETTING,
                title=desc.title,
                subtitle=f"Settings · {desc.section.capitalize()}",
                description=desc.description,
                target_section=desc.section,
                focus_target=desc.focus_target or desc.key,
                group=desc.group,
                help_md=desc.help_md,
                tags=["setting", desc.section, desc.group.value, *desc.keywords],
            ),
            desc.keywords,
        ))
    return entries


def search_catalog(
    *,
    query: str = "",
    kind: CatalogSearchKind | None = None,
    limit: int = 50,
    catalog_items: dict[str, list[dict[str, Any]]] | None = None,
    installed_skill_names: set[str] | None = None,
) -> CatalogSearchResponse:
    """Search across connections, skills, packs, routines, tools, and settings."""
    clean_query = query.strip()
    query_lower = clean_query.lower()
    tokens = [tok for tok in query_lower.split() if tok]

    candidates: list[tuple[CatalogSearchEntry, tuple[str, ...]]] = []
    if kind is None or kind == CatalogSearchKind.CONNECTION:
        candidates.extend(_collect_connection_entries())
    if kind is None or kind in (CatalogSearchKind.SKILL, CatalogSearchKind.PACK):
        candidates.extend(
            _collect_skill_and_pack_entries(
                catalog_items or {},
                installed_skill_names or set(),
            )
        )
    if kind is None or kind in (CatalogSearchKind.ROUTINE, CatalogSearchKind.BLUEPRINT):
        candidates.extend(_collect_routine_entries())
    if kind is None or kind == CatalogSearchKind.TOOL:
        candidates.extend(_collect_tool_entries())
    if kind is None or kind == CatalogSearchKind.SETTING:
        candidates.extend(_collect_setting_entries())

    scored: list[tuple[int, str, CatalogSearchEntry]] = []
    for entry, extra_kw in candidates:
        if kind is not None and entry.kind != kind:
            continue
        score = _score_entry(entry, query_lower, tokens, extra_kw)
        if score > 0:
            scored.append((score, entry.title.lower(), entry))

    scored.sort(key=lambda item: (-item[0], item[1], item[2].id))
    bounded = [entry for _, _, entry in scored[:limit]]
    return CatalogSearchResponse(
        query=clean_query,
        kind=kind,
        total=len(scored),
        items=bounded,
    )

"""Validated multi-agent specialist team manifest (#1322).

A team manifest is declarative metadata only: it grants no execution authority,
cannot widen any preset's tool list, and cannot introduce cyclic or nested
delegation. Every role maps to an existing reviewed specialist preset in
``src.agent.presets.PRESETS`` and ``src.agent.specialists.SPECIALIST_CONFIGS``.
"""

from __future__ import annotations

import re
import unicodedata
from enum import Enum
from types import MappingProxyType
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.agent.presets import PRESETS, preset_digest

MAX_TEAM_CHILDREN = 4
MAX_TEAM_HANDOFFS = 8
_ROLE_ID_RE = re.compile(r"\A[a-z][a-z0-9_]{1,47}\Z")
_PRESET_ID_RE = re.compile(r"\Aspecialist\.[a-z][a-z0-9_]{1,47}\Z")
_TEAM_ID_RE = re.compile(r"\A[a-z][a-z0-9_-]{1,63}\Z")


class TeamRoleDomain(str, Enum):
    MEMORY = "memory"
    VAULT = "vault"
    GOALS = "goals"
    RESEARCH = "research"
    FILES = "files"


def _reject_control_chars(value: str) -> str:
    for ch in value:
        cat = unicodedata.category(ch)
        if cat in {"Cc", "Cf"}:
            raise ValueError("control or format characters are not permitted")
    return value


def _require_match(pattern: re.Pattern[str], value: str, field_name: str) -> str:
    if pattern.fullmatch(value) is None:
        raise ValueError(f"invalid {field_name}")
    return value


class TeamRoleManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role_id: str = Field(min_length=2, max_length=48)
    preset_id: str = Field(min_length=13, max_length=59)
    domain: TeamRoleDomain
    description: str = Field(min_length=1, max_length=280)
    allowed_tools: tuple[str, ...] = Field(min_length=1, max_length=16)
    max_steps: int = Field(ge=1, le=12)

    @field_validator("role_id")
    @classmethod
    def check_role_id(cls, value: str) -> str:
        return _require_match(_ROLE_ID_RE, value, "role_id")

    @field_validator("preset_id")
    @classmethod
    def check_preset_id(cls, value: str) -> str:
        return _require_match(_PRESET_ID_RE, value, "preset_id")

    @field_validator("description")
    @classmethod
    def clean_description(cls, value: str) -> str:
        return _reject_control_chars(value)


class TeamHandoffRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    from_role: str = Field(min_length=2, max_length=48)
    to_role: str = Field(min_length=2, max_length=48)
    reason: str = Field(min_length=1, max_length=160)

    @field_validator("from_role", "to_role")
    @classmethod
    def check_endpoints(cls, value: str) -> str:
        return _require_match(_ROLE_ID_RE, value, "handoff role")

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str) -> str:
        return _reject_control_chars(value)


class TeamManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    team_id: str = Field(min_length=2, max_length=64)
    max_children: int = Field(default=MAX_TEAM_CHILDREN, ge=1, le=MAX_TEAM_CHILDREN)
    roles: tuple[TeamRoleManifest, ...] = Field(min_length=1, max_length=8)
    handoffs: tuple[TeamHandoffRule, ...] = Field(default=(), max_length=16)

    @field_validator("team_id")
    @classmethod
    def check_team_id(cls, value: str) -> str:
        return _require_match(_TEAM_ID_RE, value, "team_id")


class TeamValidationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    valid: bool
    issues: tuple[str, ...] = ()
    role_digests: tuple[tuple[str, str], ...] = ()

    def digests_map(self) -> MappingProxyType[str, str]:
        return MappingProxyType(dict(self.role_digests))


def _preset_allowed_tools(preset_id: str) -> frozenset[str] | None:
    entry = PRESETS.get(preset_id)
    if entry is None or entry.get("kind") != "child":
        return None
    tools = entry.get("tools")
    if isinstance(tools, (list, tuple)):
        return frozenset(str(t) for t in tools)
    return None


def validate_team_manifest(manifest: TeamManifest) -> TeamValidationResult:
    """Fail-closed validation of a specialist team manifest."""
    from src.agent.specialists import SPECIALIST_CONFIGS

    issues: list[str] = []
    role_digests: list[tuple[str, str]] = []
    role_ids: set[str] = set()

    if manifest.max_children > MAX_TEAM_CHILDREN:
        issues.append(f"max_children exceeds limit ({MAX_TEAM_CHILDREN})")

    for role in manifest.roles:
        if role.role_id in role_ids:
            issues.append(f"duplicate role_id '{role.role_id}'")
            continue
        role_ids.add(role.role_id)

        preset_entry = PRESETS.get(role.preset_id)
        if preset_entry is None or preset_entry.get("kind") != "child":
            issues.append(f"role '{role.role_id}' references unknown child preset '{role.preset_id}'")
            continue

        preset_tools = _preset_allowed_tools(role.preset_id)
        if preset_tools is None:
            issues.append(f"role '{role.role_id}' cannot reference dynamic rule preset '{role.preset_id}'")
            continue

        specialist_name = role.preset_id.removeprefix("specialist.")
        cfg = SPECIALIST_CONFIGS.get(specialist_name)
        if cfg is not None and role.domain.value != str(cfg.get("domain")):
            issues.append(
                f"role '{role.role_id}' domain '{role.domain.value}' does not match preset domain '{cfg.get('domain')}'"
            )

        if len(set(role.allowed_tools)) != len(role.allowed_tools):
            issues.append(f"role '{role.role_id}' declares duplicate allowed_tools")

        widened = sorted(set(role.allowed_tools) - preset_tools)
        if widened:
            issues.append(
                f"role '{role.role_id}' widens authority beyond '{role.preset_id}': {', '.join(widened)}"
            )

        preset_steps = preset_entry.get("max_steps")
        if type(preset_steps) is not int or preset_steps < 1:
            issues.append(f"preset '{role.preset_id}' does not define a bounded integer max_steps")
        elif role.max_steps > preset_steps:
            issues.append(
                f"role '{role.role_id}' max_steps ({role.max_steps}) exceeds preset limit ({preset_steps})"
            )

        role_digests.append((role.role_id, preset_digest(role.preset_id)))

    # Validate handoff edges: declared endpoints, no self-handoffs, no duplicates, acyclic DAG.
    adjacency: dict[str, list[str]] = {rid: [] for rid in role_ids}
    seen_edges: set[tuple[str, str]] = set()
    for edge in manifest.handoffs:
        if edge.from_role not in role_ids:
            issues.append(f"handoff references unknown from_role '{edge.from_role}'")
            continue
        if edge.to_role not in role_ids:
            issues.append(f"handoff references unknown to_role '{edge.to_role}'")
            continue
        if edge.from_role == edge.to_role:
            issues.append(f"self-handoff not permitted on role '{edge.from_role}'")
            continue
        pair = (edge.from_role, edge.to_role)
        if pair in seen_edges:
            issues.append(f"duplicate handoff '{edge.from_role} -> {edge.to_role}'")
            continue
        seen_edges.add(pair)
        adjacency[edge.from_role].append(edge.to_role)

    # DFS cycle check (0=unvisited, 1=visiting, 2=done).
    state: dict[str, int] = {}

    def _has_cycle(node: str) -> bool:
        mark = state.get(node, 0)
        if mark == 1:
            return True
        if mark == 2:
            return False
        state[node] = 1
        for nxt in adjacency.get(node, ()):
            if _has_cycle(nxt):
                return True
        state[node] = 2
        return False

    for rid in sorted(role_ids):
        if _has_cycle(rid):
            issues.append("handoff graph contains a cycle")
            break

    return TeamValidationResult(
        valid=len(issues) == 0,
        issues=tuple(issues),
        role_digests=tuple(role_digests),
    )


def validate_runnable_team_manifest(manifest: TeamManifest) -> TeamValidationResult:
    """Strict validation for executing a live specialist team run (#1322).

    Extends ``validate_team_manifest`` by enforcing the live execution bounds:
    - ``len(roles) <= manifest.max_children <= MAX_TEAM_CHILDREN`` (4)
    - ``len(handoffs) <= MAX_TEAM_HANDOFFS`` (8)
    - Zero nested delegation (``delegate_task`` forbidden in every role).
    """
    base = validate_team_manifest(manifest)
    issues = list(base.issues)
    if len(manifest.roles) > manifest.max_children:
        issues.append(
            f"role count ({len(manifest.roles)}) exceeds manifest max_children ({manifest.max_children})"
        )
    if len(manifest.roles) > MAX_TEAM_CHILDREN:
        issues.append(f"role count ({len(manifest.roles)}) exceeds MAX_TEAM_CHILDREN ({MAX_TEAM_CHILDREN})")
    if len(manifest.handoffs) > MAX_TEAM_HANDOFFS:
        issues.append(f"handoff count ({len(manifest.handoffs)}) exceeds MAX_TEAM_HANDOFFS ({MAX_TEAM_HANDOFFS})")
    for role in manifest.roles:
        if "delegate_task" in role.allowed_tools:
            issues.append(f"role '{role.role_id}' cannot include delegate_task (nested team recursion forbidden)")
    return TeamValidationResult(
        valid=len(issues) == 0,
        issues=tuple(issues),
        role_digests=base.role_digests,
    )


def select_runnable_submanifest(
    manifest: TeamManifest,
    *,
    role_ids: tuple[str, ...] | None = None,
) -> TeamManifest:
    """Project a bounded runnable sub-manifest (<= max_children) from a catalog manifest."""
    roles_by_id = {role.role_id: role for role in manifest.roles}
    if role_ids is not None:
        if not role_ids:
            raise ValueError("role_ids must select at least one role")
        if len(set(role_ids)) != len(role_ids):
            raise ValueError("duplicate role_id in role_ids")
        unknown = [rid for rid in role_ids if rid not in roles_by_id]
        if unknown:
            raise ValueError(f"unknown role_ids: {', '.join(unknown)}")
        if len(role_ids) > manifest.max_children or len(role_ids) > MAX_TEAM_CHILDREN:
            raise ValueError(
                f"selected role count ({len(role_ids)}) exceeds max_children ({min(manifest.max_children, MAX_TEAM_CHILDREN)})"
            )
        selected_roles = tuple(roles_by_id[rid] for rid in role_ids)
    else:
        limit = min(manifest.max_children, MAX_TEAM_CHILDREN)
        if len(manifest.roles) <= limit:
            selected_roles = manifest.roles
        else:
            # Exclude privileged vault_keeper from default multi-role runs unless explicitly requested.
            non_vault = [role for role in manifest.roles if role.role_id != "vault_keeper"]
            selected_roles = tuple(non_vault[:limit])

    selected_ids = {role.role_id for role in selected_roles}
    selected_handoffs = tuple(
        edge
        for edge in manifest.handoffs
        if edge.from_role in selected_ids and edge.to_role in selected_ids
    )
    if len(selected_handoffs) > MAX_TEAM_HANDOFFS:
        raise ValueError(
            f"handoff count ({len(selected_handoffs)}) exceeds MAX_TEAM_HANDOFFS ({MAX_TEAM_HANDOFFS})"
        )
    return TeamManifest(
        schema_version=manifest.schema_version,
        team_id=manifest.team_id,
        max_children=min(manifest.max_children, MAX_TEAM_CHILDREN),
        roles=selected_roles,
        handoffs=selected_handoffs,
    )


def default_team_manifest() -> TeamManifest:
    """Project built-in Tier-1 specialist presets as a validated least-privilege team."""
    from src.agent.specialists import SPECIALIST_CONFIGS

    roles: list[TeamRoleManifest] = []
    for name, cfg in SPECIALIST_CONFIGS.items():
        preset_id = f"specialist.{name}"
        preset_entry = PRESETS.get(preset_id)
        if preset_entry is None:
            continue
        raw_tools = preset_entry.get("tools")
        if not isinstance(raw_tools, (list, tuple)) or not raw_tools:
            continue
        tools = tuple(str(t) for t in raw_tools)
        roles.append(
            TeamRoleManifest(
                role_id=name,
                preset_id=preset_id,
                domain=TeamRoleDomain(str(cfg["domain"])),
                description=str(cfg["description"])[:280],
                allowed_tools=tools,
                max_steps=int(preset_entry["max_steps"]),
            )
        )
    handoffs = (
        TeamHandoffRule(
            from_role="web_researcher",
            to_role="file_worker",
            reason="Write verified research output into workspace files",
        ),
        TeamHandoffRule(
            from_role="goal_planner",
            to_role="memory_keeper",
            reason="Record updated priorities inside the guardian record",
        ),
    )
    return TeamManifest(
        team_id="seraph_default_specialists",
        max_children=MAX_TEAM_CHILDREN,
        roles=tuple(roles),
        handoffs=handoffs,
    )

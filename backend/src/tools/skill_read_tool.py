"""Progressive `SKILL.md` loader tool — loads full skill instructions on demand."""

from __future__ import annotations

from smolagents import Tool

from src.skills.manager import skill_manager


class SkillReadTool(Tool):
    name = "skill_read"
    description = (
        "Load the full SKILL.md instructions for an active skill by name on demand. "
        "Pass an empty string to list available enabled skill names."
    )
    inputs = {
        "name": {
            "type": "string",
            "description": "Exact skill name from Available Skills (or empty string to list skills).",
        }
    }
    output_type = "string"

    def __init__(self, active_tool_names: list[str] | None = None) -> None:
        super().__init__()
        self._active_tool_names = list(active_tool_names or [])

    def forward(self, name: str) -> str:
        active = skill_manager.get_active_skills(self._active_tool_names)
        target = (name or "").strip()
        if not target:
            if not active:
                return "No skills are currently active."
            lines = ["Active skills:"]
            for skill in active:
                lines.append(f"- {skill.name}: {skill.description}")
            return "\n".join(lines)

        for skill in active:
            if skill.name == target:
                header = f"### Skill: {skill.name}"
                if skill.user_invocable:
                    header += " [user-invocable]"
                return f"{header}\n\n{skill.instructions}".strip()

        raw = skill_manager.get_skill(target)
        if raw is not None:
            return f"Skill '{target}' is disabled or lacks permitted tools."
        available = ", ".join(s.name for s in active) or "none"
        return f"Unknown skill '{target}'. Active skills: {available}."


skill_read = SkillReadTool()

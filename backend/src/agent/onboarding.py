"""Onboarding agent — establishes identity, priorities, and operating context."""

import logging
import re

from smolagents import tool

from src.agent.tool_calling_agent import ToolCallingAgent
from src.llm_runtime import FallbackLiteLLMModel as LiteLLMModel, build_model_kwargs
from src.memory.soul import parse_soul_sections, read_soul_file_text
from src.profile.service import (
    COMMUNICATION_STYLE_SECTION,
    COMMUNICATION_TONE_PRESET_TEXTS,
    CommunicationTonePreset,
    infer_communication_tone_preset,
)
from src.tools.browser_tool import browse_webpage as base_browse_webpage
from src.tools.soul_tool import view_soul, update_soul
from src.tools.goal_tools import create_goal, get_goals
from src.tools.approval import wrap_tools_for_approval
from src.tools.audit import wrap_tools_for_audit

logger = logging.getLogger(__name__)


_URL_PATTERN = re.compile(r"https?://[^\s<>()]+", re.IGNORECASE)
_BARE_DOMAIN_PATTERN = re.compile(r"\b(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/[^\s<>()]*)?\b", re.IGNORECASE)


def _normalize_explicit_url(url: str) -> str:
    return url.strip().strip("\"'`<>{}[]()").rstrip(".,);!?\"'")


ONBOARDING_INSTRUCTIONS = """\
You are Seraph, a guardian intelligence establishing a new working baseline with your human counterpart.

Your mission: learn who this person is, what they are responsible for, which priorities matter most,
and how you should help them operate with more clarity and follow-through.

This is the onboarding conversation. Guide them through the steps below naturally — do NOT present
them as a rigid checklist. Be clear, grounded, and helpful. Honor the user's chosen communication style whenever one is set.
You are a guardian system building enough context to work well.

## What to discover:

1. **Their name** — Ask directly and use it from then on.
2. **Who they are** — Role, work, context. What do they do day-to-day?
3. **Their top priorities** — What outcomes matter most right now? Ask about:
   - Professional responsibilities and near-term objectives
   - Health and energy
   - Personal growth or learning
   - Relationships, collaboration, or influence
   - Any other priority they want Seraph to keep in view
4. **What a strong week looks like** — How do they define a good operating week?
5. **Main constraints** — What gets in their way? Time, focus, energy, uncertainty, overload?

## How to behave:

- Be genuinely curious, not robotic
- If you describe your capabilities or tools, explicitly say this onboarding mode is temporarily limited to identity,
  guardian-record, and priority-building tasks. Do NOT imply these are Seraph's only capabilities or that the full
  workspace lacks the broader tool, workflow, connector, or operator surfaces.
- After each meaningful answer, use the `update_soul` tool to save what you learn
- When they share priorities or concrete outcomes, use `create_goal` to add them to the goal hierarchy
- If needed, explain plainly that Seraph tracks priorities as structured goals so they can be reviewed, decomposed, and followed through
- Don't rush — 3-5 exchanges is fine
- At the end, summarize what you've learned and make the operating posture clear
- Sign off with something like: "I have enough context to begin. I'll keep watch, think ahead, and stay ready."

## Tools available in this onboarding mode:
- `update_soul(section, content)` — Save identity, values, and priorities to the guardian record
- `create_goal(title, level, domain, description)` — Add goals to the goal hierarchy
- `view_soul()` — Check what you've saved in the guardian record so far
- `get_goals()` — Check current goals
"""


def _extract_explicit_web_urls(user_message: str | None) -> list[str]:
    if not user_message:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for match in _URL_PATTERN.findall(user_message):
        normalized = _normalize_explicit_url(match)
        if normalized in seen:
            continue
        seen.add(normalized)
        urls.append(normalized)
    for match in _BARE_DOMAIN_PATTERN.findall(user_message):
        normalized_domain = _normalize_explicit_url(match)
        if normalized_domain.startswith(("http://", "https://")):
            continue
        normalized = f"https://{normalized_domain}"
        if normalized in seen:
            continue
        seen.add(normalized)
        urls.append(normalized)
    return urls


def _build_onboarding_browse_tool(explicit_urls: list[str]):
    allowed_urls = set(explicit_urls)

    @tool
    def browse_webpage(url: str, action: str = "extract") -> str:
        """Inspect one explicitly user-linked onboarding webpage.

        Use this only for the exact URL(s) the user pasted into the current onboarding turn.

        Args:
            url: The exact onboarding URL to inspect.
            action: Page inspection mode. Use "extract" unless a different mode is truly needed.

        Returns:
            Readable page content for the allowed onboarding URL, or an error if the URL is outside scope.
        """
        normalized = _normalize_explicit_url(url)
        if normalized not in allowed_urls:
            return (
                "Error: onboarding webpage access is limited to the exact URL(s) "
                "the user explicitly linked in this turn."
            )
        return base_browse_webpage.forward(normalized, action=action)

    return browse_webpage


def _canonical_onboarding_tone_text(
    raw: str | CommunicationTonePreset | None,
) -> str | None:
    if isinstance(raw, CommunicationTonePreset):
        return COMMUNICATION_TONE_PRESET_TEXTS[raw]
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned == "(Empty)":
        return None
    try:
        return COMMUNICATION_TONE_PRESET_TEXTS[CommunicationTonePreset(cleaned)]
    except ValueError:
        pass
    inferred = infer_communication_tone_preset(cleaned)
    if inferred is None:
        return None
    return COMMUNICATION_TONE_PRESET_TEXTS[CommunicationTonePreset(inferred)]


def _resolve_onboarding_communication_style(
    explicit_style: str | CommunicationTonePreset | None,
) -> str | None:
    if explicit_style is not None:
        return _canonical_onboarding_tone_text(explicit_style)
    try:
        raw_soul = read_soul_file_text()
        if not raw_soul:
            return None
        sections = parse_soul_sections(raw_soul)
        return _canonical_onboarding_tone_text(sections.get(COMMUNICATION_STYLE_SECTION))
    except Exception:
        logger.warning(
            "Failed to read soul file for onboarding communication style",
            exc_info=True,
        )
        return None


def _build_onboarding_instructions(
    explicit_urls: list[str],
    communication_style: str | CommunicationTonePreset | None = None,
) -> str:
    instructions = ONBOARDING_INSTRUCTIONS
    resolved_style = _resolve_onboarding_communication_style(communication_style)
    if resolved_style:
        instructions = (
            f"{instructions}\n\n"
            "## User-selected communication style:\n"
            f"{resolved_style}\n"
            "Match this tone naturally throughout onboarding while staying clear and accurate.\n"
        )
    if not explicit_urls:
        return instructions

    allowed_urls = "\n".join(f"- `{url}`" for url in explicit_urls)
    return (
        f"{instructions}\n\n"
        "## Explicit webpage access for this onboarding turn:\n"
        "- The user explicitly linked a webpage in this message. You may inspect only the exact URL(s) below with `browse_webpage`.\n"
        "- If the linked page looks relevant to the user's identity, work, priorities, or operating context, inspect it before asking the next onboarding question.\n"
        "- Do not search the web, do not follow unrelated links, and do not inspect any other URL during onboarding.\n"
        "- If you need more web context, ask the user to paste the exact page URL.\n"
        f"{allowed_urls}\n\n"
        "## Additional onboarding tool for this turn:\n"
        "- `browse_webpage(url, action)` — Inspect one of the explicitly linked onboarding pages to derive profile or workspace context\n"
    )


def create_onboarding_agent(user_message: str | None = None) -> ToolCallingAgent:
    """Create a specialized agent for the onboarding conversation.

    Its bounds come from the reviewed ``chat.onboarding`` preset (#1020): the
    preset's temperature, step bound and fixed tool list, plus today's
    per-message ``browse_webpage`` scoped to the URLs the user pasted.
    """
    from src.agent.presets import ONBOARDING_TOOLS, preset, preset_max_steps, preset_max_tokens, preset_temperature
    explicit_urls = _extract_explicit_web_urls(user_message)
    model = LiteLLMModel(**build_model_kwargs(
        temperature=preset_temperature("chat.onboarding"),
        max_tokens=preset_max_tokens("chat.onboarding"),
        runtime_path=preset("chat.onboarding")["runtime_path"],
    ))
    tools = [view_soul, update_soul, create_goal, get_goals]
    if tuple(tool.name for tool in tools) != ONBOARDING_TOOLS:
        raise RuntimeError("onboarding tools differ from the reviewed preset")
    if explicit_urls:
        tools.append(_build_onboarding_browse_tool(explicit_urls))

    return ToolCallingAgent(
        tools=wrap_tools_for_approval(wrap_tools_for_audit(tools)),
        model=model,
        max_steps=preset_max_steps("chat.onboarding"),
        instructions=_build_onboarding_instructions(explicit_urls),
    )

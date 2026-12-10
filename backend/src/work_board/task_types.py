"""The kinds of task an operator can start from Work, read from the registry (#1368).

This is a read-only projection, not a second registry. ``REGISTERED_CAPABILITIES``
in the dispatcher decides what exists: an entry here is listed only while the
capability it creates is registered there as task input, and it is offered as
unavailable while that registration carries a ``blocked_reason``. Two entries
create through the typed task service (``dispatcher.general_tasks``), so they
are unavailable while that service is not running. Reviewed packages you added
yourself use the authored-package namespace (``authored_packages.is_authored``),
and a hand-written board task needs no capability at all.

What this module adds is only the words a person reads, and which cockpit form
opens each kind. It never writes, contacts a provider or starts work.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

# Where an entry's capability is registered.
BUILTIN = "builtin"      # REGISTERED_CAPABILITIES in src.work_board.dispatcher
AUTHORED = "authored"    # the reviewed authored-package namespace (authored_packages.is_authored)
BOARD = "board"          # a plain board task: POST /api/work-board/tasks needs no capability


@dataclass(frozen=True, slots=True)
class TaskType:
    """One kind of task the Work menu offers."""

    id: str
    label: str
    description: str
    registry: str
    # The registry's kind code. None for a plain board task and for the
    # authored namespace, whose codes are the packages you added.
    capability_id: str | None = None
    # Created through the typed task service, which may not be running.
    needs_task_service: bool = False


# Order is the order of the menu. Labels and descriptions are for people: plain
# words, no internal names. The ids are stable codes the cockpit keys its forms on.
OPERATOR_TASK_TYPES: tuple[TaskType, ...] = (
    TaskType("describe", "Describe a task",
             "Say what you want done in your own words. Seraph proposes a plan for you to check before anything runs.",
             BUILTIN, "agent.task.v1", needs_task_service=True),
    TaskType("communications", "Prepare replies and meeting notes",
             "Draft replies and meeting work from the mail and events you pick. Nothing is sent or moved.",
             BUILTIN, "agent.task.v1", needs_task_service=True),
    TaskType("board-task", "Add a task by hand",
             "Write a task yourself and link it to one of your goals. It starts as an idea until you fill in the details.",
             BOARD),
    TaskType("browser", "Check public web pages",
             "Seraph visits the public pages you list, reads them and checks the result. It doesn't sign in anywhere.",
             BUILTIN, "browser.public-task.v1"),
    TaskType("research", "Research a question",
             "Seraph gathers sources on a question for one of your goals and writes a report that cites them.",
             BUILTIN, "work.research-dossier.v1"),
    TaskType("json-format", "Tidy up JSON",
             "Format JSON text with a small built-in tool that runs on this computer with no network.",
             BUILTIN, "work.json-format.v1"),
    TaskType("authored-package", "Run a tool you added",
             "Run a JSON tool you added and reviewed yourself, on text you give it.",
             AUTHORED),
    TaskType("document-compare", "Compare two invoices",
             "Compare the line totals of two invoice files. The files stay private and no model reads them.",
             BUILTIN, "work.document-compare.v1"),
    TaskType("near-text", "Ask a private model",
             "Ask one question to a private model on NEAR. You review the answer before it is used.",
             BUILTIN, "inference.near-text.v1"),
    TaskType("calendar-prep", "Prepare for a meeting",
             "Pick a meeting from your calendar and Seraph prepares notes for it. Your calendar is only read.",
             BUILTIN, "calendar.meeting-prep.v1"),
    TaskType("repo-repair", "Fix code in a repository",
             "Describe a fix and the tests to run. Seraph works on a sandboxed copy and shows you the change to review.",
             BUILTIN, "engineering.repo-repair.v1"),
)

# Plain sentences for the registry's block codes. Anything else gets the fallback.
_BLOCK_REASONS = {
    "selected_context_exact_operator_control_required": "Start this from the text you selected, not from this menu.",
    "calendar_exact_operator_control_required": "Start this from the meeting in your calendar, not from this menu.",
}
_BLOCKED_FALLBACK = "This kind of task is switched off in this Seraph."
TASK_SERVICE_INACTIVE = "Seraph's task planner isn't running. Restart Seraph, then try again."


def _registered(entry: TaskType, registry: Mapping[str, Any]) -> Any | None:
    """The registration that makes ``entry`` creatable as a task, or None."""
    if entry.registry != BUILTIN:
        return None
    spec = registry.get(entry.capability_id or "")
    if spec is None or getattr(spec, "input_category", None) != "task":
        return None
    return spec


def listed_task_types(registry: Mapping[str, Any]) -> list[TaskType]:
    """The entries the registry lets an operator create, in menu order."""
    return [entry for entry in OPERATOR_TASK_TYPES
            if entry.registry in (BOARD, AUTHORED) or _registered(entry, registry) is not None]


def task_types_payload(*, task_service_active: bool, registry: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The read-only answer of ``GET /api/work-board/task-types``."""
    if registry is None:
        from src.work_board.dispatcher import REGISTERED_CAPABILITIES
        registry = REGISTERED_CAPABILITIES
    items = []
    for entry in listed_task_types(registry):
        reason: str | None = None
        spec = _registered(entry, registry)
        blocked = getattr(spec, "blocked_reason", None) if spec is not None else None
        if blocked:
            reason = _BLOCK_REASONS.get(str(blocked), _BLOCKED_FALLBACK)
        elif entry.needs_task_service and not task_service_active:
            reason = TASK_SERVICE_INACTIVE
        items.append({
            "id": entry.id,
            "label": entry.label,
            "description": entry.description,
            "capability_id": entry.capability_id,
            "available": reason is None,
            "unavailable_reason": reason,
        })
    return {"task_types": items}

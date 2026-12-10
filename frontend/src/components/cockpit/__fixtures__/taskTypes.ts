// A GET /api/work-board/task-types answer for board tests (#1368). Tests mock
// the API with it; the cockpit itself never reads this file.
import type { TaskTypeItem } from "../NewTaskMenu";

function entry(id: string, label: string, capability_id: string | null = null): TaskTypeItem {
  return { id, label, description: `${label}, described for people.`, capability_id, available: true, unavailable_reason: null };
}

export const TASK_TYPES_RESPONSE: { task_types: TaskTypeItem[] } = {
  task_types: [
    entry("describe", "Describe a task", "agent.task.v1"),
    entry("communications", "Prepare replies and meeting notes", "agent.task.v1"),
    entry("board-task", "Add a task by hand"),
    entry("browser", "Check public web pages", "browser.public-task.v1"),
    entry("research", "Research a question", "work.research-dossier.v1"),
    entry("json-format", "Tidy up JSON", "work.json-format.v1"),
    entry("authored-package", "Run a tool you added"),
    entry("document-compare", "Compare two invoices", "work.document-compare.v1"),
    entry("near-text", "Ask a private model", "inference.near-text.v1"),
    entry("calendar-prep", "Prepare for a meeting", "calendar.meeting-prep.v1"),
    entry("repo-repair", "Fix code in a repository", "engineering.repo-repair.v1"),
  ],
};

export function isTaskTypesUrl(url: string): boolean {
  return url.endsWith("/api/work-board/task-types");
}

// Cockpit-wide label and hint constants (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import { COCKPIT_SECTIONS } from "./CockpitSectionNav";
import type { CockpitSection } from "../../stores/cockpitLayoutStore";
/** One page of pending approvals; a full page means there may be more (#1172). */
export const PENDING_APPROVALS_PAGE = 8;

export function pendingApprovalCountLabel(count: number): string {
  return count >= PENDING_APPROVALS_PAGE ? `${PENDING_APPROVALS_PAGE}+` : String(count);
}

export const COCKPIT_SECTION_LABELS = Object.fromEntries(
  COCKPIT_SECTIONS.map((section) => [section.id, section.label]),
) as Record<CockpitSection, string>;

export const COCKPIT_WINDOW_HINTS = {
  sessions: "Thread control, saved conversations, and continuity markers for the active thread.",
  goals: "Keep current priorities visible here; Seraph tracks them as structured goals for planning and review.",
  outputs: "Recent workspace artifacts produced in the current audit window.",
  approvals: "Pending approvals block workflow and tool execution until you inspect or approve them.",
  guardianState: "The live synthesis Seraph is using for timing, confidence, and next actions.",
  operatorTimeline: "Browse what Seraph did, why it did it, and what spent budget across user, guardian, workflow, and system activity.",
  interventions: "Recent proactive nudges, delivery outcomes, and feedback signal.",
  workflowTimeline: "Inspect runs, branch from failures, and resume repaired steps.",
  workBoard: "Start a task, check what was done, and sort out anything stuck.",
  audit: "Durable tool, memory, workflow, and integration events for the current window.",
  trace: "In-flight routing, tool, and error activity while work is happening.",
  inspector: "Pick a run, approval or event to see its details and what you can do next.",
  presence: "Live guardian state mirror.",
  conversation: "Latest replies, pending drafts, and quick thread context for the current session.",
  desktopShell: "Native continuity, queued notifications, and browser-closed follow-up state.",
  operatorTerminal: "Run packs, workflows, macros, and repair actions from one dense control surface.",
} as const;


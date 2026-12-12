// Saved operator runbook macros, persisted in localStorage (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import type { RunbookInfo } from "./cockpitViewTypes";
export const RUNBOOK_MACROS_KEY = "seraph_operator_runbook_macros";

export function readRunbookMacros(): RunbookInfo[] {
  if (typeof localStorage === "undefined" || typeof localStorage.getItem !== "function") {
    return [];
  }
  try {
    const raw = localStorage.getItem(RUNBOOK_MACROS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((item): item is RunbookInfo => {
      return !!item && typeof item === "object"
        && typeof (item as RunbookInfo).id === "string"
        && typeof (item as RunbookInfo).label === "string"
        && typeof (item as RunbookInfo).command === "string";
    });
  } catch {
    return [];
  }
}

export function writeRunbookMacros(items: RunbookInfo[]) {
  if (typeof localStorage === "undefined" || typeof localStorage.setItem !== "function") {
    return;
  }
  try {
    localStorage.setItem(RUNBOOK_MACROS_KEY, JSON.stringify(items));
  } catch {
    // ignore storage failures
  }
}

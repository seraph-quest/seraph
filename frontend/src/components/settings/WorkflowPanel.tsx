import { useCallback, useEffect, useState } from "react";

import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { useChatStore } from "../../stores/chatStore";
import { AccountCard, cardButton, markLastSeen, markMaybeStale, useCardDetails, type CardState } from "./settingsLayout";
import { buildWorkflowDraft, type WorkflowInfo } from "./workflowDraft";

/** DOM id of a workflow's entry under Details, so a card button can land on it. */
export const workflowDetailsId = (name: string) => `workflow-details-${name}`;

const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;

type WorkflowsCard = CardState<"checking" | "unreadable" | "none" | "cannot-run" | "on" | "off">;

/**
 * The Workflows card (#1280 design §3): one plain line from the same list the
 * rows show. `loaded` says a read has succeeded at least once; `readFailed`
 * that the latest read failed; `actionFailed` that the latest switch or reload
 * did not go through.
 */
export function workflowsCard(
  workflows: WorkflowInfo[], loaded: boolean, readFailed: boolean, actionFailed = false,
): WorkflowsCard {
  if (!loaded) {
    return readFailed
      ? { kind: "unreadable", status: "Seraph can't read the workflows.", tone: "bad", action: "Try again", retry: true }
      : { kind: "checking", status: "Checking workflows…", tone: "off" };
  }
  const card = workflowsListCard(workflows);
  if (readFailed) return markLastSeen(card);
  return actionFailed ? markMaybeStale(card) : card;
}

function workflowsListCard(workflows: WorkflowInfo[]): WorkflowsCard {
  if (workflows.length === 0) return { kind: "none", status: "No workflows yet.", tone: "off" };
  const on = workflows.filter((workflow) => workflow.enabled);
  const blocked = on.filter((workflow) => workflow.is_available === false);
  if (blocked.length > 0) {
    return {
      kind: "cannot-run",
      status: `${plural(blocked.length, "workflow")} can't run right now.`,
      tone: "warn",
      detail: "The reason is under Details.",
      action: "Review",
      reveal: workflowDetailsId(blocked[0].name),
    };
  }
  if (on.length === 0) {
    return { kind: "off", status: workflows.length === 1 ? "The workflow is off." : `All ${workflows.length} workflows are off.`, tone: "off" };
  }
  return {
    kind: "on",
    status: on.length === workflows.length
      ? (workflows.length === 1 ? "The workflow is on." : `All ${workflows.length} workflows are on.`)
      : `${on.length} of ${workflows.length} workflows are on.`,
    tone: "good",
  };
}

/** On top: name, one-line description and the on/off switch. */
function WorkflowRow({
  workflow,
  onToggle,
}: {
  workflow: WorkflowInfo;
  onToggle: (name: string, enabled: boolean) => void;
}) {
  // An enabled workflow that can't run shows amber, matching the card line.
  const cannotRun = workflow.enabled && workflow.is_available === false;
  const statusColor = cannotRun ? "bg-yellow-400" : workflow.enabled ? "bg-green-400" : "bg-retro-text/30";
  return (
    <div className="flex items-start gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
      <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 mt-1 ${statusColor}`} />
      <div className="flex-1 min-w-0">
        <div className="text-[10px] font-bold text-retro-text truncate">{workflow.name}</div>
        <div className="text-[9px] text-retro-text/40">{workflow.description}</div>
        {cannotRun && <div className="text-[9px] text-yellow-400">Can't run right now.</div>}
      </div>
      <button
        onClick={() => onToggle(workflow.name, !workflow.enabled)}
        aria-label={`Turn ${workflow.name} ${workflow.enabled ? "off" : "on"}`}
        aria-pressed={workflow.enabled}
        className={`text-[9px] px-0.5 ${workflow.enabled ? "text-green-400 hover:text-red-400" : "text-retro-text/40 hover:text-green-400"}`}
      >
        {workflow.enabled ? "on" : "off"}
      </button>
    </div>
  );
}

/** Under Details: step count, risk, approval, tools and the draft button. */
function WorkflowDetails({
  workflow,
  onDraft,
}: {
  workflow: WorkflowInfo;
  onDraft: (workflow: WorkflowInfo) => void;
}) {
  const approvalLabel = workflow.requires_approval ? workflow.approval_behavior : "direct";
  const isDraftable = workflow.user_invocable && workflow.enabled && workflow.is_available !== false;
  const availabilityHint = workflow.is_available === false
    ? [
        workflow.missing_tools && workflow.missing_tools.length > 0
          ? `missing tools: ${workflow.missing_tools.join(", ")}`
          : "",
        workflow.missing_skills && workflow.missing_skills.length > 0
          ? `missing skills: ${workflow.missing_skills.join(", ")}`
          : "",
      ].filter(Boolean).join(" · ")
    : "";

  return (
    <div id={workflowDetailsId(workflow.name)} tabIndex={-1} className="flex items-start gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
      <div className="flex-1 min-w-0">
        <div className="text-[10px] font-bold text-retro-text truncate">
          {`About ${workflow.name}`}
          {workflow.user_invocable && (
            <span className="text-retro-highlight/60 ml-1 font-normal">invocable</span>
          )}
        </div>
        <div className="text-[9px] text-retro-text/30 uppercase tracking-wider">
          {workflow.step_count} steps · {workflow.risk_level} risk · {approvalLabel}
        </div>
        <div className="text-[9px] text-retro-text/20">
          tools: {workflow.requires_tools.join(", ") || "none"}
          {workflow.requires_skills.length > 0 && ` · skills: ${workflow.requires_skills.join(", ")}`}
        </div>
        {availabilityHint && (
          <div className="text-[9px] text-amber-300/70">
            unavailable now · {availabilityHint}
          </div>
        )}
      </div>
      {isDraftable && (
        <button
          onClick={() => onDraft(workflow)}
          className="text-[9px] text-retro-highlight hover:text-retro-text px-0.5"
          title="Draft a workflow command in the command bar"
          aria-label={`Draft ${workflow.name}`}
        >
          draft
        </button>
      )}
    </div>
  );
}

export function WorkflowPanel() {
  const details = useCardDetails();
  const [workflows, setWorkflows] = useState<WorkflowInfo[]>([]);
  const [status, setStatus] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [readFailed, setReadFailed] = useState(false);
  const [actionFailed, setActionFailed] = useState(false);
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);

  const fetchWorkflows = useCallback(async () => {
    try {
      const response = await apiFetch(`${API_URL}/api/workflows`);
      if (!response.ok) {
        setStatus("Failed to load workflows");
        setReadFailed(true);
        return;
      }
      const payload = await response.json();
      setWorkflows(Array.isArray(payload.workflows) ? payload.workflows : []);
      setStatus(null);
      setLoaded(true);
      setReadFailed(false);
    } catch {
      setStatus("Failed to load workflows");
      setReadFailed(true);
    }
  }, []);

  useEffect(() => {
    void fetchWorkflows();
  }, [fetchWorkflows]);

  const handleToggle = async (name: string, enabled: boolean) => {
    setStatus(`${enabled ? "Enabling" : "Disabling"} ${name}...`);
    setActionFailed(false);
    try {
      const response = await apiFetch(`${API_URL}/api/workflows/${name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!response.ok) {
        setStatus(`Failed to update ${name}`);
        setActionFailed(true);
        return;
      }
      await fetchWorkflows();
      setStatus(`${name} ${enabled ? "enabled" : "disabled"}`);
    } catch {
      setStatus(`Failed to update ${name}`);
      setActionFailed(true);
    }
  };

  const handleReload = async () => {
    setStatus("Reloading workflows...");
    setActionFailed(false);
    try {
      const response = await apiFetch(`${API_URL}/api/workflows/reload`, { method: "POST" });
      if (!response.ok) {
        setStatus("Failed to reload workflows");
        setActionFailed(true);
        return;
      }
      await fetchWorkflows();
      setStatus("Workflows reloaded");
    } catch {
      setStatus("Failed to reload workflows");
      setActionFailed(true);
    }
  };

  const handleDraft = (workflow: WorkflowInfo) => {
    const message = buildWorkflowDraft(workflow);
    setSettingsPanelOpen(false);
    window.setTimeout(() => {
      window.dispatchEvent(
        new CustomEvent("seraph-cockpit-compose", {
          detail: { message },
        }),
      );
    }, 0);
  };

  const card = workflowsCard(workflows, loaded, readFailed, actionFailed);
  const body = loaded && workflows.length > 0 ? (
    <div className="border border-retro-text/10 rounded">
      {workflows.map((workflow) => (
        <WorkflowRow key={workflow.name} workflow={workflow} onToggle={handleToggle} />
      ))}
    </div>
  ) : null;

  return (
    <AccountCard
      label="Workflows"
      status={card.status}
      tone={card.tone}
      detail={card.detail}
      action={cardButton(card, details, () => void fetchWorkflows())}
      details={details}
      body={body}
    >
      <div className="px-1">
        <div className="flex items-center justify-end gap-2 mb-1">
          <button
            onClick={handleReload}
            className="text-[9px] text-retro-text/40 hover:text-retro-highlight px-0.5 uppercase tracking-wider"
          >
            Reload
          </button>
        </div>
        {workflows.length > 0 ? (
          <div className="border border-retro-text/10 rounded mb-1">
            {workflows.map((workflow) => (
              <WorkflowDetails key={workflow.name} workflow={workflow} onDraft={handleDraft} />
            ))}
          </div>
        ) : loaded ? (
          <div className="text-[9px] text-retro-text/30 px-1">No workflows available</div>
        ) : null}
        {status && <div className="text-[9px] text-retro-highlight px-1">{status}</div>}
      </div>
    </AccountCard>
  );
}

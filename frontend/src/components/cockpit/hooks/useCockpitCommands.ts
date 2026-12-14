import { type FormEvent, useRef, useState } from "react";
import { API_URL } from "../../../config/constants";
import type { CockpitData } from "../../../hooks/useCockpitData";
import { apiFetch } from "../../../lib/api";
import { useChatStore } from "../../../stores/chatStore";
import type { SessionContinuityState } from "../../../types";
import { buildWorkflowDraft, type WorkflowInfo } from "../../settings/workflowDraft";
import { formatCapabilityAction } from "../cockpitViewHelpers";
import type {
  CapabilityBootstrapResponse,
  CapabilityPreflightResponse,
  DoctorPlanRecord,
  LoggedOperatorError,
  StarterPackInfo,
} from "../cockpitViewTypes";

export interface CockpitCommandsInputs {
  cockpitData: CockpitData;
  onSend: (message: string) => boolean | void | Promise<boolean | void>;
  isAgentBusy: boolean;
  switchSession: (sessionId: string, continuityState?: SessionContinuityState) => Promise<void>;
  setOperatorStatus: (value: string | null) => void;
}

/** Composer, thread and capability commands the cockpit panes share. Moved verbatim from CockpitView (#1529). */
export function useCockpitCommands({ cockpitData, onSend, isAgentBusy, switchSession, setOperatorStatus }: CockpitCommandsInputs) {
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const [composer, setComposer] = useState("");
  const [feedbackState, setFeedbackState] = useState<Record<string, string>>({});
  const [doctorPlans, setDoctorPlans] = useState<DoctorPlanRecord[]>([]);
  const submitDisabled = isAgentBusy || !composer.trim();

  function appendOperatorFeed(summary: string, status: "info" | "success" | "failed") {
    setOperatorStatus(
      status === "failed"
        ? `Action failed: ${summary}`
        : status === "success"
          ? summary
          : `Action recorded: ${summary}`,
    );
  }

  function rememberDoctorPlan(plan: Omit<DoctorPlanRecord, "id" | "createdAt">) {
    const next: DoctorPlanRecord = {
      ...plan,
      id: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
      createdAt: new Date().toISOString(),
    };
    setDoctorPlans((current) => [next, ...current].slice(0, 6));
  }

  async function sendFeedback(interventionId: string, feedbackType: "helpful" | "not_helpful") {
    setFeedbackState((current) => ({ ...current, [interventionId]: "saving" }));

    try {
      const response = await apiFetch(`${API_URL}/api/observer/interventions/${interventionId}/feedback`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ feedback_type: feedbackType }),
      });
      const payload = await response.json();
      setFeedbackState((current) => ({
        ...current,
        [interventionId]: payload.recorded ? feedbackType : "failed",
      }));
    } catch {
      setFeedbackState((current) => ({ ...current, [interventionId]: "failed" }));
    }
  }


  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    const message = composer.trim();
    if (!message || submitDisabled) return;
    const sent = await onSend(message);
    if (sent !== false) {
      setComposer("");
    }
  }

  function queueComposerDraft(message: string) {
    setComposer(message);
    inputRef.current?.focus();
  }

  async function dismissDesktopNotification(notificationId: string) {
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/${notificationId}/dismiss`, {
        method: "POST",
      });
      if (!response.ok) return;
      await cockpitData.refreshCockpit();
    } catch {
      // ignore
    }
  }

  async function dismissAllDesktopNotifications() {
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/dismiss-all`, {
        method: "POST",
      });
      if (!response.ok) return;
      await cockpitData.refreshCockpit();
    } catch {
      // ignore
    }
  }

  function queueArtifactWorkflowDraft(
    workflow: WorkflowInfo,
    artifactPath: string,
    producedArtifactTypes?: string[],
  ) {
    queueComposerDraft(buildWorkflowDraft(workflow, artifactPath, producedArtifactTypes));
  }

  async function activateStarterPack(pack: StarterPackInfo) {
    setOperatorStatus(`Bootstrapping ${pack.label}...`);
    try {
      const payload = await bootstrapCapability("starter_pack", pack.name, pack.label);
      if (payload.ready) {
        const command = payload.command || pack.sample_prompt;
        if (command) {
          queueComposerDraft(command);
          appendOperatorFeed(`${pack.label} drafted`, "success");
          setOperatorStatus(`${pack.label} drafted to command bar`);
        } else {
          setOperatorStatus(`${pack.label} is ready`);
        }
      }
    } catch {
      // bootstrapCapability already reports failures into the operator surface
    }
  }

  async function openThread(sessionIdToOpen: string | null | undefined) {
    if (!sessionIdToOpen) return false;
    if (useChatStore.getState().sessionId === sessionIdToOpen) {
      return true;
    }
    await switchSession(sessionIdToOpen, "restored");
    const opened = useChatStore.getState().sessionId === sessionIdToOpen;
    if (!opened) {
      setOperatorStatus("Unable to open that thread.");
    }
    return opened;
  }

  async function queueThreadDraft(message: string, sessionIdToOpen?: string | null) {
    if (sessionIdToOpen) {
      const opened = await openThread(sessionIdToOpen);
      if (!opened) return;
    }
    queueComposerDraft(message);
  }

  async function preflightCapability(targetType: "runbook" | "workflow" | "starter_pack", name: string) {
    const response = await apiFetch(
      `${API_URL}/api/capabilities/preflight?target_type=${encodeURIComponent(targetType)}&name=${encodeURIComponent(name)}`,
    );
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(payload?.detail || "Capability preflight failed");
    }
    return payload as CapabilityPreflightResponse;
  }

  async function bootstrapCapability(
    targetType: "runbook" | "workflow" | "starter_pack",
    name: string,
    label: string,
    preflight?: CapabilityPreflightResponse | null,
  ) {
    const response = await apiFetch(`${API_URL}/api/capabilities/bootstrap`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_type: targetType, name }),
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok || !payload) {
      const detail = payload?.detail || `Failed to bootstrap ${label}`;
      setOperatorStatus(detail);
      appendOperatorFeed(detail, "failed");
      const error = new Error(detail) as LoggedOperatorError;
      error.operatorLogged = true;
      throw error;
    }
    const result = payload as CapabilityBootstrapResponse;
    await cockpitData.refreshCockpit();
    rememberDoctorPlan({
      label,
      source: targetType,
      availability: result.availability,
      blockingReasons: result.blocking_reasons ?? [],
      autorepairActions: preflight?.autorepair_actions ?? [],
      recommendedActions: preflight?.recommended_actions ?? [],
      manualActions: result.manual_actions ?? [],
      appliedActions: (result.applied_actions ?? []).map((action) => formatCapabilityAction(action)),
      command: result.command ?? preflight?.command ?? null,
      riskLevel: result.risk_level ?? preflight?.risk_level ?? null,
      executionBoundaries: result.execution_boundaries ?? preflight?.execution_boundaries ?? [],
    });
    if (result.applied_actions?.length) {
      appendOperatorFeed(
        `${label}: ${result.applied_actions.map((action) => formatCapabilityAction(action)).join(" · ")}`,
        result.ready ? "success" : "info",
      );
    }
    if (!result.ready && result.manual_actions?.length) {
      appendOperatorFeed(
        `${label}: ${result.manual_actions.map((action) => formatCapabilityAction(action)).join(" · ")}`,
        "info",
      );
    }
    if (result.ready) {
      setOperatorStatus(`${label} ready`);
    } else {
      setOperatorStatus(
        result.blocking_reasons?.[0]
          ? `${label} still blocked: ${result.blocking_reasons[0]}`
          : `${label} still blocked`,
      );
    }
    return result;
  }

  return {
    inputRef, composer, setComposer, feedbackState, doctorPlans, submitDisabled, appendOperatorFeed,
    rememberDoctorPlan, sendFeedback, handleSubmit, queueComposerDraft, dismissDesktopNotification,
    dismissAllDesktopNotifications, queueArtifactWorkflowDraft, activateStarterPack, openThread,
    queueThreadDraft, preflightCapability, bootstrapCapability,
  };
}

export type CockpitCommands = ReturnType<typeof useCockpitCommands>;

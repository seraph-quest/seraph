import type { ReactNode } from "react";
import type { CapabilityActions } from "../../../hooks/useCapabilityActions";
import type { WorkflowRuns } from "../../../hooks/useWorkflowRuns";
import { readActionList } from "../cockpitViewShared";
import type { CapabilityAction, LoggedOperatorError, RunbookInfo } from "../cockpitViewTypes";
import type { WorkflowRunRecord } from "../inspector";
import { workflowCheckpointActions } from "../workflowRunHelpers";
import type { CockpitCommands } from "./useCockpitCommands";

export interface CapabilityRepairInputs {
  wfRuns: WorkflowRuns;
  capActions: CapabilityActions;
  setOperatorStatus: (value: string | null) => void;
  appendOperatorFeed: CockpitCommands["appendOperatorFeed"];
  preflightCapability: CockpitCommands["preflightCapability"];
  bootstrapCapability: CockpitCommands["bootstrapCapability"];
  queueComposerDraft: CockpitCommands["queueComposerDraft"];
}

/** Workflow checkpoint/recovery controls, runbook execution and replay repair. Moved verbatim from CockpitView (#1529). */
export function useCapabilityRepair({
  wfRuns, capActions, setOperatorStatus, appendOperatorFeed, preflightCapability, bootstrapCapability, queueComposerDraft,
}: CapabilityRepairInputs) {
  function renderWorkflowCheckpointControls(
    workflow: WorkflowRunRecord,
    scopeLabel: string,
    keyPrefix: string,
  ) {
    const authority = wfRuns.workflowRecoveryAuthority(workflow);
    return workflowCheckpointActions(workflow).map((action) => (
      <button
        key={`${keyPrefix}:${action.stepId}:${action.label}`}
        className="cockpit-feedback-button"
        disabled={!authority.allowed}
        aria-label={`${action.label} from ${scopeLabel} ${workflow.workflowName}`}
        onClick={() => void wfRuns.queueLiveWorkflowResumePlan(workflow, {
          action: action.kind === "retry_failed_step" ? "retry" : "branch",
          stepId: action.stepId,
          actionHandle: action.actionHandle,
          fallbackDraft: action.draft,
          label: `${scopeLabel} ${workflow.workflowName}`,
        })}
      >
        {action.label}
      </button>
    ));
  }
  function renderWorkflowRecoveryControls(
    workflow: WorkflowRunRecord,
    scopeLabel: string,
    keyPrefix: string,
  ) {
    const failedStep = wfRuns.failedWorkflowStep(workflow);
    const authority = wfRuns.workflowRecoveryAuthority(workflow);
    const controls: ReactNode[] = [];
    if (workflow.retryFromStepDraft) {
      controls.push(
        <button
          key={`${keyPrefix}:retry-step`}
          className="cockpit-feedback-button"
          disabled={!authority.allowed}
          aria-label={`Retry step for ${scopeLabel} ${workflow.workflowName}`}
          onClick={() => void wfRuns.queueLiveWorkflowResumePlan(workflow, {
            action: "retry",
            stepId: failedStep?.id ?? workflow.resumeFromStep,
            fallbackDraft: workflow.retryFromStepDraft,
            label: `${scopeLabel} ${workflow.workflowName}`,
          })}
        >
          Retry Step
        </button>,
      );
    }
    if (workflow.replayAllowed === false && workflow.replayRecommendedActions?.length) {
      controls.push(
        <button
          key={`${keyPrefix}:repair-replay`}
          className="cockpit-feedback-button"
          disabled={!authority.allowed}
          aria-label={`Repair replay for ${scopeLabel} ${workflow.workflowName}`}
          onClick={() => void repairWorkflowReplay(workflow)}
        >
          Repair Replay
        </button>,
      );
    }
    if (failedStep?.recoveryActions?.length) {
      controls.push(
        <button
          key={`${keyPrefix}:repair-step:${failedStep.id}`}
          className="cockpit-feedback-button"
          disabled={!authority.allowed}
          aria-label={`Repair step ${failedStep.id} for ${scopeLabel} ${workflow.workflowName}`}
          onClick={() => void capActions.runCapabilityActions(readActionList(failedStep.recoveryActions), `${workflow.workflowName} ${failedStep.id}`, workflow)}
        >
          Repair Step
        </button>,
      );
    }
    return controls;
  }

  async function executeRunbook(runbook: RunbookInfo) {
    setOperatorStatus(`Preflighting ${runbook.label}...`);
    try {
      const preflight = await preflightCapability("runbook", runbook.id);
      if (!preflight.ready) {
        const bootstrap = await bootstrapCapability("runbook", runbook.id, runbook.label, preflight);
        if (bootstrap.ready && bootstrap.command) {
          queueComposerDraft(bootstrap.command);
          appendOperatorFeed(`${runbook.label} drafted`, "success");
        }
        return;
      }
      if (preflight.command) {
        queueComposerDraft(preflight.command);
        setOperatorStatus(`${runbook.label} drafted to command bar`);
        appendOperatorFeed(`${runbook.label} drafted`, "success");
      } else if (runbook.action) {
        await capActions.runCapabilityAction(runbook.action);
      }
    } catch (error) {
      const message = error instanceof Error ? error.message : "Capability preflight failed";
      if (!(error instanceof Error && (error as LoggedOperatorError).operatorLogged)) {
        setOperatorStatus(message);
        appendOperatorFeed(message, "failed");
      }
    }
  }

  async function repairWorkflowReplay(workflow: WorkflowRunRecord) {
    const actions: CapabilityAction[] = Array.isArray(workflow.replayRecommendedActions)
      ? workflow.replayRecommendedActions.flatMap((item) => {
          if (
            !item
            || typeof item !== "object"
            || typeof item.type !== "string"
            || typeof item.label !== "string"
          ) {
            return [];
          }
          return [item as unknown as CapabilityAction];
        })
      : [];
    if (!actions.length) {
      setOperatorStatus(`No replay repair actions available for ${workflow.workflowName}`);
      appendOperatorFeed(`No replay repair actions available for ${workflow.workflowName}`, "failed");
      return;
    }
    await capActions.runCapabilityActions(actions, `${workflow.workflowName} replay`, workflow);
  }

  return { renderWorkflowCheckpointControls, renderWorkflowRecoveryControls, executeRunbook, repairWorkflowReplay };
}

export type CapabilityRepair = ReturnType<typeof useCapabilityRepair>;

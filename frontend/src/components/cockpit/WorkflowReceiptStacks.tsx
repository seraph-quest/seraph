// Workflow inspector receipt stacks of the cockpit (#1516): pending approval
// context, artifact outputs, effect/readback receipts and step-focus controls,
// split out of CockpitView. Behaviour and DOM are unchanged.
import { approvalActionLabel, formatAge, readActionList, workflowStepSummary } from "./cockpitViewShared";
import { redactApprovalText } from "./cockpitAuthority";
import type { CapabilityAction, PendingApproval } from "./cockpitViewTypes";
import type { WorkflowInfo } from "../settings/workflowDraft";
import type { ArtifactRecord, WorkflowRunRecord, WorkflowStepRecord } from "./inspector";

export interface WorkflowReceiptStacksProps {
  workflow: WorkflowRunRecord;
  workflowName: string;
  approval: PendingApproval | null;
  recoveryAllowed: boolean;
  checkpointDraftByStep: Map<string, string>;
  stepFocusRecords: WorkflowStepRecord[];
  workflowDefinitionByName: Map<string, WorkflowInfo>;
  compatibleArtifactWorkflows: (
    artifactPath: string,
    producedArtifactTypes?: string[],
    excludeWorkflowNames?: string[],
  ) => WorkflowInfo[];
  onInspectArtifact: (artifact: ArtifactRecord) => void;
  onQueueComposerDraft: (message: string) => void;
  onQueueArtifactWorkflowDraft: (workflow: WorkflowInfo, artifactPath: string, producedArtifactTypes?: string[]) => void;
  onQueueLiveResumePlan: (
    workflow: WorkflowRunRecord | null | undefined,
    options: {
      action?: string;
      stepId?: string | null;
      actionHandle?: Record<string, unknown> | null;
      fallbackDraft?: string | null;
      fallbackThreadId?: string | null;
      label?: string;
    },
  ) => Promise<void>;
  onOpenThread: (sessionIdToOpen: string | null | undefined) => Promise<boolean>;
  onApprovalDecision: (approval: PendingApproval, decision: "approve" | "deny") => Promise<void>;
  approvalActionDisabled: (approval: PendingApproval | null | undefined) => boolean;
  onQueueWorkflowStepContext: (workflow: WorkflowRunRecord, step: WorkflowStepRecord) => void;
  onRunCapabilityActions: (
    actions: CapabilityAction[],
    label: string,
    workflow?: WorkflowRunRecord | null,
  ) => Promise<void>;
}

export function WorkflowReceiptStacks({
  workflow,
  workflowName,
  approval,
  recoveryAllowed,
  checkpointDraftByStep,
  stepFocusRecords,
  workflowDefinitionByName,
  compatibleArtifactWorkflows,
  onInspectArtifact,
  onQueueComposerDraft,
  onQueueArtifactWorkflowDraft,
  onQueueLiveResumePlan,
  onOpenThread,
  onApprovalDecision,
  approvalActionDisabled,
  onQueueWorkflowStepContext,
  onRunCapabilityActions,
}: WorkflowReceiptStacksProps) {
  return (
    <>
      {approval && (
            <div className="cockpit-inspector-stack">
              <div className="cockpit-inspector-stack-row">
                <div className="cockpit-key">pending approval</div>
                <div className="cockpit-value">
                  approval context · {redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}
                  {approval.thread_label
                    ? ` · ${approval.thread_label}`
                    : approval.thread_id
                      ? ` · thread ${approval.thread_id.slice(0, 6)}`
                      : ""}
                  {` · ${approval.risk_level} risk`}
                </div>
                  {approval.resume_message && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue approval context for ${workflowName}`}
                      onClick={() => void onQueueLiveResumePlan(workflow, {
                        action: "resume",
                      fallbackDraft: redactApprovalText(
                        approval.resume_message,
                        approval.approval_scope ?? approval.approval_context,
                      ),
                        fallbackThreadId: approval.thread_id ?? approval.session_id,
                        label: workflowName,
                      })}
                    >
                      Continue
                    </button>
                )}
                {(() => {
                  const threadTarget = approval.thread_id ?? approval.session_id;
                  if (!threadTarget) return null;
                  return (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Open approval thread for ${workflowName}`}
                      onClick={() => void onOpenThread(threadTarget)}
                    >
                      Open Thread
                    </button>
                  );
                })()}
                <button
                  className="cockpit-feedback-button"
                  aria-label={`${approvalActionLabel(approval)} approval context for ${workflowName}`}
                  disabled={approvalActionDisabled(approval)}
                  onClick={() => void onApprovalDecision(approval, "approve")}
                >
                  {approvalActionLabel(approval)}
                </button>
                <button
                  className="cockpit-feedback-button"
                  aria-label={`Deny approval context for ${workflowName}`}
                  disabled={approvalActionDisabled(approval)}
                  onClick={() => void onApprovalDecision(approval, "deny")}
                >
                  Deny
                </button>
              </div>
            </div>
      )}
      {workflow.artifacts.length > 0 && (
            <div className="cockpit-inspector-stack">
              {workflow.artifacts.slice(0, 3).map((artifact) => {
                const compatible = compatibleArtifactWorkflows(
                  artifact.filePath,
                  workflowDefinitionByName.get(workflow.workflowName)?.output_surface_artifact_types,
                  [workflow.workflowName, workflow.toolName],
                ).slice(0, 1);
                return (
                  <div key={`${workflow.id}:artifact:${artifact.id}`} className="cockpit-inspector-stack-row">
                    <div className="cockpit-key">artifact output</div>
                    <div className="cockpit-value">
                      artifact output · {artifact.filePath} · {artifact.source} · {formatAge(artifact.createdAt)}
                    </div>
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Inspect artifact output ${artifact.filePath}`}
                      onClick={() => onInspectArtifact(artifact)}
                    >
                      Inspect
                    </button>
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use artifact output ${artifact.filePath}`}
                      onClick={() =>
                        onQueueComposerDraft(
                          `Use the workspace file "${artifact.filePath}" as context for the next action.`,
                        )
                      }
                    >
                      Use
                    </button>
                    {compatible.map((compatibleWorkflow) => (
                      <button
                        key={`${workflow.id}:${artifact.id}:${compatibleWorkflow.name}`}
                        className="cockpit-feedback-button"
                        aria-label={`Run ${compatibleWorkflow.name} from artifact output ${artifact.filePath}`}
                        onClick={() => onQueueArtifactWorkflowDraft(compatibleWorkflow, artifact.filePath)}
                      >
                        Run {compatibleWorkflow.name}
                      </button>
                    ))}
                  </div>
                );
              })}
              {workflow.artifacts.length > 3 && (
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">artifact output</div>
                  <div className="cockpit-value">
                    {workflow.artifacts.length - 3} more artifact outputs remain available in Recent outputs.
                  </div>
                </div>
              )}
            </div>
      )}
      {Boolean(workflow.effectReceipts?.length) && (
            <div className="cockpit-inspector-stack" aria-label="Workflow effect and readback receipts">
              {workflow.effectReceipts?.map((receipt, index) => (
                <div key={`${workflow.id}:effect:${receipt.effectIdDigest ?? index}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{receipt.receiptKind === "readback" ? "readback receipt" : "effect receipt"}</div>
                  <div className="cockpit-value">
                    {receipt.effectType ?? "workflow effect"} · {receipt.status ?? "status unavailable"}
                    {receipt.reconciliationStatus ? ` · reconciliation ${receipt.reconciliationStatus}` : ""}
                    {receipt.reconciled === true ? " · reconciled" : ""}
                    {receipt.exists === true ? " · target exists" : receipt.exists === false ? " · target missing" : ""}
                  </div>
                  {receipt.effectIdDigest && <div className="cockpit-value">effect reference digest {receipt.effectIdDigest}</div>}
                  {receipt.artifactId && <div className="cockpit-value">artifact {receipt.artifactId}</div>}
                  {receipt.childJobId && <div className="cockpit-value">child workflow run {receipt.childJobId}</div>}
                  {receipt.targetPath && <div className="cockpit-value">readback path {receipt.targetPath}</div>}
                  {receipt.targetDigest && <div className="cockpit-value">target SHA-256 {receipt.targetDigest}</div>}
                  {receipt.contentSha256 && <div className="cockpit-value">artifact SHA-256 {receipt.contentSha256}</div>}
                  {receipt.readbackDigest && <div className="cockpit-value">readback SHA-256 {receipt.readbackDigest}</div>}
                  {receipt.recordedAt && <div className="cockpit-value">recorded {formatAge(receipt.recordedAt)}</div>}
                </div>
              ))}
            </div>
      )}
      {stepFocusRecords.length > 0 && (
            <div className="cockpit-inspector-stack">
              {stepFocusRecords.map((step) => {
                const checkpointDraft = checkpointDraftByStep.get(step.id) ?? null;
                const outputPath = step.artifactPaths[0] ?? null;
                const compatible = outputPath
                  ? compatibleArtifactWorkflows(
                      outputPath,
                      workflowDefinitionByName.get(workflow.workflowName)?.output_surface_artifact_types,
                      [workflow.workflowName, workflow.toolName],
                    ).slice(0, 1)
                  : [];
                return (
                  <div key={`${workflow.id}:step-focus:${step.id}`} className="cockpit-inspector-stack-row">
                    <div className="cockpit-key">{`step ${step.index + 1}`}</div>
                    <div className="cockpit-value">
                      {step.tool} · {workflowStepSummary(step)}
                    </div>
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use step context ${step.id} for ${workflowName}`}
                      onClick={() => onQueueWorkflowStepContext(workflow, step)}
                    >
                      Use Context
                    </button>
                      {checkpointDraft && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Plan retry for step ${step.id} in ${workflowName}`}
                          onClick={() => void onQueueLiveResumePlan(workflow, {
                            action: "retry",
                            stepId: step.id,
                            fallbackDraft: checkpointDraft,
                            label: workflowName,
                          })}
                        >
                          Plan Retry
                        </button>
                      )}
                    {step.recoveryActions?.length ? (
                      <button
                        className="cockpit-feedback-button"
                        disabled={!recoveryAllowed}
                        aria-label={`Repair step ${step.id} in ${workflowName}`}
                        onClick={() => void onRunCapabilityActions(readActionList(step.recoveryActions), `${workflow.workflowName} ${step.id}`, workflow)}
                      >
                        Repair
                      </button>
                    ) : null}
                    {outputPath && (
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Use step output ${outputPath}`}
                        onClick={() => onQueueComposerDraft(`Use the workspace file "${outputPath}" as context for the next action.`)}
                      >
                        Use Output
                      </button>
                    )}
                    {outputPath && compatible.map((compatibleWorkflow) => (
                      <button
                        key={`${workflow.id}:${step.id}:${compatibleWorkflow.name}`}
                        className="cockpit-feedback-button"
                        aria-label={`Run ${compatibleWorkflow.name} from step output ${outputPath}`}
                        onClick={() => onQueueArtifactWorkflowDraft(compatibleWorkflow, outputPath)}
                      >
                        Run {compatibleWorkflow.name}
                      </button>
                    ))}
                  </div>
                );
              })}
            </div>
      )}
    </>
  );
}

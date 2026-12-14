import type { ReactNode, RefObject } from "react";

import { formatInspectorValue, type WorkflowRunRecord } from "./inspector";
import { displayApprovalOwnerMetadata, displayApprovalScopeTarget, redactApprovalText, redactIdentifier } from "./cockpitAuthority";
import {
  approvalActionLabel,
  buildWorkflowReplayDraft,
  formatAge,
  formatContinuityLabel,
  isLocalHostExecutionApproval,
  readActionList,
  replayBlockCopy,
  shortIdentifier,
  workflowResumeDetails,
} from "./cockpitViewShared";
import { VerifiedResultPreview } from "./VerifiedResultPreview";
import { PartialArtifactReceiptPanel } from "./PartialArtifactReceiptPanel";
import { WorkflowReceiptStacks } from "./WorkflowReceiptStacks";
import { type BoardArtifactRecord } from "./boardBoundResults";
import { workflowCheckpointActions } from "./workflowRunHelpers";
import { type CapabilityAction, type GuardianContinuityIntervention, type InspectorSelection } from "./cockpitViewTypes";
import type { WorkflowInfo } from "../settings/workflowDraft";
import type { Approvals } from "../../hooks/useApprovals";
import type { ArtifactActions } from "../../hooks/useArtifactActions";
import type { ArtifactLineage } from "../../hooks/useArtifactLineage";
import type { CapabilityActions } from "../../hooks/useCapabilityActions";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { ExtensionStudioState } from "../../hooks/useExtensionStudio";
import type { WorkflowRuns } from "../../hooks/useWorkflowRuns";

export interface InspectorPaneProps {
  wfRuns: WorkflowRuns;
  approvals: Approvals;
  studio: ExtensionStudioState;
  capActions: CapabilityActions;
  cockpitData: CockpitData;
  artifactActions: ArtifactActions;
  artifactLineage: ArtifactLineage;
  selectedInspector: InspectorSelection | null;
  setSelectedInspector: (selection: InspectorSelection | null) => void;
  feedbackState: Record<string, string>;
  partialReceiptElement: RefObject<HTMLDivElement | null>;
  renderWorkflowCheckpointControls: (workflow: WorkflowRunRecord, scopeLabel: string, keyPrefix: string) => ReactNode;
  renderWorkflowRecoveryControls: (workflow: WorkflowRunRecord, scopeLabel: string, keyPrefix: string) => ReactNode;
  queueComposerDraft: (message: string) => void;
  queueArtifactWorkflowDraft: (
    workflow: WorkflowInfo,
    artifactPath: string,
    producedArtifactTypes?: string[],
  ) => void;
  openThread: (sessionIdToOpen: string | null | undefined) => Promise<boolean>;
  interventionsForWorkflow: (workflow: WorkflowRunRecord) => GuardianContinuityIntervention[];
  setSettingsPanelOpen: (open: boolean) => void;
}

export function InspectorPane(props: InspectorPaneProps) {
  const {
    wfRuns,
    approvals,
    studio,
    capActions,
    cockpitData,
    artifactActions,
    artifactLineage,
    selectedInspector,
    setSelectedInspector,
    feedbackState,
    partialReceiptElement,
    renderWorkflowCheckpointControls,
    renderWorkflowRecoveryControls,
    queueComposerDraft,
    queueArtifactWorkflowDraft,
    openThread,
    interventionsForWorkflow,
    setSettingsPanelOpen,
  } = props;


    if (!selectedInspector) {
      return (
        <div className="cockpit-empty">
          Pick a run, approval, event or recent result and its details appear here.
        </div>
      );
    }

    let title = "";
    let meta = "";
    let body = "";
    let details: Record<string, unknown> = {};
    const selectedWorkflow = selectedInspector?.kind === "workflow"
      ? wfRuns.resolveWorkflowRun(selectedInspector.workflow)
      : null;
    const selectedWorkflowAuthority = selectedWorkflow ? wfRuns.workflowRecoveryAuthority(selectedWorkflow) : null;
    const selectedWorkflowApproval = selectedWorkflow ? approvals.approvalForWorkflow(selectedWorkflow) : null;
    const selectedWorkflowLatestBranch = selectedWorkflow ? wfRuns.workflowLatestBranchRun(selectedWorkflow) : null;
    const selectedWorkflowBestContinuation = selectedWorkflow ? wfRuns.workflowBestContinuationRun(selectedWorkflow) : null;
    const selectedWorkflowCheckpointActions = selectedWorkflow ? workflowCheckpointActions(selectedWorkflow) : [];
    const selectedWorkflowHistorySummary = selectedWorkflow ? wfRuns.workflowHistorySummary(selectedWorkflow) : [];
    const selectedBrowserArtifact = selectedInspector.kind === "artifact"
      ? selectedInspector.artifact
      : null;
    const selectedBrowserResult = selectedBrowserArtifact?.browserResult ?? null;
    const browserResultRequested = selectedBrowserArtifact?.browserResultRequested === true;
    const selectedCalendarResult = selectedBrowserArtifact?.calendarResult ?? null;
    const calendarResultRequested = selectedBrowserArtifact?.calendarResultRequested === true;
    const selectedWorkflowName = selectedWorkflow?.workflowName ?? "workflow";
    const selectedWorkflowCheckpointDraftByStep = new Map(
      selectedWorkflowCheckpointActions.map((action) => [action.stepId, action.draft]),
    );
    const selectedWorkflowStepFocusRecords = selectedWorkflow
      ? artifactActions.workflowStepFocusRecords(selectedWorkflow)
      : [];

    if (selectedInspector.kind === "approval") {
      const approval = selectedInspector.approval;
      const owner = displayApprovalOwnerMetadata(approval);
      const localHostApproval = isLocalHostExecutionApproval(approval);
      const approvalScope = approval.approval_scope ?? approval.approval_context;
      const approvalScopeAction = approvalScope
        && typeof approvalScope === "object"
        && !Array.isArray(approvalScope)
        && typeof approvalScope.action === "string"
        ? approvalScope.action.trim()
        : null;
      const approvalScopeDisplay = [
        approvalScopeAction ? `action ${approvalScopeAction}` : null,
        ...displayApprovalScopeTarget(approvalScope),
      ].filter((value): value is string => Boolean(value)).join(" · ") || "unavailable";
      title = approval.tool_name;
      meta = `${approval.risk_level} approval${localHostApproval ? " · host execution" : ""}`;
      body = `approval request · ${redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}`;
      details = {
        approval_id: approval.id,
        session_id: approval.session_id ?? "n/a",
        thread: approval.thread_label ?? approval.thread_id ?? approval.session_id ?? "n/a",
        status: approval.status,
        resolution: approvals.approvalState[approval.id] ?? "pending",
        resume_message: approval.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : "n/a",
        extension_id: approval.extension_id ?? "n/a",
        extension_display_name: approval.extension_display_name ?? "n/a",
        extension_action: approval.extension_action ?? "n/a",
        package_path: approval.package_path ?? "n/a",
        lifecycle_boundaries: approval.lifecycle_boundaries ?? [],
        permissions: approval.permissions ?? {},
        permission_boundary: localHostApproval
          ? "Approve local tests on this host · host-user filesystem/network/resource access is visible; no isolation guarantee"
          : "n/a",
        approval_scope: approvalScopeDisplay,
        bound_revision: approval.goal_revision ?? approval.plan_revision ?? "unavailable",
        authority: approvals.approvalActionAllowed(approval) ? "ready" : "locked",
        owner_principal: owner.principal,
        owner_session: owner.session,
        owner_source: owner.source,
        approval_expiry: owner.expiry,
        current_operator_session: redactIdentifier(cockpitData.operatorAuth.sessionId),
        current_operator_expiry: cockpitData.operatorAuth.expiresAt ?? "unavailable",
      };
    } else if (selectedInspector.kind === "workflow") {
      const workflow = selectedWorkflow!;
      const linkedInterventions = interventionsForWorkflow(workflow);
      const childRuns = wfRuns.workflowChildRuns(workflow);
      const peerRuns = wfRuns.workflowPeerRuns(workflow);
      const familyRuns = wfRuns.workflowFamilyRuns(workflow);
      title = workflow.workflowName;
      meta = `${workflow.status} · ${workflow.artifacts.length} artifacts`;
      body = workflow.summary;
      details = {
        tool_name: workflow.toolName,
        session_id: workflow.sessionId ?? "n/a",
        thread: workflow.threadLabel ?? workflow.threadId ?? "ambient",
        status: workflow.status,
        run_fingerprint: workflow.runFingerprint ?? "n/a",
        run_identity: workflow.runIdentity ?? "n/a",
        parent_run_identity: workflow.parentRunIdentity ?? "none",
        root_run_identity: workflow.rootRunIdentity ?? "n/a",
        branch_kind: workflow.branchKind ?? "none",
        branch_depth: workflow.branchDepth ?? 0,
        supervision_state: wfRuns.workflowSupervisionLabel(workflow),
        branch_child_count: childRuns.length,
        branch_peer_count: peerRuns.length,
        branch_family_size: familyRuns.length,
        risk_level: workflow.riskLevel ?? "unknown",
        execution_boundaries: workflow.executionBoundaries ?? [],
        accepts_secret_refs: workflow.acceptsSecretRefs ?? false,
        step_tools: workflow.stepTools,
        step_records: workflow.stepRecords ?? [],
        continued_error_steps: workflow.continuedErrorSteps,
        checkpoint_context_available: workflow.checkpointContextAvailable ?? false,
        artifact_paths: workflow.artifactPaths,
        pending_approval: selectedWorkflowApproval ? selectedWorkflowApproval.id : "none",
        pending_approval_count: workflow.pendingApprovalCount ?? 0,
        pending_approvals: workflow.pendingApprovals
          ?.map((item) => redactApprovalText(item.summary, item.approvalScope ?? item.approvalContext))
          .join(" | ") || "none",
        replay_allowed: workflow.replayAllowed ?? false,
        replay_block_reason: workflow.replayBlockReason ?? "none",
        availability: workflow.availability ?? "unknown",
        replay_inputs: workflow.replayInputs ?? {},
        replay_recommended_actions: workflow.replayRecommendedActions ?? [],
        resume_from_step: workflow.resumeFromStep ?? "n/a",
        resume_checkpoint_label: workflow.resumeCheckpointLabel ?? "n/a",
        retry_from_step_draft: workflow.retryFromStepDraft ?? "n/a",
        timeline: workflow.timeline ?? [],
        linked_interventions: linkedInterventions.length,
      };
    } else if (selectedInspector.kind === "intervention") {
      const intervention = selectedInspector.intervention;
      title = intervention.intervention_type;
      meta = `${formatContinuityLabel(intervention.continuity_surface)} · ${formatAge(intervention.updated_at)}`;
      body = intervention.content_excerpt;
      details = {
        intervention_id: intervention.id,
        feedback: feedbackState[intervention.id] ?? intervention.feedback_type ?? "unrated",
        policy_action: intervention.policy_action,
        policy_reason: intervention.policy_reason,
        delivery_decision: intervention.delivery_decision ?? "n/a",
        latest_outcome: intervention.latest_outcome,
        continuity_surface: intervention.continuity_surface,
        transport: intervention.transport ?? "n/a",
      };
    } else if (selectedInspector.kind === "trace") {
      const message = selectedInspector.message;
      const relatedAudit = cockpitData.auditEvents.find((event) => event.tool_name === message.toolUsed);
      title = message.toolUsed ?? "trace step";
      meta = `step ${message.stepNumber ?? "?"}`;
      body = message.content;
      details = {
        tool: message.toolUsed ?? "n/a",
        related_audit: relatedAudit?.summary ?? "none",
        risk_level: relatedAudit?.risk_level ?? "n/a",
      };
    } else if (selectedInspector.kind === "audit") {
      const event = selectedInspector.event;
      title = event.tool_name ?? event.event_type;
      meta = `${event.event_type} · ${event.risk_level}`;
      body = event.summary;
      details = event.details ?? {};
    } else if (selectedInspector.kind === "operator") {
      const entity = selectedInspector.entity;
      title = entity.name;
      meta = entity.meta;
      body = entity.summary;
      details = entity.details;
    } else {
      const artifact = selectedInspector.artifact;
      title = artifact.filePath;
      meta = artifact.source;
      body = artifact.summary;
      details = {
        artifact_id: artifact.id,
        artifact_type: artifact.artifactType ?? "n/a",
        content_sha256: artifact.contentSha256 ?? "n/a",
        file_path: artifact.filePath,
        session_id: artifact.sessionId ?? "n/a",
        created_at: artifact.createdAt,
        ...(artifact.browserResultRequested
          ? { browser_result_status: artifact.browserResult ? "available" : "unavailable" }
          : {}),
        ...(artifact.calendarResultRequested
          ? { calendar_result_status: artifact.calendarResult ? "available" : "unavailable" }
          : {}),
      };
    }

    return (
      <div className="cockpit-inspector">
        <div className="cockpit-inspector-title">{title}</div>
        <div className="cockpit-inspector-meta">{meta}</div>
        <div className="cockpit-inspector-body">{body}</div>
        {selectedInspector.kind === "workflow" && selectedWorkflow && (
          <div className="cockpit-feedback-row">
            {selectedWorkflow.replayAllowed !== false ? (
              <>
	                <button
	                  className="cockpit-feedback-button"
	                  disabled={!selectedWorkflowAuthority?.allowed}
	                  onClick={() => void wfRuns.queueLiveWorkflowResumePlan(selectedWorkflow, {
	                    action: "replay",
	                    fallbackDraft: selectedWorkflow.replayDraft ?? buildWorkflowReplayDraft(selectedWorkflow),
	                    label: selectedWorkflow.workflowName,
	                  })}
	                >
	                  {selectedWorkflow.executionBoundaries?.length
	                    ? "Plan Boundary-Aware Rerun"
	                    : "Plan Rerun"}
	                </button>
                {(() => {
                  const checkpointActions = selectedWorkflowCheckpointActions.slice(0, 2);
                  if (checkpointActions.length > 0) {
                    return checkpointActions.map((action) => (
                      <button
                        key={`${selectedWorkflow.id}:${action.stepId}`}
                        className="cockpit-feedback-button"
                        disabled={!selectedWorkflowAuthority?.allowed}
                        onClick={() => void wfRuns.queueLiveWorkflowResumePlan(selectedWorkflow, {
                          action: action.kind === "retry_failed_step" ? "retry" : "branch",
                          stepId: action.stepId,
                          actionHandle: action.actionHandle,
                          fallbackDraft: action.draft,
                          label: selectedWorkflow.workflowName,
                        })}
                      >
                        {action.label}
                      </button>
                    ));
                  }
                  if (!selectedWorkflow.retryFromStepDraft) {
                    return null;
                  }
                  return (
                    <button
                      className="cockpit-feedback-button"
                      disabled={!selectedWorkflowAuthority?.allowed}
                      onClick={() => void wfRuns.queueLiveWorkflowResumePlan(selectedWorkflow, {
                        action: "retry",
                        stepId: selectedWorkflow.resumeFromStep,
                        fallbackDraft: selectedWorkflow.retryFromStepDraft ?? buildWorkflowReplayDraft(selectedWorkflow),
                        label: selectedWorkflow.workflowName,
                      })}
                    >
                      Retry From Step
                    </button>
                  );
                })()}
                {studio.studioEntryForWorkflowRun(selectedWorkflow) && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => studio.openExtensionStudio(studio.studioEntryForWorkflowRun(selectedWorkflow))}
                  >
                    Open Studio
                  </button>
                )}
                {selectedWorkflowLatestBranch && (
                  <>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => wfRuns.inspectWorkflowRun(selectedWorkflowLatestBranch)}
                    >
                      Open Latest Branch
                    </button>
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => wfRuns.continueWorkflowRun(selectedWorkflowLatestBranch)}
                    >
                      Continue Latest Branch
                    </button>
                  </>
                )}
              </>
            ) : (
              <span className="cockpit-feedback-status">
                Replay blocked: {replayBlockCopy(selectedWorkflow.replayBlockReason)}
              </span>
            )}
            {selectedWorkflowApproval && (
              <>
                <button
                  className="cockpit-feedback-button"
                  disabled={approvals.approvalActionDisabled(selectedWorkflowApproval)}
                  onClick={() => void approvals.handleApprovalDecision(selectedWorkflowApproval, "approve")}
                >
                  {approvalActionLabel(selectedWorkflowApproval)}
                </button>
                <button
                  className="cockpit-feedback-button"
                  disabled={approvals.approvalActionDisabled(selectedWorkflowApproval)}
                  onClick={() => void approvals.handleApprovalDecision(selectedWorkflowApproval, "deny")}
                >
                  Deny
                </button>
              </>
            )}
            {selectedWorkflow.threadId && (
              <button
                className="cockpit-feedback-button"
                onClick={() => void openThread(selectedWorkflow.threadId)}
              >
                Open Thread
              </button>
            )}
            {selectedWorkflow.artifactPaths[0] && (
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  queueComposerDraft(
                    `Use the workspace file "${selectedWorkflow.artifactPaths[0]}" as context for the next action.`,
                  )
                }
              >
                Use Output
              </button>
            )}
              {selectedWorkflow.artifactPaths[0]
                && wfRuns.compatibleArtifactWorkflows(
                  selectedWorkflow.artifactPaths[0]!,
                  wfRuns.workflowDefinitionByName.get(selectedWorkflow.workflowName)?.output_surface_artifact_types,
                  [selectedWorkflow.workflowName, selectedWorkflow.toolName],
                ).slice(0, 2).map((workflow) => (
                  <button
                    key={`${selectedWorkflow.id}:${workflow.name}`}
                    className="cockpit-feedback-button"
                    onClick={() =>
                      queueArtifactWorkflowDraft(
                        workflow,
                        selectedWorkflow.artifactPaths[0]!,
                        wfRuns.workflowDefinitionByName.get(selectedWorkflow.workflowName)?.output_surface_artifact_types,
                      )
                    }
                  >
                    Run {workflow.name}
                  </button>
                ))}
            {selectedWorkflow.approvalRecoveryMessage && (
              <span className="cockpit-feedback-status">
                {selectedWorkflow.approvalRecoveryMessage}
              </span>
            )}
            {selectedWorkflow.continuedErrorSteps.length > 0
              && selectedWorkflow.checkpointContextAvailable === false && (
              <span className="cockpit-feedback-status">
                Checkpoint state was not persisted for this failure. Only a full rerun is currently safe.
              </span>
            )}
            {selectedWorkflow.parentRunIdentity && (
              <button
                className="cockpit-feedback-button"
                onClick={() => wfRuns.inspectWorkflowRun(wfRuns.workflowRunByIdentity.get(selectedWorkflow.parentRunIdentity ?? ""))}
              >
                Open Parent
              </button>
            )}
            {wfRuns.workflowPeerRuns(selectedWorkflow)[0] && (
              <button
                className="cockpit-feedback-button"
                onClick={() => wfRuns.inspectWorkflowRun(wfRuns.workflowPeerRuns(selectedWorkflow)[0])}
              >
                Open Peer Branch
              </button>
            )}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && workflowResumeDetails(selectedWorkflow).length > 0 && (
          <div className="cockpit-chip-row">
            {workflowResumeDetails(selectedWorkflow).map((detail) => (
              <span key={`${selectedWorkflow.id}:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && (
          <div className="cockpit-chip-row">
            {wfRuns.workflowSupervisionSummary(selectedWorkflow).map((detail) => (
              <span key={`${selectedWorkflow.id}:supervision:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && wfRuns.workflowBranchDebugSummary(selectedWorkflow).length > 0 && (
          <div className="cockpit-chip-row">
            {wfRuns.workflowBranchDebugSummary(selectedWorkflow).map((detail) => (
              <span key={`${selectedWorkflow.id}:branch-debug:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && selectedWorkflowHistorySummary.length > 0 && (
          <div className="cockpit-chip-row">
            {selectedWorkflowHistorySummary.map((detail) => (
              <span key={`${selectedWorkflow.id}:history:${detail}`} className="cockpit-chip">
                {detail}
              </span>
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && (
          <WorkflowReceiptStacks
            workflow={selectedWorkflow}
            workflowName={selectedWorkflowName}
            approval={selectedWorkflowApproval}
            recoveryAllowed={Boolean(selectedWorkflowAuthority?.allowed)}
            checkpointDraftByStep={selectedWorkflowCheckpointDraftByStep}
            stepFocusRecords={selectedWorkflowStepFocusRecords}
            workflowDefinitionByName={wfRuns.workflowDefinitionByName}
            compatibleArtifactWorkflows={wfRuns.compatibleArtifactWorkflows}
            onInspectArtifact={(artifact) => setSelectedInspector({ kind: "artifact", artifact })}
            onQueueComposerDraft={queueComposerDraft}
            onQueueArtifactWorkflowDraft={queueArtifactWorkflowDraft}
            onQueueLiveResumePlan={wfRuns.queueLiveWorkflowResumePlan}
            onOpenThread={openThread}
            onApprovalDecision={approvals.handleApprovalDecision}
            approvalActionDisabled={approvals.approvalActionDisabled}
            onQueueWorkflowStepContext={artifactActions.queueWorkflowStepContext}
            onRunCapabilityActions={capActions.runCapabilityActions}
          />
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && (() => {
          const ancestors = wfRuns.workflowAncestorRuns(selectedWorkflow);
          const childRuns = wfRuns.workflowChildRuns(selectedWorkflow);
          const peerRuns = wfRuns.workflowPeerRuns(selectedWorkflow);
          const branchOriginSummary = wfRuns.workflowBranchOriginSummary(selectedWorkflow);
          const failureLineage = wfRuns.workflowFailureLineage(selectedWorkflow).slice(0, 3);
          const familyOutputs = wfRuns.workflowFamilyArtifactOutputs(selectedWorkflow);
          const selectedWorkflowOutputPath = wfRuns.workflowPrimaryOutputPath(selectedWorkflow);
          if (
            ancestors.length === 0
            && childRuns.length === 0
            && peerRuns.length === 0
            && branchOriginSummary.length === 0
            && !selectedWorkflowBestContinuation
            && failureLineage.length === 0
            && familyOutputs.length === 0
          ) {
            return null;
          }
          return (
            <div className="cockpit-inspector-stack">
              {branchOriginSummary.length > 0 && (
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">branch origin</div>
                  <div className="cockpit-value">{branchOriginSummary.join(" · ")}</div>
                  {selectedWorkflow.parentRunIdentity && (
                    <button
                      className="cockpit-feedback-button"
                      onClick={() => wfRuns.inspectWorkflowRun(wfRuns.workflowRunByIdentity.get(selectedWorkflow.parentRunIdentity ?? ""))}
                    >
                      Open Parent
                    </button>
                  )}
                </div>
              )}
              {selectedWorkflowBestContinuation && (
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">best continuation</div>
                  <div className="cockpit-value">
                    {selectedWorkflowBestContinuation.workflowName}
                    {" · "}
                    {selectedWorkflowBestContinuation.summary}
                    {" · "}
                    {wfRuns.workflowSupervisionLabel(selectedWorkflowBestContinuation)}
                    {" · "}
                    {formatAge(selectedWorkflowBestContinuation.updatedAt)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open best continuation for ${selectedWorkflowName}`}
                    onClick={() => wfRuns.inspectWorkflowRun(selectedWorkflowBestContinuation)}
                  >
                    Open
                  </button>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Continue best continuation for ${selectedWorkflowName}`}
                    onClick={() => wfRuns.continueWorkflowRun(selectedWorkflowBestContinuation)}
                  >
                    Continue
                  </button>
                  {(selectedWorkflowBestContinuation.artifacts[0]?.filePath ?? selectedWorkflowBestContinuation.artifactPaths[0]) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use latest output from best continuation for ${selectedWorkflowName}`}
                      onClick={() => artifactActions.queueWorkflowOutputContext(selectedWorkflowBestContinuation)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && wfRuns.workflowPrimaryOutputPath(selectedWorkflowBestContinuation) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare best continuation output for ${selectedWorkflowName}`}
                      onClick={() => wfRuns.queueWorkflowOutputComparison(selectedWorkflow, selectedWorkflowBestContinuation)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    selectedWorkflowBestContinuation,
                    "best continuation",
                    `${selectedWorkflow.id}:best-continuation`,
                  )}
                  {renderWorkflowRecoveryControls(
                    selectedWorkflowBestContinuation,
                    "best continuation",
                    `${selectedWorkflow.id}:best-continuation`,
                  )}
                </div>
              )}
              {(selectedWorkflowOutputPath || selectedWorkflowBestContinuation || failureLineage.length > 0 || familyOutputs.length > 0) && (
                <div className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">next step</div>
                  <div className="cockpit-value">Bundle current workflow-family state into one continuation-planning draft.</div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Draft next step from workflow family for ${selectedWorkflowName}`}
                    onClick={() => artifactActions.queueWorkflowFamilyPlan(selectedWorkflow)}
                  >
                    Draft Next Step
                  </button>
                </div>
              )}
              {failureLineage.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:failure-lineage:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "failure lineage" : "failure branch"}</div>
                  <div className="cockpit-value">
                    {entry.workflowName} · {entry.summary} · {wfRuns.workflowSupervisionLabel(entry)} · {formatAge(entry.updatedAt)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open failure lineage branch ${entry.workflowName}`}
                    onClick={() => wfRuns.inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  {wfRuns.workflowCanContinue(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue failure lineage branch ${entry.workflowName}`}
                      onClick={() => wfRuns.continueWorkflowRun(entry)}
                    >
                      Continue
                    </button>
                  )}
                  {wfRuns.workflowLatestFailureContext(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use failure context from ${entry.workflowName} failure lineage`}
                      onClick={() => artifactActions.queueWorkflowLatestFailureContext(entry)}
                    >
                      Use Failure
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    index === 0 ? "failure lineage branch" : "failure branch",
                    `${selectedWorkflow.id}:failure-lineage-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    index === 0 ? "failure lineage branch" : "failure branch",
                    `${selectedWorkflow.id}:failure-lineage-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
              {familyOutputs.map((output) => (
                <div key={`${selectedWorkflow.id}:family-output:${output.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">family output</div>
                  <div className="cockpit-value">
                    {output.filePath}
                    {" · "}
                    {output.sourceWorkflow.workflowName}
                    {" · "}
                    {output.sourceLabel}
                    {" · "}
                    {formatAge(output.createdAt)}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open workflow for family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                    onClick={() => wfRuns.inspectWorkflowRun(output.sourceWorkflow)}
                  >
                    Open Run
                  </button>
                  {wfRuns.workflowCanContinue(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue workflow for family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                      onClick={() => wfRuns.continueWorkflowRun(output.sourceWorkflow)}
                    >
                      Continue
                    </button>
                  )}
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Use family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                    onClick={() => queueComposerDraft(`Use the workspace file "${output.filePath}" as context for the next action.`)}
                  >
                    Use Output
                  </button>
                  {wfRuns.workflowOwnFailureContext(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use family output failure from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                      onClick={() => artifactActions.queueWorkflowStepContext(output.sourceWorkflow, wfRuns.failedWorkflowStep(output.sourceWorkflow)!)}
                    >
                      Use Failure
                    </button>
                  )}
                  {selectedWorkflowOutputPath && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare family output ${output.filePath} from ${shortIdentifier(output.sourceWorkflow.runIdentity ?? output.sourceWorkflow.id)}`}
                      onClick={() => wfRuns.queueWorkflowOutputComparison(selectedWorkflow, output.sourceWorkflow, output.filePath)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    output.sourceWorkflow,
                    `family output ${output.filePath}`,
                    `${selectedWorkflow.id}:family-output-controls:${output.key}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    output.sourceWorkflow,
                    `family output ${output.filePath}`,
                    `${selectedWorkflow.id}:family-output-controls:${output.key}`,
                  )}
                </div>
              ))}
              {ancestors.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:ancestor:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "parent run" : "ancestor run"}</div>
                  <div className="cockpit-value">
                    {[
                      entry.workflowName,
                      entry.status,
                      wfRuns.workflowSupervisionLabel(entry),
                      ...wfRuns.workflowComparisonSummary(selectedWorkflow, entry),
                      formatAge(entry.updatedAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  {wfRuns.workflowCanContinue(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue ancestor run ${entry.workflowName}`}
                      onClick={() => wfRuns.continueWorkflowRun(entry)}
                    >
                      Continue
                    </button>
                  )}
                  {wfRuns.workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use ancestor output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => artifactActions.queueWorkflowOutputContext(entry)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && wfRuns.workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare ancestor output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => wfRuns.queueWorkflowOutputComparison(selectedWorkflow, entry)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    index === 0 ? "parent run" : "ancestor run",
                    `${selectedWorkflow.id}:ancestor-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    index === 0 ? "parent run" : "ancestor run",
                    `${selectedWorkflow.id}:ancestor-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
              {childRuns.map((entry) => (
                <div key={`${selectedWorkflow.id}:child:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">child branch</div>
                  <div className="cockpit-value">
                    {[
                      entry.workflowName,
                      entry.status,
                      wfRuns.workflowSupervisionLabel(entry),
                      entry.resumeCheckpointLabel ?? entry.branchKind ?? "branch",
                      ...wfRuns.workflowComparisonSummary(selectedWorkflow, entry),
                      formatAge(entry.updatedAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.continueWorkflowRun(entry)}
                  >
                    Continue
                  </button>
                  {(entry.artifacts[0]?.filePath ?? entry.artifactPaths[0]) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use child branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => artifactActions.queueWorkflowOutputContext(entry)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && wfRuns.workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare child branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => wfRuns.queueWorkflowOutputComparison(selectedWorkflow, entry)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    "child branch",
                    `${selectedWorkflow.id}:child-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    "child branch",
                    `${selectedWorkflow.id}:child-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
              {peerRuns.map((entry) => (
                <div key={`${selectedWorkflow.id}:peer:${entry.runIdentity ?? entry.id}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">peer branch</div>
                  <div className="cockpit-value">
                    {[
                      entry.workflowName,
                      entry.status,
                      wfRuns.workflowSupervisionLabel(entry),
                      entry.resumeCheckpointLabel ?? entry.branchKind ?? "branch",
                      ...wfRuns.workflowComparisonSummary(selectedWorkflow, entry),
                      formatAge(entry.updatedAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.inspectWorkflowRun(entry)}
                  >
                    Open
                  </button>
                  {wfRuns.workflowCanContinue(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue peer branch ${entry.workflowName}`}
                      onClick={() => wfRuns.continueWorkflowRun(entry)}
                    >
                      Continue
                    </button>
                  )}
                  {(entry.artifacts[0]?.filePath ?? entry.artifactPaths[0]) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use peer branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => artifactActions.queueWorkflowOutputContext(entry)}
                    >
                      Use Output
                    </button>
                  )}
                  {selectedWorkflowOutputPath && wfRuns.workflowPrimaryOutputPath(entry) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare peer branch output ${entry.artifactPaths[0] ?? entry.artifacts[0]?.filePath}`}
                      onClick={() => wfRuns.queueWorkflowOutputComparison(selectedWorkflow, entry)}
                    >
                      Compare
                    </button>
                  )}
                  {renderWorkflowCheckpointControls(
                    entry,
                    "peer branch",
                    `${selectedWorkflow.id}:peer-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                  {renderWorkflowRecoveryControls(
                    entry,
                    "peer branch",
                    `${selectedWorkflow.id}:peer-controls:${entry.runIdentity ?? entry.id}`,
                  )}
                </div>
              ))}
            </div>
          );
        })()}
        {selectedInspector.kind === "workflow" && selectedWorkflow?.timeline?.length && (
          <div className="cockpit-inspector-stack">
            {selectedWorkflow.timeline.map((entry) => (
              (() => {
                const checkpointStepId = entry.stepId ?? null;
                const checkpointDraft = checkpointStepId
                  ? selectedWorkflowCheckpointDraftByStep.get(checkpointStepId) ?? null
                  : null;
                return (
                  <div key={`${selectedWorkflow.id}:${entry.kind}:${entry.at}`} className="cockpit-inspector-stack-row">
                    <div className="cockpit-key">{entry.kind.replace(/_/g, " ")}</div>
                    <div className="cockpit-value">
                      {entry.summary}
                      {entry.stepId ? ` · ${entry.stepId}` : ""}
                      {entry.durationMs ? ` · ${entry.durationMs}ms` : ""}
                    </div>
	                    {checkpointDraft && (
	                      <button
	                        className="cockpit-feedback-button"
	                        aria-label={`Plan retry from ${checkpointStepId} for ${selectedWorkflowName}`}
	                        onClick={() => void wfRuns.queueLiveWorkflowResumePlan(selectedWorkflow, {
	                          action: "retry",
	                          stepId: checkpointStepId,
                          actionHandle: selectedWorkflowCheckpointActions.find(
                            (action) => action.stepId === checkpointStepId,
                          )?.actionHandle,
	                          fallbackDraft: checkpointDraft,
	                          label: selectedWorkflowName,
	                        })}
	                      >
	                        Plan Retry
	                      </button>
	                    )}
                  </div>
                );
              })()
            ))}
          </div>
        )}
        {selectedInspector.kind === "workflow" && selectedWorkflow && (() => {
          const artifactHistory = wfRuns.workflowHistoryArtifactEntries(selectedWorkflow);
          const checkpointHistory = wfRuns.workflowCheckpointHistoryEntries(selectedWorkflow);
          const lineageEvents = wfRuns.workflowLineageEventEntries(selectedWorkflow);
          const selectedWorkflowOutputPath = wfRuns.workflowPrimaryOutputPath(selectedWorkflow);
          if (artifactHistory.length === 0 && checkpointHistory.length === 0 && lineageEvents.length === 0) {
            return null;
          }
          return (
            <div className="cockpit-inspector-stack">
              {artifactHistory.map((output, index) => (
                <div key={`${selectedWorkflow.id}:artifact-history:${output.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "output history" : "history output"}</div>
                  <div className="cockpit-value">
                    {[
                      output.filePath,
                      output.scopeLabel,
                      output.sourceWorkflow.workflowName,
                      output.summary,
                      formatAge(output.createdAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open ${output.scopeLabel} for output history ${output.filePath}`}
                    onClick={() => wfRuns.inspectWorkflowRun(output.sourceWorkflow)}
                  >
                    Open
                  </button>
                  {wfRuns.workflowCanContinue(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue ${output.scopeLabel} for output history ${output.filePath}`}
                      onClick={() => wfRuns.continueWorkflowRun(output.sourceWorkflow)}
                    >
                      Continue
                    </button>
                  )}
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Use ${output.scopeLabel} for output history ${output.filePath}`}
                    onClick={() => queueComposerDraft(`Use the workspace file "${output.filePath}" as context for the next action.`)}
                  >
                    Use Output
                  </button>
                  {selectedWorkflowOutputPath && wfRuns.workflowPrimaryOutputPath(output.sourceWorkflow) && selectedWorkflowOutputPath !== output.filePath && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Compare ${output.scopeLabel} for output history ${output.filePath}`}
                      onClick={() => wfRuns.queueWorkflowOutputComparison(selectedWorkflow, output.sourceWorkflow, output.filePath)}
                    >
                      Compare
                    </button>
                  )}
                  {wfRuns.workflowOwnFailureContext(output.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use failure from ${output.scopeLabel} for output history ${output.filePath}`}
                      onClick={() => artifactActions.queueWorkflowStepContext(output.sourceWorkflow, wfRuns.failedWorkflowStep(output.sourceWorkflow)!)}
                    >
                      Use Failure
                    </button>
                  )}
                </div>
              ))}
              {checkpointHistory.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:checkpoint-history:${entry.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "checkpoint history" : "checkpoint branch"}</div>
                  <div className="cockpit-value">
                    {[
                      entry.actionLabel,
                      entry.stepId,
                      entry.scopeLabel,
                      entry.sourceWorkflow.workflowName,
                      entry.sourceWorkflow.summary,
                      formatAge(entry.createdAt),
                    ].join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open ${entry.scopeLabel} for checkpoint history ${entry.stepId}`}
                    onClick={() => wfRuns.inspectWorkflowRun(entry.sourceWorkflow)}
                  >
                    Open
                  </button>
                  {wfRuns.workflowCanContinue(entry.sourceWorkflow) && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Continue ${entry.scopeLabel} for checkpoint history ${entry.stepId}`}
                      onClick={() => wfRuns.continueWorkflowRun(entry.sourceWorkflow)}
                    >
                      Continue
                    </button>
                  )}
	                  <button
	                    className="cockpit-feedback-button"
	                    aria-label={`${entry.actionLabel} from ${entry.scopeLabel} for checkpoint history ${entry.stepId}`}
	                    onClick={() => void wfRuns.queueLiveWorkflowResumePlan(entry.sourceWorkflow, {
                      action: entry.kind === "retry_failed_step" ? "retry" : "branch",
                      stepId: entry.stepId,
                      actionHandle: entry.actionHandle,
                      fallbackDraft: entry.draft,
	                      label: `${entry.scopeLabel} ${entry.sourceWorkflow.workflowName}`,
	                    })}
	                  >
	                    {entry.actionLabel}
	                  </button>
                </div>
              ))}
              {lineageEvents.map((entry, index) => (
                <div key={`${selectedWorkflow.id}:lineage-event:${entry.key}`} className="cockpit-inspector-stack-row">
                  <div className="cockpit-key">{index === 0 ? "lineage event" : "history event"}</div>
                  <div className="cockpit-value">
                    {[
                      entry.timelineEntry.kind.replace(/_/g, " "),
                      entry.scopeLabel,
                      entry.sourceWorkflow.workflowName,
                      entry.timelineEntry.summary,
                      entry.timelineEntry.stepId,
                      entry.timelineEntry.durationMs ? `${entry.timelineEntry.durationMs}ms` : null,
                      formatAge(entry.createdAt),
                    ].filter(Boolean).join(" · ")}
                  </div>
                  <button
                    className="cockpit-feedback-button"
                    aria-label={`Open ${entry.scopeLabel} for lineage event ${entry.timelineEntry.kind}`}
                    onClick={() => wfRuns.inspectWorkflowRun(entry.sourceWorkflow)}
                  >
                    Open
                  </button>
                  {entry.outputPath && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use output from ${entry.scopeLabel} lineage event ${entry.timelineEntry.kind}`}
                      onClick={() => queueComposerDraft(`Use the workspace file "${entry.outputPath}" as context for the next action.`)}
                    >
                      Use Output
                    </button>
                  )}
                  {entry.failureStep && (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Use failure from ${entry.scopeLabel} lineage event ${entry.timelineEntry.kind}`}
                      onClick={() => artifactActions.queueWorkflowStepContext(entry.sourceWorkflow, entry.failureStep!)}
                    >
                      Use Failure
                    </button>
                  )}
	                  {entry.checkpointDraft && (
	                    <button
	                      className="cockpit-feedback-button"
	                      aria-label={`Plan retry from ${entry.scopeLabel} lineage event ${entry.timelineEntry.kind}`}
	                      onClick={() => void wfRuns.queueLiveWorkflowResumePlan(entry.sourceWorkflow, {
	                        action: "retry",
	                        stepId: entry.timelineEntry.stepId,
	                        fallbackDraft: entry.checkpointDraft,
	                        label: `${entry.scopeLabel} ${entry.sourceWorkflow.workflowName}`,
	                      })}
	                    >
	                      Plan Retry
	                    </button>
	                  )}
                  {entry.failureStep?.recoveryActions?.length ? (
                    <button
                      className="cockpit-feedback-button"
                      aria-label={`Repair ${entry.scopeLabel} lineage event ${entry.failureStep.id}`}
                      onClick={() => void capActions.runCapabilityActions(readActionList(entry.failureStep?.recoveryActions), `${entry.sourceWorkflow.workflowName} ${entry.failureStep?.id}`, entry.sourceWorkflow)}
                    >
                      Repair
                    </button>
                  ) : null}
                </div>
              ))}
            </div>
          );
        })()}
        {selectedInspector.kind === "operator" && (
          <div className="cockpit-feedback-row">
            {(selectedInspector.entity.entityType === "workflow_definition"
              || selectedInspector.entity.entityType === "skill"
              || selectedInspector.entity.entityType === "mcp") && (
              <button
                className="cockpit-feedback-button"
                onClick={() => studio.openExtensionStudioForEntity(selectedInspector.entity)}
              >
                Open Studio
              </button>
            )}
            {typeof selectedInspector.entity.details.file_path === "string" && (
              <>
                <button
                  className="cockpit-feedback-button"
                  onClick={() =>
                    queueComposerDraft(
                      `Use the definition at "${String(selectedInspector.entity.details.file_path)}" as context for the next editing step.`,
                    )
                  }
                >
                  Use Path
                </button>
                <button
                  className="cockpit-feedback-button"
                  onClick={() =>
                    queueComposerDraft(
                      `Open "${String(selectedInspector.entity.details.file_path)}" and update the ${selectedInspector.entity.entityType.replace("_", " ")} "${selectedInspector.entity.name}" based on the current blocker state.`,
                    )
                  }
                >
                  Draft Authoring
                </button>
              </>
            )}
            {Array.isArray(selectedInspector.entity.details.recommended_actions)
              && selectedInspector.entity.details.recommended_actions.length > 0 && (
              <button
                className="cockpit-feedback-button"
                onClick={() =>
                  void capActions.runCapabilityActions(
                    selectedInspector.entity.details.recommended_actions as CapabilityAction[],
                    selectedInspector.entity.name,
                  )
                }
              >
                Repair
              </button>
            )}
            {selectedInspector.entity.entityType === "workflow_definition" && (
              <button
                className="cockpit-feedback-button"
                onClick={() => void studio.refreshStudioValidation()}
                disabled={studio.studioBusy === "validation"}
              >
                Validate
              </button>
            )}
            {selectedInspector.entity.entityType === "mcp"
              && Boolean(selectedInspector.entity.details.auth_hint || selectedInspector.entity.details.status_message) && (
              <button
                className="cockpit-feedback-button"
                onClick={() => setSettingsPanelOpen(true)}
              >
                Open Settings
              </button>
            )}
          </div>
        )}
        {selectedInspector.kind === "artifact" && (() => {
          const artifact = selectedInspector.artifact;
          const lineage = artifactLineage.resolveArtifactLineage(artifact);
          const sourceWorkflow = lineage.sourceWorkflow;
          const sourceFailure = artifactActions.artifactLatestFailureContext(artifact);
          const relatedOutputs = artifactActions.artifactRelatedFamilyOutputs(artifact).slice(0, 3);
          const primaryRelatedOutput = relatedOutputs[0] ?? null;
          const candidateRuns = artifactActions.artifactLineageCandidateRuns(artifact);
          const compatibleWorkflows = artifactActions.artifactCompatibleFollowOnWorkflows(artifact).slice(0, 3);
          return (
            <>
              {(artifact as BoardArtifactRecord).partialReceiptBinding && (
                <PartialArtifactReceiptPanel
                  binding={(artifact as BoardArtifactRecord).partialReceiptBinding!}
                  artifactId={artifact.id}
                  sizeBytes={artifact.sizeBytes}
                  contentSha256={artifact.contentSha256}
                  runId={artifact.runId}
                  receiptRef={partialReceiptElement}
                />
              )}
              <div className="cockpit-feedback-row">
                <button
                  className="cockpit-feedback-button"
                  onClick={() =>
                    queueComposerDraft(
                      `Use the workspace file "${artifact.filePath}" as context for the next action.`,
                    )
                  }
                >
                  Use In Command Bar
                </button>
                <button
                  className="cockpit-feedback-button"
                  onClick={() => artifactActions.queueArtifactFollowOnPlan(artifact)}
                >
                  Draft Next Step
                </button>
                {sourceWorkflow && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.inspectWorkflowRun(sourceWorkflow)}
                  >
                    Open Source Run
                  </button>
                )}
                {sourceWorkflow && wfRuns.workflowCanContinue(sourceWorkflow) && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => wfRuns.continueWorkflowRun(sourceWorkflow)}
                  >
                    Continue Source Run
                  </button>
                )}
                {sourceFailure && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => artifactActions.queueWorkflowStepContext(sourceFailure.workflow, sourceFailure.step)}
                  >
                    Use Source Failure
                  </button>
                )}
                {primaryRelatedOutput && (
                  <button
                    className="cockpit-feedback-button"
                    onClick={() => artifactActions.queueArtifactOutputComparison(artifact, primaryRelatedOutput.filePath)}
                  >
                    Compare Related Output
                  </button>
                )}
                {compatibleWorkflows.map((workflow) => (
                  <button
                    key={`${artifact.id}:${workflow.name}`}
                    className="cockpit-feedback-button"
                    onClick={() =>
                      queueArtifactWorkflowDraft(
                        workflow,
                        artifact.filePath,
                        artifactActions.artifactSourceOutputSurfaceTypes(artifact),
                      )
                    }
                  >
                    Run {workflow.name}
                  </button>
                ))}
              </div>
              {artifactActions.artifactInspectorSummary(artifact).length > 0 && (
                <div className="cockpit-chip-row">
                  {artifactActions.artifactInspectorSummary(artifact).map((detail) => (
                    <span key={`${artifact.id}:artifact-summary:${detail}`} className="cockpit-chip">
                      {detail}
                    </span>
                  ))}
                </div>
              )}
              {(sourceWorkflow || compatibleWorkflows.length > 0 || relatedOutputs.length > 0 || !sourceWorkflow) && (
                <div className="cockpit-inspector-stack">
                  {!sourceWorkflow && (
                    <div className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">source run</div>
                      <div className="cockpit-value">
                        {lineage.ambiguous
                          ? `unresolved · ${lineage.candidateWorkflows.length} recent runs wrote ${artifact.filePath}`
                          : "unresolved · source run not visible in the current lineage window"}
                      </div>
                    </div>
                  )}
                  {sourceWorkflow && (
                    <div className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">source run</div>
                      <div className="cockpit-value">
                        {[
                          sourceWorkflow.workflowName,
                          sourceWorkflow.summary,
                          wfRuns.workflowSupervisionLabel(sourceWorkflow),
                          formatAge(sourceWorkflow.updatedAt),
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Open source run for artifact ${artifact.filePath}`}
                        onClick={() => wfRuns.inspectWorkflowRun(sourceWorkflow)}
                      >
                        Open
                      </button>
                      {wfRuns.workflowCanContinue(sourceWorkflow) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Continue source run for artifact ${artifact.filePath}`}
                          onClick={() => wfRuns.continueWorkflowRun(sourceWorkflow)}
                        >
                          Continue
                        </button>
                      )}
                      {sourceFailure && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Use source failure for artifact ${artifact.filePath}`}
                          onClick={() => artifactActions.queueWorkflowStepContext(sourceFailure.workflow, sourceFailure.step)}
                        >
                          Use Failure
                        </button>
                      )}
                      {primaryRelatedOutput && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Compare related output for artifact ${artifact.filePath}`}
                          onClick={() => artifactActions.queueArtifactOutputComparison(artifact, primaryRelatedOutput.filePath)}
                        >
                          Compare
                        </button>
                      )}
                      {renderWorkflowCheckpointControls(
                        sourceWorkflow,
                        `artifact source ${artifact.filePath}`,
                        `${artifact.id}:source-run`,
                      )}
                      {renderWorkflowRecoveryControls(
                        sourceWorkflow,
                        `artifact source ${artifact.filePath}`,
                        `${artifact.id}:source-run`,
                      )}
                    </div>
                  )}
                  {!sourceWorkflow && candidateRuns.map((candidate, index) => (
                    <div key={`${artifact.id}:candidate-source:${candidate.runIdentity ?? candidate.id}`} className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">{index === 0 ? "candidate source" : "candidate branch"}</div>
                      <div className="cockpit-value">
                        {[
                          candidate.workflowName,
                          candidate.summary,
                          wfRuns.workflowSupervisionLabel(candidate),
                          formatAge(candidate.updatedAt),
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Open candidate source run ${candidate.workflowName} for artifact ${artifact.filePath}`}
                        onClick={() => wfRuns.inspectWorkflowRun(candidate)}
                      >
                        Open
                      </button>
                      {wfRuns.workflowOwnFailureContext(candidate) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Use candidate failure ${candidate.workflowName} for artifact ${artifact.filePath}`}
                          onClick={() => artifactActions.queueWorkflowStepContext(candidate, wfRuns.failedWorkflowStep(candidate)!)}
                        >
                          Use Failure
                        </button>
                      )}
                    </div>
                  ))}
                  {compatibleWorkflows.map((workflow) => (
                    <div key={`${artifact.id}:follow-on:${workflow.name}`} className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">follow-on</div>
                      <div className="cockpit-value">
                        {[
                          workflow.name,
                          workflow.description,
                          workflow.risk_level,
                          workflow.availability ?? "ready",
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Run ${workflow.name} from artifact ${artifact.filePath}`}
                        onClick={() =>
                          queueArtifactWorkflowDraft(
                            workflow,
                            artifact.filePath,
                            artifactActions.artifactSourceOutputSurfaceTypes(artifact),
                          )
                        }
                      >
                        Run
                      </button>
                    </div>
                  ))}
                  {relatedOutputs.map((output) => (
                    <div key={`${artifact.id}:related-output:${output.key}`} className="cockpit-inspector-stack-row">
                      <div className="cockpit-key">related output</div>
                      <div className="cockpit-value">
                        {[
                          output.filePath,
                          output.sourceWorkflow.workflowName,
                          output.sourceLabel,
                          formatAge(output.createdAt),
                        ].join(" · ")}
                      </div>
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Open related output run ${output.filePath}`}
                        onClick={() => wfRuns.inspectWorkflowRun(output.sourceWorkflow)}
                      >
                        Open Run
                      </button>
                      {wfRuns.workflowCanContinue(output.sourceWorkflow) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Continue related output run ${output.filePath}`}
                          onClick={() => wfRuns.continueWorkflowRun(output.sourceWorkflow)}
                        >
                          Continue
                        </button>
                      )}
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Use related output ${output.filePath}`}
                        onClick={() => queueComposerDraft(`Use the workspace file "${output.filePath}" as context for the next action.`)}
                      >
                        Use Output
                      </button>
                      {wfRuns.workflowOwnFailureContext(output.sourceWorkflow) && (
                        <button
                          className="cockpit-feedback-button"
                          aria-label={`Use related output failure ${output.filePath}`}
                          onClick={() => artifactActions.queueWorkflowStepContext(output.sourceWorkflow, wfRuns.failedWorkflowStep(output.sourceWorkflow)!)}
                        >
                          Use Failure
                        </button>
                      )}
                      <button
                        className="cockpit-feedback-button"
                        aria-label={`Compare related output ${output.filePath} with artifact ${artifact.filePath}`}
                        onClick={() => artifactActions.queueArtifactOutputComparison(artifact, output.filePath)}
                      >
                        Compare
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </>
          );
        })()}
        {selectedInspector.kind === "artifact" && (
          <VerifiedResultPreview
            browserResult={selectedBrowserResult}
            browserResultRequested={browserResultRequested}
            calendarResult={selectedCalendarResult}
            calendarResultRequested={calendarResultRequested}
            ownerPrincipalId={cockpitData.operatorAuth.principalId}
            ownerSessionId={cockpitData.operatorAuth.sessionId}
          />
        )}
        <div className="cockpit-inspector-details">
          {Object.entries(details).map(([key, value]) => (
            <div key={key} className="cockpit-inspector-detail">
              <div className="cockpit-key">{key.replace(/_/g, " ")}</div>
              <pre className="cockpit-inspector-value">{formatInspectorValue(value)}</pre>
            </div>
          ))}
        </div>
      </div>
    );
}

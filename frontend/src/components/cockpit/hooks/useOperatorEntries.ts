import { useMemo } from "react";
import type { Approvals } from "../../../hooks/useApprovals";
import type { ArtifactLineage } from "../../../hooks/useArtifactLineage";
import type { CockpitData } from "../../../hooks/useCockpitData";
import type { WorkflowRuns } from "../../../hooks/useWorkflowRuns";
import type { ChatMessage } from "../../../types";
import { redactApprovalText } from "../cockpitAuthority";
import { continuityBoundaryParts, isPresenceReachBlocked, labelForRole } from "../cockpitViewHelpers";
import { formatAge, formatContinuityLabel } from "../cockpitViewShared";
import type {
  OperatorEvidenceEntry,
  OperatorTriageEntry,
  OperatorWorkflowEntry,
  RunbookInfo,
} from "../cockpitViewTypes";
import type { ArtifactRecord } from "../inspector";
import { compareWorkflowRunsNewestFirst } from "../workflowRunHelpers";
import type { CockpitContinuity } from "./useCockpitContinuity";

export interface OperatorEntriesInputs {
  cockpitData: CockpitData;
  wfRuns: WorkflowRuns;
  approvals: Approvals;
  savedRunbooks: RunbookInfo[];
  continuity: CockpitContinuity;
  sessionTitleById: Record<string, string>;
  recentTrace: ChatMessage[];
  artifacts: ArtifactRecord[];
  artifactLineage: ArtifactLineage;
  sessionId: string | null;
}

/** The operator terminal's triage, evidence and workflow-supervision entries. Moved verbatim from CockpitView (#1529). */
export function useOperatorEntries({
  cockpitData, wfRuns, approvals, savedRunbooks, sessionTitleById, recentTrace, artifacts, artifactLineage, sessionId,
  continuity: { queuedInsights, desktopRouteStatuses, continuityRecoveryActions },
}: OperatorEntriesInputs) {
  const operatorRunbooks = useMemo(
    () => cockpitData.runbooks,
    [cockpitData.runbooks],
  );

  const operatorMacros = useMemo(
    () => savedRunbooks,
    [savedRunbooks],
  );
  const operatorTriageEntries = useMemo<OperatorTriageEntry[]>(() => {
    const entries: OperatorTriageEntry[] = [];

    cockpitData.pendingApprovals.forEach((approval) => {
      const threadLabel = approval.thread_label
        ?? (approval.thread_id ? sessionTitleById[approval.thread_id] : null)
        ?? (approval.thread_id ? `thread ${approval.thread_id.slice(0, 6)}` : null);
      entries.push({
        id: `approval:${approval.id}`,
        kind: "approval",
        label: `approval: ${approval.tool_name}`,
        detail: `awaiting approval · ${redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}`,
        meta: [approval.risk_level, threadLabel, formatAge(approval.created_at)].filter(Boolean).join(" · "),
        priority: 100,
        threadId: approval.thread_id ?? approval.session_id ?? null,
        continueMessage: approval.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : null,
        approval,
      });
    });

    wfRuns.workflowRunsWithArtifacts.forEach((workflow) => {
      const approval = approvals.approvalForWorkflow(workflow);
      const latestBranch = wfRuns.workflowLatestBranchRun(workflow);
      const needsAttention = (
        !!approval
        || workflow.status === "running"
        || workflow.status === "awaiting_approval"
        || workflow.status === "failed"
        || workflow.status === "degraded"
        || workflow.replayAllowed === false
        || workflow.checkpointContextAvailable === true
        || latestBranch !== null
      );
      if (!needsAttention) return;

      let priority = 78;
      if (approval) priority = 96;
      else if (workflow.status === "running") priority = 92;
      else if (workflow.status === "awaiting_approval") priority = 90;
      else if (workflow.status === "failed" || workflow.status === "degraded") priority = 88;
      else if (workflow.replayAllowed === false) priority = 82;

      const threadLabel = workflow.threadLabel
        ?? (workflow.threadId ? sessionTitleById[workflow.threadId] : null)
        ?? (workflow.threadId ? `thread ${workflow.threadId.slice(0, 6)}` : null);
      entries.push({
        id: `workflow:${workflow.id}`,
        kind: "workflow",
        label: `workflow ${formatContinuityLabel(workflow.status)}: ${workflow.workflowName}`,
        detail: `${formatContinuityLabel(workflow.status)} · ${workflow.summary}`,
        meta: [
          wfRuns.workflowSupervisionLabel(workflow),
          approval ? "approval waiting" : null,
          latestBranch ? `latest branch ${latestBranch.workflowName}` : null,
          threadLabel,
          formatAge(workflow.updatedAt),
        ].filter(Boolean).join(" · "),
        priority,
        threadId: approval?.thread_id ?? approval?.session_id ?? workflow.threadId ?? workflow.sessionId ?? null,
        continueMessage: approval?.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : workflow.threadContinueMessage ?? null,
        workflow,
      });
    });

    queuedInsights.forEach((item) => {
      const threadLabel = item.thread_label
        ?? (item.thread_id ? sessionTitleById[item.thread_id] : null)
        ?? (item.thread_id ? `thread ${item.thread_id.slice(0, 6)}` : "ambient queue");
      entries.push({
        id: `queued:${item.id}`,
        kind: "queued",
        label: `queued: ${item.intervention_type}`,
        detail: `queued follow-up · ${item.content_excerpt}`,
        meta: [
          item.continuation_mode ? formatContinuityLabel(item.continuation_mode) : "queued",
          threadLabel,
          formatAge(item.created_at),
        ].filter(Boolean).join(" · "),
        priority: 84,
        threadId: item.thread_id ?? item.session_id ?? null,
        continueMessage: item.resume_message ?? `Follow up on this deferred guardian item: ${item.content_excerpt}`,
      });
    });

    desktopRouteStatuses
      .filter((route) => route.status !== "ready")
      .forEach((route) => {
        entries.push({
          id: `reach:${route.route}`,
          kind: "reach",
          label: `reach: ${route.label}`,
          detail: `${formatContinuityLabel(route.status)} · ${route.summary}`,
          meta: [
            formatContinuityLabel(route.status),
            route.selected_transport ? `via ${formatContinuityLabel(route.selected_transport)}` : null,
            route.repair_hint,
          ].filter(Boolean).join(" · "),
          priority: route.status === "unavailable" ? 86 : 72,
          route,
        });
      });

    continuityRecoveryActions
      .filter((action) => (
        action.kind === "source_adapter_repair"
        || action.kind === "imported_reach_attention"
        || action.kind === "presence_repair"
        || action.kind === "presence_follow_up"
      ))
      .forEach((action) => {
        const followUpBlocked = action.kind === "presence_follow_up" && isPresenceReachBlocked(action);
        entries.push({
          id: `recovery:${action.id}`,
          kind: "reach",
          label: `reach: ${action.label}`,
          detail: `${formatContinuityLabel(action.status)} · ${action.detail}`,
          meta: [
            formatContinuityLabel(action.surface),
            ...continuityBoundaryParts(action),
            followUpBlocked ? "follow-up blocked" : null,
            action.repair_hint,
          ].filter(Boolean).join(" · "),
          priority: action.kind === "source_adapter_repair"
            ? 80
            : action.kind === "presence_repair"
              ? 76
              : action.kind === "presence_follow_up"
                ? 73
                : 74,
          repairDraft: followUpBlocked
            ? undefined
            : action.kind === "presence_follow_up"
            ? (action.continue_message ?? `Plan follow-up for ${action.label.toLowerCase()}: ${action.detail}`)
            : `Review ${action.label.toLowerCase()}: ${action.detail}${action.repair_hint ? ` Repair hint: ${action.repair_hint}` : ""}`,
          draftActionLabel: action.kind === "presence_follow_up" ? "follow-up" : "repair",
          recoveryAction: action,
        });
      });

    return entries
      .sort((left, right) => right.priority - left.priority || left.label.localeCompare(right.label))
      .slice(0, 8);
  }, [
    continuityRecoveryActions,
    desktopRouteStatuses,
    cockpitData.pendingApprovals,
    queuedInsights,
    sessionTitleById,
    wfRuns.workflowRunsWithArtifacts,
  ]);
  // The evidence entries read only the newest trace message. Chat messages are never
  // mutated in place, so keying on that message (not the whole trace) is exact and keeps
  // the entries stable across unrelated chat messages (#1368).
  const latestRecentTrace = recentTrace[0];

  const operatorEvidenceEntries = useMemo<OperatorEvidenceEntry[]>(() => {
    const entries: OperatorEvidenceEntry[] = [];
    const latestArtifactEvidence = [...artifacts]
      .sort((left, right) => new Date(right.createdAt).getTime() - new Date(left.createdAt).getTime())
      .map((artifact) => ({ artifact, lineage: artifactLineage.resolveArtifactLineage(artifact) }))[0] ?? null;
    if (latestArtifactEvidence) {
      const { artifact, lineage } = latestArtifactEvidence;
      const workflowWithArtifact = lineage.sourceWorkflow;
      const threadLabel = workflowWithArtifact
        ? workflowWithArtifact.threadLabel
          ?? (workflowWithArtifact.threadId ? sessionTitleById[workflowWithArtifact.threadId] : null)
          ?? (workflowWithArtifact.threadId ? `thread ${workflowWithArtifact.threadId.slice(0, 6)}` : null)
        : null;
      entries.push({
        id: `artifact:${artifact.id}`,
        kind: "artifact",
        label: `artifact: ${artifact.filePath}`,
        detail: workflowWithArtifact
          ? `${workflowWithArtifact.workflowName} · ${formatContinuityLabel(workflowWithArtifact.status)} · ${artifact.summary}`
          : `${lineage.ambiguous ? "source ambiguous" : "source unresolved"} · ${artifact.summary}`,
        meta: [
          artifact.source,
          lineage.ambiguous ? "source ambiguous" : !workflowWithArtifact ? "source unresolved" : null,
          threadLabel,
          formatAge(artifact.createdAt),
        ].filter(Boolean).join(" · "),
        sortKey: new Date(artifact.createdAt).getTime(),
        threadId: workflowWithArtifact?.threadId ?? workflowWithArtifact?.sessionId ?? artifact.sessionId ?? null,
        artifact,
        workflow: workflowWithArtifact ?? undefined,
      });
    }

    const latestTrace = latestRecentTrace;
    if (latestTrace) {
      const relatedAudit = cockpitData.auditEvents.find((event) => event.tool_name === latestTrace.toolUsed) ?? null;
      entries.push({
        id: `trace:${latestTrace.id}`,
        kind: "trace",
        label: `trace: ${latestTrace.toolUsed ?? labelForRole(latestTrace)}`,
        detail: latestTrace.content,
        meta: [
          latestTrace.stepNumber != null ? `step ${latestTrace.stepNumber}` : null,
          relatedAudit?.summary ?? null,
          formatAge(latestTrace.timestamp),
        ].filter(Boolean).join(" · "),
        sortKey: latestTrace.timestamp,
        trace: latestTrace,
        audit: relatedAudit,
      });
    }

    const approval = cockpitData.pendingApprovals[0] ?? null;
    if (approval) {
      const threadLabel = approval.thread_label
        ?? (approval.thread_id ? sessionTitleById[approval.thread_id] : null)
        ?? (approval.thread_id ? `thread ${approval.thread_id.slice(0, 6)}` : null);
      entries.push({
        id: `approval-context:${approval.id}`,
        kind: "approval",
        label: `approval context: ${approval.tool_name}`,
        detail: `approval context · ${redactApprovalText(approval.summary, approval.approval_scope ?? approval.approval_context)}`,
        meta: [
          approval.risk_level,
          approval.extension_action ? `extension ${approval.extension_action}` : null,
          threadLabel,
          formatAge(approval.created_at),
        ].filter(Boolean).join(" · "),
        sortKey: new Date(approval.created_at).getTime(),
        threadId: approval.thread_id ?? approval.session_id ?? null,
        continueMessage: approval.resume_message
          ? redactApprovalText(approval.resume_message, approval.approval_scope ?? approval.approval_context)
          : null,
        approval,
      });
    }

    return entries
      .sort((left, right) => right.sortKey - left.sortKey || left.label.localeCompare(right.label))
      .slice(0, 3);
  }, [
    // resolveArtifactLineage reads the lineage runs and both run indexes (#1368).
    wfRuns.artifactLineageRunsWithArtifacts,
    cockpitData.auditEvents,
    artifacts,
    latestRecentTrace,
    cockpitData.pendingApprovals,
    sessionTitleById,
    wfRuns.workflowRunById,
    wfRuns.workflowRunByIdentity,
  ]);
  const operatorWorkflowEntries = useMemo<OperatorWorkflowEntry[]>(() => {
    const seen = new Set<string>();
    return wfRuns.workspaceWorkflowRunsWithArtifacts
      .map((workflow) => wfRuns.resolveWorkflowRun(workflow))
      .filter((workflow) => {
        const key = workflow.runIdentity ?? workflow.id;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .map((workflow) => {
        const latestBranch = wfRuns.workflowLatestBranchRun(workflow);
        const bestContinuation = wfRuns.workflowBestContinuationRun(workflow);
        const latestFailure = wfRuns.workflowLatestFailureContext(workflow);
        const outputPath = wfRuns.workflowPrimaryOutputPath(workflow);
        const threadLabel = workflow.threadLabel
          ?? (workflow.threadId ? sessionTitleById[workflow.threadId] : null)
          ?? (workflow.threadId ? `thread ${workflow.threadId.slice(0, 6)}` : null);
        const historySummary = wfRuns.workflowHistorySummary(workflow);
        const branchSummary = wfRuns.workflowBranchDebugSummary(workflow);
        let priority = 50;
        if ((workflow.pendingApprovalCount ?? 0) > 0) priority = 98;
        else if (workflow.status === "running") priority = 94;
        else if (workflow.status === "awaiting_approval") priority = 92;
        else if (workflow.status === "failed" || workflow.status === "degraded") priority = 90;
        else if (latestBranch) priority = 82;
        else if (historySummary.length > 0) priority = 76;
        else if (outputPath) priority = 68;
        return {
          id: `supervision:${workflow.id}`,
          label: `workflow: ${workflow.workflowName}`,
          detail: `${wfRuns.workflowSupervisionLabel(workflow)} · ${workflow.summary}`,
          meta: [threadLabel, formatAge(workflow.updatedAt)].filter(Boolean).join(" · "),
          priority,
          threadId: workflow.threadId ?? workflow.sessionId ?? null,
          workflow,
          latestBranch,
          bestContinuation,
          latestFailure,
          outputPath,
          historySummary: historySummary.join(" · "),
          branchSummary: branchSummary.join(" · "),
        };
      })
      .sort((left, right) => (
        right.priority - left.priority
        || compareWorkflowRunsNewestFirst(left.workflow, right.workflow)
        || left.label.localeCompare(right.label)
      ))
      .slice(0, 8);
    // workflowBestContinuationRun also reads the approval and sign-in state.
  }, [cockpitData.operatorAuth, cockpitData.pendingApprovals, sessionId, sessionTitleById, wfRuns.workspaceWorkflowRunsWithArtifacts]);
  const primaryTriageEntry = operatorTriageEntries[0] ?? null;
  const primaryApprovalTriageEntry = operatorTriageEntries.find((entry) => entry.approval) ?? null;
  const primaryWorkflowTriageEntry = operatorTriageEntries.find((entry) => entry.workflow) ?? null;
  const primaryEvidenceEntry = operatorEvidenceEntries[0] ?? null;
  const primaryWorkflowSupervisionEntry = operatorWorkflowEntries[0] ?? null;
  const m7PrimaryWorkflow = operatorTriageEntries.find((entry) => (
    entry.workflow
    && ["awaiting_approval", "degraded", "failed"].includes(entry.workflow.status)
  ))?.workflow
    ?? primaryWorkflowTriageEntry?.workflow
    ?? primaryWorkflowSupervisionEntry?.workflow
    ?? wfRuns.workflowRunsWithArtifacts.find((workflow) => ["running", "awaiting_approval", "degraded", "failed"].includes(workflow.status))
    ?? wfRuns.workflowRunsWithArtifacts[0]
    ?? null;

  return {
    operatorRunbooks, operatorMacros, operatorTriageEntries, operatorEvidenceEntries, operatorWorkflowEntries,
    primaryTriageEntry, primaryApprovalTriageEntry, primaryWorkflowTriageEntry, primaryEvidenceEntry,
    primaryWorkflowSupervisionEntry, m7PrimaryWorkflow,
  };
}

export type OperatorEntries = ReturnType<typeof useOperatorEntries>;

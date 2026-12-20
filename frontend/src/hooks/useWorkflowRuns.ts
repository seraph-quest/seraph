import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from "react";

import { API_URL } from "../config/constants";
import { apiFetch } from "../lib/api";
import type { GoalInfo, GoalLoopPayload, GoalLoopReceipt, WorkBoardReceiptReference } from "../types";
import { workflowAcceptsArtifact, type WorkflowInfo } from "../components/settings/workflowDraft";
import type {
  ArtifactRecord,
  WorkflowRunRecord,
  WorkflowStepRecord,
} from "../components/cockpit/inspector";
import {
  compareWorkflowRunsNewestFirst,
  supportsArtifactRoundtrip,
  workflowCheckpointActions,
  workflowFamilyRootIdentity,
  workflowUpdatedAtMs,
  type WorkflowCheckpointHistoryEntry,
  type WorkflowFamilyArtifactOutput,
  type WorkflowHistoryArtifactEntry,
  type WorkflowLineageEventEntry,
} from "../components/cockpit/workflowRunHelpers";
import {
  isBoardBoundWorkflowRun,
  isBrowserResultReference,
  isCalendarResultReference,
  normalizeBoardBoundWorkflowJob,
  normalizeBoardBrowserResult,
  normalizeBoardCalendarResult,
  boardBoundRecord,
  type BoardBoundWorkflowRun,
  type BoardBrowserResultPreview,
  type BoardCalendarResultPreview,
} from "../components/cockpit/boardBoundResults";
import {
  goalWorkflowBindingState,
  isApprovalAuthorityReady,
  redactApprovalText,
  type ApprovalLoadState,
} from "../components/cockpit/cockpitAuthority";
import { normalizeWorkflowRun } from "../components/cockpit/cockpitViewShared";
import {
  type CockpitFetchResult,
  type DeepPaneKey,
  type DeepPaneLoadState,
  type InspectorSelection,
  type OperatorAuthState,
  type PendingApproval,
} from "../components/cockpit/cockpitViewTypes";
import { partialJobHasExactReceipt, type PartialArtifactInspectionBinding } from "../components/cockpit/partialArtifactInspection";

export interface WorkflowRunsInputs {
  artifacts: ArtifactRecord[];
  workflows: WorkflowInfo[];
  sessionId: string | null;
  approvalLoadState: ApprovalLoadState;
  operatorAuth: OperatorAuthState;
  activeGoalsForCockpit: GoalInfo[];
  currentGoal: GoalInfo | null;
  currentGoalLoop: GoalLoopPayload | null;
  latestGoalReceipt: GoalLoopReceipt | null;
  deepPaneLoadState: Record<DeepPaneKey, DeepPaneLoadState>;
  approvalForWorkflow: (workflow: WorkflowRunRecord) => PendingApproval | null;
  fetchCockpitJson: (
    url: string,
    timeoutMs?: number,
    isCancelled?: () => boolean,
  ) => Promise<CockpitFetchResult>;
  fetchCockpitBatch: (
    requests: Array<() => Promise<CockpitFetchResult>>,
    isCancelled?: () => boolean,
    concurrency?: number,
  ) => Promise<CockpitFetchResult[]>;
  updateDeepPaneState: (pane: DeepPaneKey, state: DeepPaneLoadState) => void;
  markDeepPaneLoaded: (pane: DeepPaneKey, ok: boolean) => void;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  setOperatorStatus: (value: string | null) => void;
  queueComposerDraft: (message: string) => void;
  queueThreadDraft: (message: string, sessionIdToOpen?: string | null) => Promise<void>;
}

export interface WorkflowRuns {
  workflowRuns: WorkflowRunRecord[];
  artifactLineageRuns: WorkflowRunRecord[];
  loadWorkflowRuns: (isCurrent?: () => boolean) => Promise<WorkflowRunRecord[]>;
  workflowRunsWithArtifacts: WorkflowRunRecord[];
  artifactLineageRunsWithArtifacts: WorkflowRunRecord[];
  workspaceWorkflowRunsWithArtifacts: WorkflowRunRecord[];
  workflowRunById: Map<string, WorkflowRunRecord>;
  workflowRunByIdentity: Map<string, WorkflowRunRecord>;
  workflowChildrenByParentIdentity: Map<string, WorkflowRunRecord[]>;
  workflowFamilyByRootIdentity: Map<string, WorkflowRunRecord[]>;
  artifactRoundtripWorkflows: WorkflowInfo[];
  workflowDefinitionByName: Map<string, WorkflowInfo>;
  compatibleArtifactWorkflows: (
    artifactPath: string,
    producedArtifactTypes?: string[],
    excludeWorkflowNames?: string[],
  ) => WorkflowInfo[];
  resolveWorkflowRun: (workflow: WorkflowRunRecord) => WorkflowRunRecord;
  workflowChildRuns: (workflow: WorkflowRunRecord) => WorkflowRunRecord[];
  workflowFamilyRuns: (workflow: WorkflowRunRecord) => WorkflowRunRecord[];
  workflowLineageScopeLabel: (base: WorkflowRunRecord, target: WorkflowRunRecord) => string;
  workflowRelevantHistoryRuns: (workflow: WorkflowRunRecord) => WorkflowRunRecord[];
  workflowPeerRuns: (workflow: WorkflowRunRecord) => WorkflowRunRecord[];
  workflowAncestorRuns: (workflow: WorkflowRunRecord) => WorkflowRunRecord[];
  workflowLatestBranchRun: (workflow: WorkflowRunRecord) => WorkflowRunRecord | null;
  workflowSupervisionLabel: (workflow: WorkflowRunRecord) => string;
  workflowSupervisionSummary: (workflow: WorkflowRunRecord) => string[];
  workflowCanContinue: (workflow: WorkflowRunRecord) => boolean;
  workflowBestContinuationRun: (workflow: WorkflowRunRecord) => WorkflowRunRecord | null;
  inspectLatestWorkflowBranch: (workflow: WorkflowRunRecord | null | undefined) => void;
  inspectWorkflowBestContinuation: (workflow: WorkflowRunRecord | null | undefined) => void;
  continueWorkflowBestContinuation: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowBestContinuationComparison: (workflow: WorkflowRunRecord | null | undefined) => void;
  workflowFailureLineage: (workflow: WorkflowRunRecord) => WorkflowRunRecord[];
  workflowLatestFailureContext: (
    workflow: WorkflowRunRecord | null | undefined,
  ) => { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null;
  workflowOwnFailureContext: (
    workflow: WorkflowRunRecord | null | undefined,
  ) => { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null;
  workflowComparisonSummary: (base: WorkflowRunRecord, target: WorkflowRunRecord) => string[];
  workflowFamilyArtifactOutputs: (workflow: WorkflowRunRecord) => WorkflowFamilyArtifactOutput[];
  workflowHistoryArtifactEntries: (workflow: WorkflowRunRecord) => WorkflowHistoryArtifactEntry[];
  workflowCheckpointHistoryEntries: (workflow: WorkflowRunRecord) => WorkflowCheckpointHistoryEntry[];
  workflowLineageEventEntries: (workflow: WorkflowRunRecord) => WorkflowLineageEventEntry[];
  workflowHistorySummary: (workflow: WorkflowRunRecord) => string[];
  workflowBranchOriginSummary: (workflow: WorkflowRunRecord) => string[];
  workflowBranchDebugSummary: (workflow: WorkflowRunRecord) => string[];
  inspectWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  loadBoardBoundWorkflowRun: (
    workflowRunId: string,
    ownerSessionId: string,
    isCurrentInspection: () => boolean,
    browserReference?: WorkBoardReceiptReference | null,
    calendarReference?: WorkBoardReceiptReference | null,
    partialBinding?: PartialArtifactInspectionBinding,
  ) => Promise<{
    job: Record<string, unknown> | null;
    workflow: BoardBoundWorkflowRun | null;
    status?: number;
    browserResultRequested?: boolean;
    browserResult?: BoardBrowserResultPreview | null;
    calendarResultRequested?: boolean;
    calendarResult?: BoardCalendarResultPreview | null;
  }>;
  boardWorkflowEvidenceUnavailable: (status?: number) => string;
  queueLiveWorkflowResumePlan: (
    workflow: WorkflowRunRecord | null | undefined,
    options?: {
      action?: string;
      stepId?: string | null;
      actionHandle?: Record<string, unknown> | null;
      fallbackDraft?: string | null;
      fallbackThreadId?: string | null;
      label?: string;
    },
  ) => Promise<void>;
  continueWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  buildWorkflowRedirectDraft: (workflow: WorkflowRunRecord) => string;
  workflowRecoveryAuthority: (
    workflow: WorkflowRunRecord | null | undefined,
  ) => {
    allowed: boolean;
    reason: string;
    workflow: WorkflowRunRecord | null;
    approval: PendingApproval | null;
  };
  failedWorkflowStep: (workflow: WorkflowRunRecord) => WorkflowStepRecord | null;
  workflowPrimaryOutputPath: (workflow: WorkflowRunRecord | null | undefined) => string | null;
  queueWorkflowOutputComparison: (
    currentWorkflow: WorkflowRunRecord | null | undefined,
    relatedWorkflow: WorkflowRunRecord | null | undefined,
    relatedOutputPathOverride?: string | null,
  ) => void;
}

export function useWorkflowRuns({
  artifacts,
  workflows,
  sessionId,
  approvalLoadState,
  operatorAuth,
  activeGoalsForCockpit,
  currentGoal,
  currentGoalLoop,
  latestGoalReceipt,
  deepPaneLoadState,
  approvalForWorkflow,
  fetchCockpitJson,
  fetchCockpitBatch,
  updateDeepPaneState,
  markDeepPaneLoaded,
  setSelectedInspector,
  setOperatorStatus,
  queueComposerDraft,
  queueThreadDraft,
}: WorkflowRunsInputs): WorkflowRuns {

  const [workflowRuns, setWorkflowRuns] = useState<WorkflowRunRecord[]>([]);
  const [artifactLineageRuns, setArtifactLineageRuns] = useState<WorkflowRunRecord[]>([]);

  // The chat session a workflow-run load was started for must still be current when
  // it lands; a load that finishes after a session switch, or after a newer load
  // started, is dropped (#1368). A dropped load releases its loading state, unless
  // a newer load owns it, so the operator can load the current session's runs.
  const latestSessionIdRef = useRef(sessionId);
  const workflowRunsLoadGenerationRef = useRef(0);
  const loadWorkflowRuns = useCallback(async (isCurrent?: () => boolean) => {
    const startedSessionId = sessionId;
    if ((isCurrent && !isCurrent()) || latestSessionIdRef.current !== startedSessionId) return [];
    const generation = ++workflowRunsLoadGenerationRef.current;
    const latest = () => workflowRunsLoadGenerationRef.current === generation;
    const current = () => (isCurrent ? isCurrent() : true) && latestSessionIdRef.current === startedSessionId && latest();
    // A superseded load writes nothing; the newer load owns the results and the
    // loader state. Only the latest load releases the loader when it is dropped.
    const drop = (): WorkflowRunRecord[] => {
      if (latest()) updateDeepPaneState("workflows", "idle");
      return [];
    };
    updateDeepPaneState("workflows", "loading");
    const [workflowRunsResult, artifactLineageRunsResult] = await fetchCockpitBatch([
      () => startedSessionId
        ? fetchCockpitJson(`${API_URL}/api/workflows/runs?limit=8&session_id=${encodeURIComponent(startedSessionId)}`, 5000)
        // A new conversation has no runs until it has a session ID.
        : Promise.resolve({ ok: true, payload: { runs: [] } }),
      () => fetchCockpitJson(`${API_URL}/api/workflows/runs?limit=40`, 5000),
    ]);
    if (!current()) return drop();
    let primaryOk = false;
    let primaryRuns: WorkflowRunRecord[] = [];
    let lineageRuns: WorkflowRunRecord[] = [];
    if (workflowRunsResult.ok && workflowRunsResult.payload && typeof workflowRunsResult.payload === "object") {
      const runs = (workflowRunsResult.payload as { runs?: unknown }).runs;
      primaryRuns = Array.isArray(runs)
        ? runs.map((run: Record<string, unknown>) => normalizeWorkflowRun(run))
        : [];
      setWorkflowRuns(primaryRuns);
      primaryOk = true;
    }
    if (!current()) return drop();
    if (artifactLineageRunsResult.ok && artifactLineageRunsResult.payload && typeof artifactLineageRunsResult.payload === "object") {
      const runs = (artifactLineageRunsResult.payload as { runs?: unknown }).runs;
      lineageRuns = Array.isArray(runs)
        ? runs.map((run: Record<string, unknown>) => normalizeWorkflowRun(run))
        : [];
      setArtifactLineageRuns(lineageRuns);
    } else if (!primaryOk) {
      setArtifactLineageRuns([]);
    }
    if (!current()) return drop();
    markDeepPaneLoaded("workflows", primaryOk);
    return [...lineageRuns, ...primaryRuns];
  }, [fetchCockpitBatch, fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  // The session-scoped runs (`workflowRuns`, fetched with `session_id`) belong to the
  // session they were loaded for. On a session switch they are cleared before paint,
  // so the old session's runs are never shown for the new one. If the operator had
  // asked for workflow runs (the loader is not idle), the new session's runs load
  // straight away: opening a workflow's thread from triage switches the session, and
  // the operator should keep seeing current runs rather than an empty list. The
  // lineage runs are fetched without a session filter, so they stay until that load
  // replaces them. Loads still in flight for the old session are dropped by the
  // session and generation guards above.
  //
  // Focus: draft actions move focus to the composer, which never unmounts. A workflow
  // row the operator acted on can still disappear under them: "open thread" hides
  // itself once its thread is the active session, and the clear removes the old
  // session's rows. Focus then falls to the page, so it is put back on the area the row
  // was in (triage or the timeline, both focusable and mounted while loading and once
  // loaded). Focus is only ever restored when it fell to the page because the last
  // focused element in such an area was removed, so it never takes focus from anything.
  const lastWorkflowRegionFocusRef = useRef<{ element: Element; region: HTMLElement } | null>(null);
  useEffect(() => {
    const onFocusIn = (event: FocusEvent) => {
      const target = event.target instanceof Element ? event.target : null;
      const region = target?.closest<HTMLElement>("[data-workflow-runs-region]") ?? null;
      lastWorkflowRegionFocusRef.current = target && region ? { element: target, region } : null;
    };
    // A press outside these areas is the operator moving on, even when it focuses
    // nothing, so a later removal must not pull focus back.
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target?.closest("[data-workflow-runs-region]")) lastWorkflowRegionFocusRef.current = null;
    };
    document.addEventListener("focusin", onFocusIn);
    document.addEventListener("pointerdown", onPointerDown, true);
    return () => {
      document.removeEventListener("focusin", onFocusIn);
      document.removeEventListener("pointerdown", onPointerDown, true);
    };
  }, []);
  const restoreWorkflowRegionFocus = useCallback(() => {
    const last = lastWorkflowRegionFocusRef.current;
    if (!last || last.element.isConnected) return;
    lastWorkflowRegionFocusRef.current = null;
    // Chrome can still report the removed element as active until its focus fixup runs.
    const active = document.activeElement;
    if (active && active !== document.body && active.isConnected) return;
    if (last.region.isConnected) last.region.focus({ preventScroll: true });
  }, []);
  const workflowLoadRequested = deepPaneLoadState.workflows !== "idle";
  const hasWorkflowRuns = workflowRuns.length > 0;
  useLayoutEffect(() => {
    if (latestSessionIdRef.current === sessionId) return;
    latestSessionIdRef.current = sessionId;
    // Rows tied to the old session (such as "open thread" for the new one) are already gone.
    restoreWorkflowRegionFocus();
    if (hasWorkflowRuns) setWorkflowRuns([]);
    // The inspector follows the same rule: a workflow tied to other threads closes
    // rather than showing as if it belonged to this one. It stays when this session is
    // its thread or the session that ran it, and when it names no thread at all.
    setSelectedInspector((current) => {
      if (current?.kind !== "workflow") return current;
      const owners = [current.workflow.threadId, current.workflow.sessionId].filter(Boolean);
      return owners.length > 0 && !owners.includes(sessionId) ? null : current;
    });
    if (workflowLoadRequested) void loadWorkflowRuns();
  }, [hasWorkflowRuns, loadWorkflowRuns, restoreWorkflowRegionFocus, sessionId, workflowLoadRequested]);
  useLayoutEffect(() => {
    restoreWorkflowRegionFocus();
  }, [restoreWorkflowRegionFocus, workflowRuns]);

  const workflowRunsWithArtifacts = useMemo(() => {
    const artifactMap = new Map(
      artifacts.map((artifact) => [`${artifact.sessionId ?? "global"}:${artifact.filePath}`, artifact]),
    );
    return workflowRuns.map((run) => ({
      ...run,
      artifacts: run.artifactPaths
        .map((filePath) => artifactMap.get(`${run.sessionId ?? "global"}:${filePath}`))
        .filter((artifact): artifact is ArtifactRecord => artifact != null),
    }));
  }, [artifacts, workflowRuns]);
  const artifactLineageRunsWithArtifacts = useMemo(() => {
    const artifactMap = new Map(
      artifacts.map((artifact) => [`${artifact.sessionId ?? "global"}:${artifact.filePath}`, artifact]),
    );
    return artifactLineageRuns.map((run) => ({
      ...run,
      artifacts: run.artifactPaths
        .map((filePath) => artifactMap.get(`${run.sessionId ?? "global"}:${filePath}`))
        .filter((artifact): artifact is ArtifactRecord => artifact != null),
    }));
  }, [artifactLineageRuns, artifacts]);
  const workspaceWorkflowRunsWithArtifacts = useMemo(() => {
    const entries = new Map<string, WorkflowRunRecord>();
    artifactLineageRunsWithArtifacts.forEach((workflow) => {
      entries.set(workflow.runIdentity ?? workflow.id, workflow);
    });
    workflowRunsWithArtifacts.forEach((workflow) => {
      entries.set(workflow.runIdentity ?? workflow.id, workflow);
    });
    return [...entries.values()].sort(compareWorkflowRunsNewestFirst);
  }, [artifactLineageRunsWithArtifacts, workflowRunsWithArtifacts]);
  const workflowRunById = useMemo(
    () => new Map(workspaceWorkflowRunsWithArtifacts.map((workflow) => [workflow.id, workflow])),
    [workspaceWorkflowRunsWithArtifacts],
  );
  const workflowRunByIdentity = useMemo(() => {
    const entries = workspaceWorkflowRunsWithArtifacts
      .filter((workflow) => typeof workflow.runIdentity === "string" && workflow.runIdentity.trim().length > 0)
      .map((workflow) => [workflow.runIdentity as string, workflow] as const);
    return new Map(entries);
  }, [workspaceWorkflowRunsWithArtifacts]);
  const workflowChildrenByParentIdentity = useMemo(() => {
    const grouped = new Map<string, WorkflowRunRecord[]>();
    workspaceWorkflowRunsWithArtifacts.forEach((workflow) => {
      if (!workflow.parentRunIdentity) return;
      const existing = grouped.get(workflow.parentRunIdentity) ?? [];
      existing.push(workflow);
      grouped.set(workflow.parentRunIdentity, existing);
    });
    grouped.forEach((entries, key) => {
      grouped.set(key, [...entries].sort(compareWorkflowRunsNewestFirst));
    });
    return grouped;
  }, [workspaceWorkflowRunsWithArtifacts]);
  const workflowFamilyByRootIdentity = useMemo(() => {
    const grouped = new Map<string, WorkflowRunRecord[]>();
    workspaceWorkflowRunsWithArtifacts.forEach((workflow) => {
      const rootIdentity = workflowFamilyRootIdentity(workflow);
      const existing = grouped.get(rootIdentity) ?? [];
      existing.push(workflow);
      grouped.set(rootIdentity, existing);
    });
    grouped.forEach((entries, key) => {
      grouped.set(key, [...entries].sort(compareWorkflowRunsNewestFirst));
    });
    return grouped;
  }, [workspaceWorkflowRunsWithArtifacts]);
  const artifactRoundtripWorkflows = useMemo(
    () =>
      workflows.filter(
        (workflow) =>
          workflow.user_invocable
          && workflow.enabled
          && workflow.is_available !== false
          && supportsArtifactRoundtrip(workflow),
      ),
    [workflows],
  );
  const workflowDefinitionByName = useMemo(
    () => new Map(workflows.map((workflow) => [workflow.name, workflow])),
    [workflows],
  );
  function compatibleArtifactWorkflows(
    artifactPath: string,
    producedArtifactTypes?: string[],
    excludeWorkflowNames: string[] = [],
  ): WorkflowInfo[] {
    return artifactRoundtripWorkflows.filter((workflow) =>
      !excludeWorkflowNames.includes(workflow.name)
      && !excludeWorkflowNames.includes(workflow.tool_name)
      &&
      workflowAcceptsArtifact(workflow, artifactPath, producedArtifactTypes),
    );
  }
  function resolveWorkflowRun(workflow: WorkflowRunRecord): WorkflowRunRecord {
    if (isBoardBoundWorkflowRun(workflow)) return workflow;
    if (workflow.runIdentity) {
      return workflowRunByIdentity.get(workflow.runIdentity) ?? workflowRunById.get(workflow.id) ?? workflow;
    }
    return workflowRunById.get(workflow.id) ?? workflow;
  }
  function workflowChildRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    if (!workflow.runIdentity) return [];
    return workflowChildrenByParentIdentity.get(workflow.runIdentity) ?? [];
  }
  function workflowFamilyRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    return workflowFamilyByRootIdentity.get(workflowFamilyRootIdentity(workflow)) ?? [workflow];
  }
  function workflowLineageScopeLabel(base: WorkflowRunRecord, target: WorkflowRunRecord): string {
    const baseIdentity = base.runIdentity ?? base.id;
    const targetIdentity = target.runIdentity ?? target.id;
    if (targetIdentity === baseIdentity) return "current run";
    const bestContinuation = workflowBestContinuationRun(base);
    if (bestContinuation && (bestContinuation.runIdentity ?? bestContinuation.id) === targetIdentity) {
      return "best continuation";
    }
    if (base.parentRunIdentity && target.runIdentity === base.parentRunIdentity) {
      return "parent run";
    }
    if (workflowPeerRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "peer branch";
    }
    if (workflowChildRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "child branch";
    }
    if (workflowAncestorRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "ancestor run";
    }
    if (workflowFailureLineage(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "failure lineage";
    }
    if (workflowFamilyRuns(base).some((entry) => (entry.runIdentity ?? entry.id) === targetIdentity)) {
      return "family branch";
    }
    return "related run";
  }
  function workflowRelevantHistoryRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    return [
      resolved,
      ...workflowFamilyRuns(resolved),
      ...workflowAncestorRuns(resolved),
    ].filter((entry) => {
      const key = entry.runIdentity ?? entry.id;
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    }).sort(compareWorkflowRunsNewestFirst);
  }
  function workflowPeerRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    if (!workflow.parentRunIdentity) return [];
    return (workflowChildrenByParentIdentity.get(workflow.parentRunIdentity) ?? [])
      .filter((entry) => entry.runIdentity !== workflow.runIdentity);
  }
  function workflowAncestorRuns(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    const ancestors: WorkflowRunRecord[] = [];
    const seen = new Set<string>();
    let cursor = workflow.parentRunIdentity;
    while (cursor && !seen.has(cursor)) {
      seen.add(cursor);
      const parent = workflowRunByIdentity.get(cursor);
      if (!parent) break;
      ancestors.push(parent);
      cursor = parent.parentRunIdentity ?? null;
    }
    return ancestors;
  }
  function workflowLatestBranchRun(workflow: WorkflowRunRecord): WorkflowRunRecord | null {
    const childRuns = workflowChildRuns(workflow);
    if (childRuns.length > 0) return childRuns[0] ?? null;
    if (!workflow.runIdentity) return null;
    const ancestorIds = new Set(workflowAncestorRuns(workflow).map((entry) => entry.runIdentity).filter(Boolean));
    const familyRuns = workflowFamilyRuns(workflow);
    return familyRuns.find((entry) => (
      entry.runIdentity !== workflow.runIdentity
      && !!entry.parentRunIdentity
      && !ancestorIds.has(entry.runIdentity)
    )) ?? null;
  }
  function workflowSupervisionLabel(workflow: WorkflowRunRecord): string {
    const childRuns = workflowChildRuns(workflow);
    if ((workflow.pendingApprovalCount ?? 0) > 0) return "approval gate";
    if (workflow.status === "running") return "live run";
    if (workflow.status === "awaiting_approval") return "awaiting approval";
    if ((workflow.status === "degraded" || workflow.status === "failed") && workflow.checkpointContextAvailable === true) {
      return "recovery ready";
    }
    if ((workflow.status === "degraded" || workflow.status === "failed") && workflow.continuedErrorSteps.length > 0) {
      return "rerun only";
    }
    if (childRuns.length > 0) return "branched";
    if (workflow.status === "succeeded") return "completed";
    return workflow.status.replace(/_/g, " ");
  }
  function workflowSupervisionSummary(workflow: WorkflowRunRecord): string[] {
    const summary = [workflowSupervisionLabel(workflow)];
    const childRuns = workflowChildRuns(workflow);
    const peerRuns = workflowPeerRuns(workflow);
    const familyRuns = workflowFamilyRuns(workflow);
    if (childRuns.length > 0) {
      summary.push(`${childRuns.length} child ${childRuns.length === 1 ? "branch" : "branches"}`);
    }
    if (peerRuns.length > 0) {
      summary.push(`${peerRuns.length} peer ${peerRuns.length === 1 ? "branch" : "branches"}`);
    }
    if (familyRuns.length > 1) {
      summary.push(`family ${familyRuns.length}`);
    }
    return summary;
  }
  function workflowCanContinue(workflow: WorkflowRunRecord): boolean {
    const approval = approvalForWorkflow(workflow);
    const continueTarget = approval?.thread_id ?? approval?.session_id ?? workflow.threadId ?? workflow.sessionId;
    const hasContinuation = Boolean(
      ((approval?.resume_message ?? workflow.threadContinueMessage) && continueTarget)
      || workflowCheckpointActions(workflow).length > 0
      || workflow.retryFromStepDraft,
    );
    return hasContinuation;
  }
  function workflowBestContinuationRun(workflow: WorkflowRunRecord): WorkflowRunRecord | null {
    const resolved = resolveWorkflowRun(workflow);
    const familyRuns = workflowFamilyRuns(resolved);
    const ancestorIds = new Set(
      workflowAncestorRuns(resolved)
        .map((entry) => entry.runIdentity)
        .filter((entry): entry is string => typeof entry === "string" && entry.length > 0),
    );
    const familyCandidates = familyRuns.filter((entry) => (
      entry.runIdentity !== resolved.runIdentity
      && (!entry.runIdentity || !ancestorIds.has(entry.runIdentity))
    ));
    return familyCandidates.find((entry) => (
      workflowCanContinue(entry)
      || entry.pendingApprovalCount
    )) ?? (
      workflowCanContinue(resolved) || resolved.pendingApprovalCount
        ? resolved
        : null
    );
  }
  function inspectLatestWorkflowBranch(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    inspectWorkflowRun(workflowLatestBranchRun(workflow));
  }
  function inspectWorkflowBestContinuation(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const bestContinuation = workflowBestContinuationRun(resolved);
    if (!bestContinuation) return;
    if ((bestContinuation.runIdentity ?? bestContinuation.id) === (resolved.runIdentity ?? resolved.id)) return;
    inspectWorkflowRun(bestContinuation);
  }
  function continueWorkflowBestContinuation(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const bestContinuation = workflowBestContinuationRun(resolved);
    if (!bestContinuation) return;
    if ((bestContinuation.runIdentity ?? bestContinuation.id) === (resolved.runIdentity ?? resolved.id)) return;
    continueWorkflowRun(bestContinuation);
  }
  function queueWorkflowBestContinuationComparison(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const bestContinuation = workflowBestContinuationRun(resolved);
    if (!bestContinuation) return;
    if ((bestContinuation.runIdentity ?? bestContinuation.id) === (resolved.runIdentity ?? resolved.id)) return;
    if (workflowPrimaryOutputPath(resolved) === workflowPrimaryOutputPath(bestContinuation)) return;
    queueWorkflowOutputComparison(resolved, bestContinuation);
  }
  function workflowFailureLineage(workflow: WorkflowRunRecord): WorkflowRunRecord[] {
    const familyRuns = workflowFamilyRuns(workflow);
    return familyRuns
      .filter((entry) => (
        entry.status === "failed"
        || entry.status === "degraded"
        || entry.continuedErrorSteps.length > 0
      ))
      .sort(compareWorkflowRunsNewestFirst);
  }
  function workflowLatestFailureContext(
    workflow: WorkflowRunRecord | null | undefined,
  ): { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null {
    if (!workflow) return null;
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    const candidates = [resolved, ...workflowFailureLineage(resolved)]
      .filter((entry) => {
        const key = entry.runIdentity ?? entry.id;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
      })
      .sort(compareWorkflowRunsNewestFirst);
    for (const candidate of candidates) {
      const step = failedWorkflowStep(candidate);
      if (step) {
        return { workflow: candidate, step };
      }
    }
    return null;
  }
  function workflowOwnFailureContext(
    workflow: WorkflowRunRecord | null | undefined,
  ): { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null {
    if (!workflow) return null;
    const resolved = resolveWorkflowRun(workflow);
    const step = failedWorkflowStep(resolved);
    return step ? { workflow: resolved, step } : null;
  }
  function workflowComparisonSummary(base: WorkflowRunRecord, target: WorkflowRunRecord): string[] {
    const summary: string[] = [];
    const baseUpdated = workflowUpdatedAtMs(base);
    const targetUpdated = workflowUpdatedAtMs(target);
    if (targetUpdated > baseUpdated) {
      summary.push("newer than current");
    } else if (targetUpdated < baseUpdated) {
      summary.push("older than current");
    }
    if (target.status !== base.status) {
      summary.push(`${target.status} vs ${base.status}`);
    }
    if ((target.artifactPaths.length || target.artifacts.length) > 0) {
      summary.push(`${Math.max(target.artifactPaths.length, target.artifacts.length)} outputs`);
    }
    if (target.resumeCheckpointLabel && target.resumeCheckpointLabel !== base.resumeCheckpointLabel) {
      summary.push(`checkpoint ${target.resumeCheckpointLabel}`);
    }
    return summary;
  }
  function workflowFamilyArtifactOutputs(workflow: WorkflowRunRecord): WorkflowFamilyArtifactOutput[] {
    const seen = new Set<string>();
    const outputs: WorkflowFamilyArtifactOutput[] = [];
    workflowFamilyRuns(workflow).forEach((entry) => {
      if (entry.runIdentity === workflow.runIdentity || entry.id === workflow.id) {
        return;
      }
      entry.artifacts.forEach((artifact) => {
        const key = `${artifact.filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath: artifact.filePath,
          createdAt: artifact.createdAt,
          sourceWorkflow: entry,
          sourceLabel: entry.summary,
        });
      });
      entry.artifactPaths.forEach((filePath, index) => {
        const key = `${filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath,
          createdAt: entry.updatedAt,
          sourceWorkflow: entry,
          sourceLabel: index === 0 ? entry.summary : `${entry.summary} output ${index + 1}`,
        });
      });
    });
    return outputs
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 4);
  }
  function workflowHistoryArtifactEntries(workflow: WorkflowRunRecord): WorkflowHistoryArtifactEntry[] {
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    const outputs: WorkflowHistoryArtifactEntry[] = [];
    workflowRelevantHistoryRuns(resolved).forEach((entry) => {
      const scopeLabel = workflowLineageScopeLabel(resolved, entry);
      entry.artifacts.forEach((artifact, index) => {
        const key = `${artifact.filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath: artifact.filePath,
          createdAt: artifact.createdAt,
          sourceWorkflow: entry,
          scopeLabel,
          summary: index === 0 ? entry.summary : `${entry.summary} output ${index + 1}`,
        });
      });
      entry.artifactPaths.forEach((filePath, index) => {
        const key = `${filePath}:${entry.runIdentity ?? entry.id}`;
        if (seen.has(key)) return;
        seen.add(key);
        outputs.push({
          key,
          filePath,
          createdAt: entry.updatedAt,
          sourceWorkflow: entry,
          scopeLabel,
          summary: index === 0 ? entry.summary : `${entry.summary} output ${index + 1}`,
        });
      });
    });
    return outputs
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 8);
  }
  function workflowCheckpointHistoryEntries(workflow: WorkflowRunRecord): WorkflowCheckpointHistoryEntry[] {
    const resolved = resolveWorkflowRun(workflow);
    const seen = new Set<string>();
    const entries: WorkflowCheckpointHistoryEntry[] = [];
    workflowRelevantHistoryRuns(resolved).forEach((entry) => {
      const scopeLabel = workflowLineageScopeLabel(resolved, entry);
      workflowCheckpointActions(entry).forEach((action) => {
        const key = `${entry.runIdentity ?? entry.id}:${action.stepId}:${action.label}`;
        if (seen.has(key)) return;
        seen.add(key);
        entries.push({
          key,
          createdAt: entry.updatedAt,
          stepId: action.stepId,
          kind: action.kind,
          actionLabel: action.label,
          sourceWorkflow: entry,
          scopeLabel,
          draft: action.draft,
          actionHandle: action.actionHandle,
        });
      });
      if (entry.retryFromStepDraft) {
        const failedStep = failedWorkflowStep(entry);
        const stepId = failedStep?.id ?? entry.resumeFromStep ?? "failed_step";
        const key = `${entry.runIdentity ?? entry.id}:${stepId}:retry-step`;
        if (!seen.has(key)) {
          seen.add(key);
          entries.push({
            key,
            createdAt: entry.updatedAt,
            stepId,
            kind: "retry_failed_step",
            actionLabel: "Retry Step",
            sourceWorkflow: entry,
            scopeLabel,
            draft: entry.retryFromStepDraft,
            actionHandle: entry.actionHandle,
          });
        }
      }
    });
    return entries
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 8);
  }
  function workflowLineageEventEntries(workflow: WorkflowRunRecord): WorkflowLineageEventEntry[] {
    const resolved = resolveWorkflowRun(workflow);
    const entries: WorkflowLineageEventEntry[] = [];
    workflowRelevantHistoryRuns(resolved).forEach((entry) => {
      const scopeLabel = workflowLineageScopeLabel(resolved, entry);
      const checkpointDraftByStep = new Map(
        workflowCheckpointActions(entry).map((action) => [action.stepId, action.draft]),
      );
      (entry.timeline ?? []).forEach((timelineEntry) => {
        const failedStep = failedWorkflowStep(entry);
        const timelineStep = timelineEntry.stepId
          ? entry.stepRecords?.find((record) => record.id === timelineEntry.stepId) ?? null
          : null;
        const failureStep = (timelineStep?.status === "failed" ? timelineStep : null) ?? (
          timelineEntry.kind.includes("failed") || timelineEntry.kind.includes("degraded")
            ? failedStep
            : null
        );
        const checkpointStepId = timelineEntry.stepId ?? failureStep?.id ?? null;
        const outputPath = timelineStep?.artifactPaths[0]
          ?? failureStep?.artifactPaths[0]
          ?? (timelineEntry.kind.includes("succeeded") || timelineEntry.kind.includes("degraded")
            ? workflowPrimaryOutputPath(entry)
            : null);
        entries.push({
          key: `${entry.runIdentity ?? entry.id}:${timelineEntry.kind}:${timelineEntry.at}:${timelineEntry.stepId ?? "none"}`,
          createdAt: timelineEntry.at,
          sourceWorkflow: entry,
          scopeLabel,
          timelineEntry,
          failureStep,
          checkpointDraft: checkpointStepId
            ? checkpointDraftByStep.get(checkpointStepId)
              ?? ((failedStep?.id ?? entry.resumeFromStep ?? null) === checkpointStepId
                ? entry.retryFromStepDraft ?? null
                : null)
            : null,
          outputPath,
        });
      });
    });
    return entries
      .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))
      .slice(0, 10);
  }
  function workflowHistorySummary(workflow: WorkflowRunRecord): string[] {
    const historyRuns = workflowRelevantHistoryRuns(workflow);
    const artifactCount = workflowHistoryArtifactEntries(workflow).length;
    const checkpointHistory = workflowCheckpointHistoryEntries(workflow);
    const checkpointCount = new Set(checkpointHistory.map((entry) => entry.stepId)).size;
    const recoveryPathCount = checkpointHistory.length;
    const lineageEventCount = workflowLineageEventEntries(workflow).length;
    const familyCount = Math.max(workflowFamilyRuns(workflow).length - 1, 0);
    const summary: string[] = [];
    if (familyCount > 0) summary.push(`family ${familyCount + 1}`);
    if (artifactCount > 0) summary.push(`history ${artifactCount} outputs`);
    if (checkpointCount > 0) summary.push(`${checkpointCount} checkpoints`);
    if (recoveryPathCount > checkpointCount) summary.push(`${recoveryPathCount} recovery paths`);
    if (lineageEventCount > 0) summary.push(`${lineageEventCount} lineage events`);
    if (historyRuns.length > 1) summary.push(`${historyRuns.length - 1} related runs`);
    return summary;
  }
  function workflowBranchOriginSummary(workflow: WorkflowRunRecord): string[] {
    const summary: string[] = [];
    const parent = workflow.parentRunIdentity
      ? workflowRunByIdentity.get(workflow.parentRunIdentity)
      : null;
    const familyRuns = workflowFamilyRuns(workflow);
    if (parent) {
      summary.push(`from ${parent.workflowName}`);
    } else if (familyRuns.length > 1) {
      summary.push("root branch");
    }
    if (workflow.resumeCheckpointLabel) {
      summary.push(`checkpoint ${workflow.resumeCheckpointLabel}`);
    } else if (workflow.branchKind) {
      summary.push(workflow.branchKind.replace(/_/g, " "));
    }
    if (typeof workflow.branchDepth === "number") {
      summary.push(`depth ${workflow.branchDepth}`);
    }
    return summary;
  }
  function workflowBranchDebugSummary(workflow: WorkflowRunRecord): string[] {
    const summary = workflowBranchOriginSummary(workflow);
    const bestContinuation = workflowBestContinuationRun(workflow);
    if (bestContinuation) {
      summary.push(
        bestContinuation.runIdentity === workflow.runIdentity
          ? "continue here"
          : `continue ${bestContinuation.workflowName}`,
      );
      summary.push(workflowSupervisionLabel(bestContinuation));
    }
    const latestFailure = workflowFailureLineage(workflow)[0];
    if (latestFailure) {
      summary.push(`latest failure ${latestFailure.summary}`);
    }
    return summary;
  }
  function inspectWorkflowRun(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    setSelectedInspector({ kind: "workflow", workflow: resolveWorkflowRun(workflow) });
  }

  async function loadBoardBoundWorkflowRun(
    workflowRunId: string,
    ownerSessionId: string,
    isCurrentInspection: () => boolean,
    browserReference?: WorkBoardReceiptReference | null,
    calendarReference?: WorkBoardReceiptReference | null,
    partialBinding?: PartialArtifactInspectionBinding,
  ): Promise<{
    job: Record<string, unknown> | null;
    workflow: BoardBoundWorkflowRun | null;
    status?: number;
    browserResultRequested?: boolean;
    browserResult?: BoardBrowserResultPreview | null;
    calendarResultRequested?: boolean;
    calendarResult?: BoardCalendarResultPreview | null;
  }> {
    const browserResultRequested = Boolean(
      browserReference && isBrowserResultReference(browserReference),
    );
    const calendarResultRequested = Boolean(
      calendarReference && isCalendarResultReference(calendarReference),
    );
    const query = browserResultRequested
      ? "?include_browser_result=true"
      : calendarResultRequested
        ? "?include_calendar_result=true"
        : "";
    const result = await fetchCockpitJson(
      `${API_URL}/api/workflows/jobs/${encodeURIComponent(workflowRunId)}${query}`,
      5000,
      () => !isCurrentInspection(),
    );
    if (!isCurrentInspection() || !result.ok) {
      return {
        job: null,
        workflow: null,
        status: result.status,
        browserResultRequested,
        browserResult: null,
        calendarResultRequested,
        calendarResult: null,
      };
    }
    const payload = boardBoundRecord(result.payload);
    const job = boardBoundRecord(payload?.job);
    if (!job || job.job_id !== workflowRunId) {
      return {
        job: null,
        workflow: null,
        status: result.status,
        browserResultRequested,
        browserResult: null,
        calendarResultRequested,
        calendarResult: null,
      };
    }
    if (partialBinding && !partialJobHasExactReceipt(job, partialBinding)) {
      return { job: null, workflow: null, status: result.status };
    }
    const browserResultStatus = job.browser_result_status;
    const browserResult = browserResultRequested && browserResultStatus === "available"
      ? normalizeBoardBrowserResult(job.browser_result, browserReference!)
      : null;
    const calendarResultStatus = job.calendar_result_status;
    const calendarResult = calendarResultRequested && calendarResultStatus === "available"
      ? normalizeBoardCalendarResult(job.calendar_result, calendarReference!)
      : null;
    return {
      job,
      workflow: normalizeBoardBoundWorkflowJob(job, ownerSessionId),
      status: result.status,
      browserResultRequested,
      browserResult,
      calendarResultRequested,
      calendarResult,
    };
  }

  function boardWorkflowEvidenceUnavailable(status?: number): string {
    if (status === 401 || status === 403 || status === 404) {
      return "The task's linked workflow evidence is unavailable for the current authenticated session. Refresh the task and retry.";
    }
    return "Workflow evidence could not be loaded. Refresh workflow evidence and retry.";
  }

  async function queueLiveWorkflowResumePlan(
    workflow: WorkflowRunRecord | null | undefined,
    options: {
      action?: string;
      stepId?: string | null;
      actionHandle?: Record<string, unknown> | null;
      fallbackDraft?: string | null;
      fallbackThreadId?: string | null;
      label?: string;
    } = {},
  ) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const label = options.label ?? resolved.workflowName;
    const authority = workflowRecoveryAuthority(resolved);
    if (!authority.allowed) {
      setOperatorStatus(`Live recovery control blocked ${label}: ${authority.reason}.`);
      return;
    }
    if (!resolved.runIdentity) return;
    setOperatorStatus(`Checking live recovery plan for ${label}...`);
    try {
      const action = options.action ?? "resume";
      const actionHandle = options.actionHandle ?? resolved.actionHandle;
      const response = await apiFetch(
        `${API_URL}/api/workflows/runs/${encodeURIComponent(resolved.runIdentity)}/control`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            action,
            step_id: options.stepId ?? undefined,
            action_handle: actionHandle && actionHandle.action === action ? actionHandle : undefined,
            target: options.stepId ?? resolved.workflowName,
            owner: "cockpit",
            operator_context: {
              source: "cockpit",
              workflow_name: resolved.workflowName,
              status: resolved.status,
              session_id: resolved.sessionId,
              conversation_id: resolved.sessionId,
              approval_conversation_id: resolved.sessionId,
              thread_id: resolved.threadId,
              owner_principal_id: operatorAuth.principalId,
              approval_owner_principal_id: operatorAuth.principalId,
              approval_owner_operator_session_id: operatorAuth.sessionId,
              operator_session_id: operatorAuth.sessionId,
              approval_id: authority.approval?.id,
              approval_receipt: authority.approval?.approval_receipt,
              workflow_run_identity: resolved.runIdentity,
              goal_id: resolved.goalId,
              goal_revision: resolved.goalRevision,
              criterion_id: resolved.criterionId,
              plan_revision: resolved.planRevision,
              candidate_id: resolved.candidateId,
            },
          }),
        },
      );
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const rawDetail = payload && typeof payload === "object" && "detail" in payload
          ? (payload as { detail?: unknown }).detail
          : null;
        const detail = rawDetail && typeof rawDetail === "object" && !Array.isArray(rawDetail)
          ? String(
            (rawDetail as { message?: unknown; code?: unknown }).message
              ?? (rawDetail as { code?: unknown }).code
              ?? `Could not build a live recovery plan for ${label}`,
          )
          : typeof rawDetail === "string"
            ? rawDetail
            : `Could not build a live recovery plan for ${label}`;
        setOperatorStatus(`Live recovery control refused ${label}: ${detail}`);
        return;
      }
      const plan = payload && typeof payload === "object"
        ? (payload as { resume_plan?: unknown }).resume_plan
        : null;
      const planRecord = plan && typeof plan === "object" && !Array.isArray(plan)
        ? plan as Record<string, unknown>
        : null;
      const returnedActionHandle = planRecord?.action_handle && typeof planRecord.action_handle === "object" && !Array.isArray(planRecord.action_handle)
        ? planRecord.action_handle as Record<string, unknown>
        : null;
      const approvalScope = authority.approval?.approval_scope ?? authority.approval?.approval_context;
      const draft = typeof planRecord?.draft === "string" && planRecord.draft.trim()
        ? redactApprovalText(planRecord.draft, approvalScope)
        : (
          !returnedActionHandle && typeof planRecord?.continue_message === "string" && planRecord.continue_message.trim()
            ? redactApprovalText(planRecord.continue_message, approvalScope)
            : null
        );
      if (!draft) {
        setOperatorStatus(
          returnedActionHandle
            ? `Live recovery control recorded for ${label}`
            : `No recovery draft is available for ${label}`,
        );
        return;
      }
      const threadId = options.fallbackThreadId ?? resolved.threadId ?? resolved.sessionId;
      if (typeof planRecord?.continue_message === "string" && planRecord.continue_message === draft && threadId) {
        await queueThreadDraft(draft, threadId);
      } else {
        queueComposerDraft(draft);
      }
      const checkpointLabel = typeof planRecord?.resume_checkpoint_label === "string"
        ? planRecord.resume_checkpoint_label
        : null;
      setOperatorStatus(
        checkpointLabel
          ? `Loaded live recovery plan for ${label}: ${checkpointLabel}`
          : `Loaded live recovery plan for ${label}`,
      );
    } catch {
      setOperatorStatus(`Could not reach workflow recovery controls for ${label}; no fallback draft was queued.`);
    }
  }
  function continueWorkflowRun(workflow: WorkflowRunRecord | null | undefined) {
    if (!workflow) return;
    const resolved = resolveWorkflowRun(workflow);
    const approval = approvalForWorkflow(resolved);
    const continueMessage = approval?.resume_message ?? resolved.threadContinueMessage;
    const threadId = approval?.thread_id ?? approval?.session_id ?? resolved.threadId ?? resolved.sessionId;
    void queueLiveWorkflowResumePlan(resolved, {
      action: "resume",
      fallbackDraft: continueMessage ?? undefined,
      fallbackThreadId: threadId,
      label: resolved.workflowName,
    });
  }

  function buildWorkflowRedirectDraft(workflow: WorkflowRunRecord): string {
    const resolved = resolveWorkflowRun(workflow);
    const parts = [
      `Redirect workflow "${resolved.workflowName}" from its current state.`,
      `Current status: ${resolved.status}.`,
      `Current summary: ${resolved.summary}.`,
    ];
    if (resolved.threadContinueMessage) {
      parts.push("Keep the current thread continuity instead of starting a fresh run.");
    }
    if (resolved.artifactPaths[0]) {
      parts.push(`Consider the latest artifact at "${resolved.artifactPaths[0]}".`);
    }
    return parts.join(" ");
  }

  function workflowRecoveryAuthority(workflow: WorkflowRunRecord | null | undefined): {
    allowed: boolean;
    reason: string;
    workflow: WorkflowRunRecord | null;
    approval: PendingApproval | null;
  } {
    if (!workflow) {
      return {
        allowed: false,
        reason: "workflow identity is unavailable",
        workflow: null,
        approval: null,
      };
    }
    const resolved = resolveWorkflowRun(workflow);
    const approval = approvalForWorkflow(resolved);
    const hasPendingApproval = Boolean(
      (resolved.pendingApprovalCount ?? 0) > 0
      || resolved.pendingApprovalIds?.length
      || resolved.pendingApprovals?.length,
    );
    const bindingState = goalWorkflowBindingState({
      activeGoalCount: activeGoalsForCockpit.length,
      goalId: currentGoal?.id,
      goalRevision: currentGoal?.revision ?? currentGoalLoop?.goal.revision,
      criterionId: currentGoalLoop?.criterion?.criterion_id ?? currentGoal?.success_criterion?.criterion_id,
      planRevision: latestGoalReceipt?.plan_revision ?? null,
      candidateId: latestGoalReceipt?.candidate_id ?? null,
      workflowGoalId: resolved.goalId,
      workflowGoalRevision: resolved.goalRevision,
      workflowCriterionId: resolved.criterionId,
      workflowPlanRevision: resolved.planRevision,
      workflowCandidateId: resolved.candidateId,
    });
    if (operatorAuth.status !== "authenticated" || !operatorAuth.principalId || !operatorAuth.sessionId) {
      return {
        allowed: false,
        reason: "operator authority is unavailable",
        workflow: resolved,
        approval,
      };
    }
    if (!resolved.runIdentity) {
      return {
        allowed: false,
        reason: "workflow run identity is unavailable",
        workflow: resolved,
        approval,
      };
    }
    if (!resolved.sessionId || resolved.sessionId !== operatorAuth.sessionId) {
      return {
        allowed: false,
        reason: "workflow conversation or operator session does not match",
        workflow: resolved,
        approval,
      };
    }
    if (bindingState !== "matched") {
      return {
        allowed: false,
        reason: "workflow goal, criterion, or revision binding is unavailable or stale",
        workflow: resolved,
        approval,
      };
    }
    if (
      resolved.availability === "durable"
      && resolved.status === "awaiting_approval"
      && (!approval || !approval.approval_receipt)
    ) {
      return {
        allowed: false,
        reason: "typed approval receipt is unavailable",
        workflow: resolved,
        approval,
      };
    }
    if (approvalLoadState !== "ready") {
      return {
        allowed: false,
        reason: "approval authority is unavailable or stale",
        workflow: resolved,
        approval,
      };
    }
    if ((hasPendingApproval || Boolean(approval)) && !isApprovalAuthorityReady(approval, operatorAuth, approvalLoadState)) {
      return {
        allowed: false,
        reason: "approval authority is unavailable or stale",
        workflow: resolved,
        approval,
      };
    }
    return { allowed: true, reason: "", workflow: resolved, approval };
  }

  function failedWorkflowStep(workflow: WorkflowRunRecord): WorkflowStepRecord | null {
    return (
      workflow.stepRecords?.find((step) =>
        step.status !== "succeeded" || workflow.continuedErrorSteps.includes(step.id),
      ) ?? null
    );
  }

  function workflowPrimaryOutputPath(workflow: WorkflowRunRecord | null | undefined): string | null {
    if (!workflow) return null;
    const resolved = resolveWorkflowRun(workflow);
    return resolved.artifacts[0]?.filePath ?? resolved.artifactPaths[0] ?? null;
  }

  function queueWorkflowOutputComparison(
    currentWorkflow: WorkflowRunRecord | null | undefined,
    relatedWorkflow: WorkflowRunRecord | null | undefined,
    relatedOutputPathOverride?: string | null,
  ) {
    const currentOutputPath = workflowPrimaryOutputPath(currentWorkflow);
    const relatedOutputPath = relatedOutputPathOverride ?? workflowPrimaryOutputPath(relatedWorkflow);
    if (!currentOutputPath || !relatedOutputPath) return;
    queueComposerDraft(
      `Compare the workspace files "${currentOutputPath}" and "${relatedOutputPath}". `
      + "Summarize the key differences, what changed between these workflow outputs, and whether the related branch improved the result.",
    );
  }

  return {
    workflowRuns,
    artifactLineageRuns,
    loadWorkflowRuns,
    workflowRunsWithArtifacts,
    artifactLineageRunsWithArtifacts,
    workspaceWorkflowRunsWithArtifacts,
    workflowRunById,
    workflowRunByIdentity,
    workflowChildrenByParentIdentity,
    workflowFamilyByRootIdentity,
    artifactRoundtripWorkflows,
    workflowDefinitionByName,
    compatibleArtifactWorkflows,
    resolveWorkflowRun,
    workflowChildRuns,
    workflowFamilyRuns,
    workflowLineageScopeLabel,
    workflowRelevantHistoryRuns,
    workflowPeerRuns,
    workflowAncestorRuns,
    workflowLatestBranchRun,
    workflowSupervisionLabel,
    workflowSupervisionSummary,
    workflowCanContinue,
    workflowBestContinuationRun,
    inspectLatestWorkflowBranch,
    inspectWorkflowBestContinuation,
    continueWorkflowBestContinuation,
    queueWorkflowBestContinuationComparison,
    workflowFailureLineage,
    workflowLatestFailureContext,
    workflowOwnFailureContext,
    workflowComparisonSummary,
    workflowFamilyArtifactOutputs,
    workflowHistoryArtifactEntries,
    workflowCheckpointHistoryEntries,
    workflowLineageEventEntries,
    workflowHistorySummary,
    workflowBranchOriginSummary,
    workflowBranchDebugSummary,
    inspectWorkflowRun,
    loadBoardBoundWorkflowRun,
    boardWorkflowEvidenceUnavailable,
    queueLiveWorkflowResumePlan,
    continueWorkflowRun,
    buildWorkflowRedirectDraft,
    workflowRecoveryAuthority,
    failedWorkflowStep,
    workflowPrimaryOutputPath,
    queueWorkflowOutputComparison,
  };
}

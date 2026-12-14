// Operator terminal window of the cockpit (#1368): split out of CockpitView so it
// re-renders only when its own props change. Behaviour and DOM are unchanged.
import { memo, useCallback, useInsertionEffect, useMemo, useRef, useState, type Dispatch, type ReactNode, type SetStateAction } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { useChatStore } from "../../stores/chatStore";
import { buildWorkflowDraft, type WorkflowInfo } from "../settings/workflowDraft";
import type { ArtifactRecord, CockpitAuditEvent, WorkflowRunRecord, WorkflowStepRecord } from "./inspector";
import { redactApprovalText } from "./cockpitAuthority";
import { type ExtensionGovernanceSummary, type GovernedExtensionConsoleRow, IMPORTED_CAPABILITY_FAMILY_DEFS, type ImportedCapabilityFamilySummary, type OperatorBackgroundSessions, type OperatorBackgroundSupervisionEntry, type OperatorContinuityGraph, type OperatorControlPlane, type OperatorEngineeringMemory, type OperatorEngineeringMemoryEntry, type OperatorM5OperatingLayer, type OperatorM6MemorySuperiority, type OperatorM7Cockpit, type OperatorWorkflowOrchestration, type OperatorWorkflowOrchestrationEntry, buildCatalogExtensionConsoleRow, buildExtensionPackageReviewDraft, buildInstalledExtensionConsoleRow, extensionPackageQuarantined, extensionPackageRevoked, formatExtensionGovernanceSummary, formatExtensionPublisherLabel, isContributionActive, mergeRuntimeReadiness, normalizeOperatorBackgroundSessions, normalizeOperatorContinuityGraph, normalizeOperatorControlPlane, normalizeOperatorEngineeringMemory, normalizeOperatorM5OperatingLayer, normalizeOperatorM6MemorySuperiority, normalizeOperatorM7Cockpit, normalizeWorkflowOrchestration, summarizeMissingPermissions } from "./operatorSurfaceModel";
import { approvalActionLabel, buildExtensionManifestEntity, buildMcpEntity, buildSkillEntity, buildWorkflowDefinitionEntity, canOpenLedgerThread, formatAge, formatContinuityLabel, formatExtensionCompatibilityLabel, formatExtensionContractSummary, formatExtensionDiagnosticsSummary, formatOperatorMode, formatUsd, normalizeRuntimeStatus, normalizeWorkflowRun, readActionList, shortIdentifier, storeRuntimeReceipt, workflowStepSummary } from "./cockpitViewShared";
import type { ActivityLedgerSummary, ApprovalMode, BrowserProviderControlInfo, BrowserSessionControlInfo, BrowserSessionJournalEntry, CapabilityAction, CapabilityBootstrapResponse, CapabilityPackReadback, CapabilityPreflightResponse, CapabilityRecommendation, CatalogItemInfo, CockpitFetchResult, DeepPaneKey, DeepPaneLoadState, DoctorPlanRecord, ExtensionPackageInfo, ExtensionStudioEntry, GuardianMemoryLiveControl, InspectorSelection, MarketplaceFlowInfo, McpPolicyMode, McpServerInfo, ObserverPresenceSurfaceSnapshot, OperatorBenchmarkProof, OperatorEvidenceEntry, OperatorTriageEntry, OperatorWorkflowEntry, PendingApproval, RunbookInfo, RuntimeReceipt, SkillInfo, StarterPackInfo, ToolInfo, ToolPolicyMode } from "./cockpitViewTypes";

/**
 * State the operator terminal reads. It lives with CockpitView (this hook is called
 * there), not inside the window: the window unmounts when it is closed, and the deep
 * load state CockpitView keeps would otherwise say "loaded" over empty data.
 */
export interface OperatorSurfaceState {
  operatorControlPlane: OperatorControlPlane | null;
  setOperatorControlPlane: Dispatch<SetStateAction<OperatorControlPlane | null>>;
  operatorWorkflowOrchestration: OperatorWorkflowOrchestration | null;
  setOperatorWorkflowOrchestration: Dispatch<SetStateAction<OperatorWorkflowOrchestration | null>>;
  operatorBackgroundSessions: OperatorBackgroundSessions | null;
  setOperatorBackgroundSessions: Dispatch<SetStateAction<OperatorBackgroundSessions | null>>;
  operatorM5OperatingLayer: OperatorM5OperatingLayer | null;
  setOperatorM5OperatingLayer: Dispatch<SetStateAction<OperatorM5OperatingLayer | null>>;
  operatorM6MemorySuperiority: OperatorM6MemorySuperiority | null;
  setOperatorM6MemorySuperiority: Dispatch<SetStateAction<OperatorM6MemorySuperiority | null>>;
  operatorM7Cockpit: OperatorM7Cockpit | null;
  setOperatorM7Cockpit: Dispatch<SetStateAction<OperatorM7Cockpit | null>>;
  operatorEngineeringMemory: OperatorEngineeringMemory | null;
  setOperatorEngineeringMemory: Dispatch<SetStateAction<OperatorEngineeringMemory | null>>;
  operatorContinuityGraph: OperatorContinuityGraph | null;
  setOperatorContinuityGraph: Dispatch<SetStateAction<OperatorContinuityGraph | null>>;
  browserWorkbenchUrl: string;
  setBrowserWorkbenchUrl: Dispatch<SetStateAction<string>>;
  browserWorkbenchProvider: string;
  setBrowserWorkbenchProvider: Dispatch<SetStateAction<string>>;
  browserWorkbenchCapture: "extract" | "html" | "screenshot";
  setBrowserWorkbenchCapture: Dispatch<SetStateAction<"extract" | "html" | "screenshot">>;
}

export function useOperatorSurfaceState(): OperatorSurfaceState {
  const [operatorControlPlane, setOperatorControlPlane] = useState<OperatorControlPlane | null>(null);
  const [operatorWorkflowOrchestration, setOperatorWorkflowOrchestration] = useState<OperatorWorkflowOrchestration | null>(null);
  const [operatorBackgroundSessions, setOperatorBackgroundSessions] = useState<OperatorBackgroundSessions | null>(null);
  const [operatorM5OperatingLayer, setOperatorM5OperatingLayer] = useState<OperatorM5OperatingLayer | null>(null);
  const [operatorM6MemorySuperiority, setOperatorM6MemorySuperiority] = useState<OperatorM6MemorySuperiority | null>(null);
  const [operatorM7Cockpit, setOperatorM7Cockpit] = useState<OperatorM7Cockpit | null>(null);
  const [operatorEngineeringMemory, setOperatorEngineeringMemory] = useState<OperatorEngineeringMemory | null>(null);
  const [operatorContinuityGraph, setOperatorContinuityGraph] = useState<OperatorContinuityGraph | null>(null);
  const [browserWorkbenchUrl, setBrowserWorkbenchUrl] = useState("");
  const [browserWorkbenchProvider, setBrowserWorkbenchProvider] = useState("");
  const [browserWorkbenchCapture, setBrowserWorkbenchCapture] = useState<"extract" | "html" | "screenshot">("extract");
  return useMemo(() => ({
    operatorControlPlane,
    setOperatorControlPlane,
    operatorWorkflowOrchestration,
    setOperatorWorkflowOrchestration,
    operatorBackgroundSessions,
    setOperatorBackgroundSessions,
    operatorM5OperatingLayer,
    setOperatorM5OperatingLayer,
    operatorM6MemorySuperiority,
    setOperatorM6MemorySuperiority,
    operatorM7Cockpit,
    setOperatorM7Cockpit,
    operatorEngineeringMemory,
    setOperatorEngineeringMemory,
    operatorContinuityGraph,
    setOperatorContinuityGraph,
    browserWorkbenchUrl,
    setBrowserWorkbenchUrl,
    browserWorkbenchProvider,
    setBrowserWorkbenchProvider,
    browserWorkbenchCapture,
    setBrowserWorkbenchCapture,
  }), [operatorControlPlane, operatorWorkflowOrchestration, operatorBackgroundSessions, operatorM5OperatingLayer, operatorM6MemorySuperiority, operatorM7Cockpit, operatorEngineeringMemory, operatorContinuityGraph, browserWorkbenchUrl, browserWorkbenchProvider, browserWorkbenchCapture]);
}

/**
 * Stable wrappers around event callbacks: each keeps its identity for the life of the
 * caller and always calls the latest version passed in. Use only for callbacks that run
 * from events or async work, never for anything read while rendering.
 */
export function useLatestCallbacks<T extends Record<string, (...args: any[]) => unknown>>(callbacks: T): T {
  const latest = useRef(callbacks);
  // Updated in an insertion effect (the commit's mutation phase, before layout effects),
  // not during render, so an abandoned concurrent render never leaks its callbacks, and
  // it runs before the browser can deliver an event.
  useInsertionEffect(() => {
    latest.current = callbacks;
  });
  const [stable] = useState(() => {
    const wrappers: Record<string, (...args: unknown[]) => unknown> = {};
    for (const key of Object.keys(callbacks)) {
      wrappers[key] = (...args: unknown[]) => (latest.current[key] as (...args: unknown[]) => unknown)(...args);
    }
    return wrappers as T;
  });
  return stable;
}

export interface OperatorSurfaceActions {
  activateStarterPack: (pack: StarterPackInfo) => Promise<unknown>;
  appendOperatorFeed: (summary: string, status: "info" | "success" | "failed") => void;
  approveOperatorTriageEntry: (entry: OperatorTriageEntry | null | undefined) => void;
  bootstrapCapability: (targetType: "runbook" | "workflow" | "starter_pack", name: string, label: string, preflight?: CapabilityPreflightResponse | null) => Promise<CapabilityBootstrapResponse>;
  buildWorkflowRedirectDraft: (workflow: WorkflowRunRecord) => string;
  continueOperatorTriageEntry: (entry: OperatorTriageEntry | null | undefined) => void;
  continueOperatorWorkflowEntry: (entry: OperatorWorkflowEntry | null | undefined) => void;
  continueWorkflowBestContinuation: (workflow: WorkflowRunRecord | null | undefined) => void;
  continueWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  executeRunbook: (runbook: RunbookInfo) => Promise<unknown>;
  fetchCockpitBatch: (requests: Array<() => Promise<CockpitFetchResult>>, isCancelled?: () => boolean, concurrency?: number) => Promise<CockpitFetchResult[]>;
  fetchCockpitJson: (url: string, timeoutMs?: number, isCancelled?: () => boolean) => Promise<CockpitFetchResult>;
  handleApprovalDecision: (approval: PendingApproval, decision: "approve" | "deny") => Promise<unknown>;
  handleExtensionLifecycleFailure: (payload: unknown, fallbackMessage: string, setStatus: (value: string) => void) => Promise<boolean>;
  inspectLatestWorkflowBranch: (workflow: WorkflowRunRecord | null | undefined) => void;
  inspectOperatorEvidenceEntry: (entry: OperatorEvidenceEntry | null | undefined) => void;
  inspectOperatorTriageEntry: (entry: OperatorTriageEntry | null | undefined) => void;
  inspectOperatorWorkflowEntry: (entry: OperatorWorkflowEntry | null | undefined) => void;
  inspectWorkflowBestContinuation: (workflow: WorkflowRunRecord | null | undefined) => void;
  inspectWorkflowRun: (workflow: WorkflowRunRecord | null | undefined) => void;
  installCatalogItem: (item: CatalogItemInfo) => Promise<unknown>;
  loadBenchmarkProof: () => Promise<void>;
  loadGuardianMemory: () => Promise<void>;
  markDeepPaneLoaded: (pane: DeepPaneKey, ok: boolean) => void;
  openExtensionStudio: (entry: ExtensionStudioEntry | null) => void;
  openOperatorTriageThread: (entry: OperatorTriageEntry | null | undefined) => void;
  openOperatorWorkflowThread: (entry: OperatorWorkflowEntry | null | undefined) => void;
  openThread: (sessionIdToOpen: string | null | undefined) => Promise<boolean>;
  preflightCapability: (targetType: "runbook" | "workflow" | "starter_pack", name: string) => Promise<CapabilityPreflightResponse>;
  queueArtifactFollowOnPlan: (artifact: ArtifactRecord | null | undefined) => void;
  queueComposerDraft: (message: string) => void;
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
  ) => Promise<unknown>;
  queueThreadDraft: (message: string, sessionIdToOpen?: string | null) => Promise<void>;
  queueWorkflowBestContinuationComparison: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowFamilyPlan: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowLatestFailureContext: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowOutputComparison: (currentWorkflow: WorkflowRunRecord | null | undefined, relatedWorkflow: WorkflowRunRecord | null | undefined, relatedOutputPathOverride?: string | null) => void;
  queueWorkflowOutputContext: (workflow: WorkflowRunRecord | null | undefined) => void;
  queueWorkflowStepContext: (workflow: WorkflowRunRecord, step: WorkflowStepRecord) => void;
  refreshCockpit: (isCancelled?: () => boolean) => Promise<void>;
  repairWorkflowReplay: (workflow: WorkflowRunRecord) => Promise<unknown>;
  runCapabilityAction: (action: CapabilityAction | null | undefined) => Promise<boolean>;
  runCapabilityActions: (actions: CapabilityAction[], label: string, workflow?: WorkflowRunRecord | null) => Promise<unknown>;
  sendTestNativeNotification: () => Promise<unknown>;
  testMcpServer: (server: McpServerInfo) => Promise<unknown>;
  toggleMcpServer: (server: McpServerInfo) => Promise<unknown>;
  toggleSkill: (skill: SkillInfo) => Promise<unknown>;
  updateDeepPaneState: (pane: DeepPaneKey, state: DeepPaneLoadState) => void;
  updateMcpPolicy: (mode: McpPolicyMode) => Promise<unknown>;
  updateToolPolicy: (mode: ToolPolicyMode) => Promise<unknown>;
}

export interface OperatorSurfacePaneProps {
  surfaceState: OperatorSurfaceState;
  /** From useLatestCallbacks: stable for the life of CockpitView. */
  actions: OperatorSurfaceActions;
  /* Render-time helpers: CockpitView keys each to the data it reads. */
  approvalActionDisabled: (approval: PendingApproval | null | undefined) => boolean;
  failedWorkflowStep: (workflow: WorkflowRunRecord) => WorkflowStepRecord | null;
  renderDeepLoadButton: (pane: DeepPaneKey, label: string, onClick: () => void) => ReactNode;
  renderDeepLoadState: (pane: DeepPaneKey) => string;
  workflowBestContinuationRun: (workflow: WorkflowRunRecord) => WorkflowRunRecord | null;
  workflowCanContinue: (workflow: WorkflowRunRecord) => boolean;
  workflowLatestBranchRun: (workflow: WorkflowRunRecord) => WorkflowRunRecord | null;
  workflowLatestFailureContext: (workflow: WorkflowRunRecord | null | undefined) => { workflow: WorkflowRunRecord; step: WorkflowStepRecord } | null;
  workflowPrimaryOutputPath: (workflow: WorkflowRunRecord | null | undefined) => string | null;
  activitySummary: ActivityLedgerSummary | null;
  approvalMode: ApprovalMode | "unknown";
  artifacts: ArtifactRecord[];
  auditEvents: CockpitAuditEvent[];
  browserJournal: BrowserSessionJournalEntry[];
  browserProviders: BrowserProviderControlInfo[];
  browserSessions: BrowserSessionControlInfo[];
  capabilityPackReadback: CapabilityPackReadback | null;
  capabilityPackReadbackError: string | null;
  capabilityRecommendations: CapabilityRecommendation[];
  catalogItems: CatalogItemInfo[];
  continuityPresenceSurfaces: ObserverPresenceSurfaceSnapshot | null;
  doctorPlans: DoctorPlanRecord[];
  extensionPackages: ExtensionPackageInfo[];
  guardianMemoryLiveControl: GuardianMemoryLiveControl | null;
  knownSessionIds: Set<string>;
  m7PrimaryWorkflow: WorkflowRunRecord | null;
  marketplaceFlows: MarketplaceFlowInfo[];
  mcpPolicyMode: McpPolicyMode | "unknown";
  mcpServers: McpServerInfo[];
  operatorBenchmarkProof: OperatorBenchmarkProof | null;
  operatorEvidenceEntries: OperatorEvidenceEntry[];
  operatorMacros: RunbookInfo[];
  operatorRunbooks: RunbookInfo[];
  operatorStatus: string | null;
  operatorTriageEntries: OperatorTriageEntry[];
  operatorWorkflowEntries: OperatorWorkflowEntry[];
  pendingApprovals: PendingApproval[];
  primaryApprovalTriageEntry: OperatorTriageEntry | null;
  primaryEvidenceEntry: OperatorEvidenceEntry | null;
  primaryWorkflowTriageEntry: OperatorTriageEntry | null;
  runtimeReceipt: RuntimeReceipt | null;
  savedRunbooks: RunbookInfo[];
  setOperatorStatus: Dispatch<SetStateAction<string | null>>;
  setPaletteOpen: Dispatch<SetStateAction<boolean>>;
  setRuntimeReceipt: Dispatch<SetStateAction<RuntimeReceipt | null>>;
  setSavedRunbooks: Dispatch<SetStateAction<RunbookInfo[]>>;
  setSelectedInspector: Dispatch<SetStateAction<InspectorSelection | null>>;
  setStudioOpen: Dispatch<SetStateAction<boolean>>;
  setStudioSelectedId: Dispatch<SetStateAction<string | null>>;
  skills: SkillInfo[];
  starterPacks: StarterPackInfo[];
  studioEntries: ExtensionStudioEntry[];
  toolPolicyMode: ToolPolicyMode | "unknown";
  tools: ToolInfo[];
  workflowRunByIdentity: Map<string, WorkflowRunRecord>;
  workflowRunsWithArtifacts: WorkflowRunRecord[];
  workflows: WorkflowInfo[];
}

export const OperatorSurfacePane = memo(function OperatorSurfacePane({
  surfaceState,
  actions,
  approvalActionDisabled,
  failedWorkflowStep,
  renderDeepLoadButton,
  renderDeepLoadState,
  workflowBestContinuationRun,
  workflowCanContinue,
  workflowLatestBranchRun,
  workflowLatestFailureContext,
  workflowPrimaryOutputPath,
  activitySummary,
  approvalMode,
  artifacts,
  auditEvents,
  browserJournal,
  browserProviders,
  browserSessions,
  capabilityPackReadback,
  capabilityPackReadbackError,
  capabilityRecommendations,
  catalogItems,
  continuityPresenceSurfaces,
  doctorPlans,
  extensionPackages,
  guardianMemoryLiveControl,
  knownSessionIds,
  m7PrimaryWorkflow,
  marketplaceFlows,
  mcpPolicyMode,
  mcpServers,
  operatorBenchmarkProof,
  operatorEvidenceEntries,
  operatorMacros,
  operatorRunbooks,
  operatorStatus,
  operatorTriageEntries,
  operatorWorkflowEntries,
  pendingApprovals,
  primaryApprovalTriageEntry,
  primaryEvidenceEntry,
  primaryWorkflowTriageEntry,
  runtimeReceipt,
  savedRunbooks,
  setOperatorStatus,
  setPaletteOpen,
  setRuntimeReceipt,
  setSavedRunbooks,
  setSelectedInspector,
  setStudioOpen,
  setStudioSelectedId,
  skills,
  starterPacks,
  studioEntries,
  toolPolicyMode,
  tools,
  workflowRunByIdentity,
  workflowRunsWithArtifacts,
  workflows,
}: OperatorSurfacePaneProps) {
  const {
    operatorControlPlane,
    setOperatorControlPlane,
    operatorWorkflowOrchestration,
    setOperatorWorkflowOrchestration,
    operatorBackgroundSessions,
    setOperatorBackgroundSessions,
    operatorM5OperatingLayer,
    setOperatorM5OperatingLayer,
    operatorM6MemorySuperiority,
    setOperatorM6MemorySuperiority,
    operatorM7Cockpit,
    setOperatorM7Cockpit,
    operatorEngineeringMemory,
    setOperatorEngineeringMemory,
    operatorContinuityGraph,
    setOperatorContinuityGraph,
    browserWorkbenchUrl,
    setBrowserWorkbenchUrl,
    browserWorkbenchProvider,
    setBrowserWorkbenchProvider,
    browserWorkbenchCapture,
    setBrowserWorkbenchCapture,
  } = surfaceState;
  const {
    activateStarterPack,
    appendOperatorFeed,
    approveOperatorTriageEntry,
    bootstrapCapability,
    buildWorkflowRedirectDraft,
    continueOperatorTriageEntry,
    continueOperatorWorkflowEntry,
    continueWorkflowBestContinuation,
    continueWorkflowRun,
    executeRunbook,
    fetchCockpitBatch,
    fetchCockpitJson,
    handleApprovalDecision,
    handleExtensionLifecycleFailure,
    inspectLatestWorkflowBranch,
    inspectOperatorEvidenceEntry,
    inspectOperatorTriageEntry,
    inspectOperatorWorkflowEntry,
    inspectWorkflowBestContinuation,
    inspectWorkflowRun,
    installCatalogItem,
    loadBenchmarkProof,
    loadGuardianMemory,
    markDeepPaneLoaded,
    openExtensionStudio,
    openOperatorTriageThread,
    openOperatorWorkflowThread,
    openThread,
    preflightCapability,
    queueArtifactFollowOnPlan,
    queueComposerDraft,
    queueLiveWorkflowResumePlan,
    queueThreadDraft,
    queueWorkflowBestContinuationComparison,
    queueWorkflowFamilyPlan,
    queueWorkflowLatestFailureContext,
    queueWorkflowOutputComparison,
    queueWorkflowOutputContext,
    queueWorkflowStepContext,
    refreshCockpit,
    repairWorkflowReplay,
    runCapabilityAction,
    runCapabilityActions,
    sendTestNativeNotification,
    testMcpServer,
    toggleMcpServer,
    toggleSkill,
    updateDeepPaneState,
    updateMcpPolicy,
    updateToolPolicy,
  } = actions;
  const sessionId = useChatStore((s) => s.sessionId);
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);
  const switchSession = useChatStore((s) => s.switchSession);

  const loadControlPlane = useCallback(async () => {
    updateDeepPaneState("control_plane", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/operator/control-plane`, 5000);
    if (result.ok) {
      const nextOperatorControlPlane = normalizeOperatorControlPlane(result.payload);
      setOperatorControlPlane(nextOperatorControlPlane);
      const operatorPostureRuntime = normalizeRuntimeStatus(nextOperatorControlPlane?.runtime_posture.runtime);
      if (operatorPostureRuntime) {
        const mergedRuntime = mergeRuntimeReadiness(runtimeReceipt?.status ?? null, operatorPostureRuntime);
        storeRuntimeReceipt(mergedRuntime);
        setRuntimeReceipt({
          status: mergedRuntime,
          source: runtimeReceipt?.source === "retained" ? "retained" : "operator_posture",
        });
      }
      markDeepPaneLoaded("control_plane", Boolean(nextOperatorControlPlane));
      return;
    }
    markDeepPaneLoaded("control_plane", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, runtimeReceipt, updateDeepPaneState]);

  const loadWorkflowOrchestration = useCallback(async () => {
    updateDeepPaneState("workflow_orchestration", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/operator/workflow-orchestration`, 5000);
    if (result.ok) {
      setOperatorWorkflowOrchestration(normalizeWorkflowOrchestration(result.payload));
      markDeepPaneLoaded("workflow_orchestration", true);
      return;
    }
    markDeepPaneLoaded("workflow_orchestration", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, updateDeepPaneState]);

  const loadBackgroundContinuity = useCallback(async () => {
    updateDeepPaneState("background", "loading");
    const [backgroundSessionsResult, engineeringMemoryResult, continuityGraphResult] = await fetchCockpitBatch([
      () => fetchCockpitJson(`${API_URL}/api/operator/background-sessions`, 5000),
      () => fetchCockpitJson(`${API_URL}/api/operator/engineering-memory?limit_bundles=4&limit_session_matches=2&window_hours=168`, 5000),
      () => fetchCockpitJson(`${API_URL}/api/operator/continuity-graph?limit_sessions=4`, 5000),
    ], undefined, 2);
    if (backgroundSessionsResult.ok) setOperatorBackgroundSessions(normalizeOperatorBackgroundSessions(backgroundSessionsResult.payload));
    if (engineeringMemoryResult.ok) setOperatorEngineeringMemory(normalizeOperatorEngineeringMemory(engineeringMemoryResult.payload));
    if (continuityGraphResult.ok) setOperatorContinuityGraph(normalizeOperatorContinuityGraph(continuityGraphResult.payload));
    markDeepPaneLoaded("background", backgroundSessionsResult.ok || engineeringMemoryResult.ok || continuityGraphResult.ok);
  }, [fetchCockpitBatch, fetchCockpitJson, markDeepPaneLoaded, updateDeepPaneState]);

  const loadM5OperatingLayer = useCallback(async () => {
    updateDeepPaneState("m5", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/operator/m5-operating-layer`, 5000);
    if (result.ok) {
      setOperatorM5OperatingLayer(normalizeOperatorM5OperatingLayer(result.payload));
      markDeepPaneLoaded("m5", true);
      return;
    }
    markDeepPaneLoaded("m5", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, updateDeepPaneState]);

  const loadM6MemorySuperiority = useCallback(async () => {
    updateDeepPaneState("m6", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/operator/m6-memory-superiority${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (result.ok) {
      setOperatorM6MemorySuperiority(normalizeOperatorM6MemorySuperiority(result.payload));
      markDeepPaneLoaded("m6", true);
      return;
    }
    markDeepPaneLoaded("m6", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  const loadM7Cockpit = useCallback(async () => {
    updateDeepPaneState("m7", "loading");
    const result = await fetchCockpitJson(`${API_URL}/api/operator/m7-cockpit${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (result.ok) {
      setOperatorM7Cockpit(normalizeOperatorM7Cockpit(result.payload));
      markDeepPaneLoaded("m7", true);
      return;
    }
    markDeepPaneLoaded("m7", false);
  }, [fetchCockpitJson, markDeepPaneLoaded, sessionId, updateDeepPaneState]);

  const openBrowserWorkbenchSession = useCallback(async () => {
    if (!sessionId) {
      setOperatorStatus("Browser workbench unavailable: no active session");
      return;
    }
    const url = browserWorkbenchUrl.trim();
    if (!url) {
      setOperatorStatus("Browser workbench needs a URL");
      return;
    }
    const fallbackProvider = browserProviders.find((providerInfo) => providerInfo.selected) ?? browserProviders[0] ?? null;
    const provider = browserWorkbenchProvider || fallbackProvider?.name || "";
    try {
      const response = await apiFetch(`${API_URL}/api/browser/sessions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          owner_session_id: sessionId,
          url,
          provider,
          capture: browserWorkbenchCapture,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" ? (payload as Record<string, unknown>).detail : null;
        setOperatorStatus(`Browser workbench open refused: ${String(detail ?? response.status)}`);
        await refreshCockpit();
        return;
      }
      setOperatorStatus(`Browser workbench opened ${url}`);
      await refreshCockpit();
    } catch (error) {
      setOperatorStatus(`Browser workbench open failed: ${error instanceof Error ? error.message : "unknown error"}`);
    }
  }, [
    browserWorkbenchCapture,
    browserWorkbenchProvider,
    browserWorkbenchUrl,
    browserProviders,
    refreshCockpit,
    sessionId,
  ]);

  const snapshotBrowserWorkbenchSession = useCallback(async (session: BrowserSessionControlInfo) => {
    if (!sessionId) {
      setOperatorStatus("Browser snapshot unavailable: no active session");
      return;
    }
    try {
      const response = await apiFetch(`${API_URL}/api/browser/sessions/${encodeURIComponent(session.session_id)}/snapshot`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          owner_session_id: sessionId,
          capture: browserWorkbenchCapture,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" ? (payload as Record<string, unknown>).detail : null;
        const reason = detail && typeof detail === "object"
          ? String((detail as Record<string, unknown>).error ?? "refused")
          : String(detail ?? response.status);
        setOperatorStatus(`Browser snapshot refused ${session.session_id}: ${reason}`);
        await refreshCockpit();
        return;
      }
      setOperatorStatus(`Browser snapshot recorded ${session.session_id}`);
      await refreshCockpit();
    } catch (error) {
      setOperatorStatus(`Browser snapshot failed ${session.session_id}: ${error instanceof Error ? error.message : "unknown error"}`);
    }
  }, [browserWorkbenchCapture, refreshCockpit, sessionId]);

  const runBrowserSessionControl = useCallback(async (
    session: BrowserSessionControlInfo,
    action: "quarantine" | "recover" | "reset_partition" | "replay_snapshot" | "close",
  ) => {
    if (!sessionId) {
      setOperatorStatus("Browser control unavailable: no active session");
      return;
    }
    const acknowledgeDegradedFallback = action === "replay_snapshot" && session.provider_degradation.degraded === true;
    if (acknowledgeDegradedFallback) {
      const confirmed = window.confirm(
        "Replay this degraded local-fallback browser session?",
      );
      if (!confirmed) {
        setOperatorStatus(`Browser replay cancelled ${session.session_id}: degraded fallback not acknowledged`);
        return;
      }
    }
    try {
      const response = await apiFetch(`${API_URL}/api/operator/browser-computer-use-control/actions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          owner_session_id: sessionId,
          session_id: session.session_id,
          action,
          reason: "cockpit_operator_control",
          acknowledge_degraded_fallback: acknowledgeDegradedFallback,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" ? (payload as Record<string, unknown>).detail : null;
        const reason = detail && typeof detail === "object"
          ? String((detail as Record<string, unknown>).error ?? "refused")
          : String(detail ?? response.status);
        setOperatorStatus(`Browser control refused ${session.session_id}: ${reason}`);
        await refreshCockpit();
        return;
      }
      setOperatorStatus(`Browser control ${action.replace(/_/g, " ")} applied to ${session.session_id}`);
      await refreshCockpit();
    } catch (error) {
      setOperatorStatus(`Browser control failed ${session.session_id}: ${error instanceof Error ? error.message : "unknown error"}`);
    }
  }, [refreshCockpit, sessionId]);

  const runGuardianMemoryControl = useCallback(async (
    action: string,
    target: { memoryId?: string; providerName?: string },
    outcome?: string,
  ) => {
    if (!sessionId) {
      setOperatorStatus("Guardian memory control unavailable: no active session");
      return;
    }
    const acknowledgeRollback = action === "rollback_memory";
    if (acknowledgeRollback) {
      const confirmed = window.confirm("Rollback this guardian memory control state?");
      if (!confirmed) {
        setOperatorStatus("Guardian memory rollback cancelled: boundary not acknowledged");
        return;
      }
    }
    try {
      const response = await apiFetch(`${API_URL}/api/operator/guardian-memory-live-control/actions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          owner_session_id: sessionId,
          action,
          acknowledged: true,
          memory_id: target.memoryId,
          provider_name: target.providerName,
          outcome,
          reason: "cockpit_operator_control",
          privacy_boundary: "operator_visible",
          acknowledge_rollback_boundary: acknowledgeRollback,
        }),
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload && typeof payload === "object" ? (payload as Record<string, unknown>).detail : null;
        const reason = detail && typeof detail === "object"
          ? String((detail as Record<string, unknown>).error ?? "refused")
          : String(detail ?? response.status);
        setOperatorStatus(`Guardian memory control refused: ${reason}`);
        await refreshCockpit();
        return;
      }
      const label = target.memoryId ?? target.providerName ?? "guardian memory";
      setOperatorStatus(`Guardian memory ${action.replace(/_/g, " ")} applied to ${label}`);
      await refreshCockpit();
    } catch (error) {
      setOperatorStatus(`Guardian memory control failed: ${error instanceof Error ? error.message : "unknown error"}`);
    }
  }, [refreshCockpit, sessionId]);

  const selectedBrowserProvider = browserProviders.find((provider) => provider.selected) ?? browserProviders[0] ?? null;
  const degradedBrowserProviderCount = browserProviders.filter(
    (provider) => provider.runtime_state.includes("fallback") || provider.runtime_state.includes("degraded"),
  ).length;
  const quarantinedBrowserSessionCount = browserSessions.filter((session) => session.status === "quarantined").length;
  const browserJournalCount = browserJournal.length;
  const recentBrowserJournal = browserJournal.slice(0, 3);
  const browserControlSummary = [
    `${browserProviders.length} providers`,
    `${browserSessions.length} sessions`,
    `${browserJournalCount} journaled`,
    degradedBrowserProviderCount ? `${degradedBrowserProviderCount} degraded` : "no degraded fallback",
    quarantinedBrowserSessionCount ? `${quarantinedBrowserSessionCount} quarantined` : "no quarantine",
  ].join(" · ");
  const availableWorkflows = useMemo(
    () => workflows.filter((workflow) => workflow.is_available !== false),
    [workflows],
  );
  const blockedWorkflows = useMemo(
    () => workflows.filter((workflow) => workflow.is_available === false),
    [workflows],
  );
  const readySkills = useMemo(
    () => skills.filter((skill) => skill.availability === "ready"),
    [skills],
  );
  const readyMcpServers = useMemo(
    () => mcpServers.filter((server) => server.availability === "ready"),
    [mcpServers],
  );
  const mcpTools = useMemo(
    () => tools.filter((tool) => tool.name.startsWith("mcp_") || tool.execution_boundaries?.includes("external_mcp")),
    [tools],
  );
  const highRiskTools = useMemo(
    () => tools.filter((tool) => tool.risk_level === "high"),
    [tools],
  );
  const blockedTools = useMemo(
    () => tools.filter((tool) => tool.availability === "blocked"),
    [tools],
  );
  const invocableWorkflows = useMemo(
    () => workflows.filter((workflow) => workflow.user_invocable),
    [workflows],
  );
  const approvalWorkflows = useMemo(
    () => availableWorkflows.filter((workflow) => workflow.user_invocable && workflow.requires_approval),
    [availableWorkflows],
  );
  const readyStarterPacks = useMemo(
    () => starterPacks.filter((pack) => pack.availability === "ready"),
    [starterPacks],
  );
  const controlPlaneHandoffEntries = useMemo(
    () => (
      operatorControlPlane
        ? [
          ...operatorControlPlane.handoff.pending_approvals,
          ...operatorControlPlane.handoff.blocked_workflows,
          ...operatorControlPlane.handoff.follow_ups,
        ].slice(0, 6)
        : []
    ),
    [operatorControlPlane],
  );
  const controlPlaneRuntimeSummary = operatorControlPlane
    ? [
      `${operatorControlPlane.runtime_posture.runtime.provider}/${operatorControlPlane.runtime_posture.runtime.model_label}`,
      `${operatorControlPlane.runtime_posture.extensions.ready}/${operatorControlPlane.runtime_posture.extensions.total} extensions ready`,
      `${operatorControlPlane.runtime_posture.extensions.governed} governed`,
      `${operatorControlPlane.runtime_posture.continuity.continuity_health} continuity`,
    ].join(" · ")
    : null;
  const controlPlaneUsageSummary = operatorControlPlane
    ? [
      `last ${operatorControlPlane.usage.window_hours}h`,
      `${operatorControlPlane.usage.llm_call_count} llm`,
      `${formatUsd(operatorControlPlane.usage.llm_cost_usd) ?? "$0.0000"} spend`,
      `${operatorControlPlane.usage.pending_approvals} approvals`,
      `${operatorControlPlane.usage.blocked_workflows} blocked workflows`,
    ].join(" · ")
    : null;
  const benchmarkProofSummary = operatorBenchmarkProof
    ? [
      `${operatorBenchmarkProof.summary.suite_count} suites`,
      `${operatorBenchmarkProof.summary.scenario_count} scenarios`,
      operatorBenchmarkProof.summary.benchmark_posture.replace(/_/g, " "),
      `${operatorBenchmarkProof.governed_improvement.target_count} evolution targets`,
    ].join(" · ")
    : null;
  const m6MemorySummary = operatorM6MemorySuperiority
    ? [
      operatorM6MemorySuperiority.summary.operator_status.replace(/_/g, " "),
      `${operatorM6MemorySuperiority.summary.active_memory_count} active`,
      `${operatorM6MemorySuperiority.summary.control_receipt_count} control receipts`,
      `${operatorM6MemorySuperiority.summary.behavior_receipt_count} behavior receipts`,
      `${operatorM6MemorySuperiority.summary.provider_writeback_blocked_count} provider-blocked`,
    ].join(" · ")
    : null;
  const guardianMemoryControlSummary = guardianMemoryLiveControl
    ? [
      guardianMemoryLiveControl.summary.operator_status.replace(/_/g, " "),
      `${guardianMemoryLiveControl.summary.memory_candidate_count} memories`,
      `${guardianMemoryLiveControl.summary.provider_count} providers`,
      `${guardianMemoryLiveControl.summary.quarantined_provider_count} quarantined`,
      `${guardianMemoryLiveControl.summary.rollback_available_count} rollback-ready`,
      `${guardianMemoryLiveControl.summary.delete_export_pending_count} delete/export pending`,
    ].join(" · ")
    : m6MemorySummary;
  const backgroundContinuitySummary = (
    operatorBackgroundSessions
    && operatorEngineeringMemory
    && operatorContinuityGraph
  )
    ? [
      `${operatorBackgroundSessions.summary.tracked_sessions} sessions`,
      `${operatorBackgroundSessions.summary.running_background_process_count}/${operatorBackgroundSessions.summary.background_process_count} running procs`,
      `${operatorEngineeringMemory.summary.tracked_bundles} bundles`,
      `${operatorContinuityGraph.summary.edge_count} edges`,
    ].join(" · ")
    : null;
  const importedCapabilityFamilies = useMemo<ImportedCapabilityFamilySummary[]>(
    () => IMPORTED_CAPABILITY_FAMILY_DEFS.map((definition) => {
      const entries = extensionPackages.flatMap((extensionPackage) => (
        extensionPackage.contributions
          .filter((contribution) => contribution.type === definition.type)
          .map((contribution) => ({
            packageId: extensionPackage.id,
            packageLabel: extensionPackage.display_name,
            contribution,
          }))
      ));
      const packages = Array.from(new Set(entries.map((entry) => entry.packageLabel)));
      const activeEntries = entries.filter((entry) => isContributionActive(entry.contribution));
      const ready = activeEntries.filter((entry) => (
        entry.contribution.health?.ready
        || ["ready", "active"].includes(entry.contribution.status ?? "")
      )).length;
      const attention = entries.filter((entry) => {
        const status = entry.contribution.status ?? entry.contribution.health?.state ?? "";
        return [
          "degraded",
          "invalid",
          "invalid_config",
          "requires_config",
          "planned",
          "overridden",
        ].includes(status)
          || entry.contribution.permission_profile?.status === "missing_permissions";
      }).length;
      const approval = entries.filter((entry) => (
        entry.contribution.permission_profile?.requires_approval
        || entry.contribution.approval_behavior === "always"
      )).length;
      const contractCount = entries.filter((entry) => entry.contribution.capability_contract).length;
      return {
        type: definition.type,
        label: definition.label,
        total: activeEntries.length,
        installed: entries.length,
        ready,
        attention,
        approval,
        contractCount,
        packages,
        entries,
      };
    }).filter((entry) => entry.installed > 0),
    [extensionPackages],
  );
  const extensionGovernanceQueue = useMemo<ExtensionGovernanceSummary[]>(
    () => extensionPackages
      .flatMap((extensionPackage) => {
        const details: string[] = [];
        const missingPermissions = summarizeMissingPermissions(extensionPackage.permission_summary);
        if (missingPermissions.length > 0) {
          details.push(`missing ${missingPermissions.join(", ")}`);
        }
        if (extensionPackage.approval_profile?.requires_lifecycle_approval) {
          const boundaries = extensionPackage.approval_profile.lifecycle_boundaries.length
            ? extensionPackage.approval_profile.lifecycle_boundaries.join(", ")
            : extensionPackage.approval_profile.runtime_behavior;
          details.push(`lifecycle approval ${boundaries}`);
        }
        if (extensionPackage.approval_profile?.requires_runtime_approval) {
          details.push(`runtime approval ${extensionPackage.approval_profile.runtime_behavior}`);
        }
        if (extensionPackage.connector_summary?.states) {
          const degradedStates = Object.entries(extensionPackage.connector_summary.states)
            .filter(([state, count]) => state !== "ready" && count > 0)
            .map(([state, count]) => `${count} ${state}`);
          if (degradedStates.length > 0) {
            details.push(`connectors ${degradedStates.join(", ")}`);
          }
        }
        if (extensionPackage.status === "degraded" && extensionPackage.issues[0]?.message) {
          details.push(extensionPackage.issues[0].message);
        }
        if (details.length === 0) return [];
        return [{
          packageId: extensionPackage.id,
          label: extensionPackage.display_name,
          riskLevel: extensionPackage.permission_summary?.risk_level ?? extensionPackage.approval_profile?.risk_level ?? "low",
          status: extensionPackage.status,
          detail: details.join(" · "),
          packageInfo: extensionPackage,
        }];
      })
      .sort((left, right) => {
        const severity = (value: ExtensionGovernanceSummary) => {
          if (value.status === "degraded") return 0;
          if (value.riskLevel === "high") return 1;
          if (value.detail.includes("missing")) return 2;
          return 3;
        };
        return severity(left) - severity(right) || left.label.localeCompare(right.label);
      }),
    [extensionPackages],
  );
  const orchestrationWorkflowRunByIdentity = useMemo(() => {
    if (!operatorWorkflowOrchestration) return new Map<string, WorkflowRunRecord>();
    const entries = operatorWorkflowOrchestration.workflows.flatMap((workflow) => {
      if (!workflow.run_identity) return [];
      return [[workflow.run_identity, normalizeWorkflowRun(workflow as unknown as Record<string, unknown>)] as const];
    });
    return new Map(entries);
  }, [operatorWorkflowOrchestration]);
  const continuityGraphSessionByThreadId = useMemo(() => {
    const entries = operatorContinuityGraph?.sessions.flatMap((entry) => (
      entry.thread_id ? [[entry.thread_id, entry] as const] : []
    )) ?? [];
    return new Map(entries);
  }, [operatorContinuityGraph]);
  const operatorWorkflowOrchestrationEntries = useMemo<OperatorWorkflowOrchestrationEntry[]>(() => {
    if (!operatorWorkflowOrchestration) return [];
    return operatorWorkflowOrchestration.sessions.map((entry) => {
      const orchestrationWorkflow = entry.lead_run_identity
        ? operatorWorkflowOrchestration.workflows.find((workflowEntry) => workflowEntry.run_identity === entry.lead_run_identity) ?? null
        : null;
      const workflow = entry.lead_run_identity
        ? workflowRunByIdentity.get(entry.lead_run_identity)
          ?? orchestrationWorkflowRunByIdentity.get(entry.lead_run_identity)
          ?? null
        : null;
      const latestBranchWorkflow = entry.lead_latest_branch_run_identity
        ? workflowRunByIdentity.get(entry.lead_latest_branch_run_identity)
          ?? orchestrationWorkflowRunByIdentity.get(entry.lead_latest_branch_run_identity)
          ?? null
        : workflow
          ? workflowLatestBranchRun(workflow)
          : null;
      const compareOutputPath = orchestrationWorkflow?.output_debugger?.comparison_ready
        ? orchestrationWorkflow.output_debugger.latest_branch_output_path ?? null
        : null;
      return {
        id: `orchestration:${entry.thread_id ?? "ambient"}:${entry.lead_run_identity ?? entry.lead_workflow_name ?? "workflow"}`,
        threadId: entry.thread_id ?? null,
        threadLabel: entry.thread_label ?? (entry.thread_id ? `thread ${entry.thread_id.slice(0, 6)}` : "Ambient workflows"),
        workflowCount: entry.workflow_count,
        activeWorkflows: entry.active_workflows,
        blockedWorkflows: entry.blocked_workflows,
        awaitingApprovalWorkflows: entry.awaiting_approval_workflows,
        recoverableWorkflows: entry.recoverable_workflows,
        latestUpdatedAt: entry.latest_updated_at,
        continueMessage: entry.continue_message ?? workflow?.threadContinueMessage ?? null,
        leadWorkflowName: entry.lead_workflow_name ?? workflow?.workflowName ?? null,
        leadStatus: entry.lead_status ?? workflow?.status ?? null,
        leadSummary: entry.lead_summary ?? workflow?.summary ?? null,
        leadStepFocus: entry.lead_step_focus ?? null,
        leadStateCapsule: entry.lead_state_capsule ?? orchestrationWorkflow?.state_capsule ?? null,
        totalStepCount: entry.total_step_count || orchestrationWorkflow?.step_count || 0,
        visibleStepCount: orchestrationWorkflow?.visible_step_count ?? 0,
        compactedStepCount: entry.compacted_step_count || orchestrationWorkflow?.compacted_step_count || 0,
        compactedWorkflowCount: entry.compacted_workflow_count,
        longRunningWorkflowCount: entry.long_running_workflow_count || (orchestrationWorkflow?.is_long_running ? 1 : 0),
        artifactCount: entry.artifact_count || orchestrationWorkflow?.artifact_count || 0,
        recentStepLabels: orchestrationWorkflow?.recent_step_labels ?? [],
        queueState: entry.queue_state ?? null,
        queuePosition: entry.queue_position ?? 0,
        queueReason: entry.queue_reason ?? null,
        attentionSummary: entry.attention_summary ?? null,
        repairReadyWorkflows: entry.repair_ready_workflows,
        branchReadyWorkflows: entry.branch_ready_workflows,
        anticipatoryReadyWorkflows: entry.anticipatory_ready_workflows,
        backupBranchReadyWorkflows: entry.backup_branch_ready_workflows,
        fidelityWatchWorkflows: entry.fidelity_watch_workflows,
        stalledWorkflows: entry.stalled_workflows,
        outputDebuggerReadyWorkflows: entry.output_debugger_ready_workflows,
        queueDraft: entry.queue_draft ?? null,
        handoffDraft: entry.handoff_draft ?? null,
        backupBranchDraft: entry.lead_backup_branch_draft ?? workflow?.anticipatory_plan?.backup_branch_draft ?? null,
        backupBranchLabel: entry.lead_backup_branch_label ?? workflow?.anticipatory_plan?.backup_branch_label ?? null,
        anticipatoryRepairDraft: entry.lead_anticipatory_repair_draft ?? workflow?.anticipatory_plan?.anticipatory_repair_draft ?? null,
        anticipatoryRiskLevel: entry.lead_anticipatory_risk_level ?? workflow?.anticipatory_plan?.risk_level ?? null,
        anticipatorySummary: entry.lead_anticipatory_summary ?? workflow?.anticipatory_plan?.summary ?? null,
        condensationFidelityState: entry.lead_condensation_fidelity_state ?? workflow?.condensation_fidelity?.state ?? null,
        condensationFidelitySummary: entry.lead_condensation_fidelity_summary ?? workflow?.condensation_fidelity?.summary ?? null,
        leadRecommendedRecoveryPath: entry.lead_recommended_recovery_path ?? null,
        leadRelatedOutputPaths: entry.lead_related_output_paths ?? [],
        leadOutputHistory: entry.lead_output_history ?? [],
        leadLatestBranchSummary: entry.lead_latest_branch_summary ?? null,
        workflow,
        latestBranchWorkflow,
        latestFailure: workflow ? workflowLatestFailureContext(workflow) : null,
        outputPath: workflow ? workflowPrimaryOutputPath(workflow) : null,
        compareOutputPath,
      };
    });
  }, [operatorWorkflowOrchestration, orchestrationWorkflowRunByIdentity, workflowLatestBranchRun, workflowLatestFailureContext, workflowPrimaryOutputPath, workflowRunByIdentity]);
  const operatorBackgroundSupervisionEntries = useMemo<OperatorBackgroundSupervisionEntry[]>(() => {
    if (!operatorBackgroundSessions) return [];
    return operatorBackgroundSessions.sessions.map((entry) => {
      const workflow = entry.branch_handoff.run_identity
        ? workflowRunByIdentity.get(entry.branch_handoff.run_identity)
          ?? orchestrationWorkflowRunByIdentity.get(entry.branch_handoff.run_identity)
          ?? null
        : null;
      const continuitySession = continuityGraphSessionByThreadId.get(entry.session_id) ?? null;
      const latestBranch = workflow ? workflowLatestBranchRun(workflow) : null;
      const detail = [
        entry.lead_workflow_name ? `${entry.lead_workflow_name}` : null,
        entry.lead_workflow_status ? formatContinuityLabel(entry.lead_workflow_status) : null,
        entry.lead_process?.command ? `proc ${entry.lead_process.command}` : null,
        entry.branch_handoff_available ? `${entry.branch_handoff.target_type.replace(/_/g, " ")}` : null,
        entry.branch_handoff.summary ?? entry.last_message ?? null,
      ].filter(Boolean).join(" · ");
      const meta = [
        `${entry.workflow_count} workflows`,
        entry.active_workflows > 0 ? `${entry.active_workflows} active` : null,
        entry.blocked_workflows > 0 ? `${entry.blocked_workflows} blocked` : null,
        entry.running_background_process_count > 0 ? `${entry.running_background_process_count} running proc` : null,
        continuitySession ? `${continuitySession.metadata.linked_item_count} linked` : null,
        continuitySession?.metadata.notification_count ? `${continuitySession.metadata.notification_count} notifications` : null,
        continuitySession?.metadata.artifact_count ? `${continuitySession.metadata.artifact_count} artifacts` : null,
        entry.latest_updated_at ? formatAge(entry.latest_updated_at) : null,
      ].filter(Boolean).join(" · ");
      return {
        id: `background:${entry.session_id}`,
        sessionId: entry.session_id,
        title: entry.title,
        detail,
        meta,
        threadId: entry.session_id,
        continueMessage: entry.continue_message ?? continuitySession?.continue_message ?? null,
        workflow,
        latestBranch,
        outputPath: workflow ? workflowPrimaryOutputPath(workflow) : null,
      };
    });
  }, [continuityGraphSessionByThreadId, operatorBackgroundSessions, orchestrationWorkflowRunByIdentity, workflowLatestBranchRun, workflowPrimaryOutputPath, workflowRunByIdentity]);
  const operatorEngineeringMemoryEntries = useMemo<OperatorEngineeringMemoryEntry[]>(() => {
    if (!operatorEngineeringMemory) return [];
    return operatorEngineeringMemory.bundles.slice(0, 3).map((entry) => ({
      id: `memory:${entry.reference}`,
      reference: entry.reference,
      detail: [
        entry.target_kind.replace(/_/g, " "),
        entry.repository_reference && entry.repository_reference !== entry.reference ? entry.repository_reference : null,
        entry.artifact_paths[0] ?? null,
      ].filter(Boolean).join(" · "),
      meta: [
        entry.workflow_count > 0 ? `${entry.workflow_count} workflows` : null,
        entry.approval_count > 0 ? `${entry.approval_count} approvals` : null,
        entry.audit_event_count > 0 ? `${entry.audit_event_count} receipts` : null,
        entry.session_match_count > 0 ? `${entry.session_match_count} matches` : null,
        entry.thread_labels[0] ?? null,
        entry.latest_updated_at ? formatAge(entry.latest_updated_at) : null,
      ].filter(Boolean).join(" · "),
      threadId: entry.thread_ids[0] ?? entry.session_matches[0]?.session_id ?? null,
      continueMessage: entry.continue_message ?? null,
    }));
  }, [operatorEngineeringMemory]);
  const m7PrimaryFailure = m7PrimaryWorkflow ? workflowLatestFailureContext(m7PrimaryWorkflow) : null;
  const m7PrimaryBranch = m7PrimaryWorkflow ? workflowLatestBranchRun(m7PrimaryWorkflow) : null;
  const m7BestContinuation = m7PrimaryWorkflow ? workflowBestContinuationRun(m7PrimaryWorkflow) : null;
  const m7PrimaryOutputPath = m7PrimaryWorkflow ? workflowPrimaryOutputPath(m7PrimaryWorkflow) : null;
  const m7BestContinuationOutputPath = m7BestContinuation ? workflowPrimaryOutputPath(m7BestContinuation) : null;
  const m7CanCompare = Boolean(
    m7PrimaryWorkflow
    && m7BestContinuation
    && m7PrimaryOutputPath
    && m7BestContinuationOutputPath
    && m7PrimaryOutputPath !== m7BestContinuationOutputPath,
  );
  const m7RevocationTarget = continuityPresenceSurfaces?.surfaces.find((surface) => (
    surface.active
    && surface.revocation_state !== "revoked"
    && surface.trust_state !== "revoked"
  )) ?? continuityPresenceSurfaces?.surfaces.find((surface) => surface.attention) ?? null;
  const m7Summary = operatorM7Cockpit?.summary ?? null;
  const m7ActiveWorkCount = (
    m7Summary?.active_work_count
    ?? operatorM5OperatingLayer?.summary.active_work_count
    ?? workflowRunsWithArtifacts.filter((workflow) => ["running", "awaiting_approval", "degraded"].includes(workflow.status)).length
  );
  const m7PausedWorkCount = operatorM5OperatingLayer?.summary.paused_work_count ?? 0;
  const m7ToolCallCount = m7Summary?.tool_call_count
    ?? activitySummary?.llm_call_count
    ?? auditEvents.filter((event) => event.event_type === "tool_call").length
    ?? 0;
  const m7FallbackTrustBoundaryCount = [
    approvalMode !== "off" ? "approval" : null,
    toolPolicyMode !== "unknown" ? "tool policy" : null,
    mcpPolicyMode !== "unknown" ? "mcp policy" : null,
    ...(m7RevocationTarget
      || (continuityPresenceSurfaces?.summary.surface_count ?? 0) > 0
      ? [m7RevocationTarget?.boundary_scope ?? m7RevocationTarget?.boundary_posture ?? "presence"]
      : []),
  ].filter(Boolean).length;
  const m7TrustBoundaryCount = m7Summary?.trust_boundary_count ?? m7FallbackTrustBoundaryCount;
  const m7MemoryEvidenceCount = operatorM6MemorySuperiority
    ? (
      m7Summary?.memory_evidence_count
      ?? (
        operatorM6MemorySuperiority.summary.source_receipt_count
        + operatorM6MemorySuperiority.summary.control_receipt_count
        + operatorM6MemorySuperiority.summary.behavior_receipt_count
      )
    )
    : m7Summary?.memory_evidence_count ?? operatorEngineeringMemory?.summary.tracked_bundles ?? 0;
  const m7ArtifactCount = m7Summary?.artifact_count ?? artifacts.length;
  const m7NextActionLabel = primaryApprovalTriageEntry?.label
    ?? primaryWorkflowTriageEntry?.label
    ?? operatorWorkflowOrchestrationEntries[0]?.threadLabel
    ?? primaryEvidenceEntry?.label
    ?? "no urgent action";
  const m7SignalTiles = [
    { label: "active work", value: `${m7ActiveWorkCount} active · ${m7PausedWorkCount} paused` },
    { label: "trust", value: `${m7TrustBoundaryCount} boundaries · approval ${approvalMode}` },
    { label: "approvals", value: `${m7Summary?.pending_approval_count ?? pendingApprovals.length} pending · ${operatorTriageEntries.filter((entry) => entry.approval).length} hot` },
    { label: "memory evidence", value: `${m7MemoryEvidenceCount} receipts · ${operatorM6MemorySuperiority?.summary.memory_confidence ?? "unknown"}` },
    { label: "tool calls", value: `${m7ToolCallCount} calls · ${activitySummary?.failure_count ?? 0} failures` },
    { label: "artifacts", value: `${m7ArtifactCount} files · ${m7PrimaryOutputPath ?? "no primary output"}` },
    { label: "next action", value: m7NextActionLabel },
  ];
  const m7ControlByAction = new Map(
    (operatorM7Cockpit?.fast_controls ?? []).map((control) => [control.action, control]),
  );
  const m7ControlEnabled = (action: string, fallback: boolean) => (
    m7ControlByAction.get(action)?.enabled ?? fallback
  );
  const m7ControlModeLabel = (action: string, fallback: string) => (
    m7ControlByAction.get(action)?.control_mode ?? fallback
  ).replace(/_/g, " ");
  function draftOperatorTriageRepair(entry: OperatorTriageEntry | null | undefined) {
    if (!entry?.repairDraft) return;
    queueComposerDraft(entry.repairDraft);
  }
  function draftOperatorEvidenceEntry(entry: OperatorEvidenceEntry | null | undefined) {
    if (!entry) return;
    if (entry.approval?.resume_message) {
      void queueThreadDraft(
        redactApprovalText(
          entry.approval.resume_message,
          entry.approval.approval_scope ?? entry.approval.approval_context,
        ),
        entry.threadId ?? undefined,
      );
      return;
    }
    if (entry.artifact) {
      queueArtifactFollowOnPlan(entry.artifact);
    }
  }
  function inspectOperatorWorkflowOrchestrationEntry(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry?.workflow) return;
    inspectWorkflowRun(entry.workflow);
  }
  function continueOperatorWorkflowOrchestrationEntry(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry) return;
    if (entry.workflow) {
      continueWorkflowRun(entry.workflow);
      return;
    }
    if (entry.continueMessage) {
      void queueThreadDraft(entry.continueMessage, entry.threadId ?? undefined);
    }
  }
  function openOperatorWorkflowOrchestrationThread(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry?.threadId) return;
    void openThread(entry.threadId);
  }
  function queueOperatorWorkflowOrchestrationFocus(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry?.queueDraft) return;
    queueComposerDraft(entry.queueDraft);
  }
  function queueOperatorWorkflowOrchestrationHandoff(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry?.handoffDraft) return;
    queueComposerDraft(entry.handoffDraft);
  }
  function queueOperatorWorkflowOrchestrationBackupBranch(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry?.backupBranchDraft) return;
    queueComposerDraft(entry.backupBranchDraft);
  }
  function queueOperatorWorkflowOrchestrationPreRepair(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry?.anticipatoryRepairDraft) return;
    queueComposerDraft(entry.anticipatoryRepairDraft);
  }
  function redirectOperatorWorkflowOrchestrationEntry(entry: OperatorWorkflowOrchestrationEntry | null | undefined) {
    if (!entry?.workflow) return;
    queueComposerDraft(buildWorkflowRedirectDraft(entry.workflow));
  }
  function inspectOperatorBackgroundSupervisionEntry(entry: OperatorBackgroundSupervisionEntry | null | undefined) {
    if (!entry?.workflow) return;
    inspectWorkflowRun(entry.workflow);
  }
  function continueOperatorBackgroundSupervisionEntry(entry: OperatorBackgroundSupervisionEntry | null | undefined) {
    if (!entry) return;
    if (entry.workflow) {
      continueWorkflowRun(entry.workflow);
      return;
    }
    if (entry.continueMessage) {
      void queueThreadDraft(entry.continueMessage, entry.threadId ?? undefined);
    }
  }
  function openOperatorBackgroundSupervisionThread(entry: OperatorBackgroundSupervisionEntry | null | undefined) {
    if (!entry?.threadId) return;
    void openThread(entry.threadId);
  }
  function continueOperatorEngineeringMemoryEntry(entry: OperatorEngineeringMemoryEntry | null | undefined) {
    if (!entry?.continueMessage) return;
    void queueThreadDraft(entry.continueMessage, entry.threadId ?? undefined);
  }
  function openOperatorEngineeringMemoryThread(entry: OperatorEngineeringMemoryEntry | null | undefined) {
    if (!entry?.threadId) return;
    void openThread(entry.threadId);
  }
  const catalogExtensionItems = useMemo(
    () => catalogItems.filter((item) => item.type === "extension_pack"),
    [catalogItems],
  );
  const catalogExtensionItemsById = useMemo(
    () => new Map(
      catalogExtensionItems.map((item) => [item.catalog_id ?? item.name, item] as const),
    ),
    [catalogExtensionItems],
  );
  const installableCatalogItems = useMemo(
    () => catalogItems.filter((item) => !item.installed || item.update_available),
    [catalogItems],
  );
  const extensionPackagesNeedingAttention = useMemo(
    () => extensionPackages.filter((extensionPackage) => {
      const catalogItem = catalogExtensionItemsById.get(extensionPackage.id) ?? null;
      return (
        extensionPackage.status !== "ready"
        || Boolean(catalogItem?.update_available)
        || Boolean(formatExtensionGovernanceSummary(extensionPackage))
      );
    }),
    [catalogExtensionItemsById, extensionPackages],
  );
  const extensionHealthSummary = useMemo(() => {
    const degraded = extensionPackages.filter((item) => item.status !== "ready").length;
    const updateReady = extensionPackages.filter((item) => {
      const catalogItem = catalogExtensionItemsById.get(item.id);
      return Boolean(catalogItem?.update_available);
    }).length;
    const approvalGated = extensionPackages.filter((item) => item.approval_profile?.requires_lifecycle_approval).length;
    const attention = extensionPackagesNeedingAttention.length;
    return [
      `${extensionPackages.length} installed`,
      degraded > 0 ? `${degraded} degraded` : null,
      updateReady > 0 ? `${updateReady} updates` : null,
      approvalGated > 0 ? `${approvalGated} approval gated` : null,
      attention > 0 ? `${attention} attention` : null,
    ].filter(Boolean).join(" · ");
  }, [catalogExtensionItemsById, extensionPackages, extensionPackagesNeedingAttention.length]);
  const installableCatalogSummary = useMemo(() => {
    const extensionItems = installableCatalogItems.filter((item) => item.type === "extension_pack");
    const updateCount = installableCatalogItems.filter((item) => item.installed && item.update_available).length;
    const compatibleCount = extensionItems.filter((item) => item.compatibility?.compatible !== false).length;
    const reviewNeeded = extensionItems.filter((item) =>
      item.status && item.status !== "ready"
      || item.compatibility?.compatible === false
      || (item.diagnostics_summary?.issue_count ?? 0) > 0
      || (item.diagnostics_summary?.load_error_count ?? 0) > 0,
    ).length;
    return [
      `${installableCatalogItems.length} available`,
      updateCount > 0 ? `${updateCount} updates` : null,
      extensionItems.length > 0 ? `${extensionItems.length} extension packs` : null,
      compatibleCount > 0 ? `${compatibleCount} compatible` : null,
      reviewNeeded > 0 ? `${reviewNeeded} review` : null,
    ].filter(Boolean).join(" · ");
  }, [installableCatalogItems]);
  const marketplaceFlowSummary = useMemo(() => {
    const readyCount = marketplaceFlows.filter((flow) => flow.availability === "ready" || flow.availability === "installed").length;
    const updateCount = marketplaceFlows.filter((flow) => flow.kind === "extension_pack" && flow.update_available).length;
    const blockedCount = marketplaceFlows.filter(
      (flow) => flow.availability === "blocked" || flow.availability === "attention" || flow.availability === "partial",
    ).length;
    return [
      `${readyCount}/${marketplaceFlows.length} ready`,
      updateCount > 0 ? `${updateCount} updates` : null,
      blockedCount > 0 ? `${blockedCount} attention` : null,
    ].filter(Boolean).join(" · ");
  }, [marketplaceFlows]);
  const marketplaceExtensionFlowsByCatalogId = useMemo(
    () => new Map(
      marketplaceFlows
        .filter((flow) => flow.kind === "extension_pack")
        .map((flow) => [flow.catalog_id ?? flow.id, flow] as const),
    ),
    [marketplaceFlows],
  );
  const governedExtensionRows = useMemo<GovernedExtensionConsoleRow[]>(() => {
    const installedRows = extensionPackages.map((extensionPackage) => (
      buildInstalledExtensionConsoleRow(
        extensionPackage,
        catalogExtensionItemsById.get(extensionPackage.id) ?? null,
      )
    ));
    const installedIds = new Set(extensionPackages.map((extensionPackage) => extensionPackage.id));
    const marketplaceRows = catalogExtensionItems
      .filter((item) => {
        const key = item.catalog_id ?? item.name;
        return !installedIds.has(key) || item.update_available || !item.installed;
      })
      .map((item) => {
        const key = item.catalog_id ?? item.name;
        return buildCatalogExtensionConsoleRow(
          item,
          marketplaceExtensionFlowsByCatalogId.get(key) ?? marketplaceExtensionFlowsByCatalogId.get(item.name) ?? null,
        );
      });
    return [...installedRows, ...marketplaceRows].sort((left, right) => {
      const rank = (row: GovernedExtensionConsoleRow) => {
        if (row.status.includes("revoked")) return 0;
        if (row.actionReadiness.includes("blocked")) return 1;
        if (row.actionReadiness.includes("review")) return 2;
        if (row.actionReadiness.includes("update")) return 3;
        if (row.kind === "marketplace") return 4;
        return 5;
      };
      return rank(left) - rank(right) || left.label.localeCompare(right.label);
    });
  }, [catalogExtensionItems, catalogExtensionItemsById, extensionPackages, marketplaceExtensionFlowsByCatalogId]);
  const governedExtensionConsoleSummary = useMemo(() => {
    const blocked = governedExtensionRows.filter((row) => row.actionReadiness.includes("blocked")).length;
    const review = governedExtensionRows.filter((row) => row.actionReadiness.includes("review")).length;
    const rollbackReady = governedExtensionRows.filter((row) => row.rollbackReceipt).length;
    const installed = governedExtensionRows.filter((row) => row.kind === "installed").length;
    const marketplace = governedExtensionRows.filter((row) => row.kind === "marketplace").length;
    return [
      `${installed} installed`,
      `${marketplace} installable`,
      blocked > 0 ? `${blocked} blocked` : null,
      review > 0 ? `${review} review` : null,
      `${rollbackReady} rollback receipts`,
    ].filter(Boolean).join(" · ");
  }, [governedExtensionRows]);

  async function runExtensionConsoleLifecycleAction(
    extensionPackage: ExtensionPackageInfo,
    action: "enable" | "disable" | "remove" | "review" | "quarantine" | "reentry" | "rollback",
    snapshotId?: string | null,
  ) {
    const label = extensionPackage.display_name;
    const actionLabel = action === "reentry" ? "re-entry" : action;
    setOperatorStatus(`${actionLabel} ${label}...`);
    const encodedId = encodeURIComponent(extensionPackage.id);
    const body = action === "review"
      ? { reason: "cockpit lifecycle review" }
      : action === "quarantine"
        ? { reason: "cockpit operator quarantine" }
        : action === "reentry"
          ? { reason: "cockpit re-entry review" }
          : action === "rollback"
            ? { snapshot_id: snapshotId ?? null }
            : null;
    const endpoint = action === "remove"
      ? `${API_URL}/api/extensions/${encodedId}`
      : `${API_URL}/api/extensions/${encodedId}/${action}`;
    try {
      const response = await apiFetch(endpoint, {
        method: action === "remove" ? "DELETE" : "POST",
        headers: body ? { "Content-Type": "application/json" } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      });
      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const handled = await handleExtensionLifecycleFailure(
          payload,
          `Failed to ${actionLabel} ${label}`,
          setOperatorStatus,
        );
        if (!handled) appendOperatorFeed(`Failed to ${actionLabel} ${label}`, "failed");
        return;
      }
      await refreshCockpit();
      const nextLabel = typeof payload?.extension?.display_name === "string"
        ? payload.extension.display_name
        : label;
      const receiptId = typeof payload?.receipt?.id === "string" ? ` · ${shortIdentifier(payload.receipt.id, 18)}` : "";
      setOperatorStatus(`${nextLabel} ${actionLabel} complete${receiptId}`);
      appendOperatorFeed(`${nextLabel} ${actionLabel} complete${receiptId}`, "success");
    } catch {
      setOperatorStatus(`Failed to ${actionLabel} ${label}`);
      appendOperatorFeed(`Failed to ${actionLabel} ${label}`, "failed");
    }
  }

  async function resolveCapabilityPackRecovery(readback: CapabilityPackReadback) {
    const job = readback.jobs?.find((item) => item.status === "blocked" || item.reconciliation_required);
    if (!readback.pack_id || !job?.job_id) {
      setOperatorStatus("No blocked capability-pack job is available for recovery.");
      return;
    }
    setOperatorStatus(`Resolving capability-pack job ${job.job_id}...`);
    try {
      const response = await apiFetch(
        `${API_URL}/api/capability-packs/${encodeURIComponent(readback.pack_id)}/reconcile/resolve`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ job_id: job.job_id, action: "cancel" }),
        },
      );
      if (!response.ok) {
        setOperatorStatus("Capability-pack recovery was rejected; inspect the durable receipt.");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`Capability-pack job ${job.job_id} resolved.`);
    } catch {
      setOperatorStatus("Capability-pack recovery failed; lifecycle state remains guarded.");
    }
  }

  async function inspectExtensionDiagnostics(extensionPackage: ExtensionPackageInfo) {
    const label = extensionPackage.display_name;
    setOperatorStatus(`Loading diagnostics for ${label}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/extensions/${encodeURIComponent(extensionPackage.id)}/diagnostics`);
      const payload = await response.json().catch(() => null);
      if (!response.ok || !payload || typeof payload !== "object") {
        setOperatorStatus(`Failed to load diagnostics for ${label}`);
        appendOperatorFeed(`Failed to load diagnostics for ${label}`, "failed");
        return;
      }
      const record = payload as Record<string, unknown>;
      const extensionRecord = record.extension && typeof record.extension === "object"
        ? record.extension as Record<string, unknown>
        : {};
      const recommendedActions = Array.isArray(record.recommended_actions)
        ? record.recommended_actions
        : [];
      const rollbackRecord = record.lifecycle && typeof record.lifecycle === "object"
        ? (record.lifecycle as Record<string, unknown>).rollback
        : null;
      const rollbackAvailable = rollbackRecord && typeof rollbackRecord === "object"
        ? Boolean((rollbackRecord as Record<string, unknown>).available)
        : false;
      setSelectedInspector({
        kind: "operator",
        entity: {
          entityType: "extension_manifest",
          name: label,
          meta: [
            typeof extensionRecord.status === "string" ? extensionRecord.status : extensionPackage.status,
            typeof extensionRecord.version_line === "string" ? extensionRecord.version_line : extensionPackage.version_line,
            rollbackAvailable ? "rollback available" : null,
          ].filter(Boolean).join(" · "),
          summary: recommendedActions.length
            ? `Diagnostics ready: ${recommendedActions.map((item) => {
              if (item && typeof item === "object" && typeof (item as Record<string, unknown>).label === "string") {
                return (item as Record<string, unknown>).label;
              }
              return "operator action";
            }).slice(0, 3).join(", ")}`
            : "Diagnostics ready",
          details: {
            diagnostics: record,
            claim_boundary: record.claim_boundary,
            blocked_claims: record.blocked_claims,
            operator_recommended_actions: recommendedActions,
          },
        },
      });
      setOperatorStatus(`${label} diagnostics loaded`);
      appendOperatorFeed(`${label} diagnostics loaded`, "info");
    } catch {
      setOperatorStatus(`Failed to load diagnostics for ${label}`);
      appendOperatorFeed(`Failed to load diagnostics for ${label}`, "failed");
    }
  }

  function saveRunbookMacro(runbook: RunbookInfo) {
    setSavedRunbooks((current) => {
      if (current.some((item) => item.id === runbook.id)) return current;
      const next = [runbook, ...current].slice(0, 8);
      return next;
    });
    setOperatorStatus(`${runbook.label} saved to macros`);
    appendOperatorFeed(`Saved runbook macro: ${runbook.label}`, "success");
  }

  function removeRunbookMacro(runbookId: string) {
    const existing = savedRunbooks.find((item) => item.id === runbookId);
    setSavedRunbooks((current) => current.filter((item) => item.id !== runbookId));
    if (existing) {
      setOperatorStatus(`${existing.label} removed from macros`);
      appendOperatorFeed(`Removed runbook macro: ${existing.label}`, "info");
    }
  }

  async function reloadOperatorSurface(path: "skills" | "workflows") {
    setOperatorStatus(`Reloading ${path}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/${path}/reload`, { method: "POST" });
      if (!response.ok) {
        setOperatorStatus(`Failed to reload ${path}`);
        appendOperatorFeed(`Failed to reload ${path}`, "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`${path} reloaded`);
      appendOperatorFeed(`${path} reloaded`, "success");
    } catch {
      setOperatorStatus(`Failed to reload ${path}`);
      appendOperatorFeed(`Failed to reload ${path}`, "failed");
    }
  }

  async function updateApprovalPolicy(mode: ApprovalMode) {
    if (approvalMode === mode) return;
    setOperatorStatus(`Setting approval mode to ${formatOperatorMode(mode)}...`);
    try {
      const response = await apiFetch(`${API_URL}/api/settings/approval-mode`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      if (!response.ok) {
        setOperatorStatus("Failed to update approval mode");
        appendOperatorFeed("Failed to update approval mode", "failed");
        return;
      }
      await refreshCockpit();
      setOperatorStatus(`Approval mode set to ${formatOperatorMode(mode)}`);
      appendOperatorFeed(`Approval mode set to ${formatOperatorMode(mode)}`, "success");
    } catch {
      setOperatorStatus("Failed to update approval mode");
      appendOperatorFeed("Failed to update approval mode", "failed");
    }
  }

  return (
      <section className="cockpit-panel cockpit-panel--embedded">
      <div className="cockpit-state-grid">
        <div>
          <div className="cockpit-key">approval</div>
          <div className="cockpit-value">{approvalMode}</div>
        </div>
        <div>
          <div className="cockpit-key">visible tools</div>
          <div className="cockpit-value">
            {tools.length - blockedTools.length}/{tools.length} ready · {highRiskTools.length} high risk
          </div>
        </div>
        <div>
          <div className="cockpit-key">skills</div>
          <div className="cockpit-value">
            {readySkills.length}/{skills.length} ready
          </div>
        </div>
        <div>
          <div className="cockpit-key">mcp</div>
          <div className="cockpit-value">
            {readyMcpServers.length}/{mcpServers.length} ready · {mcpTools.length} tools
          </div>
        </div>
        <div>
          <div className="cockpit-key">workflows</div>
          <div className="cockpit-value">
            {availableWorkflows.length}/{workflows.length} available
          </div>
        </div>
        <div>
          <div className="cockpit-key">starter packs</div>
          <div className="cockpit-value">
            {readyStarterPacks.length}/{starterPacks.length} ready
          </div>
        </div>
        <div>
          <div className="cockpit-key">extensions</div>
          <div className="cockpit-value">
            {extensionPackages.length} loaded · {extensionGovernanceQueue.length} governed
          </div>
        </div>
        <div>
          <div className="cockpit-key">imported reach</div>
          <div className="cockpit-value">
            {importedCapabilityFamilies.length} families · {importedCapabilityFamilies.reduce((sum, item) => sum + item.total, 0)} active / {importedCapabilityFamilies.reduce((sum, item) => sum + item.installed, 0)} installed
          </div>
        </div>
      </div>
      <div className="cockpit-sublist">
        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">quick actions</span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("control_plane", "control plane", () => void loadControlPlane())}
              {renderDeepLoadButton("workflow_orchestration", "workflow orchestration", () => void loadWorkflowOrchestration())}
              {renderDeepLoadButton("background", "background continuity", () => void loadBackgroundContinuity())}
              <button
                type="button"
                className="cockpit-operator-button"
                onClick={() => {
                  setStudioSelectedId(studioEntries[0]?.id ?? null);
                  setStudioOpen(true);
                }}
              >
                studio
              </button>
              <button
                type="button"
                className="cockpit-operator-button"
                onClick={() => setPaletteOpen(true)}
              >
                palette
              </button>
              <button
                type="button"
                className="cockpit-operator-button"
                onClick={() => void sendTestNativeNotification()}
              >
                test native
              </button>
            </div>
          </div>
          {operatorStatus && (
            <div className="cockpit-sublist-item">{operatorStatus}</div>
          )}
          {!operatorStatus && (
            <div className="cockpit-sublist-item">
              Search commands, install missing capabilities, and run starter packs from one place.
            </div>
          )}
          <div className="cockpit-sublist-item">
            Shift+I inspect top triage · Shift+A approve top approval · Shift+C continue · Shift+O open thread · Shift+R redirect workflow · Shift+E inspect latest evidence · Shift+F use failure · Shift+T draft recovery · Shift+W inspect top workflow · Shift+H inspect top supervised workflow · Shift+L inspect latest branch · Shift+B open best continuation · Shift+N continue best continuation · Shift+G compare best continuation · Shift+U use latest output · Shift+P draft next step · Shift+M inspect latest artifact · Shift+S open artifact source · Shift+D continue artifact source · Shift+Q use artifact source failure · Shift+X compare related output · Shift+J draft artifact next step · Shift+Y run suggested artifact follow-on
          </div>
        </div>

        <section className="cockpit-operator-section" aria-label="M9 governed extension console">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">M9 governed extensions</span>
            <span className="cockpit-operator-link">{governedExtensionConsoleSummary || "no extension rows"}</span>
          </div>
          <div className="cockpit-sublist-item">
            rollback requires backend receipt · blocked/degraded/revoked rows stay guarded
          </div>
          {governedExtensionRows.slice(0, 10).map((row) => (
            <div key={row.id} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: row.extensionPackage
                      ? buildExtensionManifestEntity(row.extensionPackage)
                      : {
                        entityType: "extension_manifest",
                        name: row.label,
                        meta: `${row.kind} · ${row.status}`,
                        summary: row.catalogItem?.description ?? row.marketplaceFlow?.summary ?? row.actionReadiness,
                        details: {
                          source: row.source,
                          trust: row.trust,
                          publisher: row.publisher,
                          version: row.version,
                          compatibility: row.compatibility,
                          health: row.health,
                          permissions: row.permissions,
                          risk: row.risk,
                          provenance: row.provenance,
                          contribution_families: row.contributionFamilies,
                          action_readiness: row.actionReadiness,
                          rollback: row.rollback,
                          reasons: row.reasons,
                          alternatives: row.alternatives,
                        },
                      },
                  })
                }
              >
                <div className="cockpit-value">{row.label}</div>
                <div className="cockpit-operator-note">
                  {[row.kind, row.status, row.source, row.trust, row.publisher, row.version].filter(Boolean).join(" · ")}
                </div>
                <div className="cockpit-operator-note">
                  {[row.compatibility, row.health, `risk ${row.risk}`, row.permissions].filter(Boolean).join(" · ")}
                </div>
                <div className="cockpit-operator-note">
                  {[row.contributionFamilies, row.actionReadiness, row.rollback].filter(Boolean).join(" · ")}
                </div>
                <div className="cockpit-operator-note">
                  reasons: {row.reasons.slice(0, 3).join(" · ")}
                </div>
                <div className="cockpit-operator-note">
                  provenance: {row.provenance} · alternatives: {row.alternatives.join(", ") || "none"}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                {row.catalogItem && (row.kind === "marketplace" || row.catalogItem.update_available) ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    disabled={!row.actionReady}
                    title={row.actionReady ? row.actionReadiness : row.reasons.join(" · ")}
                    onClick={() => void installCatalogItem(row.catalogItem as CatalogItemInfo)}
                  >
                    {row.catalogItem.installed && row.catalogItem.update_available ? "update" : row.actionReady ? "install" : "install guarded"}
                  </button>
                ) : null}
                {row.extensionPackage ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => openExtensionStudio(
                      studioEntries.find((entry) => entry.id === `extension:${row.extensionPackage?.id}`) ?? null,
                    )}
                  >
                    studio
                  </button>
                ) : null}
                {row.extensionPackage ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void inspectExtensionDiagnostics(row.extensionPackage as ExtensionPackageInfo)}
                  >
                    diagnostics
                  </button>
                ) : null}
                {row.extensionPackage?.disable_supported && !extensionPackageRevoked(row.extensionPackage) ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    disabled={extensionPackageQuarantined(row.extensionPackage)}
                    onClick={() => void runExtensionConsoleLifecycleAction(row.extensionPackage as ExtensionPackageInfo, "disable")}
                  >
                    disable
                  </button>
                ) : null}
                {row.extensionPackage?.removable && !extensionPackageRevoked(row.extensionPackage) ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runExtensionConsoleLifecycleAction(row.extensionPackage as ExtensionPackageInfo, "remove")}
                  >
                    remove
                  </button>
                ) : null}
                {row.extensionPackage && !extensionPackageRevoked(row.extensionPackage) && !extensionPackageQuarantined(row.extensionPackage) ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runExtensionConsoleLifecycleAction(row.extensionPackage as ExtensionPackageInfo, "quarantine")}
                  >
                    quarantine
                  </button>
                ) : null}
                {row.extensionPackage && extensionPackageQuarantined(row.extensionPackage) ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runExtensionConsoleLifecycleAction(row.extensionPackage as ExtensionPackageInfo, "reentry")}
                  >
                    re-entry
                  </button>
                ) : null}
                <button
                  type="button"
                  className="cockpit-operator-button"
                  disabled={!row.extensionPackage || !row.rollbackSnapshotId}
                  title={row.rollback}
                  onClick={() => {
                    if (row.extensionPackage && row.rollbackSnapshotId) {
                      void runExtensionConsoleLifecycleAction(row.extensionPackage, "rollback", row.rollbackSnapshotId);
                    }
                  }}
                >
                  {row.rollbackSnapshotId ? "rollback" : "rollback unavailable"}
                </button>
                <button
                  type="button"
                  className="cockpit-operator-button"
                  disabled={!row.extensionPackage}
                  onClick={() => {
                    if (row.extensionPackage) {
                      void runExtensionConsoleLifecycleAction(row.extensionPackage, "review");
                    }
                  }}
                >
                  review
                </button>
              </div>
            </div>
          ))}
          {governedExtensionRows.length === 0 ? (
            <div className="cockpit-empty">No governed extension payloads loaded.</div>
          ) : null}
        </section>

        {capabilityPackReadbackError && (
          <section className="cockpit-operator-section" aria-label="Capability pack lifecycle degraded state">
            <div className="cockpit-operator-row">
              <span className="cockpit-key">Capability pack lifecycle</span>
              <span className="cockpit-operator-link">degraded</span>
            </div>
            <div className="cockpit-sublist-item">{capabilityPackReadbackError}</div>
          </section>
        )}
        {capabilityPackReadback && (
          <section className="cockpit-operator-section" aria-label="Capability pack lifecycle readback">
            <div className="cockpit-operator-row">
              <span className="cockpit-key">Capability pack lifecycle</span>
              <span className="cockpit-operator-link">
                {capabilityPackReadback.active?.status ?? "inactive"}
                {capabilityPackReadback.reconciliation?.status === "blocked" ? " · recovery required" : ""}
              </span>
            </div>
            <div className="cockpit-sublist-item">
              {[
                capabilityPackReadback.pack_id,
                capabilityPackReadback.active?.version ? `v${capabilityPackReadback.active.version}` : null,
                capabilityPackReadback.active?.goal_id ? `goal ${capabilityPackReadback.active.goal_id}` : null,
                capabilityPackReadback.active?.digest ? `digest ${capabilityPackReadback.active.digest.slice(0, 12)}` : null,
                `${capabilityPackReadback.jobs?.length ?? 0} pinned jobs`,
                `${capabilityPackReadback.local_executions?.length ?? 0} local outcomes`,
              ].filter(Boolean).join(" · ")}
            </div>
            {capabilityPackReadback.reconciliation?.status === "blocked" && (
              <>
                <div className="cockpit-sublist-item">
                  Reconcile interrupted work before retrying; canonical artifacts and outcome receipts remain available.
                </div>
                <button
                  type="button"
                  className="cockpit-operator-button"
                  disabled={!capabilityPackReadback.jobs?.some((job) => job.status === "blocked" || job.reconciliation_required)}
                  onClick={() => void resolveCapabilityPackRecovery(capabilityPackReadback)}
                >
                  resolve recovery
                </button>
              </>
            )}
          </section>
        )}

        <section className="cockpit-operator-section cockpit-m7-board" aria-label="M7 command board">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">M7 command board</span>
            <span className="cockpit-operator-link">
              {m7PrimaryWorkflow
                ? `${m7PrimaryWorkflow.workflowName} · ${formatContinuityLabel(m7PrimaryWorkflow.status)}`
                : "standing by"}
            </span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("m7", "M7 cockpit", () => void loadM7Cockpit())}
            </div>
          </div>
          <div className="cockpit-m7-signal-grid">
            {m7SignalTiles.map((tile) => (
              <div key={tile.label} className="cockpit-m7-signal">
                <div className="cockpit-key">{tile.label}</div>
                <div className="cockpit-value">{tile.value}</div>
              </div>
            ))}
          </div>
          <div className="cockpit-m7-control-strip" aria-label="M7 fast controls">
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label={`${approvalActionLabel(primaryApprovalTriageEntry?.approval)} top M7 approval`}
              disabled={
                !primaryApprovalTriageEntry?.approval
                || !m7ControlEnabled("approve", Boolean(primaryApprovalTriageEntry?.approval))
                || approvalActionDisabled(primaryApprovalTriageEntry.approval)
              }
              onClick={() => approveOperatorTriageEntry(primaryApprovalTriageEntry)}
            >
              {approvalActionLabel(primaryApprovalTriageEntry?.approval)}
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Deny top M7 approval"
              disabled={
                !primaryApprovalTriageEntry?.approval
                || !m7ControlEnabled("deny", Boolean(primaryApprovalTriageEntry?.approval))
                || approvalActionDisabled(primaryApprovalTriageEntry?.approval)
              }
              onClick={() => {
                if (primaryApprovalTriageEntry?.approval) {
                  void handleApprovalDecision(primaryApprovalTriageEntry.approval, "deny");
                }
              }}
            >
              deny
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Pause active M7 work"
              disabled={!m7ControlEnabled("pause", true)}
              onClick={() => queueComposerDraft(
                `Pause active Seraph work. Active items: ${m7ActiveWorkCount}. Keep approvals, memory evidence, tool calls, and artifact lineage visible before resuming.`,
              )}
            >
              pause
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Resume paused M7 work"
              disabled={!m7ControlEnabled("resume", true)}
              onClick={() => queueComposerDraft(
                `Resume paused Seraph work. Paused items: ${m7PausedWorkCount}. Start with ${m7NextActionLabel}.`,
              )}
            >
              resume
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Retry primary M7 workflow"
              disabled={!m7PrimaryWorkflow?.retryFromStepDraft || !m7ControlEnabled("retry", Boolean(m7PrimaryWorkflow?.retryFromStepDraft))}
              onClick={() => {
                if (m7PrimaryWorkflow?.retryFromStepDraft) void queueLiveWorkflowResumePlan(m7PrimaryWorkflow, {
                  action: "retry",
                  stepId: m7PrimaryWorkflow.resumeFromStep,
                  fallbackDraft: m7PrimaryWorkflow.retryFromStepDraft,
                  label: m7PrimaryWorkflow.workflowName,
                });
              }}
            >
              retry
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Repair primary M7 workflow"
              disabled={!m7PrimaryFailure?.step.recoveryActions?.length || !m7ControlEnabled("repair", Boolean(m7PrimaryFailure?.step.recoveryActions?.length))}
              onClick={() => {
                if (m7PrimaryFailure?.step.recoveryActions?.length) {
                  void runCapabilityActions(
                    readActionList(m7PrimaryFailure.step.recoveryActions),
                    `${m7PrimaryFailure.workflow.workflowName} ${m7PrimaryFailure.step.id}`,
                    m7PrimaryFailure.workflow,
                  );
                }
              }}
            >
              repair
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Open primary M7 branch"
              disabled={!m7PrimaryBranch || !m7ControlEnabled("branch", Boolean(m7PrimaryBranch))}
              onClick={() => inspectWorkflowRun(m7PrimaryBranch)}
            >
              branch
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Compare primary M7 outputs"
              disabled={
                !m7CanCompare
                || !m7PrimaryWorkflow
                || !m7BestContinuation
                || !m7BestContinuationOutputPath
                || !m7ControlEnabled("compare", m7CanCompare)
              }
              onClick={() => {
                if (m7PrimaryWorkflow && m7BestContinuation && m7BestContinuationOutputPath) {
                  queueWorkflowOutputComparison(m7PrimaryWorkflow, m7BestContinuation, m7BestContinuationOutputPath);
                }
              }}
            >
              compare
            </button>
            <button
              type="button"
              className="cockpit-operator-button"
              aria-label="Revoke M7 reach target"
              disabled={!m7RevocationTarget || !m7ControlEnabled("revoke", Boolean(m7RevocationTarget))}
              onClick={() => queueComposerDraft(
                m7RevocationTarget
                  ? `Review and revoke reach for "${m7RevocationTarget.label}". Boundary: ${[
                    m7RevocationTarget.boundary_posture,
                    m7RevocationTarget.boundary_scope,
                    m7RevocationTarget.trust_state,
                    m7RevocationTarget.pairing_state,
                  ].filter(Boolean).join(" · ") || "unknown"}.`
                  : "Review reach targets and revoke any unsafe external or device surface.",
              )}
            >
              revoke
            </button>
          </div>
          <div className="cockpit-m7-evidence-line">
            <span>{m7PrimaryWorkflow ? `work ${m7PrimaryWorkflow.summary}` : "no primary workflow loaded"}</span>
            <span>{m7PrimaryFailure ? `failure ${workflowStepSummary(m7PrimaryFailure.step)}` : "no active failure"}</span>
            <span>{m7PrimaryOutputPath ? `artifact ${m7PrimaryOutputPath}` : "artifact pending"}</span>
            <span>{m7RevocationTarget ? `boundary ${m7RevocationTarget.label}` : "no reach revocation target"}</span>
            <span>{`approve ${m7ControlModeLabel("approve", "direct_backend_control")}`}</span>
            <span>{`repair ${m7ControlModeLabel("repair", "routed_or_policy_gated_control")}`}</span>
            <span>{`branch ${m7ControlModeLabel("branch", "operator_draft_control")}`}</span>
          </div>
        </section>

        <section className="cockpit-operator-section" aria-label="Browser computer-use live controls">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">browser control</span>
            <span className="cockpit-operator-link">{browserControlSummary}</span>
          </div>
          {selectedBrowserProvider ? (
            <div className="cockpit-sublist-item">
              {[
                selectedBrowserProvider.name,
                selectedBrowserProvider.provider_kind.replace(/_/g, " "),
                selectedBrowserProvider.runtime_state.replace(/_/g, " "),
                selectedBrowserProvider.execution_mode.replace(/_/g, " "),
                selectedBrowserProvider.fallback_policy ? `fallback ${selectedBrowserProvider.fallback_policy.replace(/_/g, " ")}` : null,
              ].filter(Boolean).join(" · ")}
            </div>
          ) : (
            <div className="cockpit-sublist-item">No browser provider inventory loaded.</div>
          )}
          <div className="cockpit-operator-row cockpit-operator-row--entry">
            <div className="cockpit-operator-details">
              <div className="cockpit-value">Workbench session</div>
              <div className="cockpit-operator-note">
                metadata-first journal · owner scoped · raw page bodies stay out of summaries
              </div>
              <div className="cockpit-operator-note cockpit-browser-workbench-controls">
                <input
                  aria-label="Browser workbench URL"
                  className="cockpit-input cockpit-browser-workbench-url"
                  placeholder="https://example.com"
                  value={browserWorkbenchUrl}
                  onChange={(event) => setBrowserWorkbenchUrl(event.currentTarget.value)}
                />
                <select
                  aria-label="Browser workbench provider"
                  className="cockpit-input cockpit-browser-workbench-select"
                  value={browserWorkbenchProvider}
                  onChange={(event) => setBrowserWorkbenchProvider(event.currentTarget.value)}
                >
                  <option value="">selected provider</option>
                  {browserProviders.map((provider) => (
                    <option key={provider.name} value={provider.name}>
                      {provider.name}
                    </option>
                  ))}
                </select>
                <select
                  aria-label="Browser workbench capture mode"
                  className="cockpit-input cockpit-browser-workbench-select"
                  value={browserWorkbenchCapture}
                  onChange={(event) => setBrowserWorkbenchCapture(event.currentTarget.value as "extract" | "html" | "screenshot")}
                >
                  <option value="extract">extract</option>
                  <option value="html">html</option>
                  <option value="screenshot">screenshot</option>
                </select>
              </div>
            </div>
            <div className="cockpit-operator-actions">
              <button
                type="button"
                className="cockpit-operator-button"
                disabled={!sessionId || !browserWorkbenchUrl.trim()}
                onClick={() => void openBrowserWorkbenchSession()}
              >
                open
              </button>
            </div>
          </div>
          {recentBrowserJournal.length > 0 ? (
            <div className="cockpit-sublist-item">
              journal: {recentBrowserJournal.map((entry) => [
                entry.action.replace(/_/g, " "),
                entry.status.replace(/_/g, " "),
                entry.redaction.metadata_only ? "metadata only" : "redaction unknown",
              ].join(" ")).join(" · ")}
            </div>
          ) : (
            <div className="cockpit-sublist-item">Journal is empty for this thread.</div>
          )}
          {browserSessions.slice(0, 4).map((browserSession) => {
            const boundaryNames = Object.entries(browserSession.boundary_decisions)
              .filter(([, decision]) => decision.operator_visible)
              .slice(0, 6)
              .map(([name]) => name.replace(/_/g, " "));
            const artifactHandle = browserSession.latest_artifact_provenance?.artifact_handle
              ?? browserSession.latest_artifact_provenance?.handle
              ?? "receipt pending";
            const degraded = browserSession.provider_degradation.degraded === true;
            const quarantined = browserSession.status === "quarantined";
            return (
              <div key={browserSession.session_id} className="cockpit-operator-row cockpit-operator-row--entry">
                <button
                  type="button"
                  className="cockpit-operator-details cockpit-operator-details--button"
                  onClick={() =>
                    setSelectedInspector({
                      kind: "operator",
                      entity: {
                        entityType: "browser_session",
                        name: browserSession.session_id,
                        meta: `${browserSession.provider_name} · ${browserSession.status}`,
                        summary: browserSession.latest_summary || browserSession.url,
                        details: {
                          owner_session_id: browserSession.owner_session_id,
                          url: browserSession.url,
                          provider: browserSession.provider_name,
                          provider_kind: browserSession.provider_kind,
                          execution_mode: browserSession.execution_mode,
                          status: browserSession.status,
                          risk_state: browserSession.risk_state,
                          recovery_state: browserSession.recovery_state,
                          partition_id: browserSession.partition_id,
                          partition_revision: browserSession.partition_revision,
                          provider_degradation: browserSession.provider_degradation,
                          boundary_decisions: browserSession.boundary_decisions,
                          latest_artifact_provenance: browserSession.latest_artifact_provenance,
                          control_events: browserSession.control_events,
                        },
                      },
                    })
                  }
                >
                  <div className="cockpit-value">
                    {browserSession.provider_name} · {browserSession.url}
                  </div>
                  <div className="cockpit-operator-note">
                    {[
                      browserSession.status.replace(/_/g, " "),
                      browserSession.risk_state.replace(/_/g, " "),
                      browserSession.recovery_state.replace(/_/g, " "),
                      `partition r${browserSession.partition_revision}`,
                      `${browserSession.snapshot_count} snapshots`,
                      `${browserSession.journal_entry_count} journal`,
                    ].join(" · ")}
                  </div>
                  <div className="cockpit-operator-note">
                    {[
                      browserSession.provider_kind.replace(/_/g, " "),
                      browserSession.execution_mode.replace(/_/g, " "),
                      degraded ? "degraded fallback labeled" : "no silent fallback",
                      browserSession.provider_degradation.silent_fallback_allowed === false ? "silent fallback blocked" : null,
                    ].filter(Boolean).join(" · ")}
                  </div>
                  <div className="cockpit-operator-note">
                    boundaries: {boundaryNames.join(" · ") || "none visible"}
                  </div>
                  <div className="cockpit-operator-note">
                    receipt: {artifactHandle}
                  </div>
                </button>
                <div className="cockpit-operator-actions">
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    disabled={quarantined}
                    onClick={() => void runBrowserSessionControl(browserSession, "quarantine")}
                  >
                    quarantine
                  </button>
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    disabled={!quarantined && browserSession.recovery_state !== "needs_fresh_snapshot"}
                    onClick={() => void runBrowserSessionControl(browserSession, "recover")}
                  >
                    recover
                  </button>
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    disabled={quarantined}
                    onClick={() => void snapshotBrowserWorkbenchSession(browserSession)}
                  >
                    snapshot
                  </button>
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runBrowserSessionControl(browserSession, "reset_partition")}
                  >
                    reset
                  </button>
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    disabled={quarantined}
                    title={degraded ? "replay acknowledges labeled local fallback" : "replay latest capture"}
                    onClick={() => void runBrowserSessionControl(browserSession, "replay_snapshot")}
                  >
                    replay
                  </button>
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runBrowserSessionControl(browserSession, "close")}
                  >
                    close
                  </button>
                </div>
              </div>
            );
          })}
          {browserSessions.length === 0 ? (
            <div className="cockpit-empty">No browser/computer-use sessions for this thread yet.</div>
          ) : null}
        </section>

        <section className="cockpit-operator-section" aria-label="Team control plane">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">team control plane</span>
            <span className="cockpit-operator-link">
              {operatorControlPlane?.governance.delegation_enabled ? "delegation on" : `delegation off · ${renderDeepLoadState("control_plane")}`}
            </span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("control_plane", "control plane", () => void loadControlPlane())}
            </div>
          </div>
          {operatorControlPlane ? (
            <>
              <div className="cockpit-sublist-item">
                {[
                  operatorControlPlane.governance.workspace_mode.replace(/_/g, " "),
                  `approval ${operatorControlPlane.governance.approval_mode}`,
                  `tool ${operatorControlPlane.governance.tool_policy_mode}`,
                  `mcp ${operatorControlPlane.governance.mcp_policy_mode}`,
                ].join(" · ")}
              </div>
              <div className="cockpit-sublist-item">{operatorControlPlane.governance.review_posture}</div>
              {controlPlaneUsageSummary ? (
                <div className="cockpit-sublist-item">{controlPlaneUsageSummary}</div>
              ) : null}
              {controlPlaneRuntimeSummary ? (
                <div className="cockpit-sublist-item">{controlPlaneRuntimeSummary}</div>
              ) : null}
              {operatorControlPlane.governance.roles.slice(0, 4).map((role) => (
                <div key={role.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{role.label}</div>
                    <div className="cockpit-operator-note">
                      {[role.scope.replace(/_/g, " "), role.status, ...role.boundaries].filter(Boolean).join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">{role.summary}</div>
                  </div>
                </div>
              ))}
              {controlPlaneHandoffEntries.map((entry) => (
                <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{entry.label}</div>
                    <div className="cockpit-operator-note">
                      {[entry.kind.replace(/_/g, " "), entry.status, entry.thread_label].filter(Boolean).join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">{entry.detail}</div>
                  </div>
                  <div className="cockpit-operator-actions">
                    {entry.continue_message ? (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        onClick={() => queueComposerDraft(entry.continue_message ?? "")}
                      >
                        continue
                      </button>
                    ) : null}
                    {entry.thread_id ? (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        onClick={() => {
                          void switchSession(entry.thread_id ?? "", "live");
                        }}
                      >
                        open thread
                      </button>
                    ) : null}
                  </div>
                </div>
              ))}
              {operatorControlPlane.handoff.review_receipts.slice(0, 4).map((receipt) => (
                <div key={receipt.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{receipt.title}</div>
                    <div className="cockpit-operator-note">
                      {[receipt.status.replace(/_/g, " "), receipt.thread_label].filter(Boolean).join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">{receipt.summary}</div>
                  </div>
                </div>
              ))}
              {controlPlaneHandoffEntries.length === 0 && operatorControlPlane.handoff.review_receipts.length === 0 ? (
                <div className="cockpit-empty">No approvals, blocked workflows, or review receipts need handoff.</div>
              ) : null}
            </>
          ) : (
            <div className="cockpit-empty">Team control plane summary unavailable.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="Benchmark proof">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">benchmark proof</span>
            <span className="cockpit-operator-link">{benchmarkProofSummary ?? renderDeepLoadState("benchmark")}</span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("benchmark", "benchmark proof", () => void loadBenchmarkProof())}
            </div>
          </div>
          {operatorBenchmarkProof ? (
            <>
              {operatorBenchmarkProof.summary.recovery ? (
                // #1026: the running app does not run benchmarks; say how to run them offline.
                <div className="cockpit-operator-note" role="note">{operatorBenchmarkProof.summary.recovery}</div>
              ) : null}
              <div className="cockpit-sublist-item">
                {[
                  operatorBenchmarkProof.summary.operator_status.replace(/_/g, " "),
                  operatorBenchmarkProof.summary.governed_improvement_status.replace(/_/g, " "),
                  `review gate >= ${operatorBenchmarkProof.governed_improvement.gate_policy.min_review_ready_score.toFixed(1)}`,
                  `strong >= ${operatorBenchmarkProof.governed_improvement.gate_policy.min_strong_score.toFixed(1)}`,
                ].join(" · ")}
              </div>
              <div className="cockpit-sublist-item">
                {[
                  `${operatorBenchmarkProof.governed_improvement.required_suite_count} required suites`,
                  `${operatorBenchmarkProof.governed_improvement.target_types.join(", ") || "no evolution targets"}`,
                  operatorBenchmarkProof.governed_improvement.gate_policy.proof_contract.replace(/_/g, " "),
                ].join(" · ")}
              </div>
              {operatorBenchmarkProof.governed_improvement.summary && operatorBenchmarkProof.governed_improvement.policy ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Governed improvement benchmark</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.governed_improvement.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.governed_improvement.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.governed_improvement.summary.dimension_count} dimensions`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.governed_improvement.summary.anti_misevolution_state.replace(/_/g, " "),
                        operatorBenchmarkProof.governed_improvement.summary.canary_rollout_state.replace(/_/g, " "),
                        operatorBenchmarkProof.governed_improvement.summary.rollback_state.replace(/_/g, " "),
                        operatorBenchmarkProof.governed_improvement.summary.operator_receipt_state.replace(/_/g, " "),
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.governed_improvement.policy.preference_diversity_policy.replace(/_/g, " "),
                        operatorBenchmarkProof.governed_improvement.policy.canary_rollout_policy.replace(/_/g, " "),
                        `${operatorBenchmarkProof.governed_improvement.policy.receipt_surfaces.length} receipt surfaces`,
                      ].join(" · ")}
                    </div>
                    {operatorBenchmarkProof.governed_improvement.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                    {operatorBenchmarkProof.governed_improvement.recent_receipts.slice(0, 2).map((receipt) => (
                      <div key={receipt.id} className="cockpit-operator-note">
                        {[
                          receipt.candidate_name,
                          receipt.acceptance_state.replace(/_/g, " "),
                          receipt.diversity_guard_state.replace(/_/g, " "),
                          receipt.rollback_ready ? "rollback ready" : "rollback pending",
                        ].join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.memory_benchmark ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Guardian memory benchmark</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.memory_benchmark.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.memory_benchmark.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.memory_benchmark.summary.dimension_count} dimensions`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        `contradiction ${operatorBenchmarkProof.memory_benchmark.summary.contradiction_state.replace(/_/g, " ")}`,
                        `forgetting ${operatorBenchmarkProof.memory_benchmark.summary.selective_forgetting_state.replace(/_/g, " ")}`,
                        operatorBenchmarkProof.memory_benchmark.policy.retrieval_ranking_policy.replace(/_/g, " "),
                      ].join(" · ")}
                    </div>
                    {operatorBenchmarkProof.memory_benchmark.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.user_model_benchmark ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Guardian user-model benchmark</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.user_model_benchmark.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.user_model_benchmark.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.user_model_benchmark.summary.dimension_count} dimensions`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.user_model_benchmark.summary.clarification_policy_state.replace(/_/g, " "),
                        operatorBenchmarkProof.user_model_benchmark.summary.restraint_policy_state.replace(/_/g, " "),
                        operatorBenchmarkProof.user_model_benchmark.policy.canonical_authority.replace(/_/g, " "),
                      ].join(" · ")}
                    </div>
                    {operatorBenchmarkProof.user_model_benchmark.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.workflow_endurance_benchmark ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Workflow endurance benchmark</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.workflow_endurance_benchmark.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.workflow_endurance_benchmark.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.workflow_endurance_benchmark.summary.dimension_count} dimensions`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.workflow_endurance_benchmark.summary.anticipatory_repair_state.replace(/_/g, " "),
                        operatorBenchmarkProof.workflow_endurance_benchmark.summary.condensation_fidelity_state.replace(/_/g, " "),
                        operatorBenchmarkProof.workflow_endurance_benchmark.summary.branch_continuity_state.replace(/_/g, " "),
                      ].join(" · ")}
                    </div>
                    {operatorBenchmarkProof.workflow_endurance_benchmark.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.live_workflow_endurance_canary ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Live workflow endurance canary</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.live_workflow_endurance_canary.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.session_count} sessions`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.run_count} runs`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.branch_run_count} branches`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.checkpoint_count} checkpoints`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.failure_injection_count} injected failures`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.recovery_action_count} recoveries`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.artifact_receipt_count} artifact receipts`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.approval_preservation_count} approvals preserved`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.trust_boundary_block_count} trust-boundary blocks`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.summary.audit_receipt_count} audit receipts`,
                        `${operatorBenchmarkProof.live_workflow_endurance_canary.policy.receipt_surfaces.length} receipt surfaces`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {Object.entries(operatorBenchmarkProof.live_workflow_endurance_canary.operator_story)
                        .filter(([, visible]) => visible)
                        .map(([key]) => key.replace(/_/g, " "))
                        .join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.live_workflow_endurance_canary.summary.claim_boundary.replace(/_/g, " "),
                        operatorBenchmarkProof.live_workflow_endurance_canary.policy.not_claimed.slice(0, 2).map((item) => `not ${item.replace(/_/g, " ")}`).join(" · "),
                      ].filter(Boolean).join(" · ")}
                    </div>
                    {operatorBenchmarkProof.live_workflow_endurance_canary.protocol.replay_command ? (
                      <div className="cockpit-operator-note">{operatorBenchmarkProof.live_workflow_endurance_canary.protocol.replay_command}</div>
                    ) : null}
                    {operatorBenchmarkProof.live_workflow_endurance_canary.protocol.time_anchor ? (
                      <div className="cockpit-operator-note">
                        {[
                          operatorBenchmarkProof.live_workflow_endurance_canary.protocol.time_anchor,
                          `${operatorBenchmarkProof.live_workflow_endurance_canary.policy.required_receipts.length || operatorBenchmarkProof.live_workflow_endurance_canary.protocol.receipt_contract.length} required receipts`,
                        ].join(" · ")}
                      </div>
                    ) : null}
                    {operatorBenchmarkProof.live_workflow_endurance_canary.runs.map((run, index) => {
                      const runId = typeof run.run_identity === "string" ? run.run_identity : `canary-run-${index}`;
                      const workflowName = typeof run.workflow_name === "string" ? run.workflow_name : "workflow";
                      const status = typeof run.status === "string" ? run.status : "unknown";
                      const branchKind = typeof run.branch_kind === "string" ? run.branch_kind : "root";
                      const summary = typeof run.summary === "string" ? run.summary : "";
                      const replayBlock = typeof run.replay_block_reason === "string" ? run.replay_block_reason : "";
                      const checkpointCount = Array.isArray(run.checkpoint_candidates) ? run.checkpoint_candidates.length : 0;
                      const auditCount = Array.isArray(run.audit_receipts) ? run.audit_receipts.length : 0;
                      const artifacts = Array.isArray(run.artifact_receipts) ? run.artifact_receipts.length : 0;
                      return (
                        <div key={runId} className="cockpit-operator-row cockpit-operator-row--entry">
                          <div className="cockpit-operator-details">
                            <div className="cockpit-value">{workflowName.replace(/_/g, " ")}</div>
                            <div className="cockpit-operator-note">
                              {[status.replace(/_/g, " "), branchKind.replace(/_/g, " "), summary].filter(Boolean).join(" · ")}
                            </div>
                            <div className="cockpit-operator-note">
                              {[
                                `${checkpointCount} checkpoints`,
                                `${artifacts} artifacts`,
                                `${auditCount} audit receipts`,
                                replayBlock ? `blocked ${replayBlock.replace(/_/g, " ")}` : null,
                              ].filter(Boolean).join(" · ")}
                            </div>
                          </div>
                        </div>
                      );
                    })}
                    {operatorBenchmarkProof.live_workflow_endurance_canary.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.one_reach_channel_canary ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">One reach-channel canary</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.one_reach_channel_canary.summary.benchmark_posture.replace(/_/g, " "),
                        operatorBenchmarkProof.one_reach_channel_canary.summary.selected_channel.replace(/_/g, " "),
                        `${operatorBenchmarkProof.one_reach_channel_canary.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.one_reach_channel_canary.summary.e2e_step_count} E2E steps`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        `pairing ${operatorBenchmarkProof.one_reach_channel_canary.summary.pairing_state.replace(/_/g, " ")}`,
                        `revocation ${operatorBenchmarkProof.one_reach_channel_canary.summary.revocation_state.replace(/_/g, " ")}`,
                        `health ${operatorBenchmarkProof.one_reach_channel_canary.summary.health_state.replace(/_/g, " ")}`,
                        `degraded ${operatorBenchmarkProof.one_reach_channel_canary.summary.degraded_state.replace(/_/g, " ")}`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.one_reach_channel_canary.summary.retry_state.replace(/_/g, " "),
                        operatorBenchmarkProof.one_reach_channel_canary.summary.thread_continuity_state.replace(/_/g, " "),
                        operatorBenchmarkProof.one_reach_channel_canary.summary.approval_handoff_state.replace(/_/g, " "),
                        `${operatorBenchmarkProof.one_reach_channel_canary.summary.audit_receipt_count} audit receipts`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {Object.entries(operatorBenchmarkProof.one_reach_channel_canary.operator_story)
                        .filter(([, visible]) => visible)
                        .map(([key]) => key.replace(/_/g, " "))
                        .join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.one_reach_channel_canary.summary.channel_sprawl_state.replace(/_/g, " "),
                        operatorBenchmarkProof.one_reach_channel_canary.summary.claim_boundary.replace(/_/g, " "),
                        operatorBenchmarkProof.one_reach_channel_canary.policy.not_claimed.slice(0, 2).map((item) => `not ${item.replace(/_/g, " ")}`).join(" · "),
                      ].filter(Boolean).join(" · ")}
                    </div>
                    {operatorBenchmarkProof.one_reach_channel_canary.protocol.replay_command ? (
                      <div className="cockpit-operator-note">{operatorBenchmarkProof.one_reach_channel_canary.protocol.replay_command}</div>
                    ) : null}
                    {(() => {
                      const receipt = operatorBenchmarkProof.one_reach_channel_canary.receipt;
                      const continuity = receipt.continuity && typeof receipt.continuity === "object" && !Array.isArray(receipt.continuity)
                        ? receipt.continuity as Record<string, unknown>
                        : {};
                      const degraded = receipt.degraded_state_ui && typeof receipt.degraded_state_ui === "object" && !Array.isArray(receipt.degraded_state_ui)
                        ? receipt.degraded_state_ui as Record<string, unknown>
                        : {};
                      const e2eFlow = Array.isArray(receipt.e2e_flow)
                        ? receipt.e2e_flow.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === "object" && !Array.isArray(item))
                        : [];
                      return (
                        <>
                          <div className="cockpit-operator-note">
                            {[
                              typeof continuity.thread_id === "string" ? continuity.thread_id : null,
                              typeof continuity.memory_context_id === "string" ? continuity.memory_context_id : null,
                              typeof degraded.primary_degraded_reason === "string" ? `degraded ${degraded.primary_degraded_reason.replace(/_/g, " ")}` : null,
                              typeof degraded.repair_action === "string" ? `repair ${degraded.repair_action.replace(/_/g, " ")}` : null,
                            ].filter(Boolean).join(" · ")}
                          </div>
                          {e2eFlow.map((step, index) => {
                            const stepName = typeof step.step === "string" ? step.step : `step-${index + 1}`;
                            const decision = typeof step.decision === "string" ? step.decision : typeof step.action === "string" ? step.action : "";
                            const status = typeof step.status === "string" ? step.status : "";
                            const reason = typeof step.reason === "string" ? step.reason : "";
                            return (
                              <div key={`${stepName}:${index}`} className="cockpit-operator-note">
                                {[stepName.replace(/_/g, " "), decision.replace(/_/g, " "), status.replace(/_/g, " "), reason].filter(Boolean).join(" · ")}
                              </div>
                            );
                          })}
                        </>
                      );
                    })()}
                    {operatorBenchmarkProof.one_reach_channel_canary.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.trust_boundary_benchmark ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Trust-boundary benchmark</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.trust_boundary_benchmark.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.trust_boundary_benchmark.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.trust_boundary_benchmark.summary.dimension_count} dimensions`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.trust_boundary_benchmark.summary.secret_egress_state.replace(/_/g, " "),
                        operatorBenchmarkProof.trust_boundary_benchmark.summary.delegation_partition_state.replace(/_/g, " "),
                        operatorBenchmarkProof.trust_boundary_benchmark.summary.workflow_replay_state.replace(/_/g, " "),
                        operatorBenchmarkProof.trust_boundary_benchmark.summary.operator_receipt_state.replace(/_/g, " "),
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.trust_boundary_benchmark.policy.secret_egress_policy.replace(/_/g, " "),
                        operatorBenchmarkProof.trust_boundary_benchmark.policy.workflow_replay_policy.replace(/_/g, " "),
                        `${operatorBenchmarkProof.trust_boundary_benchmark.policy.receipt_surfaces.length} receipt surfaces`,
                      ].join(" · ")}
                    </div>
                    {operatorBenchmarkProof.trust_boundary_benchmark.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.secure_capability_host_benchmark ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Secure capability-host benchmark</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.secure_capability_host_benchmark.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.secure_capability_host_benchmark.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.secure_capability_host_benchmark.summary.dimension_count} dimensions`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.secure_capability_host_benchmark.summary.credential_egress_state.replace(/_/g, " "),
                        operatorBenchmarkProof.secure_capability_host_benchmark.summary.workspace_secret_file_state.replace(/_/g, " "),
                        operatorBenchmarkProof.secure_capability_host_benchmark.summary.process_environment_state.replace(/_/g, " "),
                        operatorBenchmarkProof.secure_capability_host_benchmark.summary.prompt_surface_state.replace(/_/g, " "),
                        operatorBenchmarkProof.secure_capability_host_benchmark.summary.delegation_provider_state.replace(/_/g, " "),
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.secure_capability_host_benchmark.policy.credential_egress_policy.replace(/_/g, " "),
                        operatorBenchmarkProof.secure_capability_host_benchmark.policy.claim_boundary.replace(/_/g, " "),
                        `${operatorBenchmarkProof.secure_capability_host_benchmark.policy.receipt_surfaces.length} receipt surfaces`,
                      ].join(" · ")}
                    </div>
                    {operatorBenchmarkProof.secure_capability_host_benchmark.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.computer_use_benchmark ? (
                <div className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">Computer-use benchmark</div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.computer_use_benchmark.summary.benchmark_posture.replace(/_/g, " "),
                        `${operatorBenchmarkProof.computer_use_benchmark.summary.active_failure_count} active failures`,
                        `${operatorBenchmarkProof.computer_use_benchmark.summary.dimension_count} dimensions`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.computer_use_benchmark.summary.browser_replay_state.replace(/_/g, " "),
                        operatorBenchmarkProof.computer_use_benchmark.summary.desktop_action_state.replace(/_/g, " "),
                        operatorBenchmarkProof.computer_use_benchmark.summary.cross_surface_receipt_state.replace(/_/g, " "),
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        operatorBenchmarkProof.computer_use_benchmark.policy.browser_task_replay_policy.replace(/_/g, " "),
                        operatorBenchmarkProof.computer_use_benchmark.policy.desktop_action_replay_policy.replace(/_/g, " "),
                        `${operatorBenchmarkProof.computer_use_benchmark.policy.receipt_surfaces.length} receipt surfaces`,
                      ].join(" · ")}
                    </div>
                    {operatorBenchmarkProof.computer_use_benchmark.failure_report.slice(0, 2).map((failure) => (
                      <div key={`${failure.type}:${failure.summary}`} className="cockpit-operator-note">
                        {[failure.type.replace(/_/g, " "), failure.summary, failure.reason.replace(/_/g, " ")].filter(Boolean).join(" · ")}
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
              {operatorBenchmarkProof.suites.map((suite) => (
                <div key={suite.name} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{suite.label}</div>
                    <div className="cockpit-operator-note">
                      {[suite.benchmark_axis.replace(/_/g, " "), `${suite.scenario_count} scenarios`].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">{suite.operator_summary}</div>
                    <div className="cockpit-operator-note">{suite.remaining_gap}</div>
                  </div>
                </div>
              ))}
            </>
          ) : (
            <div className="cockpit-empty">Benchmark proof summary unavailable.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="Guardian memory controls">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">guardian memory controls</span>
            <span className="cockpit-operator-link">{guardianMemoryControlSummary ?? `${renderDeepLoadState("guardian_memory")} · m6 ${renderDeepLoadState("m6")}`}</span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("guardian_memory", "guardian memory controls", () => void loadGuardianMemory())}
              {renderDeepLoadButton("m6", "M6 memory", () => void loadM6MemorySuperiority())}
            </div>
          </div>
          {guardianMemoryLiveControl ? (
            <>
              <div className="cockpit-sublist-item">
                {[
                  `${guardianMemoryLiveControl.summary.stale_candidate_count} stale evidence`,
                  `${guardianMemoryLiveControl.summary.action_receipt_count} live receipts`,
                  guardianMemoryLiveControl.summary.claim_boundary.replace(/_/g, " "),
                ].join(" · ")}
              </div>
              {guardianMemoryLiveControl.memory_candidates.slice(0, 4).map((memory) => (
                <div key={memory.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{memory.summary || memory.content || memory.kind}</div>
                    <div className="cockpit-operator-note">
                      {[
                        memory.kind.replace(/_/g, " "),
                        memory.status.replace(/_/g, " "),
                        `outcome ${memory.learning_outcome.replace(/_/g, " ")}`,
                        memory.stale_evidence ? "stale evidence" : "fresh enough",
                        memory.rollback_available ? "rollback available" : "rollback gated",
                        `delete/export ${memory.delete_export_state.replace(/_/g, " ")}`,
                        `privacy ${memory.privacy_boundary.replace(/_/g, " ")}`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-feedback-row">
                      <button
                        type="button"
                        className="cockpit-feedback-button"
                        onClick={() => void runGuardianMemoryControl("review_outcome", { memoryId: memory.id }, "helpful")}
                      >
                        Helpful
                      </button>
                      <button
                        type="button"
                        className="cockpit-feedback-button"
                        onClick={() => void runGuardianMemoryControl("review_outcome", { memoryId: memory.id }, "harmful")}
                      >
                        Harmful
                      </button>
                      <button
                        type="button"
                        className="cockpit-feedback-button"
                        onClick={() => void runGuardianMemoryControl("decay_stale_evidence", { memoryId: memory.id })}
                      >
                        Decay
                      </button>
                      <button
                        type="button"
                        className="cockpit-feedback-button"
                        disabled={!memory.rollback_available}
                        onClick={() => void runGuardianMemoryControl("rollback_memory", { memoryId: memory.id })}
                      >
                        Rollback
                      </button>
                    </div>
                  </div>
                </div>
              ))}
              {guardianMemoryLiveControl.provider_controls.slice(0, 4).map((provider) => (
                <div key={provider.name} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{provider.name}</div>
                    <div className="cockpit-operator-note">
                      {[
                        provider.runtime_state.replace(/_/g, " "),
                        provider.control_state.replace(/_/g, " "),
                        provider.retrieval_allowed ? "retrieval allowed" : "retrieval blocked",
                        provider.writeback_allowed ? "writeback allowed" : "writeback blocked",
                        provider.advisory_only ? "advisory only" : "canonical risk",
                        "runtime-local control",
                      ].join(" · ")}
                    </div>
                    {provider.notes.length ? (
                      <div className="cockpit-operator-note">{provider.notes.slice(0, 2).join(" · ")}</div>
                    ) : null}
                    <div className="cockpit-feedback-row">
                      <button
                        type="button"
                        className="cockpit-feedback-button"
                        onClick={() => void runGuardianMemoryControl("quarantine_provider", { providerName: provider.name })}
                      >
                        Quarantine
                      </button>
                      <button
                        type="button"
                        className="cockpit-feedback-button"
                        onClick={() => void runGuardianMemoryControl("reinstate_provider", { providerName: provider.name })}
                      >
                        Reinstate
                      </button>
                    </div>
                  </div>
                </div>
              ))}
              {guardianMemoryLiveControl.action_receipts.slice(0, 3).map((receipt) => (
                <div key={receipt.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{receipt.action.replace(/_/g, " ")}</div>
                    <div className="cockpit-operator-note">
                      {[receipt.target_kind, receipt.outcome.replace(/_/g, " "), receipt.risk_level, receipt.created_at ? formatAge(receipt.created_at) : null].filter(Boolean).join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">{receipt.summary}</div>
                  </div>
                </div>
              ))}
            </>
          ) : null}
          {operatorM6MemorySuperiority ? (
            <>
              <div className="cockpit-sublist-item">
                {[
                  `confidence ${operatorM6MemorySuperiority.summary.memory_confidence.replace(/_/g, " ")}`,
                  `posture ${operatorM6MemorySuperiority.summary.action_posture.replace(/_/g, " ")}`,
                  `${operatorM6MemorySuperiority.summary.superseded_memory_count} corrected/superseded`,
                  `${operatorM6MemorySuperiority.summary.archived_memory_count} forgotten/archived`,
                  `${operatorM6MemorySuperiority.summary.source_receipt_count} source receipts`,
                  `${operatorM6MemorySuperiority.summary.privacy_boundary_count} privacy boundaries`,
                ].join(" · ")}
              </div>
              <div className="cockpit-sublist-item">
                {operatorM6MemorySuperiority.summary.claim_boundary.replace(/_/g, " ")}
              </div>
              {operatorM6MemorySuperiority.behavior_receipts.slice(0, 2).map((receipt) => (
                <div key={receipt.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">
                      {receipt.changed ? "Memory changed behavior" : "Memory behavior unchanged"}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        receipt.changed_dimensions.length ? receipt.changed_dimensions.map((item) => item.replace(/_/g, " ")).join(", ") : "no changed dimension",
                        `intent ${receipt.intent_resolution.replace(/_/g, " ")}`,
                        `confidence ${receipt.memory_confidence.replace(/_/g, " ")}`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {receipt.evidence.length ? receipt.evidence.slice(0, 3).join(" · ") : receipt.receipt_contract.replace(/_/g, " ")}
                    </div>
                    {receipt.diagnostics.length ? (
                      <div className="cockpit-operator-note">{receipt.diagnostics.slice(0, 2).join(" · ")}</div>
                    ) : null}
                  </div>
                </div>
              ))}
              {operatorM6MemorySuperiority.memory_records.slice(0, 5).map((memory) => (
                <div key={memory.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{memory.summary || memory.content || memory.kind}</div>
                    <div className="cockpit-operator-note">
                      {[
                        memory.kind.replace(/_/g, " "),
                        memory.status.replace(/_/g, " "),
                        memory.control.pinned ? "pinned" : null,
                        memory.control.corrected ? "corrected" : null,
                        memory.control.forgotten ? "forgotten" : null,
                        memory.conflict.superseded_reason ? `conflict ${memory.conflict.superseded_reason}` : null,
                        memory.conflict.archived_reason ? `stale ${memory.conflict.archived_reason}` : null,
                        `privacy ${memory.control.privacy_boundary.replace(/_/g, " ")}`,
                        memory.control.provider_writeback_allowed ? "provider writeback allowed" : "provider writeback blocked",
                      ].filter(Boolean).join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        `${memory.provenance.source_count} sources`,
                        memory.provenance.source_types.length ? memory.provenance.source_types.join(", ") : "source type pending",
                        memory.provenance.has_source_receipt ? "source receipt" : "no source receipt",
                        memory.last_confirmed_at ? `confirmed ${formatAge(memory.last_confirmed_at)}` : `updated ${formatAge(memory.updated_at)}`,
                      ].join(" · ")}
                    </div>
                  </div>
                </div>
              ))}
              {operatorM6MemorySuperiority.control_receipts.slice(0, 4).map((receipt) => (
                <div key={receipt.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{`memory ${receipt.action}`}</div>
                    <div className="cockpit-operator-note">
                      {[receipt.event_type.replace(/[_.]/g, " "), receipt.risk_level, receipt.created_at ? formatAge(receipt.created_at) : null].filter(Boolean).join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">{receipt.summary}</div>
                  </div>
                </div>
              ))}
              {operatorM6MemorySuperiority.memory_records.length === 0 && operatorM6MemorySuperiority.control_receipts.length === 0 ? (
                <div className="cockpit-empty">No guardian memory decisions or control receipts are available yet.</div>
              ) : null}
            </>
          ) : (
            <div className="cockpit-empty">Guardian memory controls unavailable.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="Active triage" data-workflow-runs-region="" tabIndex={-1}>
          <div className="cockpit-operator-row">
            <span className="cockpit-key">active triage</span>
            <span className="cockpit-operator-link">{operatorTriageEntries.length} requiring action</span>
          </div>
          {renderDeepLoadState("workflows") === "loading" && (
            <div className="cockpit-operator-row">
              <span className="cockpit-operator-note">Loading workflow runs…</span>
            </div>
          )}
          {operatorTriageEntries.map((entry) => {
            const triageWorkflow = entry.workflow ?? null;
            const latestBranch = triageWorkflow ? workflowLatestBranchRun(triageWorkflow) : null;
            const bestContinuation = triageWorkflow ? workflowBestContinuationRun(triageWorkflow) : null;
            const latestFailureContext = triageWorkflow ? workflowLatestFailureContext(triageWorkflow) : null;
            const failedStep = triageWorkflow ? failedWorkflowStep(triageWorkflow) : null;
            const hasCurrentOutput = triageWorkflow ? workflowPrimaryOutputPath(triageWorkflow) : null;
            const bestContinuationOutput = bestContinuation ? workflowPrimaryOutputPath(bestContinuation) : null;
            const hasDistinctBestContinuation = triageWorkflow && bestContinuation
              ? (bestContinuation.runIdentity ?? bestContinuation.id) !== (triageWorkflow.runIdentity ?? triageWorkflow.id)
              : false;
            return (
            <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                aria-label={`Inspect ${entry.label}`}
                onClick={() => inspectOperatorTriageEntry(entry)}
              >
                <div className="cockpit-value">{entry.label}</div>
                <div className="cockpit-operator-note">{entry.detail}</div>
                <div className="cockpit-operator-note">{entry.meta}</div>
              </button>
              <div className="cockpit-operator-actions">
                {entry.continueMessage && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Continue ${entry.label}`}
                    onClick={() => continueOperatorTriageEntry(entry)}
                  >
                    continue
                  </button>
                )}
                {entry.repairDraft && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Draft ${entry.draftActionLabel ?? "repair"} for ${entry.label}`}
                    onClick={() => draftOperatorTriageRepair(entry)}
                  >
                    {`draft ${entry.draftActionLabel ?? "repair"}`}
                  </button>
                )}
                {triageWorkflow && hasCurrentOutput && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Use latest output for ${entry.label}`}
                    onClick={() => queueWorkflowOutputContext(triageWorkflow)}
                  >
                    use output
                  </button>
                )}
                {triageWorkflow && latestFailureContext && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Use failure context for ${entry.label}`}
                    onClick={() => queueWorkflowLatestFailureContext(triageWorkflow)}
                  >
                    use failure
                  </button>
                )}
                {triageWorkflow?.retryFromStepDraft && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Retry step for ${entry.label}`}
                    onClick={() => void queueLiveWorkflowResumePlan(triageWorkflow, {
                      action: "retry",
                      stepId: triageWorkflow.resumeFromStep,
                      fallbackDraft: triageWorkflow.retryFromStepDraft,
                      label: entry.label,
                    })}
                  >
                    retry step
                  </button>
                )}
                {triageWorkflow && triageWorkflow.replayAllowed === false && triageWorkflow.replayRecommendedActions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Repair replay for ${entry.label}`}
                    onClick={() => void repairWorkflowReplay(triageWorkflow)}
                  >
                    repair replay
                  </button>
                ) : null}
                {triageWorkflow && failedStep?.recoveryActions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Repair step for ${entry.label}`}
                    onClick={() => void runCapabilityActions(
                      readActionList(failedStep.recoveryActions),
                      `${triageWorkflow.workflowName} ${failedStep.id}`,
                      triageWorkflow,
                    )}
                  >
                    repair step
                  </button>
                ) : null}
                {triageWorkflow && hasDistinctBestContinuation && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Open best continuation for ${entry.label}`}
                    onClick={() => inspectWorkflowBestContinuation(triageWorkflow)}
                  >
                    open best
                  </button>
                )}
                {triageWorkflow && hasDistinctBestContinuation && bestContinuation && workflowCanContinue(bestContinuation) && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Continue best continuation for ${entry.label}`}
                    onClick={() => continueWorkflowBestContinuation(triageWorkflow)}
                  >
                    continue best
                  </button>
                )}
                {triageWorkflow && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Draft next step for ${entry.label}`}
                    onClick={() => queueWorkflowFamilyPlan(triageWorkflow)}
                  >
                    draft next step
                  </button>
                )}
                {triageWorkflow && hasCurrentOutput && hasDistinctBestContinuation && bestContinuationOutput && bestContinuationOutput !== hasCurrentOutput && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Compare best continuation for ${entry.label}`}
                    onClick={() => queueWorkflowBestContinuationComparison(triageWorkflow)}
                  >
                    compare best
                  </button>
                )}
                {entry.approval && (
                  <>
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`${approvalActionLabel(entry.approval)} ${entry.label}`}
                      onClick={() => approveOperatorTriageEntry(entry)}
                    >
                      {approvalActionLabel(entry.approval)}
                    </button>
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Deny ${entry.label}`}
                      disabled={approvalActionDisabled(entry.approval)}
                      onClick={() => void handleApprovalDecision(entry.approval!, "deny")}
                    >
                      deny
                    </button>
                  </>
                )}
                {triageWorkflow && latestBranch && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Inspect latest branch for ${entry.label}`}
                    onClick={() => inspectLatestWorkflowBranch(triageWorkflow)}
                  >
                    latest branch
                  </button>
                )}
                {entry.threadId && canOpenLedgerThread(entry.threadId, sessionId, knownSessionIds) && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Open thread for ${entry.label}`}
                    onClick={() => openOperatorTriageThread(entry)}
                  >
                    open thread
                  </button>
                )}
                {entry.route && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Open desktop shell for ${entry.label}`}
                    onClick={() => inspectOperatorTriageEntry(entry)}
                  >
                    desktop shell
                  </button>
                )}
                {entry.recoveryAction && !entry.route && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Open operator surface for ${entry.label}`}
                    onClick={() => inspectOperatorTriageEntry(entry)}
                  >
                    operator
                  </button>
                )}
              </div>
            </div>
            );
          })}
          {operatorTriageEntries.length === 0 && (
            <div className="cockpit-empty">No active workflows, approvals, queued guardian items, or reach failures need action.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="M5 operating layer">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">M5 operating layer</span>
            <span className="cockpit-operator-link">
              {operatorM5OperatingLayer
                ? `${operatorM5OperatingLayer.summary.work_item_count} work items · ${operatorM5OperatingLayer.summary.scheduled_job_count} jobs · ${operatorM5OperatingLayer.summary.delegation_partition_count} delegations`
                : renderDeepLoadState("m5")}
            </span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("m5", "M5 operating layer", () => void loadM5OperatingLayer())}
            </div>
          </div>
          {operatorM5OperatingLayer ? (
            <>
              <div className="cockpit-sublist-item">
                {[
                  operatorM5OperatingLayer.summary.operator_status.replace(/_/g, " "),
                  `${operatorM5OperatingLayer.summary.active_work_count} active`,
                  `${operatorM5OperatingLayer.summary.paused_work_count} paused`,
                  `${operatorM5OperatingLayer.summary.awaiting_approval_count} awaiting approval`,
                  `${operatorM5OperatingLayer.summary.failed_work_count} failed`,
                  `${operatorM5OperatingLayer.summary.repair_ready_count} repair-ready`,
                  `${operatorM5OperatingLayer.summary.checkpoint_ready_count} checkpoint-ready`,
                  `${operatorM5OperatingLayer.summary.branch_ready_count} branch-ready`,
                  `${operatorM5OperatingLayer.summary.durable_run_receipt_count} run receipts`,
                ].join(" · ")}
              </div>
              <div className="cockpit-sublist-item">
                {[
                  operatorM5OperatingLayer.summary.claim_boundary.replace(/_/g, " "),
                  operatorM5OperatingLayer.missing_trigger_classes.length
                    ? `future triggers: ${operatorM5OperatingLayer.missing_trigger_classes.join(", ")}`
                    : "trigger classes represented",
                ].join(" · ")}
              </div>
              {operatorM5OperatingLayer.work_queue.slice(0, 5).map((entry) => (
                <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <button
                    type="button"
                    className="cockpit-operator-details cockpit-operator-details--button"
                    aria-label={`Inspect M5 work item ${entry.label}`}
                    onClick={() => setSelectedInspector({
                      kind: "operator",
                      entity: {
                        entityType: "activity_item",
                        name: entry.label,
                        meta: `${entry.kind} · ${entry.status} · ${entry.priority}`,
                        summary: entry.detail,
                        details: entry as unknown as Record<string, unknown>,
                      },
                    })}
                  >
                    <div className="cockpit-value">{entry.label}</div>
                    <div className="cockpit-operator-note">{entry.detail || entry.kind}</div>
                    <div className="cockpit-operator-note">
                      {[
                        entry.status.replace(/_/g, " "),
                        entry.checkpoint_ready ? "checkpoint" : null,
                        entry.repair_ready ? "repair" : null,
                        entry.branch_ready ? "branch" : null,
                        entry.delegation_ready ? "delegation" : null,
                        entry.approval_required ? "approval" : null,
                        entry.actions.join(", "),
                      ].filter(Boolean).join(" · ")}
                    </div>
                  </button>
                  <div className="cockpit-operator-actions">
                    {entry.continue_message ? (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Continue M5 work item ${entry.label}`}
                        onClick={() => queueComposerDraft(entry.continue_message ?? "")}
                      >
                        continue
                      </button>
                    ) : null}
                    {entry.thread_id && canOpenLedgerThread(entry.thread_id, sessionId, knownSessionIds) ? (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Open thread for M5 work item ${entry.label}`}
                        onClick={() => void openThread(entry.thread_id)}
                      >
                        open thread
                      </button>
                    ) : null}
                  </div>
                </div>
              ))}
              {operatorM5OperatingLayer.jobs.slice(0, 4).map((job) => (
                <div key={job.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{job.name}</div>
                    <div className="cockpit-operator-note">
                      {[
                        job.enabled ? "enabled" : "paused",
                        job.trigger_label,
                        job.action_label,
                        job.last_outcome ? `last ${job.last_outcome}` : "not run yet",
                        job.run_count > 0 ? `${job.run_count} runs` : null,
                      ].filter(Boolean).join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        job.last_approval_id ? `approval ${shortIdentifier(job.last_approval_id)}` : null,
                        job.last_error ? `error ${job.last_error}` : null,
                        job.lifecycle_controls.length ? `controls ${job.lifecycle_controls.join(", ")}` : null,
                        job.audit_receipts.length ? `${job.audit_receipts.length} receipts` : null,
                      ].filter(Boolean).join(" · ") || "No run receipt yet."}
                    </div>
                  </div>
                </div>
              ))}
              {operatorM5OperatingLayer.delegations.slice(0, 4).map((delegation) => (
                <div key={delegation.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{delegation.specialist}</div>
                    <div className="cockpit-operator-note">
                      {[
                        delegation.status.replace(/_/g, " "),
                        delegation.risk_level,
                        delegation.trust_partition.mode.replace(/_/g, " "),
                        delegation.trust_partition.blocked ? "blocked" : "available",
                        `${delegation.delegated_tool_names.length} tools`,
                      ].join(" · ")}
                    </div>
                    <div className="cockpit-operator-note">
                      {[
                        delegation.task_summary,
                        delegation.execution_boundaries.join(", "),
                        delegation.review_state.replace(/_/g, " "),
                      ].filter(Boolean).join(" · ")}
                    </div>
                  </div>
                </div>
              ))}
              {operatorM5OperatingLayer.work_queue.length === 0 && operatorM5OperatingLayer.jobs.length === 0 && (
                <div className="cockpit-empty">No supervised M5 jobs, routines, or delegated work are surfaced yet.</div>
              )}
            </>
          ) : (
            <div className="cockpit-empty">M5 operating layer summary unavailable.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="Workflow orchestration">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">workflow orchestration</span>
            <span className="cockpit-operator-link">
              {operatorWorkflowOrchestration
                ? `${operatorWorkflowOrchestration.summary.workflow_count} workflows · ${operatorWorkflowOrchestration.summary.tracked_sessions} sessions · ${operatorWorkflowOrchestration.summary.compacted_workflows} compacted`
                : renderDeepLoadState("workflow_orchestration")}
            </span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("workflow_orchestration", "workflow orchestration", () => void loadWorkflowOrchestration())}
            </div>
          </div>
          {operatorWorkflowOrchestration ? (
            <>
              <div className="cockpit-sublist-item">
                {[
                  `${operatorWorkflowOrchestration.summary.active_workflows} active`,
                  `${operatorWorkflowOrchestration.summary.awaiting_approval_workflows} awaiting approval`,
                  `${operatorWorkflowOrchestration.summary.blocked_workflows} blocked`,
                  `${operatorWorkflowOrchestration.summary.recoverable_workflows} recoverable`,
                  `${operatorWorkflowOrchestration.summary.long_running_workflows} long-running`,
                  `${operatorWorkflowOrchestration.summary.total_step_count} steps`,
                  operatorWorkflowOrchestration.summary.compacted_step_count > 0
                    ? `${operatorWorkflowOrchestration.summary.compacted_step_count} compacted`
                    : null,
                  operatorWorkflowOrchestration.summary.repair_ready_workflows > 0
                    ? `${operatorWorkflowOrchestration.summary.repair_ready_workflows} repair-ready`
                    : null,
                  operatorWorkflowOrchestration.summary.branch_ready_workflows > 0
                    ? `${operatorWorkflowOrchestration.summary.branch_ready_workflows} branch-ready`
                    : null,
                  operatorWorkflowOrchestration.summary.anticipatory_ready_workflows > 0
                    ? `${operatorWorkflowOrchestration.summary.anticipatory_ready_workflows} anticipatory-ready`
                    : null,
                  operatorWorkflowOrchestration.summary.backup_branch_ready_workflows > 0
                    ? `${operatorWorkflowOrchestration.summary.backup_branch_ready_workflows} backup-branch ready`
                    : null,
                  operatorWorkflowOrchestration.summary.fidelity_watch_workflows > 0
                    ? `${operatorWorkflowOrchestration.summary.fidelity_watch_workflows} fidelity-watch`
                    : null,
                  operatorWorkflowOrchestration.summary.output_debugger_ready_workflows > 0
                    ? `${operatorWorkflowOrchestration.summary.output_debugger_ready_workflows} debugger-ready`
                    : null,
                  operatorWorkflowOrchestration.summary.stalled_workflows > 0
                    ? `${operatorWorkflowOrchestration.summary.stalled_workflows} stalled`
                    : null,
                  operatorWorkflowOrchestration.summary.attention_sessions > 0
                    ? `${operatorWorkflowOrchestration.summary.attention_sessions} attention sessions`
                    : null,
                ].filter(Boolean).join(" · ")}
              </div>
              {operatorWorkflowOrchestrationEntries.map((entry) => {
                const stepFocusSummary = [
                  entry.leadStepFocus?.kind ? formatContinuityLabel(entry.leadStepFocus.kind) : null,
                  entry.leadStepFocus?.tool ? `tool ${entry.leadStepFocus.tool}` : null,
                  entry.leadStepFocus?.summary ?? entry.leadStepFocus?.error_summary ?? entry.leadStepFocus?.recovery_hint ?? null,
                ].filter(Boolean).join(" · ");
                return (
                  <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
                    <button
                      type="button"
                      className="cockpit-operator-details cockpit-operator-details--button"
                      aria-label={`Inspect workflow orchestration for ${entry.threadLabel}`}
                      onClick={() => inspectOperatorWorkflowOrchestrationEntry(entry)}
                    >
                      <div className="cockpit-value">{entry.threadLabel}</div>
                      <div className="cockpit-operator-note">
                        {[
                          entry.leadWorkflowName ? `${entry.leadWorkflowName}` : null,
                          entry.leadStatus ? formatContinuityLabel(entry.leadStatus) : null,
                          entry.leadSummary,
                        ].filter(Boolean).join(" · ")}
                      </div>
                      <div className="cockpit-operator-note">
                        {[
                          `${entry.workflowCount} workflows`,
                          entry.activeWorkflows > 0 ? `${entry.activeWorkflows} active` : null,
                          entry.awaitingApprovalWorkflows > 0 ? `${entry.awaitingApprovalWorkflows} awaiting approval` : null,
                          entry.blockedWorkflows > 0 ? `${entry.blockedWorkflows} blocked` : null,
                          entry.recoverableWorkflows > 0 ? `${entry.recoverableWorkflows} recoverable` : null,
                          entry.longRunningWorkflowCount > 0 ? `${entry.longRunningWorkflowCount} long-running` : null,
                          entry.totalStepCount > 0 ? `${entry.totalStepCount} steps` : null,
                          entry.compactedStepCount > 0 ? `${entry.compactedStepCount} compacted` : null,
                          entry.artifactCount > 0 ? `${entry.artifactCount} artifacts` : null,
                          entry.latestUpdatedAt ? formatAge(entry.latestUpdatedAt) : null,
                        ].filter(Boolean).join(" · ")}
                      </div>
                      <div className="cockpit-operator-note">
                        {entry.leadStateCapsule || "No workflow compaction capsule surfaced yet."}
                      </div>
                      <div className="cockpit-operator-note">
                        {[
                          entry.queuePosition > 0 ? `queue #${entry.queuePosition}` : null,
                          entry.queueState ? `queue ${formatContinuityLabel(entry.queueState)}` : null,
                          entry.leadRecommendedRecoveryPath
                            ? `next ${formatContinuityLabel(entry.leadRecommendedRecoveryPath)}`
                            : null,
                          entry.repairReadyWorkflows > 0 ? `${entry.repairReadyWorkflows} repair-ready` : null,
                          entry.branchReadyWorkflows > 0 ? `${entry.branchReadyWorkflows} branch-ready` : null,
                          entry.anticipatoryReadyWorkflows > 0 ? `${entry.anticipatoryReadyWorkflows} anticipatory-ready` : null,
                          entry.backupBranchReadyWorkflows > 0 ? `${entry.backupBranchReadyWorkflows} backup-branch ready` : null,
                          entry.fidelityWatchWorkflows > 0 ? `${entry.fidelityWatchWorkflows} fidelity-watch` : null,
                          entry.outputDebuggerReadyWorkflows > 0 ? `${entry.outputDebuggerReadyWorkflows} debugger-ready` : null,
                          entry.stalledWorkflows > 0 ? `${entry.stalledWorkflows} stalled` : null,
                        ].filter(Boolean).join(" · ") || "No queue-state workflow recovery surfaced yet."}
                      </div>
                      {entry.attentionSummary ? (
                        <div className="cockpit-operator-note">
                          {entry.attentionSummary}
                        </div>
                      ) : null}
                      {entry.anticipatorySummary ? (
                        <div className="cockpit-operator-note">
                          {[
                            entry.anticipatoryRiskLevel ? `anticipatory ${formatContinuityLabel(entry.anticipatoryRiskLevel)}` : null,
                            entry.anticipatorySummary,
                          ].filter(Boolean).join(" · ")}
                        </div>
                      ) : null}
                      {entry.queueReason ? (
                        <div className="cockpit-operator-note">
                          {entry.queueReason}
                        </div>
                      ) : null}
                      {entry.recentStepLabels.length > 0 ? (
                        <div className="cockpit-operator-note">
                          {[
                            entry.visibleStepCount > 0 && entry.totalStepCount > 0
                              ? `visible steps ${entry.visibleStepCount}/${entry.totalStepCount}`
                              : null,
                            entry.recentStepLabels.join(" · "),
                          ].filter(Boolean).join(" · ")}
                        </div>
                      ) : null}
                      <div className="cockpit-operator-note">
                        {stepFocusSummary || "No step-level workflow focus surfaced yet."}
                      </div>
                      {entry.condensationFidelitySummary ? (
                        <div className="cockpit-operator-note">
                          {[
                            entry.condensationFidelityState ? `fidelity ${formatContinuityLabel(entry.condensationFidelityState)}` : null,
                            entry.condensationFidelitySummary,
                          ].filter(Boolean).join(" · ")}
                        </div>
                      ) : null}
                      {(entry.outputPath || entry.leadRelatedOutputPaths.length > 0) ? (
                        <div className="cockpit-operator-note">
                          {[
                            entry.outputPath ? `output ${entry.outputPath}` : null,
                            entry.leadRelatedOutputPaths.length > 0
                              ? `related ${entry.leadRelatedOutputPaths.join(" · ")}`
                              : null,
                          ].filter(Boolean).join(" · ")}
                        </div>
                      ) : null}
                      {(entry.leadOutputHistory.length > 0 || entry.leadLatestBranchSummary) ? (
                        <div className="cockpit-operator-note">
                          {[
                            entry.leadOutputHistory.length > 0
                              ? `${entry.leadOutputHistory.length} history outputs`
                              : null,
                            entry.leadLatestBranchSummary
                              ? `latest branch ${entry.leadLatestBranchSummary}`
                              : null,
                          ].filter(Boolean).join(" · ")}
                        </div>
                      ) : null}
                    </button>
                    <div className="cockpit-operator-actions">
                      {entry.workflow && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Inspect workflow orchestration for ${entry.threadLabel}`}
                          onClick={() => inspectOperatorWorkflowOrchestrationEntry(entry)}
                        >
                          inspect
                        </button>
                      )}
                      {(entry.continueMessage || (entry.workflow && workflowCanContinue(entry.workflow))) && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Continue workflow orchestration for ${entry.threadLabel}`}
                          onClick={() => continueOperatorWorkflowOrchestrationEntry(entry)}
                        >
                          continue
                        </button>
                      )}
                      {entry.outputPath && entry.workflow && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Use latest output for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueWorkflowOutputContext(entry.workflow)}
                        >
                          use output
                        </button>
                      )}
                      {entry.latestFailure && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Use failure context for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueWorkflowStepContext(entry.latestFailure!.workflow, entry.latestFailure!.step)}
                        >
                          use failure
                        </button>
                      )}
                      {entry.latestFailure?.step.recoveryActions?.length ? (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Repair workflow orchestration for ${entry.threadLabel}`}
                          onClick={() => void runCapabilityActions(
                            readActionList(entry.latestFailure?.step.recoveryActions),
                            `${entry.leadWorkflowName ?? "workflow"} ${entry.latestFailure?.step.id ?? "repair"}`,
                            entry.latestFailure?.workflow,
                          )}
                        >
                          repair
                        </button>
                      ) : null}
                      {entry.workflow?.retryFromStepDraft && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Retry step for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => void queueLiveWorkflowResumePlan(entry.workflow, {
                            action: "retry",
                            stepId: entry.workflow?.resumeFromStep,
                            fallbackDraft: entry.workflow?.retryFromStepDraft,
                            label: `workflow orchestration ${entry.threadLabel}`,
                          })}
                        >
                          retry step
                        </button>
                      )}
                      {entry.latestBranchWorkflow && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Open latest branch for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => inspectWorkflowRun(entry.latestBranchWorkflow)}
                        >
                          open branch
                        </button>
                      )}
                      {entry.workflow && entry.latestBranchWorkflow && entry.compareOutputPath && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Compare branch output for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueWorkflowOutputComparison(entry.workflow, entry.latestBranchWorkflow, entry.compareOutputPath)}
                        >
                          compare output
                        </button>
                      )}
                      {entry.workflow && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Redirect workflow orchestration for ${entry.threadLabel}`}
                          onClick={() => redirectOperatorWorkflowOrchestrationEntry(entry)}
                        >
                          redirect
                        </button>
                      )}
                      {entry.queueDraft ? (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Plan queue focus for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueOperatorWorkflowOrchestrationFocus(entry)}
                        >
                          queue focus
                        </button>
                      ) : null}
                      {entry.handoffDraft ? (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Draft handoff for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueOperatorWorkflowOrchestrationHandoff(entry)}
                        >
                          handoff
                        </button>
                      ) : null}
                      {entry.backupBranchDraft ? (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Draft backup branch for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueOperatorWorkflowOrchestrationBackupBranch(entry)}
                        >
                          backup branch
                        </button>
                      ) : null}
                      {entry.anticipatoryRepairDraft ? (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Draft anticipatory repair for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueOperatorWorkflowOrchestrationPreRepair(entry)}
                        >
                          pre-repair
                        </button>
                      ) : null}
                      {entry.workflow && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Draft next step for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => queueWorkflowFamilyPlan(entry.workflow)}
                        >
                          draft next step
                        </button>
                      )}
                      {entry.threadId && (
                        <button
                          type="button"
                          className="cockpit-operator-button"
                          aria-label={`Open thread for workflow orchestration ${entry.threadLabel}`}
                          onClick={() => openOperatorWorkflowOrchestrationThread(entry)}
                        >
                          open thread
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
              {operatorWorkflowOrchestrationEntries.length === 0 && (
                <div className="cockpit-empty">No multi-session workflow orchestration is available yet.</div>
              )}
            </>
          ) : (
            <div className="cockpit-empty">Workflow orchestration summary unavailable.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="Background continuity">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">background continuity</span>
            <span className="cockpit-operator-link">{backgroundContinuitySummary ?? renderDeepLoadState("background")}</span>
            <div className="cockpit-operator-actions">
              {renderDeepLoadButton("background", "background continuity", () => void loadBackgroundContinuity())}
            </div>
          </div>
          {operatorBackgroundSessions && operatorEngineeringMemory && operatorContinuityGraph ? (
            <>
              <div className="cockpit-sublist-item">
                {[
                  `${operatorBackgroundSessions.summary.sessions_with_branch_handoff} handoff-ready`,
                  `${operatorBackgroundSessions.summary.sessions_with_active_workflows} active sessions`,
                  `${operatorEngineeringMemory.summary.repository_bundle_count} repos`,
                  `${operatorEngineeringMemory.summary.pull_request_bundle_count} prs`,
                  `${operatorEngineeringMemory.summary.work_item_bundle_count} work items`,
                  operatorContinuityGraph.summary.recommended_focus
                    ? `focus ${operatorContinuityGraph.summary.recommended_focus}`
                    : null,
                ].filter(Boolean).join(" · ")}
              </div>
              {operatorBackgroundSupervisionEntries.map((entry) => (
                <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <button
                    type="button"
                    className="cockpit-operator-details cockpit-operator-details--button"
                    aria-label={`Inspect background continuity for ${entry.title}`}
                    onClick={() => inspectOperatorBackgroundSupervisionEntry(entry)}
                    disabled={!entry.workflow}
                  >
                    <div className="cockpit-value">{entry.title}</div>
                    <div className="cockpit-operator-note">{entry.detail || "Background handoff is ready for inspection."}</div>
                    <div className="cockpit-operator-note">{entry.meta}</div>
                  </button>
                  <div className="cockpit-operator-actions">
                    {entry.workflow && (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Inspect background continuity for ${entry.title}`}
                        onClick={() => inspectOperatorBackgroundSupervisionEntry(entry)}
                      >
                        inspect
                      </button>
                    )}
                    {(entry.continueMessage || (entry.workflow && workflowCanContinue(entry.workflow))) && (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Continue background continuity for ${entry.title}`}
                        onClick={() => continueOperatorBackgroundSupervisionEntry(entry)}
                      >
                        continue
                      </button>
                    )}
                    {entry.outputPath && entry.workflow && (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Use latest output for background continuity ${entry.title}`}
                        onClick={() => queueWorkflowOutputContext(entry.workflow)}
                      >
                        use output
                      </button>
                    )}
                    {entry.workflow && (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Draft next step for background continuity ${entry.title}`}
                        onClick={() => queueWorkflowFamilyPlan(entry.workflow)}
                      >
                        draft next step
                      </button>
                    )}
                    {entry.latestBranch && entry.workflow && (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Inspect latest branch for background continuity ${entry.title}`}
                        onClick={() => inspectLatestWorkflowBranch(entry.workflow)}
                      >
                        latest branch
                      </button>
                    )}
                    {entry.threadId && (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Open thread for background continuity ${entry.title}`}
                        onClick={() => openOperatorBackgroundSupervisionThread(entry)}
                      >
                        open thread
                      </button>
                    )}
                  </div>
                </div>
              ))}
              {operatorEngineeringMemoryEntries.map((entry) => (
                <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
                  <div className="cockpit-operator-details">
                    <div className="cockpit-value">{entry.reference}</div>
                    <div className="cockpit-operator-note">{entry.detail || "Engineering memory bundle"}</div>
                    <div className="cockpit-operator-note">{entry.meta}</div>
                  </div>
                  <div className="cockpit-operator-actions">
                    {entry.continueMessage ? (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Continue engineering memory for ${entry.reference}`}
                        onClick={() => continueOperatorEngineeringMemoryEntry(entry)}
                      >
                        continue
                      </button>
                    ) : null}
                    {entry.threadId ? (
                      <button
                        type="button"
                        className="cockpit-operator-button"
                        aria-label={`Open thread for engineering memory ${entry.reference}`}
                        onClick={() => openOperatorEngineeringMemoryThread(entry)}
                      >
                        open thread
                      </button>
                    ) : null}
                  </div>
                </div>
              ))}
              {operatorBackgroundSupervisionEntries.length === 0 && operatorEngineeringMemoryEntries.length === 0 ? (
                <div className="cockpit-empty">No background supervision or engineering-memory handoff is available yet.</div>
              ) : null}
            </>
          ) : (
            <div className="cockpit-empty">Background continuity summary unavailable.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="Workflow supervision">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">workflow supervision</span>
            <span className="cockpit-operator-link">{operatorWorkflowEntries.length} tracked</span>
          </div>
          {operatorWorkflowEntries.map((entry) => {
            const hasDistinctBestContinuation = entry.bestContinuation
              ? (entry.bestContinuation.runIdentity ?? entry.bestContinuation.id) !== (entry.workflow.runIdentity ?? entry.workflow.id)
              : false;
            const bestContinuationOutput = entry.bestContinuation ? workflowPrimaryOutputPath(entry.bestContinuation) : null;
            const latestFailure = entry.latestFailure;
            return (
              <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
                <button
                  type="button"
                  className="cockpit-operator-details cockpit-operator-details--button"
                  aria-label={`Inspect workflow supervision for ${entry.workflow.workflowName}`}
                  onClick={() => inspectOperatorWorkflowEntry(entry)}
                >
                  <div className="cockpit-value">{entry.label}</div>
                  <div className="cockpit-operator-note">{entry.detail}</div>
                  <div className="cockpit-operator-note">
                    {entry.historySummary.length > 0 ? entry.historySummary : "history just started"}
                  </div>
                  <div className="cockpit-operator-note">
                    {[entry.branchSummary, entry.meta].filter(Boolean).join(" · ")}
                  </div>
                </button>
                <div className="cockpit-operator-actions">
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Inspect workflow supervision for ${entry.workflow.workflowName}`}
                    onClick={() => inspectOperatorWorkflowEntry(entry)}
                  >
                    inspect
                  </button>
                  {workflowCanContinue(entry.workflow) && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Continue workflow supervision for ${entry.workflow.workflowName}`}
                      onClick={() => continueOperatorWorkflowEntry(entry)}
                    >
                      continue
                    </button>
                  )}
                  {entry.outputPath && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Use latest output for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => queueWorkflowOutputContext(entry.workflow)}
                    >
                      use output
                    </button>
                  )}
                  {latestFailure && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Use failure context for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => queueWorkflowStepContext(latestFailure.workflow, latestFailure.step)}
                    >
                      use failure
                    </button>
                  )}
                  {entry.workflow.retryFromStepDraft && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Retry step for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => void queueLiveWorkflowResumePlan(entry.workflow, {
                        action: "retry",
                        stepId: entry.workflow.resumeFromStep,
                        fallbackDraft: entry.workflow.retryFromStepDraft,
                        label: `workflow supervision ${entry.workflow.workflowName}`,
                      })}
                    >
                      retry step
                    </button>
                  )}
                  {entry.workflow.replayAllowed === false && entry.workflow.replayRecommendedActions?.length ? (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Repair replay for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => void repairWorkflowReplay(entry.workflow)}
                    >
                      repair replay
                    </button>
                  ) : null}
                  {latestFailure?.step.recoveryActions?.length ? (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Repair step for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => void runCapabilityActions(
                        readActionList(latestFailure.step.recoveryActions),
                        `${latestFailure.workflow.workflowName} ${latestFailure.step.id}`,
                        latestFailure.workflow,
                      )}
                    >
                      repair step
                    </button>
                  ) : null}
                  {entry.latestBranch && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Inspect latest branch for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => inspectLatestWorkflowBranch(entry.workflow)}
                    >
                      latest branch
                    </button>
                  )}
                  {hasDistinctBestContinuation && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Open best continuation for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => inspectWorkflowBestContinuation(entry.workflow)}
                    >
                      open best
                    </button>
                  )}
                  {hasDistinctBestContinuation && entry.bestContinuation && workflowCanContinue(entry.bestContinuation) && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Continue best continuation for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => continueWorkflowBestContinuation(entry.workflow)}
                    >
                      continue best
                    </button>
                  )}
                  {entry.outputPath && hasDistinctBestContinuation && bestContinuationOutput && bestContinuationOutput !== entry.outputPath && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Compare best continuation for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => queueWorkflowBestContinuationComparison(entry.workflow)}
                    >
                      compare best
                    </button>
                  )}
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Draft next step for workflow supervision ${entry.workflow.workflowName}`}
                    onClick={() => queueWorkflowFamilyPlan(entry.workflow)}
                  >
                    draft next step
                  </button>
                  {entry.threadId && canOpenLedgerThread(entry.threadId, sessionId, knownSessionIds) && (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      aria-label={`Open thread for workflow supervision ${entry.workflow.workflowName}`}
                      onClick={() => openOperatorWorkflowThread(entry)}
                    >
                      open thread
                    </button>
                  )}
                </div>
              </div>
            );
          })}
          {operatorWorkflowEntries.length === 0 && (
            <div className="cockpit-empty">No recent workflow runs are available for supervision.</div>
          )}
        </section>

        <section className="cockpit-operator-section" aria-label="Evidence shortcuts">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">evidence shortcuts</span>
            <span className="cockpit-operator-link">{operatorEvidenceEntries.length} surfaced</span>
          </div>
          {operatorEvidenceEntries.map((entry) => (
            <div key={entry.id} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                aria-label={`Inspect ${entry.label}`}
                onClick={() => inspectOperatorEvidenceEntry(entry)}
              >
                <div className="cockpit-value">{entry.label}</div>
                <div className="cockpit-operator-note">{entry.detail}</div>
                <div className="cockpit-operator-note">{entry.meta}</div>
              </button>
              <div className="cockpit-operator-actions">
                {(entry.artifact || entry.approval?.resume_message) && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Draft next step for ${entry.label}`}
                    onClick={() => draftOperatorEvidenceEntry(entry)}
                  >
                    draft
                  </button>
                )}
                {entry.approval && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`${approvalActionLabel(entry.approval)} ${entry.label}`}
                    disabled={approvalActionDisabled(entry.approval)}
                    onClick={() => void handleApprovalDecision(entry.approval!, "approve")}
                  >
                    {approvalActionLabel(entry.approval)}
                  </button>
                )}
                {entry.threadId && canOpenLedgerThread(entry.threadId, sessionId, knownSessionIds) && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Open thread for ${entry.label}`}
                    onClick={() => void openThread(entry.threadId)}
                  >
                    open thread
                  </button>
                )}
                {entry.trace?.toolUsed && entry.audit && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    aria-label={`Inspect audit for ${entry.label}`}
                    onClick={() => setSelectedInspector({ kind: "audit", event: entry.audit! })}
                  >
                    audit
                  </button>
                )}
              </div>
            </div>
          ))}
          {operatorEvidenceEntries.length === 0 && (
            <div className="cockpit-empty">No artifact, trace, or approval evidence needs surfacing yet.</div>
          )}
        </section>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">imported capability reach</span>
            <span className="cockpit-operator-link">{importedCapabilityFamilies.length} families</span>
          </div>
          {importedCapabilityFamilies.map((family) => (
            <div key={family.type} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType: "extension_manifest",
                      name: family.label,
                      meta: `${family.total} entries · ${family.packages.length} packages`,
                      summary: family.entries[0]?.contribution.description ?? `${family.label} imported through the extension platform.`,
                      details: {
                        family: family.type,
                        ready: family.ready,
                        attention: family.attention,
                        approval: family.approval,
                        packages: family.packages,
                        entries: family.entries.map((entry) => ({
                          package_id: entry.packageId,
                          package_label: entry.packageLabel,
                          type: entry.contribution.type,
                          name: entry.contribution.name,
                          status: entry.contribution.status,
                          health: entry.contribution.health,
                          permission_profile: entry.contribution.permission_profile,
                          capability_contract: entry.contribution.capability_contract,
                        })),
                      },
                    },
                  })
                }
              >
                <div className="cockpit-value">{family.label}</div>
                <div className="cockpit-operator-note">
                  {family.total} active
                  {family.ready ? ` · ${family.ready} ready` : ""}
                  {family.installed > family.total ? ` · ${family.installed - family.total} inactive` : ""}
                  {family.attention ? ` · ${family.attention} attention` : ""}
                  {family.approval ? ` · ${family.approval} approval` : ""}
                  {family.contractCount ? ` · ${family.contractCount} contracts` : ""}
                  {family.packages.length ? ` · ${family.packages.join(", ")}` : ""}
                </div>
              </button>
            </div>
          ))}
          {importedCapabilityFamilies.length === 0 && (
            <div className="cockpit-empty">No packaged reach or imported capability families are active yet.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">extension boundaries</span>
            <span className="cockpit-operator-link">{extensionGovernanceQueue.length} requiring attention</span>
          </div>
          {extensionGovernanceQueue.map((item) => (
            <div key={item.packageId} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: buildExtensionManifestEntity(item.packageInfo),
                  })
                }
              >
                <div className="cockpit-value">{item.label}</div>
                <div className="cockpit-operator-note">
                  {item.riskLevel} risk · {item.detail}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => {
                    setStudioSelectedId(`extension:${item.packageId}`);
                    setStudioOpen(true);
                  }}
                >
                  inspect
                </button>
              </div>
            </div>
          ))}
          {extensionGovernanceQueue.length === 0 && (
            <div className="cockpit-empty">No extension approval, permission, or connector issues in the current workspace.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">doctor plans</span>
            <span className="cockpit-operator-link">{doctorPlans.length} recent</span>
          </div>
          {doctorPlans.map((plan) => (
            <div key={plan.id} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType: "workflow_definition",
                      name: plan.label,
                      meta: `${plan.source} · ${plan.availability}`,
                      summary: plan.blockingReasons[0] ?? "Capability plan snapshot",
                      details: {
                        blocking_reasons: plan.blockingReasons,
                        autorepair_actions: plan.autorepairActions,
                        recommended_actions: plan.recommendedActions,
                        manual_actions: plan.manualActions,
                        applied_actions: plan.appliedActions,
                        command: plan.command ?? "",
                        risk_level: plan.riskLevel ?? "unknown",
                        execution_boundaries: plan.executionBoundaries ?? [],
                      },
                    },
                  })
                }
              >
                <div className="cockpit-value">{plan.label}</div>
                <div className="cockpit-operator-note">
                  {plan.source} · {plan.availability}
                  {plan.blockingReasons[0] ? ` · ${plan.blockingReasons[0]}` : ""}
                  {plan.manualActions.length ? ` · ${plan.manualActions.length} manual` : ""}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                {plan.command ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => queueComposerDraft(plan.command ?? "")}
                  >
                    draft
                  </button>
                ) : null}
                {plan.manualActions.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(plan.manualActions, plan.label)}
                  >
                    run manual
                  </button>
                ) : null}
                {plan.autorepairActions.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(plan.autorepairActions, plan.label)}
                  >
                    run safe
                  </button>
                ) : null}
              </div>
            </div>
          ))}
          {doctorPlans.length === 0 && (
            <div className="cockpit-empty">No bootstrap or doctor plans captured yet.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">recommendations</span>
            <span className="cockpit-operator-link">{capabilityRecommendations.length} queued</span>
          </div>
          {capabilityRecommendations.map((item) => (
            <div key={item.id} className="cockpit-operator-row">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType: "starter_pack",
                      name: item.label,
                      meta: "recommended next action",
                      summary: item.description,
                      details: { action: item.action ?? null },
                    },
                  })
                }
              >
                <div className="cockpit-value">{item.label}</div>
                <div className="cockpit-operator-note">{item.description}</div>
              </button>
              {item.action && (
                <div className="cockpit-operator-actions">
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityAction(item.action)}
                  >
                    {item.action.label}
                  </button>
                </div>
              )}
            </div>
          ))}
          {capabilityRecommendations.length === 0 && (
            <div className="cockpit-empty">No queued recommendations.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-key">policy state</div>
          <div className="cockpit-operator-row">
            <span className="cockpit-operator-label">tools</span>
            <div className="cockpit-operator-actions">
              {(["safe", "balanced", "full"] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  aria-label={`Set tool policy to ${mode}`}
                  aria-pressed={toolPolicyMode === mode}
                  className={`cockpit-operator-button ${toolPolicyMode === mode ? "cockpit-operator-button--active" : ""}`}
                  onClick={() => void updateToolPolicy(mode)}
                >
                  {mode}
                </button>
              ))}
            </div>
          </div>
          <div className="cockpit-operator-row">
            <span className="cockpit-operator-label">mcp</span>
            <div className="cockpit-operator-actions">
              {([
                { value: "disabled", label: "off" },
                { value: "approval", label: "ask" },
                { value: "full", label: "full" },
              ] as const).map((mode) => (
                <button
                  key={mode.value}
                  type="button"
                  aria-label={`Set MCP policy to ${mode.value}`}
                  aria-pressed={mcpPolicyMode === mode.value}
                  className={`cockpit-operator-button ${mcpPolicyMode === mode.value ? "cockpit-operator-button--active" : ""}`}
                  onClick={() => void updateMcpPolicy(mode.value)}
                >
                  {mode.label}
                </button>
              ))}
            </div>
          </div>
          <div className="cockpit-operator-row">
            <span className="cockpit-operator-label">approval</span>
            <div className="cockpit-operator-actions">
              {([
                { value: "high_risk", label: "high risk" },
                { value: "off", label: "off" },
              ] as const).map((mode) => (
                <button
                  key={mode.value}
                  type="button"
                  aria-label={`Set approval mode to ${mode.value}`}
                  aria-pressed={approvalMode === mode.value}
                  className={`cockpit-operator-button ${approvalMode === mode.value ? "cockpit-operator-button--active" : ""}`}
                  onClick={() => void updateApprovalPolicy(mode.value)}
                >
                  {mode.label}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">runbooks</span>
            <span className="cockpit-operator-link">
              {operatorRunbooks.filter((item) => item.availability === "ready").length}/{operatorRunbooks.length} ready
            </span>
          </div>
          {operatorRunbooks.map((runbook) => (
            <div key={runbook.id} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType: "workflow_definition",
                      name: runbook.label,
                      meta: `${runbook.source.replace("_", " ")} · ${runbook.availability ?? "unknown"}`,
                      summary: runbook.description,
                      details: {
                        command: runbook.command,
                        blocking_reasons: runbook.blocking_reasons ?? [],
                        risk_level: runbook.risk_level ?? "unknown",
                        execution_boundaries: runbook.execution_boundaries ?? [],
                        parameter_schema: runbook.parameter_schema ?? {},
                        recommended_actions: runbook.recommended_actions ?? [],
                      },
                    },
                  })
                }
              >
                <div className="cockpit-value">{runbook.label}</div>
                <div className="cockpit-operator-note">
                  {runbook.availability ?? "unknown"} · {runbook.description}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => void executeRunbook(runbook)}
                >
                  {runbook.availability === "ready" ? "draft" : "repair"}
                </button>
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => saveRunbookMacro(runbook)}
                >
                  save macro
                </button>
                {runbook.action && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityAction(runbook.action)}
                  >
                    {runbook.action.label}
                  </button>
                )}
              </div>
            </div>
          ))}
          {operatorRunbooks.length === 0 && (
            <div className="cockpit-empty">No runbooks published.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">saved macros</span>
            <span className="cockpit-operator-link">{operatorMacros.length} saved</span>
          </div>
          {operatorMacros.map((runbook) => (
            <div key={`macro:${runbook.id}`} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() => void executeRunbook(runbook)}
              >
                <div className="cockpit-value">{runbook.label}</div>
                <div className="cockpit-operator-note">{runbook.description}</div>
              </button>
              <div className="cockpit-operator-actions">
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => void executeRunbook(runbook)}
                >
                  {runbook.availability === "ready" ? "draft" : "repair"}
                </button>
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => removeRunbookMacro(runbook.id)}
                >
                  remove
                </button>
              </div>
            </div>
          ))}
          {operatorMacros.length === 0 && (
            <div className="cockpit-empty">No saved macros yet.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">starter packs</span>
            <span className="cockpit-operator-link">{readyStarterPacks.length}/{starterPacks.length} ready</span>
          </div>
          {starterPacks.map((pack) => (
            <div key={pack.name} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType: "starter_pack",
                      name: pack.label,
                      meta: `${pack.availability} · ${pack.ready_skills.length + pack.ready_workflows.length} ready items`,
                      summary: pack.description,
                      details: {
                        skills: pack.skills,
                        workflows: pack.workflows,
                        ready_skills: pack.ready_skills,
                        ready_workflows: pack.ready_workflows,
                        blocked_skills: pack.blocked_skills,
                        blocked_workflows: pack.blocked_workflows,
                        sample_prompt: pack.sample_prompt ?? "",
                      },
                    },
                  })
                }
              >
                <div className="cockpit-value">{pack.label}</div>
                <div className="cockpit-operator-note">
                  {pack.availability === "ready"
                    ? "ready now"
                    : pack.availability === "partial"
                      ? "partially blocked"
                      : "blocked"}
                  {pack.blocked_skills[0]
                    ? ` · skill ${pack.blocked_skills[0].name}`
                    : pack.blocked_workflows[0]
                      ? ` · workflow ${pack.blocked_workflows[0].name}`
                      : ""}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => void activateStarterPack(pack)}
                >
                  activate
                </button>
                {pack.recommended_actions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(pack.recommended_actions ?? [], pack.label)}
                  >
                    repair
                  </button>
                ) : null}
                {pack.sample_prompt && (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => queueComposerDraft(pack.sample_prompt ?? "")}
                  >
                    draft
                  </button>
                )}
              </div>
            </div>
          ))}
          {starterPacks.length === 0 && (
            <div className="cockpit-empty">No starter packs published.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">marketplace flows</span>
            <span className="cockpit-operator-link">{marketplaceFlowSummary || "0/0 ready"}</span>
          </div>
          {marketplaceFlows.slice(0, 6).map((flow) => (
            <div key={flow.id} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType: flow.kind === "starter_pack" ? "starter_pack" : "extension_manifest",
                      name: flow.label,
                      meta: `${flow.kind.replace("_", " ")} · ${flow.availability}`,
                      summary: flow.summary,
                      details: {
                        detail: flow.detail,
                        ready_count: flow.ready_count,
                        total_count: flow.total_count,
                        blocking_reasons: flow.blocking_reasons ?? [],
                        install_items: flow.install_items ?? [],
                        skills: flow.skills ?? [],
                        workflows: flow.workflows ?? [],
                        related_runbooks: flow.related_runbooks ?? [],
                        contribution_types: flow.contribution_types ?? [],
                        trust: flow.trust ?? "",
                        version_line: flow.version_line ?? "",
                        installed_version: flow.installed_version ?? "",
                        update_available: flow.update_available ?? false,
                        compatibility: flow.compatibility ?? null,
                        publisher: flow.publisher ?? null,
                        diagnostics_summary: flow.diagnostics_summary ?? null,
                        recommended_actions: flow.recommended_actions ?? [],
                      },
                    },
                  })
                }
              >
                <div className="cockpit-value">{flow.label}</div>
                <div className="cockpit-operator-note">
                  {[flow.detail, flow.summary].filter(Boolean).join(" · ")}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                {flow.primary_action ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityAction(flow.primary_action ?? null)}
                  >
                    {flow.primary_action.label}
                  </button>
                ) : null}
                {flow.recommended_actions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(flow.recommended_actions ?? [], flow.label)}
                  >
                    repair
                  </button>
                ) : null}
                {flow.draft_command ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => queueComposerDraft(flow.draft_command ?? "")}
                  >
                    draft
                  </button>
                ) : null}
                {flow.kind === "extension_pack" && flow.catalog_id && flow.installed ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => openExtensionStudio(
                      studioEntries.find((entry) => entry.id === `extension:${flow.catalog_id}`) ?? null,
                    )}
                  >
                    studio
                  </button>
                ) : null}
              </div>
            </div>
          ))}
          {marketplaceFlows.length === 0 && (
            <div className="cockpit-empty">No marketplace flows composed yet.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">extension health</span>
            <button
              type="button"
              className="cockpit-operator-link"
              onClick={() => setStudioOpen(true)}
            >
              studio
            </button>
          </div>
          <div className="cockpit-sublist-item">{extensionHealthSummary}</div>
          {extensionPackagesNeedingAttention.slice(0, 6).map((extensionPackage) => {
            const catalogItem = catalogExtensionItemsById.get(extensionPackage.id) ?? null;
            return (
              <div key={extensionPackage.id} className="cockpit-operator-row cockpit-operator-row--entry">
                <button
                  type="button"
                  className="cockpit-operator-details cockpit-operator-details--button"
                  onClick={() =>
                    setSelectedInspector({
                      kind: "operator",
                      entity: buildExtensionManifestEntity(extensionPackage),
                    })
                  }
                >
                  <div className="cockpit-value">{extensionPackage.display_name}</div>
                  <div className="cockpit-operator-note">
                    {[
                      extensionPackage.version ?? null,
                      catalogItem?.update_available && catalogItem.version
                        ? `${catalogItem.installed_version ?? extensionPackage.version ?? "installed"} -> ${catalogItem.version}`
                        : null,
                      formatExtensionCompatibilityLabel(extensionPackage.compatibility),
                      formatExtensionDiagnosticsSummary(extensionPackage.diagnostics_summary),
                      formatExtensionGovernanceSummary(extensionPackage),
                      formatExtensionContractSummary(extensionPackage),
                      formatExtensionPublisherLabel(extensionPackage.publisher),
                    ].filter(Boolean).join(" · ")}
                  </div>
                </button>
                <div className="cockpit-operator-actions">
                  {catalogItem?.update_available ? (
                    <button
                      type="button"
                      className="cockpit-operator-button"
                      onClick={() => void installCatalogItem(catalogItem)}
                    >
                      update
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => openExtensionStudio(
                      studioEntries.find((entry) => entry.id === `extension:${extensionPackage.id}`) ?? null,
                    )}
                  >
                    studio
                  </button>
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => queueComposerDraft(buildExtensionPackageReviewDraft(extensionPackage, catalogItem))}
                  >
                    draft
                  </button>
                </div>
              </div>
            );
          })}
          {extensionPackagesNeedingAttention.length === 0 && (
            <div className="cockpit-empty">Installed extension packages are healthy.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">installable now</span>
            <span className="cockpit-operator-link">{installableCatalogSummary}</span>
          </div>
          {installableCatalogItems.map((item) => (
            <div key={item.catalog_id ?? `${item.type}:${item.name}`} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType:
                        item.type === "skill"
                          ? "skill"
                          : item.type === "mcp_server"
                            ? "mcp"
                            : "extension_manifest",
                      name: item.name,
                      meta: `${item.installed && item.update_available ? "update" : "install"} ${item.type.replace("_", " ")}`,
                      summary: item.description,
                      details: {
                        catalog_id: item.catalog_id ?? item.name,
                        category: item.category ?? "",
                        bundled: item.bundled ?? false,
                        missing_tools: item.missing_tools ?? [],
                        contribution_types: item.contribution_types ?? [],
                        trust: item.trust ?? "",
                        version: item.version ?? "",
                        version_line: item.version_line ?? "",
                        installed_version: item.installed_version ?? "",
                        update_available: item.update_available ?? false,
                        compatibility: item.compatibility ?? null,
                        publisher: item.publisher ?? null,
                        status: item.status ?? "ready",
                        doctor_ok: item.doctor_ok ?? true,
                        issues: item.issues ?? [],
                        load_errors: item.load_errors ?? [],
                        diagnostics_summary: item.diagnostics_summary ?? null,
                      },
                    },
                  })
                }
              >
                <div className="cockpit-value">{item.name}</div>
                <div className="cockpit-operator-note">{item.description}</div>
                {item.type === "extension_pack" ? (
                  <div className="cockpit-operator-note">
                    {[
                      item.installed && item.update_available
                        ? `${item.installed_version ?? "installed"} -> ${item.version ?? "candidate"}`
                        : item.version ?? null,
                      formatExtensionPublisherLabel(item.publisher),
                      item.trust ? `trust ${item.trust}` : null,
                      formatExtensionCompatibilityLabel(item.compatibility),
                      formatExtensionDiagnosticsSummary(item.diagnostics_summary),
                    ].filter(Boolean).join(" · ")}
                  </div>
                ) : null}
              </button>
              <div className="cockpit-operator-actions">
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => void installCatalogItem(item)}
                >
                  {item.installed && item.update_available ? "update" : "install"}
                </button>
                {item.type === "extension_pack" && item.installed ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => openExtensionStudio(
                      studioEntries.find((entry) => entry.id === `extension:${item.catalog_id ?? item.name}`) ?? null,
                    )}
                  >
                    studio
                  </button>
                ) : null}
                {item.recommended_actions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(item.recommended_actions ?? [], item.name)}
                  >
                    repair
                  </button>
                ) : null}
              </div>
            </div>
          ))}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">tool inventory</span>
            <span className="cockpit-operator-link">{blockedTools.length} blocked</span>
          </div>
          {tools.map((tool) => (
            <div key={tool.name} className="cockpit-operator-row">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() =>
                  setSelectedInspector({
                    kind: "operator",
                    entity: {
                      entityType: "tool",
                      name: tool.name,
                      meta: `${tool.risk_level ?? "unknown"} risk`,
                      summary: tool.description ?? "Native tool capability",
                      details: {
                        availability: tool.availability ?? "unknown",
                        blocked_reason: tool.blocked_reason ?? "none",
                        execution_boundaries: tool.execution_boundaries ?? [],
                        accepts_secret_refs: tool.accepts_secret_refs ?? false,
                      },
                    },
                  })
                }
              >
                <div className="cockpit-value">{tool.name}</div>
                <div className="cockpit-operator-note">
                  {tool.availability === "ready" ? "ready" : tool.blocked_reason ?? "blocked"}
                  {tool.execution_boundaries?.length
                    ? ` · ${tool.execution_boundaries.join(", ")}`
                    : ""}
                </div>
              </button>
            </div>
          ))}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">mcp servers</span>
            <button
              type="button"
              className="cockpit-operator-link"
              onClick={() => setSettingsPanelOpen(true)}
            >
              full settings
            </button>
          </div>
          {mcpServers.map((server) => (
            <div key={server.name} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() => setSelectedInspector({ kind: "operator", entity: buildMcpEntity(server) })}
              >
                <div className="cockpit-value">{server.name}</div>
                <div className="cockpit-operator-note">
                  {server.status === "connected"
                    ? `${server.tool_count ?? 0} tools live`
                    : server.status === "auth_required"
                      ? "auth required"
                      : server.status === "error"
                        ? server.status_message || "error"
                        : server.enabled
                          ? "disconnected"
                          : "disabled"}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                <button
                  type="button"
                  aria-label={`Test ${server.name}`}
                  className="cockpit-operator-button"
                  onClick={() => void testMcpServer(server)}
                >
                  test
                </button>
                <button
                  type="button"
                  aria-label={`${server.enabled ? "Turn off" : "Turn on"} ${server.name}`}
                  className={`cockpit-operator-button ${server.enabled ? "cockpit-operator-button--active" : ""}`}
                  onClick={() => void toggleMcpServer(server)}
                >
                  {server.enabled ? "on" : "off"}
                </button>
                {server.recommended_actions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(server.recommended_actions ?? [], server.name)}
                  >
                    repair
                  </button>
                ) : null}
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => openExtensionStudio(
                    studioEntries.find((entry) => entry.id === `mcp:${server.name}`) ?? null,
                  )}
                >
                  studio
                </button>
                {(server.status === "auth_required" || server.has_headers) && (
                  <button
                    type="button"
                    aria-label={`Open settings for ${server.name}`}
                    className="cockpit-operator-button"
                    onClick={() => setSettingsPanelOpen(true)}
                  >
                    setup
                  </button>
                )}
              </div>
            </div>
          ))}
          {mcpServers.length === 0 && (
            <div className="cockpit-empty">No MCP servers configured.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">skills</span>
            <button
              type="button"
              className="cockpit-operator-link"
              onClick={() => void reloadOperatorSurface("skills")}
            >
              reload
            </button>
          </div>
          {skills.map((skill) => (
            <div key={skill.name} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() => setSelectedInspector({ kind: "operator", entity: buildSkillEntity(skill) })}
              >
                <div className="cockpit-value">{skill.name}</div>
                <div className="cockpit-operator-note">
                  {skill.availability ?? (skill.enabled ? "ready" : "disabled")}
                  {skill.missing_tools?.length ? ` · missing ${skill.missing_tools.join(", ")}` : ""}
                  {!skill.missing_tools?.length && skill.requires_tools?.length
                    ? ` · ${skill.requires_tools.join(", ")}`
                    : ""}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                <button
                  type="button"
                  aria-label={`${skill.enabled ? "Turn off" : "Turn on"} ${skill.name}`}
                  className={`cockpit-operator-button ${skill.enabled ? "cockpit-operator-button--active" : ""}`}
                  onClick={() => void toggleSkill(skill)}
                >
                  {skill.enabled ? "on" : "off"}
                </button>
                {skill.recommended_actions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(skill.recommended_actions ?? [], skill.name)}
                  >
                    repair
                  </button>
                ) : null}
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => openExtensionStudio(
                    studioEntries.find((entry) => entry.id === `skill:${skill.name}`) ?? null,
                  )}
                >
                  studio
                </button>
              </div>
            </div>
          ))}
          {skills.length === 0 && (
            <div className="cockpit-empty">No skills loaded.</div>
          )}
        </div>

        <div className="cockpit-operator-section">
          <div className="cockpit-operator-row">
            <span className="cockpit-key">workflow availability</span>
            <button
              type="button"
              className="cockpit-operator-link"
              onClick={() => void reloadOperatorSurface("workflows")}
            >
              reload
            </button>
          </div>
          <div className="cockpit-sublist-item">
            invocable {availableWorkflows.filter((workflow) => workflow.user_invocable).length}/{invocableWorkflows.length} available
          </div>
          <div className="cockpit-sublist-item">
            approval {approvalWorkflows.length} · blocked {blockedWorkflows.length}
          </div>
          {blockedWorkflows.map((workflow) => (
            <div key={workflow.name} className="cockpit-operator-row cockpit-operator-row--entry">
              <button
                type="button"
                className="cockpit-operator-details cockpit-operator-details--button"
                onClick={() => setSelectedInspector({ kind: "operator", entity: buildWorkflowDefinitionEntity(workflow) })}
              >
                <div className="cockpit-value">blocked {workflow.name}</div>
                <div className="cockpit-operator-note">
                  {workflow.missing_tools?.length ? `tools ${workflow.missing_tools.join(", ")}` : ""}
                  {workflow.missing_tools?.length && workflow.missing_skills?.length ? " · " : ""}
                  {workflow.missing_skills?.length ? `skills ${workflow.missing_skills.join(", ")}` : ""}
                </div>
              </button>
              <div className="cockpit-operator-actions">
                {workflow.recommended_actions?.length ? (
                  <button
                    type="button"
                    className="cockpit-operator-button"
                    onClick={() => void runCapabilityActions(readActionList(workflow.recommended_actions), workflow.name)}
                  >
                    repair
                  </button>
                ) : null}
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={() => openExtensionStudio(
                    studioEntries.find((entry) => entry.id === `workflow:${workflow.name}`) ?? null,
                  )}
                >
                  studio
                </button>
                <button
                  type="button"
                  className="cockpit-operator-button"
                  onClick={async () => {
                    try {
                      const preflight = await preflightCapability("workflow", workflow.name);
                      if (!preflight.ready) {
                        const bootstrap = await bootstrapCapability("workflow", workflow.name, workflow.name, preflight);
                        if (bootstrap.ready && bootstrap.command) {
                          queueComposerDraft(bootstrap.command);
                        }
                        return;
                      }
                      queueComposerDraft(preflight.command ?? buildWorkflowDraft(workflow));
                    } catch {
                      queueComposerDraft(buildWorkflowDraft(workflow));
                    }
                  }}
                >
                  draft
                </button>
              </div>
            </div>
          ))}
          {workflows.length === 0 && (
            <div className="cockpit-empty">No workflows available.</div>
          )}
        </div>
        <div className="cockpit-feedback-row">
          <button
            className="cockpit-feedback-button"
            onClick={() => setSettingsPanelOpen(true)}
          >
            Open Settings
          </button>
          <button
            className="cockpit-feedback-button"
            onClick={() => setPaletteOpen(true)}
          >
            Capability Palette
          </button>
        </div>
        {workflows.length === 0 && skills.length === 0 && mcpServers.length === 0 && tools.length === 0 && (
          <div className="cockpit-empty">Operator surface unavailable.</div>
        )}
      </div>
    </section>
  );
});

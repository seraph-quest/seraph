import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";

import { API_URL } from "../config/constants";
import { apiFetch } from "../lib/api";
import {
  lifecycleRuntimeOrUnavailable,
  normalizeGuardianRuntime,
  normalizeRuntimeDomains,
  type GuardianRuntimeStatus,
  type LifecycleRuntimeStatus,
  type RuntimeDomainStatus,
} from "../lib/cordisRuntime";
import { PENDING_APPROVALS_PAGE } from "../components/cockpit/cockpitConstants";
import { normalizeExtensionPackagesPayload } from "../components/cockpit/extensionStudioModel";
import {
  loadStoredRuntimeReceipt,
  normalizeBrowserJournal,
  normalizeBrowserProviders,
  normalizeBrowserSessions,
  normalizePendingApprovals,
  strictReasonOf,
} from "../components/cockpit/cockpitViewHelpers";
import { normalizeRuntimeStatus, storeRuntimeReceipt } from "../components/cockpit/cockpitViewShared";
import type {
  ApprovalMode,
  BrowserProviderControlInfo,
  BrowserSessionControlInfo,
  BrowserSessionJournalEntry,
  CapabilityOverview,
  CapabilityPackReadback,
  CapabilityRecommendation,
  CatalogItemInfo,
  CockpitFetchResult,
  CockpitRefreshRequest,
  DeepPaneKey,
  DeepPaneLoadState,
  ExtensionPackageInfo,
  MarketplaceFlowInfo,
  McpPolicyMode,
  McpServerInfo,
  ObserverState,
  OperatorAuthState,
  PendingApproval,
  RuntimeReceipt,
  RunbookInfo,
  SkillInfo,
  StarterPackInfo,
  ToolInfo,
  ToolPolicyMode,
} from "../components/cockpit/cockpitViewTypes";
import type { CockpitAuditEvent } from "../components/cockpit/inspector";
import type { ApprovalLoadState } from "../components/cockpit/cockpitAuthority";
import type { WorkflowInfo } from "../components/settings/workflowDraft";

export interface CockpitDataInputs {
  sessionId: string | null;
}

export interface CockpitData {
  runtimeReceipt: RuntimeReceipt | null;
  setRuntimeReceipt: Dispatch<SetStateAction<RuntimeReceipt | null>>;
  runtimeOwners: {
    guardian: GuardianRuntimeStatus | null;
    domains: RuntimeDomainStatus[];
    lifecycle: LifecycleRuntimeStatus[];
  };
  setRuntimeOwners: Dispatch<SetStateAction<{
    guardian: GuardianRuntimeStatus | null;
    domains: RuntimeDomainStatus[];
    lifecycle: LifecycleRuntimeStatus[];
  }>>;
  observerState: ObserverState | null;
  setObserverState: Dispatch<SetStateAction<ObserverState | null>>;
  auditEvents: CockpitAuditEvent[];
  setAuditEvents: Dispatch<SetStateAction<CockpitAuditEvent[]>>;
  pendingApprovals: PendingApproval[];
  setPendingApprovals: Dispatch<SetStateAction<PendingApproval[]>>;
  approvalLoadState: ApprovalLoadState;
  setApprovalLoadState: Dispatch<SetStateAction<ApprovalLoadState>>;
  operatorAuth: OperatorAuthState;
  setOperatorAuth: Dispatch<SetStateAction<OperatorAuthState>>;
  workflows: WorkflowInfo[];
  setWorkflows: Dispatch<SetStateAction<WorkflowInfo[]>>;
  skills: SkillInfo[];
  setSkills: Dispatch<SetStateAction<SkillInfo[]>>;
  mcpServers: McpServerInfo[];
  setMcpServers: Dispatch<SetStateAction<McpServerInfo[]>>;
  tools: ToolInfo[];
  setTools: Dispatch<SetStateAction<ToolInfo[]>>;
  starterPacks: StarterPackInfo[];
  setStarterPacks: Dispatch<SetStateAction<StarterPackInfo[]>>;
  catalogItems: CatalogItemInfo[];
  setCatalogItems: Dispatch<SetStateAction<CatalogItemInfo[]>>;
  capabilityRecommendations: CapabilityRecommendation[];
  setCapabilityRecommendations: Dispatch<SetStateAction<CapabilityRecommendation[]>>;
  runbooks: RunbookInfo[];
  setRunbooks: Dispatch<SetStateAction<RunbookInfo[]>>;
  marketplaceFlows: MarketplaceFlowInfo[];
  setMarketplaceFlows: Dispatch<SetStateAction<MarketplaceFlowInfo[]>>;
  extensionPackages: ExtensionPackageInfo[];
  setExtensionPackages: Dispatch<SetStateAction<ExtensionPackageInfo[]>>;
  capabilityPackReadback: CapabilityPackReadback | null;
  setCapabilityPackReadback: Dispatch<SetStateAction<CapabilityPackReadback | null>>;
  capabilityPackReadbackError: string | null;
  setCapabilityPackReadbackError: Dispatch<SetStateAction<string | null>>;
  toolPolicyMode: ToolPolicyMode | "unknown";
  setToolPolicyMode: Dispatch<SetStateAction<ToolPolicyMode | "unknown">>;
  mcpPolicyMode: McpPolicyMode | "unknown";
  setMcpPolicyMode: Dispatch<SetStateAction<McpPolicyMode | "unknown">>;
  approvalMode: ApprovalMode | "unknown";
  setApprovalMode: Dispatch<SetStateAction<ApprovalMode | "unknown">>;
  strictModesReason: string | null;
  setStrictModesReason: Dispatch<SetStateAction<string | null>>;
  browserProviders: BrowserProviderControlInfo[];
  setBrowserProviders: Dispatch<SetStateAction<BrowserProviderControlInfo[]>>;
  browserSessions: BrowserSessionControlInfo[];
  setBrowserSessions: Dispatch<SetStateAction<BrowserSessionControlInfo[]>>;
  browserJournal: BrowserSessionJournalEntry[];
  setBrowserJournal: Dispatch<SetStateAction<BrowserSessionJournalEntry[]>>;
  deepPaneLoadState: Record<DeepPaneKey, DeepPaneLoadState>;
  setDeepPaneLoadState: Dispatch<SetStateAction<Record<DeepPaneKey, DeepPaneLoadState>>>;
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
  beginShellDataRead: () => number;
  claimShellDataWrite: (generation: number) => boolean;
  refreshCockpitNow: (isCancelled?: () => boolean) => Promise<void>;
  refreshCockpit: (isCancelled?: () => boolean) => Promise<void>;
  cockpitMountedRef: { current: boolean };
}

export function useCockpitData({ sessionId }: CockpitDataInputs): CockpitData {

  const [runtimeReceipt, setRuntimeReceipt] = useState<RuntimeReceipt | null>(() => loadStoredRuntimeReceipt());
  const [runtimeOwners, setRuntimeOwners] = useState<{ guardian: GuardianRuntimeStatus | null; domains: RuntimeDomainStatus[];
    lifecycle: LifecycleRuntimeStatus[] }>({ guardian: null, domains: [], lifecycle: [] });
  const [observerState, setObserverState] = useState<ObserverState | null>(null);
  const [auditEvents, setAuditEvents] = useState<CockpitAuditEvent[]>([]);
  const [pendingApprovals, setPendingApprovals] = useState<PendingApproval[]>([]);
  const [approvalLoadState, setApprovalLoadState] = useState<ApprovalLoadState>("loading");

  const [operatorAuth, setOperatorAuth] = useState<OperatorAuthState>({
    status: "loading",
    principalId: null,
    sessionId: null,
    expiresAt: null,
  });

  const [workflows, setWorkflows] = useState<WorkflowInfo[]>([]);
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const [mcpServers, setMcpServers] = useState<McpServerInfo[]>([]);
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [starterPacks, setStarterPacks] = useState<StarterPackInfo[]>([]);
  const [catalogItems, setCatalogItems] = useState<CatalogItemInfo[]>([]);
  const [capabilityRecommendations, setCapabilityRecommendations] = useState<CapabilityRecommendation[]>([]);
  const [runbooks, setRunbooks] = useState<RunbookInfo[]>([]);
  const [marketplaceFlows, setMarketplaceFlows] = useState<MarketplaceFlowInfo[]>([]);
  const [extensionPackages, setExtensionPackages] = useState<ExtensionPackageInfo[]>([]);
  const [capabilityPackReadback, setCapabilityPackReadback] = useState<CapabilityPackReadback | null>(null);
  const [capabilityPackReadbackError, setCapabilityPackReadbackError] = useState<string | null>(null);

  const [browserProviders, setBrowserProviders] = useState<BrowserProviderControlInfo[]>([]);
  const [browserSessions, setBrowserSessions] = useState<BrowserSessionControlInfo[]>([]);
  const [browserJournal, setBrowserJournal] = useState<BrowserSessionJournalEntry[]>([]);

  const cockpitRefreshInFlightRef = useRef(false);
  const cockpitRefreshCurrentRef = useRef<CockpitRefreshRequest | null>(null);
  const cockpitRefreshPendingRef = useRef<CockpitRefreshRequest | null>(null);
  const cockpitMountedRef = useRef(false);


  const [toolPolicyMode, setToolPolicyMode] = useState<ToolPolicyMode | "unknown">("unknown");
  const [mcpPolicyMode, setMcpPolicyMode] = useState<McpPolicyMode | "unknown">("unknown");
  const [approvalMode, setApprovalMode] = useState<ApprovalMode | "unknown">("unknown");
  const [strictModesReason, setStrictModesReason] = useState<string | null>(null);

  const [deepPaneLoadState, setDeepPaneLoadState] = useState<Record<DeepPaneKey, DeepPaneLoadState>>({
    presence: "idle",
    activity: "idle",
    workflows: "idle",
    control_plane: "idle",
    workflow_orchestration: "idle",
    background: "idle",
    m5: "idle",
    m6: "idle",
    m7: "idle",
    guardian_memory: "idle",
    benchmark: "idle",
    m8: "idle",
  });

  const fetchCockpitJson = useCallback(async (
    url: string,
    timeoutMs = 5000,
    isCancelled: () => boolean = () => false,
  ): Promise<CockpitFetchResult> => {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await apiFetch(url, { signal: controller.signal });
      if (isCancelled() || !response.ok) {
        return { ok: false, payload: null, status: response.status };
      }
      const payload = await response.json().catch(() => null);
      if (isCancelled()) {
        return { ok: false, payload: null };
      }
      return { ok: true, payload, status: response.status };
    } catch {
      return { ok: false, payload: null, status: 0 };
    } finally {
      window.clearTimeout(timeout);
    }
  }, []);

  const fetchCockpitBatch = useCallback(async (
    requests: Array<() => Promise<CockpitFetchResult>>,
    isCancelled: () => boolean = () => false,
    concurrency = 4,
  ): Promise<CockpitFetchResult[]> => {
    const results: CockpitFetchResult[] = new Array(requests.length);
    let nextIndex = 0;
    const workers = Array.from({ length: Math.min(concurrency, requests.length) }, async () => {
      while (!isCancelled()) {
        const index = nextIndex;
        nextIndex += 1;
        if (index >= requests.length) return;
        results[index] = await requests[index]();
      }
    });
    await Promise.all(workers);
    return results.map((result) => result ?? { ok: false, payload: null });
  }, []);

  const updateDeepPaneState = useCallback((pane: DeepPaneKey, state: DeepPaneLoadState) => {
    setDeepPaneLoadState((current) => ({ ...current, [pane]: state }));
  }, []);

  const markDeepPaneLoaded = useCallback((pane: DeepPaneKey, ok: boolean) => {
    updateDeepPaneState(pane, ok ? "loaded" : "stale");
  }, [updateDeepPaneState]);

  // both the bounded shell refresh and the full cockpit refresh. Each read
  // takes a generation; an older response never overwrites newer state (#1172).
  const shellDataGenerationRef = useRef({ next: 0, applied: 0 });
  const beginShellDataRead = useCallback(() => {
    shellDataGenerationRef.current.next += 1;
    return shellDataGenerationRef.current.next;
  }, []);
  const claimShellDataWrite = useCallback((generation: number) => {
    if (generation < shellDataGenerationRef.current.applied) return false;
    shellDataGenerationRef.current.applied = generation;
    return true;
  }, []);

  const refreshCockpitNow = useCallback(async (isCancelled: () => boolean = () => false) => {
    const shellGeneration = beginShellDataRead();
    const [
      authResult,
      runtimeStatusResult,
      observerResult,
      auditResult,
      approvalsResult,
      capabilitiesResult,
      extensionsResult,
      browserProvidersResult,
      browserSessionsResult,
      toolModeResult,
      mcpModeResult,
      approvalModeResult,
    ] = await fetchCockpitBatch([
      () => fetchCockpitJson(`${API_URL}/api/auth/session`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/runtime/status`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/observer/state`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/audit/events?limit=12`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/approvals/pending?limit=${PENDING_APPROVALS_PAGE}`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/capabilities/overview`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/extensions`, 5000, isCancelled),
      () => sessionId
        ? fetchCockpitJson(`${API_URL}/api/browser/providers?owner_session_id=${encodeURIComponent(sessionId)}`, 5000, isCancelled)
        : Promise.resolve({ ok: false, payload: null }),
      () => sessionId
        ? fetchCockpitJson(`${API_URL}/api/operator/browser-computer-use-control?owner_session_id=${encodeURIComponent(sessionId)}`, 5000, isCancelled)
        : Promise.resolve({ ok: true, payload: { sessions: [] } }),
      () => fetchCockpitJson(`${API_URL}/api/settings/tool-policy-mode`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/settings/mcp-policy-mode`, 5000, isCancelled),
      () => fetchCockpitJson(`${API_URL}/api/settings/approval-mode`, 5000, isCancelled),
    ], isCancelled);

    if (isCancelled()) return;
    const ownsShellData = claimShellDataWrite(shellGeneration);
    const authPayload = authResult.ok && authResult.payload && typeof authResult.payload === "object"
      ? authResult.payload as {
        authenticated?: unknown;
        principal_id?: unknown;
        session_id?: unknown;
        absolute_expires_at?: unknown;
        idle_expires_at?: unknown;
      }
      : null;
    if (
      authPayload?.authenticated === true
      && typeof authPayload.principal_id === "string"
      && authPayload.principal_id.trim()
      && typeof authPayload.session_id === "string"
      && authPayload.session_id.trim()
    ) {
      setOperatorAuth({
        status: "authenticated",
        principalId: authPayload.principal_id.trim(),
        sessionId: authPayload.session_id.trim(),
        expiresAt: typeof authPayload.absolute_expires_at === "string"
          ? authPayload.absolute_expires_at
          : typeof authPayload.idle_expires_at === "string" ? authPayload.idle_expires_at : null,
      });
    } else if (authResult.status === 401 || authResult.status === 403) {
      setOperatorAuth({ status: "unauthorized", principalId: null, sessionId: null, expiresAt: null });
    } else {
      setOperatorAuth({ status: "degraded", principalId: null, sessionId: null, expiresAt: null });
    }
    const runtimeStatusPayload = runtimeStatusResult.ok
      ? normalizeRuntimeStatus(runtimeStatusResult.payload)
      : null;
    if (runtimeStatusResult.ok && runtimeStatusResult.payload && typeof runtimeStatusResult.payload === "object") {
      const raw = runtimeStatusResult.payload as { guardian_runtime?: unknown; runtime_domains?: unknown;
        scheduler_runtime?: unknown; dispatch_runtime?: unknown };
      setRuntimeOwners({ guardian: normalizeGuardianRuntime(raw.guardian_runtime ?? null),
        domains: normalizeRuntimeDomains(raw.runtime_domains ?? null),
        lifecycle: [lifecycleRuntimeOrUnavailable(raw.scheduler_runtime, "seraph.scheduler.v1"),
          lifecycleRuntimeOrUnavailable(raw.dispatch_runtime, "seraph.dispatch.v1")] });
    }
    if (ownsShellData && runtimeStatusPayload) {
      storeRuntimeReceipt(runtimeStatusPayload);
      setRuntimeReceipt({ status: runtimeStatusPayload, source: "runtime_status" });
    } else if (ownsShellData) {
      setRuntimeReceipt((current) => (current ? { ...current, source: "retained" } : null));
    }
    if (ownsShellData && observerResult.ok) {
      setObserverState((observerResult.payload as ObserverState | null) ?? {});
    }
    if (auditResult.ok) {
      setAuditEvents(Array.isArray(auditResult.payload) ? auditResult.payload : []);
    }
    if (ownsShellData && approvalsResult.ok && Array.isArray(approvalsResult.payload)) {
      setPendingApprovals(normalizePendingApprovals(approvalsResult.payload));
      setApprovalLoadState("ready");
    } else if (ownsShellData) {
      // A failed approval read must not leave stale effect buttons actionable.
      setPendingApprovals([]);
      setApprovalLoadState("stale");
    }
    if (capabilitiesResult.ok && capabilitiesResult.payload) {
      const capabilityPayload = capabilitiesResult.payload as CapabilityOverview;
      setWorkflows(Array.isArray(capabilityPayload.workflows) ? capabilityPayload.workflows : []);
      setSkills(Array.isArray(capabilityPayload.skills) ? capabilityPayload.skills : []);
      setMcpServers(Array.isArray(capabilityPayload.mcp_servers) ? capabilityPayload.mcp_servers : []);
      setTools(Array.isArray(capabilityPayload.native_tools) ? capabilityPayload.native_tools : []);
      setStarterPacks(Array.isArray(capabilityPayload.starter_packs) ? capabilityPayload.starter_packs : []);
      setCatalogItems(Array.isArray(capabilityPayload.catalog_items) ? capabilityPayload.catalog_items : []);
      setCapabilityRecommendations(
        Array.isArray(capabilityPayload.recommendations) ? capabilityPayload.recommendations : [],
      );
      setRunbooks(Array.isArray(capabilityPayload.runbooks) ? capabilityPayload.runbooks : []);
      setMarketplaceFlows(
        Array.isArray(capabilityPayload.marketplace_flows) ? capabilityPayload.marketplace_flows : [],
      );
    }
    if (extensionsResult.ok) {
      const normalizedExtensions = normalizeExtensionPackagesPayload(extensionsResult.payload);
      setExtensionPackages(normalizedExtensions);
      const capabilityPack = normalizedExtensions.find((item) => item.kind === "capability-pack");
      if (capabilityPack?.id) {
        const readbackResult = await fetchCockpitJson(
          `${API_URL}/api/capability-packs/${encodeURIComponent(capabilityPack.id)}`,
          5000,
          isCancelled,
        );
        if (!isCancelled() && readbackResult.ok && readbackResult.payload && typeof readbackResult.payload === "object") {
          setCapabilityPackReadback(readbackResult.payload as CapabilityPackReadback);
          setCapabilityPackReadbackError(null);
        } else if (!isCancelled()) {
          setCapabilityPackReadbackError("Capability-pack lifecycle readback is unavailable; recovery state is unverified.");
        }
      } else {
        setCapabilityPackReadback(null);
        setCapabilityPackReadbackError(null);
      }
    } else {
      // Keep the last-known package/readback controls visible while metadata
      // is temporarily unavailable; recovery actions must remain reviewable.
      setCapabilityPackReadbackError("Capability-pack metadata is unavailable; showing the last known lifecycle state.");
    }
    setBrowserProviders(normalizeBrowserProviders(browserProvidersResult.payload));
    setBrowserSessions(normalizeBrowserSessions(browserSessionsResult.payload));
    setBrowserJournal(normalizeBrowserJournal(browserSessionsResult.payload));
    if (ownsShellData && toolModeResult.ok && toolModeResult.payload && typeof toolModeResult.payload === "object") {
      setToolPolicyMode(((toolModeResult.payload as { mode?: string }).mode ?? "unknown") as ToolPolicyMode | "unknown");
    }
    if (ownsShellData && mcpModeResult.ok && mcpModeResult.payload && typeof mcpModeResult.payload === "object") {
      setMcpPolicyMode(((mcpModeResult.payload as { mode?: string }).mode ?? "unknown") as McpPolicyMode | "unknown");
    }
    if (ownsShellData && approvalModeResult.ok && approvalModeResult.payload && typeof approvalModeResult.payload === "object") {
      setApprovalMode(((approvalModeResult.payload as { mode?: string }).mode ?? "unknown") as ApprovalMode | "unknown");
    }
    if (ownsShellData) setStrictModesReason((current) => strictReasonOf(current, [toolModeResult, mcpModeResult, approvalModeResult]));
  }, [beginShellDataRead, claimShellDataWrite, fetchCockpitBatch, fetchCockpitJson, sessionId]);

  // Keep one metadata batch in flight while coalescing the latest request
  // raised by a navigation/effect transition. A cancelled effect never
  // starts a stale follow-up, but a live successor gets its own refresh as
  // soon as the current batch releases the gate.
  const refreshCockpit = useCallback((isCancelled: () => boolean = () => false): Promise<void> => {
    if (isCancelled()) return Promise.resolve();
    const createRequest = (): CockpitRefreshRequest => {
      let resolveRequest: () => void = () => {};
      const promise = new Promise<void>((resolve) => {
        resolveRequest = resolve;
      });
      return { isCancelled, promise, resolve: resolveRequest };
    };
    const run = (next: CockpitRefreshRequest) => {
      if (next.isCancelled()) {
        next.resolve();
        return;
      }
      cockpitRefreshInFlightRef.current = true;
      cockpitRefreshCurrentRef.current = next;
      void refreshCockpitNow(next.isCancelled)
        .catch(() => undefined)
        .finally(() => {
          next.resolve();
          if (cockpitRefreshCurrentRef.current === next) {
            cockpitRefreshCurrentRef.current = null;
          }
          cockpitRefreshInFlightRef.current = false;
          const pending = cockpitRefreshPendingRef.current;
          // Clear before invoking the successor so a successor-triggered
          // request replaces this slot instead of recursively reusing it.
          cockpitRefreshPendingRef.current = null;
          if (pending && !pending.isCancelled()) run(pending);
          else pending?.resolve();
        });
    };

    if (cockpitRefreshInFlightRef.current) {
      const current = cockpitRefreshCurrentRef.current;
      if (current && !current.isCancelled()) return current.promise;
      const pending = cockpitRefreshPendingRef.current;
      if (pending) {
        // Keep one bounded pending promise while allowing the newest live
        // effect to own cancellation for the successor batch.
        pending.isCancelled = isCancelled;
        return pending.promise;
      }
      const request = createRequest();
      cockpitRefreshPendingRef.current = request;
      return request.promise;
    }

    const request = createRequest();
    run(request);
    return request.promise;
  }, [refreshCockpitNow]);

  return {
    fetchCockpitJson,
    fetchCockpitBatch,
    runtimeReceipt,
    setRuntimeReceipt,
    runtimeOwners,
    setRuntimeOwners,
    observerState,
    setObserverState,
    auditEvents,
    setAuditEvents,
    pendingApprovals,
    setPendingApprovals,
    approvalLoadState,
    setApprovalLoadState,
    operatorAuth,
    setOperatorAuth,
    workflows,
    setWorkflows,
    skills,
    setSkills,
    mcpServers,
    setMcpServers,
    tools,
    setTools,
    starterPacks,
    setStarterPacks,
    catalogItems,
    setCatalogItems,
    capabilityRecommendations,
    setCapabilityRecommendations,
    runbooks,
    setRunbooks,
    marketplaceFlows,
    setMarketplaceFlows,
    extensionPackages,
    setExtensionPackages,
    capabilityPackReadback,
    setCapabilityPackReadback,
    capabilityPackReadbackError,
    setCapabilityPackReadbackError,
    toolPolicyMode,
    setToolPolicyMode,
    mcpPolicyMode,
    setMcpPolicyMode,
    approvalMode,
    setApprovalMode,
    strictModesReason,
    setStrictModesReason,
    browserProviders,
    setBrowserProviders,
    browserSessions,
    setBrowserSessions,
    browserJournal,
    setBrowserJournal,
    deepPaneLoadState,
    setDeepPaneLoadState,
    updateDeepPaneState,
    markDeepPaneLoaded,
    beginShellDataRead,
    claimShellDataWrite,
    refreshCockpitNow,
    refreshCockpit,
    cockpitMountedRef,
  };
}

/**
 * Marks the cockpit mounted. CockpitView calls it right after its attention navigation hook,
 * where this effect ran before the data moved into useCockpitData, so the effect order is
 * unchanged (#1529).
 */
export function useCockpitMountedEffect(cockpitMountedRef: { current: boolean }) {
  useEffect(() => {
    // StrictMode runs effect cleanup/setup during its development probe. Reset
    // the flag in setup so a probe cleanup cannot suppress the real mount.
    cockpitMountedRef.current = true;
    return () => {
      cockpitMountedRef.current = false;
    };
  }, []);
}

import { useCallback, useEffect, useRef } from "react";
import { API_URL } from "../../../config/constants";
import type { CockpitData } from "../../../hooks/useCockpitData";
import {
  lifecycleRuntimeOrUnavailable,
  normalizeGuardianRuntime,
  normalizeRuntimeDomains,
} from "../../../lib/cordisRuntime";
import { type CockpitSection, useCockpitLayoutStore } from "../../../stores/cockpitLayoutStore";
import { PENDING_APPROVALS_PAGE } from "../cockpitConstants";
import { normalizePendingApprovals, strictReasonOf } from "../cockpitViewHelpers";
import { normalizeRuntimeStatus, storeRuntimeReceipt } from "../cockpitViewShared";
import type {
  ApprovalMode,
  CockpitFetchResult,
  McpPolicyMode,
  ObserverState,
  ToolPolicyMode,
} from "../cockpitViewTypes";
import type { CockpitContinuity } from "./useCockpitContinuity";

export interface CockpitSectionRefreshInputs {
  cockpitData: CockpitData;
  activeSection: CockpitSection;
  advancedWorkspaceOpen: boolean;
  libraryCapabilitiesOpen: boolean;
  loadPresenceContinuity: CockpitContinuity["loadPresenceContinuity"];
}

/**
 * The shell-status poll and the per-section refresh effects. CockpitView calls this where the
 * effects used to sit, so they run in the same order as before. Moved verbatim from CockpitView (#1529).
 */
export function useCockpitSectionRefresh({
  cockpitData, activeSection, advancedWorkspaceOpen, libraryCapabilitiesOpen, loadPresenceContinuity,
}: CockpitSectionRefreshInputs) {
  // Shell status (#1172): the header, status popover and attention summary are
  // visible in every section, so their sources refresh in every section. The
  // full cockpit batch below still owns Work/Connections/Windows; this bounded
  // batch only reads the runtime, observer, approval and policy endpoints the
  // shell displays, and never runs while the full batch is active.
  const refreshShellStatus = useCallback(async (isCancelled: () => boolean = () => false) => {
    const generation = cockpitData.beginShellDataRead();
    const [runtimeStatusResult, observerResult, approvalsResult, toolModeResult, mcpModeResult, approvalModeResult] = await cockpitData.fetchCockpitBatch([
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/runtime/status`, 5000, isCancelled),
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/observer/state`, 5000, isCancelled),
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/approvals/pending?limit=${PENDING_APPROVALS_PAGE}`, 5000, isCancelled),
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/settings/tool-policy-mode`, 5000, isCancelled),
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/settings/mcp-policy-mode`, 5000, isCancelled),
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/settings/approval-mode`, 5000, isCancelled),
    ], isCancelled, 3);
    if (isCancelled() || !cockpitData.claimShellDataWrite(generation)) return;
    const runtimeStatusPayload = runtimeStatusResult.ok ? normalizeRuntimeStatus(runtimeStatusResult.payload) : null;
    if (runtimeStatusResult.ok && runtimeStatusResult.payload && typeof runtimeStatusResult.payload === "object") {
      const raw = runtimeStatusResult.payload as { guardian_runtime?: unknown; runtime_domains?: unknown;
        scheduler_runtime?: unknown; dispatch_runtime?: unknown };
      cockpitData.setRuntimeOwners({ guardian: normalizeGuardianRuntime(raw.guardian_runtime ?? null),
        domains: normalizeRuntimeDomains(raw.runtime_domains ?? null),
        lifecycle: [lifecycleRuntimeOrUnavailable(raw.scheduler_runtime, "seraph.scheduler.v1"),
          lifecycleRuntimeOrUnavailable(raw.dispatch_runtime, "seraph.dispatch.v1")] });
    }
    if (runtimeStatusPayload) {
      storeRuntimeReceipt(runtimeStatusPayload);
      cockpitData.setRuntimeReceipt({ status: runtimeStatusPayload, source: "runtime_status" });
    } else {
      cockpitData.setRuntimeReceipt((current) => (current ? { ...current, source: "retained" } : null));
    }
    if (observerResult.ok) cockpitData.setObserverState((observerResult.payload as ObserverState | null) ?? {});
    if (approvalsResult.ok && Array.isArray(approvalsResult.payload)) {
      cockpitData.setPendingApprovals(normalizePendingApprovals(approvalsResult.payload));
      cockpitData.setApprovalLoadState("ready");
    } else {
      cockpitData.setPendingApprovals([]);
      cockpitData.setApprovalLoadState("stale");
    }
    const modeOf = (result: CockpitFetchResult) => (result.ok && result.payload && typeof result.payload === "object"
      ? (result.payload as { mode?: string }).mode ?? "unknown" : null);
    const toolMode = modeOf(toolModeResult);
    if (toolMode) cockpitData.setToolPolicyMode(toolMode as ToolPolicyMode | "unknown");
    const mcpMode = modeOf(mcpModeResult);
    if (mcpMode) cockpitData.setMcpPolicyMode(mcpMode as McpPolicyMode | "unknown");
    const approvalModeValue = modeOf(approvalModeResult);
    if (approvalModeValue) cockpitData.setApprovalMode(approvalModeValue as ApprovalMode | "unknown");
    cockpitData.setStrictModesReason((current) => strictReasonOf(current, [toolModeResult, mcpModeResult, approvalModeResult]));
  }, [cockpitData.beginShellDataRead, cockpitData.claimShellDataWrite, cockpitData.fetchCockpitBatch, cockpitData.fetchCockpitJson]);

  const fullCockpitRefreshActive = advancedWorkspaceOpen || activeSection === "work" || activeSection === "connections";
  useEffect(() => {
    if (fullCockpitRefreshActive) return;
    let disposed = false;
    const isCancelled = () => disposed || !cockpitData.cockpitMountedRef.current;
    void refreshShellStatus(isCancelled);
    const interval = window.setInterval(() => void refreshShellStatus(isCancelled), 30_000);
    return () => {
      disposed = true;
      window.clearInterval(interval);
    };
  }, [fullCockpitRefreshActive, refreshShellStatus]);

  // Desktop presence is part of the shell status; confirm it once per mount
  // (Connections and the status popover refresh it on demand).
  const presenceShellCheckRef = useRef(false);
  useEffect(() => {
    if (presenceShellCheckRef.current) return;
    presenceShellCheckRef.current = true;
    void loadPresenceContinuity(() => cockpitData.cockpitMountedRef.current);
  }, [loadPresenceContinuity]);

  useEffect(() => {
    if (!advancedWorkspaceOpen && activeSection !== "work" && activeSection !== "connections") return;
    let disposed = false;
    const effectWasAdvanced = advancedWorkspaceOpen;
    const isCancelled = () => {
      if (!cockpitData.cockpitMountedRef.current) return true;
      if (useCockpitLayoutStore.getState().activeSection !== activeSection) return true;
      // Opening Windows replaces the quiet section effect while keeping the
      // in-flight batch useful. Closing an already-open Windows workspace
      // should cancel its refresh because that surface is no longer visible.
      return disposed && effectWasAdvanced;
    };

    const refresh = () => {
      if (isCancelled()) return;
      void cockpitData.refreshCockpit(isCancelled);
    };

    void refresh();
    const interval = window.setInterval(() => {
      void refresh();
    }, 30_000);
    return () => {
      disposed = true;
      window.clearInterval(interval);
    };
  }, [activeSection, advancedWorkspaceOpen, cockpitData.refreshCockpit]);

  useEffect(() => {
    if (activeSection !== "connections") return;
    let cancelled = false;
    const isCurrent = () => (
      !cancelled
      && cockpitData.cockpitMountedRef.current
      && useCockpitLayoutStore.getState().activeSection === "connections"
    );
    void loadPresenceContinuity(isCurrent);
    return () => {
      cancelled = true;
    };
  }, [activeSection, loadPresenceContinuity]);

  useEffect(() => {
    if (activeSection !== "library" || !libraryCapabilitiesOpen) return;
    let cancelled = false;
    void cockpitData.refreshCockpit(() => cancelled);
    return () => {
      cancelled = true;
    };
  }, [activeSection, libraryCapabilitiesOpen, cockpitData.refreshCockpit]);

  useEffect(() => {
    if (activeSection !== "inbox" && activeSection !== "library" && activeSection !== "work" && activeSection !== "connections") return;
    let cancelled = false;
    void cockpitData.fetchCockpitJson(`${API_URL}/api/auth/session`, 5000, () => cancelled).then((result) => {
      if (cancelled) return;
      const payload = result.ok && result.payload && typeof result.payload === "object"
        ? result.payload as { authenticated?: unknown; principal_id?: unknown; session_id?: unknown; absolute_expires_at?: unknown; idle_expires_at?: unknown }
        : null;
      if (
        payload?.authenticated === true
        && typeof payload.principal_id === "string"
        && payload.principal_id.trim()
        && typeof payload.session_id === "string"
        && payload.session_id.trim()
      ) {
        cockpitData.setOperatorAuth({
          status: "authenticated",
          principalId: payload.principal_id.trim(),
          sessionId: payload.session_id.trim(),
          expiresAt: typeof payload.absolute_expires_at === "string"
            ? payload.absolute_expires_at
            : typeof payload.idle_expires_at === "string" ? payload.idle_expires_at : null,
        });
      } else if (result.status === 401 || result.status === 403) {
        cockpitData.setOperatorAuth({ status: "unauthorized", principalId: null, sessionId: null, expiresAt: null });
      } else {
        cockpitData.setOperatorAuth({ status: "degraded", principalId: null, sessionId: null, expiresAt: null });
      }
    });
    return () => {
      cancelled = true;
    };
  }, [activeSection, cockpitData.fetchCockpitJson]);

  return { refreshShellStatus, fullCockpitRefreshActive };
}

export type CockpitSectionRefresh = ReturnType<typeof useCockpitSectionRefresh>;

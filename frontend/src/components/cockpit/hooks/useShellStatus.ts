import { useCallback, useMemo } from "react";
import { SERAPH_BUILD_ID } from "../../../config/release";
import type { CockpitData } from "../../../hooks/useCockpitData";
import {
  chatFabricRouteDegraded,
  deriveChatRuntimeIdentity,
  deriveConnectionItem,
  deriveContextItem,
  deriveDesktopItem,
  deriveInterruptionItem,
  derivePolicyItem,
  deriveVersionItem,
  type ShellStatusAction,
  type ShellStatusItem,
  summarizeShellStatus,
} from "../../../lib/cockpitShellStatus";
import { openSettingsSection } from "../../../lib/settingsNavigation";
import { type CockpitSection, useCockpitLayoutStore } from "../../../stores/cockpitLayoutStore";
import type { AgentVisualState, AmbientState, ChatMessage, ConnectionStatus } from "../../../types";
import { deriveSeraphPresenceMetadataState, deriveSeraphPresenceState } from "../seraphPresence";
import type { CockpitContinuity } from "./useCockpitContinuity";
import type { CockpitSectionRefresh } from "./useCockpitSectionRefresh";

export interface ShellStatusInputs {
  cockpitData: CockpitData;
  connectionStatus: ConnectionStatus;
  continuity: CockpitContinuity;
  agentVisual: AgentVisualState;
  isAgentBusy: boolean;
  ambientState: AmbientState;
  recentTrace: ChatMessage[];
  latestResponse: ChatMessage | null;
  operatorStatus: string | null;
  activeSection: CockpitSection;
  advancedWorkspaceOpen: boolean;
  sectionRefresh: CockpitSectionRefresh;
}

/**
 * The runtime route, Seraph presence and the shell status summary shown in the header and
 * its popover. Moved verbatim from CockpitView (#1529).
 */
export function useShellStatus({
  cockpitData, connectionStatus, agentVisual, isAgentBusy, ambientState, recentTrace, latestResponse,
  operatorStatus, activeSection, advancedWorkspaceOpen,
  continuity: {
    daemonPresence, desktopNotifications, queuedInsights, queuedBundleCount, recentInterventions,
    desktopRouteStatuses, continuityImportedReach, continuitySourceAdapters, continuityPresenceSurfaces,
    continuitySummary, continuityHasConfirmedPayload, continuityThreads, loadPresenceContinuity,
  },
  sectionRefresh: { fullCockpitRefreshActive, refreshShellStatus },
}: ShellStatusInputs) {
  const runtimeStatus = cockpitData.runtimeReceipt?.status ?? null;
  const runtimeAvailable = cockpitData.runtimeReceipt !== null;
  const effectiveConnectionStatus: ConnectionStatus = connectionStatus === "connected"
    ? "connected"
    : connectionStatus === "connecting" || connectionStatus === "error"
      ? "disconnected"
      : connectionStatus;
  const runtimeRouteLabel = runtimeStatus?.effective_runtime?.route_label
    || runtimeStatus?.effective_runtime?.provider_label
    || runtimeStatus?.provider
    || "unknown";
  const interactiveFabricRoute = runtimeStatus?.model_fabric?.runtime_paths.chat_agent
    ?? runtimeStatus?.model_fabric?.workloads.interactive;
  const actualFabricRoute = interactiveFabricRoute?.succeeded;
  const attemptedFabricRoute = interactiveFabricRoute?.attempted;
  const selectedFabricRoute = interactiveFabricRoute?.selected;
  // A route with no attempts reports persistence "unknown"; that is not a
  // degraded route (#1172). chatFabricRouteDegraded needs attempt evidence.
  const runtimeDegraded = runtimeStatus?.model_fabric?.status === "degraded"
    || chatFabricRouteDegraded(interactiveFabricRoute);
  const runtimeReadinessStatus = runtimeStatus?.effective_runtime?.inference_readiness?.status;
  const runtimeBlocked = runtimeStatus?.effective_runtime?.inference_ready === false
    || runtimeReadinessStatus === "configuration_required";
  const runtimeReadinessDegraded = runtimeReadinessStatus === "degraded";
  // An empty effective model means no slot serves chat (#1189): fall through
  // to the backend's "not configured" label rather than showing nothing.
  const runtimeModelLabel = (
    actualFabricRoute?.model
    || attemptedFabricRoute?.model
    || selectedFabricRoute?.model
    || runtimeStatus?.effective_runtime?.model_label
    || runtimeStatus?.effective_runtime?.model
    || runtimeStatus?.model_label
    || runtimeStatus?.model
    || "unknown"
  )
    .replace(/^openrouter\//, "")
    .replace(/^anthropic\//, "")
    .replace(/[_/-]+/g, " ")
    .toUpperCase();
  const presenceMetadataState = deriveSeraphPresenceMetadataState(
    cockpitData.deepPaneLoadState.presence,
    continuityHasConfirmedPayload,
  );
  const presenceMetadataUnavailable = presenceMetadataState === "unavailable";
  const presenceMetadataStale = presenceMetadataState === "stale";
  // Connections, outside the floating Windows workspace (#1368 slice 7).
  const connectionsDocked = activeSection === "connections" && !advancedWorkspaceOpen;
  // The desktop row reuses the continuity read Connections already makes.
  const connectionsDesktop = {
    status: continuityHasConfirmedPayload ? daemonPresence : null,
    failed: cockpitData.deepPaneLoadState.presence === "stale",
  };
  const isConnectionsCurrent = () => (
    cockpitData.cockpitMountedRef.current && useCockpitLayoutStore.getState().activeSection === "connections"
  );
  const desktopShellMeta = presenceMetadataUnavailable
    ? "presence unknown · alerts unknown"
    : presenceMetadataStale
      ? `last confirmed · ${daemonPresence?.connected ? "linked" : "offline"} · ${desktopNotifications.length} alerts`
      : `${daemonPresence?.connected ? "linked" : "offline"} · ${desktopNotifications.length} alerts`;
  const desktopContinuitySummary = presenceMetadataUnavailable
    ? "presence unknown · bundle unknown · recent unknown"
    : presenceMetadataStale
      ? `presence last confirmed · ${daemonPresence?.connected ? "linked" : "offline"} · bundle last confirmed ${queuedInsights.length} · recent last confirmed ${recentInterventions.length}`
      : `presence ${daemonPresence?.connected ? "linked" : "offline"} · bundle ${queuedInsights.length} · recent ${recentInterventions.length}`;

  const seraphPresenceSnapshot = useMemo(
    () => ({
      connectionStatus: effectiveConnectionStatus,
      metadataState: presenceMetadataState,
      animationState: agentVisual.animationState,
      isAgentBusy,
      pendingApprovalCount: cockpitData.pendingApprovals.length,
      pendingNotificationCount: continuitySummary?.pending_notification_count ?? desktopNotifications.length,
      queuedInsightCount: continuitySummary?.queued_insight_count ?? queuedInsights.length,
      degradedRouteCount: continuitySummary?.degraded_route_count ?? desktopRouteStatuses.filter((route) => route.status !== "ready").length,
      degradedSourceAdapterCount: continuitySummary?.degraded_source_adapter_count ?? continuitySourceAdapters?.summary.degraded_adapter_count ?? 0,
      attentionImportedFamilyCount: continuitySummary?.attention_family_count ?? continuityImportedReach?.summary.attention_family_count ?? 0,
      attentionPresenceSurfaceCount: continuitySummary?.attention_presence_surface_count ?? continuityPresenceSurfaces?.summary.attention_surface_count ?? 0,
      actionableThreadCount: continuitySummary?.actionable_thread_count ?? continuityThreads.length,
      continuityHealth: continuitySummary?.continuity_health ?? null,
      recommendedFocus: continuitySummary?.recommended_focus ?? null,
      recentTraceRole: recentTrace[0]?.role ?? null,
      recentTraceTool: recentTrace.find((message) => message.toolUsed)?.toolUsed ?? null,
      latestResponseRole: latestResponse?.role ?? null,
      ambientState,
      dataQuality: cockpitData.observerState?.data_quality ?? null,
      dataQualityReason: cockpitData.observerState?.data_quality_reason ?? null,
      recentInterventionCount: recentInterventions.length,
      operatorStatus,
    }),
    [
      agentVisual.animationState,
      ambientState,
      effectiveConnectionStatus,
      continuityHasConfirmedPayload,
      presenceMetadataState,
      continuitySummary?.actionable_thread_count,
      continuitySummary?.attention_family_count,
      continuitySummary?.attention_presence_surface_count,
      continuitySummary?.continuity_health,
      continuitySummary?.degraded_route_count,
      continuitySummary?.degraded_source_adapter_count,
      continuitySummary?.pending_notification_count,
      continuitySummary?.queued_insight_count,
      continuitySummary?.recommended_focus,
      continuityImportedReach?.summary.attention_family_count,
      continuityPresenceSurfaces?.summary.attention_surface_count,
      continuitySourceAdapters?.summary.degraded_adapter_count,
      continuityThreads.length,
      desktopNotifications.length,
      desktopRouteStatuses,
      cockpitData.deepPaneLoadState.presence,
      isAgentBusy,
      latestResponse?.role,
      cockpitData.observerState?.data_quality,
      cockpitData.observerState?.data_quality_reason,
      operatorStatus,
      cockpitData.pendingApprovals.length,
      queuedInsights.length,
      recentInterventions.length,
      recentTrace,
    ],
  );
  // Shell status (#1172): one honest summary for the header and its popover.
  const chatRuntimeIdentity = useMemo(
    () => deriveChatRuntimeIdentity(runtimeStatus, cockpitData.runtimeReceipt?.source ?? null),
    [cockpitData.runtimeReceipt?.source, runtimeStatus],
  );
  const shellStatusItems = useMemo<ShellStatusItem[]>(() => {
    const chatItem: ShellStatusItem = {
      id: "chat_model",
      label: "Chat model",
      value: chatRuntimeIdentity.label,
      tone: chatRuntimeIdentity.tone,
      reason: chatRuntimeIdentity.reason
        ?? (chatRuntimeIdentity.lastReceipt ? `Last chat receipt: ${chatRuntimeIdentity.lastReceipt}.` : null),
      source: "/api/runtime/status · effective_runtime",
      action: chatRuntimeIdentity.tone === "ok"
        ? { kind: "settings", label: "Open Settings → Model", section: "model" }
        : chatRuntimeIdentity.tone === "unknown"
          ? { kind: "refresh", label: "Check again" }
          : { kind: "settings", label: "Open Settings → Model", section: "model" },
    };
    return [
      deriveConnectionItem(connectionStatus),
      chatItem,
      derivePolicyItem(cockpitData.toolPolicyMode, cockpitData.mcpPolicyMode, cockpitData.approvalMode, cockpitData.strictModesReason),
      deriveContextItem(cockpitData.observerState?.data_quality ?? null, cockpitData.observerState !== null, cockpitData.observerState?.data_quality_reason ?? null),
      deriveDesktopItem(daemonPresence, presenceMetadataState, cockpitData.deepPaneLoadState.presence === "stale"),
      deriveInterruptionItem(
        cockpitData.observerState?.attention_budget_remaining ?? null,
        cockpitData.observerState !== null,
        presenceMetadataState === "unavailable" ? null : queuedBundleCount,
      ),
      deriveVersionItem(SERAPH_BUILD_ID, runtimeStatus, cockpitData.runtimeReceipt?.source ?? null),
    ];
  }, [
    cockpitData.approvalMode,
    chatRuntimeIdentity,
    connectionStatus,
    daemonPresence,
    cockpitData.deepPaneLoadState.presence,
    cockpitData.mcpPolicyMode,
    cockpitData.observerState,
    presenceMetadataState,
    queuedBundleCount,
    cockpitData.runtimeReceipt?.source,
    runtimeStatus,
    cockpitData.strictModesReason,
    cockpitData.toolPolicyMode,
  ]);
  const shellStatusSummary = useMemo(() => summarizeShellStatus(shellStatusItems), [shellStatusItems]);
  const seraphActivity = useMemo(() => deriveSeraphPresenceState(seraphPresenceSnapshot), [seraphPresenceSnapshot]);

  const handleShellStatusAction = useCallback((action: ShellStatusAction) => {
    if (action.kind === "settings") openSettingsSection(action.section);
    else if (action.kind === "load-presence") void loadPresenceContinuity(() => cockpitData.cockpitMountedRef.current);
    else if (fullCockpitRefreshActive) void cockpitData.refreshCockpit();
    else void refreshShellStatus(() => !cockpitData.cockpitMountedRef.current);
  }, [fullCockpitRefreshActive, loadPresenceContinuity, cockpitData.refreshCockpit, refreshShellStatus]);

  return {
    runtimeStatus, runtimeAvailable, effectiveConnectionStatus, runtimeRouteLabel, actualFabricRoute,
    attemptedFabricRoute, selectedFabricRoute, runtimeDegraded, runtimeBlocked, runtimeReadinessDegraded,
    runtimeModelLabel, presenceMetadataUnavailable, presenceMetadataStale, connectionsDocked, connectionsDesktop,
    isConnectionsCurrent, desktopShellMeta, desktopContinuitySummary, seraphPresenceSnapshot, chatRuntimeIdentity,
    shellStatusItems, shellStatusSummary, seraphActivity, handleShellStatusAction,
  };
}

export type ShellStatus = ReturnType<typeof useShellStatus>;

import { useCallback, useState } from "react";
import { API_URL } from "../../../config/constants";
import type { CockpitData } from "../../../hooks/useCockpitData";
import { hasConfirmedContinuityPayload } from "../cockpitViewHelpers";
import type {
  DaemonPresenceState,
  GuardianContinuityIntervention,
  ObserverContinuityRecoveryAction,
  ObserverContinuitySnapshot,
  ObserverContinuitySummary,
  ObserverContinuityThread,
  ObserverImportedReachSnapshot,
  ObserverPresenceSurfaceSnapshot,
  ObserverReachRouteStatus,
  ObserverSourceAdapterSnapshot,
} from "../cockpitViewTypes";
import type { WorkflowRunRecord } from "../inspector";

export interface CockpitContinuityInputs {
  cockpitData: CockpitData;
  sessionId: string | null;
}

/** Desktop presence and continuity read from the observer. Moved verbatim from CockpitView (#1529). */
export function useCockpitContinuity({ cockpitData, sessionId }: CockpitContinuityInputs) {
  const [daemonPresence, setDaemonPresence] = useState<DaemonPresenceState | null>(null);
  const [desktopNotifications, setDesktopNotifications] = useState<ObserverContinuitySnapshot["notifications"]>([]);
  const [queuedInsights, setQueuedInsights] = useState<ObserverContinuitySnapshot["queued_insights"]>([]);
  const [queuedBundleCount, setQueuedBundleCount] = useState(0);
  const [recentInterventions, setRecentInterventions] = useState<GuardianContinuityIntervention[]>([]);
  const [desktopRouteStatuses, setDesktopRouteStatuses] = useState<ObserverReachRouteStatus[]>([]);
  const [continuityImportedReach, setContinuityImportedReach] = useState<ObserverImportedReachSnapshot | null>(null);
  const [continuitySourceAdapters, setContinuitySourceAdapters] = useState<ObserverSourceAdapterSnapshot | null>(null);
  const [continuityPresenceSurfaces, setContinuityPresenceSurfaces] = useState<ObserverPresenceSurfaceSnapshot | null>(null);
  const [continuitySummary, setContinuitySummary] = useState<ObserverContinuitySummary | null>(null);
  const [continuityHasConfirmedPayload, setContinuityHasConfirmedPayload] = useState(false);
  const [continuityThreads, setContinuityThreads] = useState<ObserverContinuityThread[]>([]);
  const [continuityRecoveryActions, setContinuityRecoveryActions] = useState<ObserverContinuityRecoveryAction[]>([]);

  const loadPresenceContinuity = useCallback(async (isCurrent: () => boolean = () => true) => {
    if (!isCurrent()) return;
    cockpitData.updateDeepPaneState("presence", "loading");
    const result = await cockpitData.fetchCockpitJson(`${API_URL}/api/observer/continuity`, 5000, () => !isCurrent());
    if (!isCurrent()) {
      // A hidden Connections refresh may be cancelled during section
      // hydration/navigation. Release its visible loading state so an
      // operator can explicitly retry from the current surface.
      cockpitData.updateDeepPaneState("presence", "idle");
      return;
    }
    if (result.ok && hasConfirmedContinuityPayload(result.payload)) {
      const continuityPayload = result.payload;
      setDaemonPresence(continuityPayload.daemon);
      setDesktopNotifications(continuityPayload.notifications ?? []);
      setQueuedInsights(continuityPayload.queued_insights);
      // Older observer receipts did not include the aggregate count. Preserve
      // the useful queued-item signal from the bounded page in that case.
      setQueuedBundleCount(continuityPayload.queued_insight_count);
      setRecentInterventions(continuityPayload.recent_interventions);
      setDesktopRouteStatuses(continuityPayload.reach?.route_statuses ?? []);
      setContinuityImportedReach(continuityPayload.imported_reach ?? null);
      setContinuitySourceAdapters(continuityPayload.source_adapters ?? null);
      setContinuityPresenceSurfaces(continuityPayload.presence_surfaces ?? null);
      setContinuitySummary(continuityPayload.summary ?? null);
      setContinuityThreads(continuityPayload.threads ?? []);
      setContinuityRecoveryActions(continuityPayload.recovery_actions ?? []);
      setContinuityHasConfirmedPayload(true);
      cockpitData.markDeepPaneLoaded("presence", true);
      return;
    }
    cockpitData.markDeepPaneLoaded("presence", false);
  }, [cockpitData.fetchCockpitJson, cockpitData.markDeepPaneLoaded, cockpitData.updateDeepPaneState]);

  function interventionsForWorkflow(workflow: WorkflowRunRecord): GuardianContinuityIntervention[] {
    if (!workflow.sessionId || workflow.sessionId !== sessionId) return [];
    return recentInterventions.filter((intervention) => intervention.session_id === workflow.sessionId);
  }

  return {
    daemonPresence, desktopNotifications, queuedInsights, queuedBundleCount, recentInterventions,
    desktopRouteStatuses, continuityImportedReach, continuitySourceAdapters, continuityPresenceSurfaces,
    continuitySummary, continuityHasConfirmedPayload, continuityThreads, continuityRecoveryActions,
    loadPresenceContinuity, interventionsForWorkflow,
  };
}

export type CockpitContinuity = ReturnType<typeof useCockpitContinuity>;

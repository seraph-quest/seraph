import { useState, useEffect, type ReactNode } from "react";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { AccountCard, settingsActionClass, useCardDetails, type SettingsTone } from "./settingsLayout";

interface DaemonStatusData {
  connected: boolean;
  daemon_alive?: boolean;
  last_post: number | null;
  active_window: string | null;
  has_screen_context: boolean;
  capture_mode?: string | null;
  daemon_state?: string | null;
  daemon_status_updated_at?: string | null;
  screen_analysis?: string | null;
  capture_ready?: boolean;
  last_error?: string | null;
  last_error_kind?: string | null;
  status_reason?: string | null;
  recovery_hint?: string | null;
  pending_notification_count: number;
  last_native_notification_at: string | null;
  last_native_notification_title: string | null;
  last_native_notification_outcome: string | null;
}

interface PendingNotification {
  id: string;
  intervention_id: string | null;
  title: string;
  body: string;
  intervention_type: string | null;
  urgency: number | null;
  created_at: string;
  session_id?: string | null;
  thread_id?: string | null;
  thread_label?: string | null;
  thread_source?: string | null;
  continuation_mode?: string | null;
  resume_message?: string | null;
}

interface QueuedInsightItem {
  id: string;
  intervention_id: string | null;
  session_id?: string | null;
  content_excerpt: string;
  intervention_type: string;
  urgency: number;
  reasoning: string;
  thread_id?: string | null;
  thread_label?: string | null;
  thread_source?: string | null;
  continuation_mode?: string | null;
  resume_message?: string | null;
  created_at: string;
}

interface RecentInterventionItem {
  id: string;
  session_id: string | null;
  intervention_type: string;
  content_excerpt: string;
  policy_action: string;
  policy_reason: string;
  delivery_decision: string | null;
  latest_outcome: string;
  transport: string | null;
  notification_id: string | null;
  feedback_type: string | null;
  thread_id?: string | null;
  thread_label?: string | null;
  thread_source?: string | null;
  continuation_mode?: string | null;
  resume_message?: string | null;
  updated_at: string;
  continuity_surface: string;
}

interface ReachRouteStatus {
  route: string;
  label: string;
  status: string;
  summary: string;
  selected_transport?: string | null;
  selected_mode?: string | null;
  repair_hint?: string | null;
}

interface ContinuitySnapshot {
  daemon: DaemonStatusData;
  notifications: PendingNotification[];
  queued_insights: QueuedInsightItem[];
  queued_insight_count: number;
  recent_interventions: RecentInterventionItem[];
  reach?: {
    route_statuses?: ReachRouteStatus[];
  };
}

function formatSurfaceLabel(value: string): string {
  // The settings card calls the macOS helper "Desktop", so its notifications
  // are desktop notifications everywhere in this panel: route status and
  // transport, and the continuity surface of recent guardian items. Summaries
  // the backend writes ("falling back to native notification") are shown as sent.
  if (value === "native_notification") return "desktop notification";
  return value.replace(/_/g, " ");
}

export function DaemonStatus({ children }: {
  /** More desktop controls, shown under the same Details. */
  children?: ReactNode;
} = {}) {
  const details = useCardDetails();
  const [readFailed, setReadFailed] = useState(false);
  const [status, setStatus] = useState<DaemonStatusData | null>(null);
  const [notifications, setNotifications] = useState<PendingNotification[]>([]);
  const [queuedInsights, setQueuedInsights] = useState<QueuedInsightItem[]>([]);
  const [recentInterventions, setRecentInterventions] = useState<RecentInterventionItem[]>([]);
  const [routeStatuses, setRouteStatuses] = useState<ReachRouteStatus[]>([]);
  const [testState, setTestState] = useState<"idle" | "sending" | "sent" | "failed">("idle");
  const [dismissState, setDismissState] = useState<"idle" | "dismissing" | "dismissed" | "failed">("idle");

  async function fetchStatus() {
    try {
      const continuityResponse = await apiFetch(`${API_URL}/api/observer/continuity`);
      if (continuityResponse.ok) {
        const data: ContinuitySnapshot = await continuityResponse.json();
        setStatus(data.daemon);
        setNotifications(data.notifications ?? []);
        setQueuedInsights(data.queued_insights ?? []);
        setRecentInterventions(data.recent_interventions ?? []);
        setRouteStatuses(data.reach?.route_statuses ?? []);
        setReadFailed(false);
      } else {
        setReadFailed(true);
      }
    } catch {
      setReadFailed(true);
    }
  }

  useEffect(() => {
    fetchStatus();
    const interval = setInterval(fetchStatus, 10_000);
    return () => clearInterval(interval);
  }, []);

  async function handleSendTestNotification() {
    if (testState === "sending") return;
    setTestState("sending");
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/test`, {
        method: "POST",
      });
      if (!response.ok) {
        setTestState("failed");
        return;
      }
      await fetchStatus();
      setTestState("sent");
    } catch {
      setTestState("failed");
    }
  }

  async function handleDismissNotification(notificationId: string) {
    if (dismissState === "dismissing") return;
    setDismissState("dismissing");
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/${notificationId}/dismiss`, {
        method: "POST",
      });
      if (!response.ok) {
        setDismissState("failed");
        return;
      }
      await fetchStatus();
      setDismissState("dismissed");
    } catch {
      setDismissState("failed");
    }
  }

  async function handleDismissAllNotifications() {
    if (dismissState === "dismissing") return;
    setDismissState("dismissing");
    try {
      const response = await apiFetch(`${API_URL}/api/observer/notifications/dismiss-all`, {
        method: "POST",
      });
      if (!response.ok) {
        setDismissState("failed");
        return;
      }
      await fetchStatus();
      setDismissState("dismissed");
    } catch {
      setDismissState("failed");
    }
  }

  const connected = status?.connected ?? false;
  const isConfiguredOff = status?.last_error_kind === "configured_off" || status?.daemon_state === "disabled";
  const isPermissionBlocked = status?.last_error_kind === "automation_permission_denied";
  const needsRecovery = !connected && Boolean(status?.recovery_hint || status?.status_reason || status?.last_error);
  const dotColor = connected
    ? "bg-green-400"
    : isConfiguredOff
      ? "bg-retro-text/30"
      : isPermissionBlocked
        ? "bg-yellow-400"
        : "bg-retro-text/30";
  const activeWindow = status?.active_window;
  const pendingCount = status?.pending_notification_count ?? 0;
  const lastNativeOutcome = status?.last_native_notification_outcome;
  const lastNativeTitle = status?.last_native_notification_title;
  const displayWindow =
    activeWindow && activeWindow.length > 40
      ? activeWindow.slice(0, 37) + "..."
      : activeWindow;
  const presenceLabel = connected
    ? "Linked"
    : isConfiguredOff
      ? "Disabled"
      : isPermissionBlocked
        ? "Permission"
        : status?.daemon_alive
          ? "Daemon alive"
          : "Offline";
  const headline = connected
    ? "Desktop link live"
    : isConfiguredOff
      ? "Daemon disabled"
      : isPermissionBlocked
        ? "Automation permission needed"
        : status?.daemon_alive
          ? "Daemon alive, awaiting context"
          : "Daemon offline";
  const statusDetail =
    status?.status_reason ?? (isPermissionBlocked ? status?.last_error : null) ?? displayWindow ?? "No active window yet";
  const lastNativeLabel =
    lastNativeOutcome === "queued"
      ? "Queued for desktop delivery"
      : lastNativeOutcome === "queued_test"
        ? "Queued test notification"
        : lastNativeOutcome === "acked"
          ? "Desktop notification acknowledged"
          : lastNativeOutcome === "dismissed"
            ? "Desktop notification dismissed in browser"
          : "No desktop notification sent yet";

  let cardStatus: string;
  let tone: SettingsTone;
  let cardDetail: string | undefined;
  if (!status) {
    cardStatus = readFailed ? "Seraph can't read the desktop app's status." : "Checking the desktop app…";
    tone = readFailed ? "bad" : "off";
  } else if (connected) {
    cardStatus = "Desktop link is live.";
    tone = "good";
  } else if (isConfiguredOff) {
    cardStatus = "The desktop app is turned off.";
    tone = "off";
  } else if (isPermissionBlocked) {
    cardStatus = "The desktop app needs a permission.";
    tone = "warn";
  } else if (status.daemon_alive) {
    cardStatus = "The desktop app is running and waiting for a window.";
    tone = "warn";
  } else {
    cardStatus = "The desktop app isn't running.";
    tone = "off";
  }
  const waitingLine = notifications.length === 0 ? undefined : notifications.length === 1
    ? "1 desktop notification is waiting. It's under Details."
    : `${notifications.length} desktop notifications are waiting. They're under Details.`;
  if (status && needsRecovery) cardDetail = isConfiguredOff ? "How to turn it on is under Details." : "How to fix it is under Details.";
  else if (status && waitingLine) cardDetail = waitingLine;
  if (connected && testState !== "idle") {
    const testLine = testState === "sent" ? "Test notification queued." : testState === "failed" ? "The test notification failed." : "Sending a test notification…";
    // The test re-reads the status, so the waiting count stays current beside the result.
    cardDetail = waitingLine ? `${testLine} ${waitingLine}` : testLine;
  }
  if (status && readFailed) {
    // A later read failed: say the line may be out of date rather than show it as
    // current. This wins over an earlier test result.
    tone = "warn";
    cardDetail = "Seraph can't refresh this right now. This is the last state it saw.";
  }
  const testButton = (
    <button
      type="button"
      onClick={() => void handleSendTestNotification()}
      disabled={testState === "sending"}
      className={settingsActionClass}
    >
      {testState === "sending" ? "Sending..." : "Send test notification"}
    </button>
  );

  return (
    <AccountCard label="Desktop" status={cardStatus} tone={tone} detail={cardDetail} action={connected ? testButton : null} details={details}>
    <div className="px-1">
      <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-2">
        Desktop
      </div>
      <div className="border border-retro-text/10 rounded px-2 py-2 flex flex-col gap-2">
        <div className="flex items-center gap-1.5">
          <div className={`w-2 h-2 rounded-full flex-shrink-0 ${dotColor}`} />
          <div className="flex-1 min-w-0">
            <div className="text-[10px] text-retro-text">
              {headline}
            </div>
            <div className="text-[9px] text-retro-text/40 truncate">
              {statusDetail}
            </div>
          </div>
          {connected && status?.has_screen_context && (
            <div className="text-[9px] text-retro-text/30">OCR</div>
          )}
        </div>

        <div className="grid grid-cols-2 gap-2 text-[9px] text-retro-text/50 uppercase tracking-wider">
          <div>
            <div className="text-retro-text/30">Presence</div>
            <div className="text-retro-text">{presenceLabel}</div>
          </div>
          <div>
            <div className="text-retro-text/30">Pending</div>
            <div className="text-retro-text">{pendingCount}</div>
          </div>
        </div>

        {needsRecovery && (
          <div className="border border-retro-text/10 rounded px-2 py-1 text-[9px] text-retro-text/50">
            <div className="text-retro-text/30 uppercase tracking-wider mb-0.5">Recovery</div>
            {status?.last_error && !isConfiguredOff && (
              <div className="text-retro-text/40 mb-1 truncate">{status.last_error}</div>
            )}
            <div className="text-retro-text">{status?.recovery_hint ?? status?.status_reason}</div>
          </div>
        )}

        <div className="text-[9px] text-retro-text/50">
          <div className="text-retro-text/30 uppercase tracking-wider mb-0.5">Last desktop event</div>
          <div className="text-retro-text">{lastNativeLabel}</div>
          {lastNativeTitle && (
            <div className="text-retro-text/40 truncate">{lastNativeTitle}</div>
          )}
        </div>

        {/* While the link is live, the card's own button sends the test. */}
        {!connected && <div className="flex items-center gap-2">
          <button
            onClick={() => void handleSendTestNotification()}
            disabled={testState === "sending"}
            className="text-[9px] uppercase tracking-wider px-2 py-1 border border-retro-text/20 rounded text-retro-text/70 hover:text-retro-highlight hover:border-retro-highlight disabled:opacity-40"
          >
            {testState === "sending" ? "Sending..." : "Send test notification"}
          </button>
          {testState !== "idle" && (
            <span className="text-[9px] text-retro-text/40">
              {testState === "sent" ? "Queued" : testState === "failed" ? "Failed" : "Sending"}
            </span>
          )}
        </div>}

        <div className="text-[9px] text-retro-text/50">
          <div className="flex items-center justify-between gap-2 mb-1">
            <div className="text-retro-text/30 uppercase tracking-wider">Pending desktop notifications</div>
            {notifications.length > 1 && (
              <button
                onClick={() => void handleDismissAllNotifications()}
                disabled={dismissState === "dismissing"}
                className="text-[9px] uppercase tracking-wider text-retro-text/50 hover:text-retro-highlight disabled:opacity-40"
              >
                Dismiss all
              </button>
            )}
          </div>
          {notifications.length === 0 ? (
            <div className="text-retro-text/40">No pending desktop notifications.</div>
          ) : (
            <div className="flex flex-col gap-1">
              {notifications.map((notification) => (
                <div
                  key={notification.id}
                  className="border border-retro-text/10 rounded px-2 py-1 flex items-start justify-between gap-2"
                >
                  <div className="min-w-0">
                    <div className="text-retro-text truncate">{notification.title}</div>
                    <div className="text-retro-text/40 truncate">{notification.body}</div>
                  </div>
                  <button
                    onClick={() => void handleDismissNotification(notification.id)}
                    disabled={dismissState === "dismissing"}
                    className="text-[9px] uppercase tracking-wider text-retro-text/50 hover:text-retro-highlight disabled:opacity-40"
                  >
                    Dismiss
                  </button>
                </div>
              ))}
            </div>
          )}
          {dismissState !== "idle" && (
            <div className="mt-1 text-retro-text/40">
              {dismissState === "dismissed"
                ? "Desktop queue updated"
                : dismissState === "failed"
                  ? "Dismiss failed"
                  : "Updating"}
            </div>
          )}
        </div>

        <div className="text-[9px] text-retro-text/50">
          <div className="flex items-center justify-between gap-2 mb-1">
            <div className="text-retro-text/30 uppercase tracking-wider">Delivery routing</div>
            <div className="text-retro-text/40">{routeStatuses.length}</div>
          </div>
          {routeStatuses.length === 0 ? (
            <div className="text-retro-text/40">No routing health available.</div>
          ) : (
            <div className="flex flex-col gap-1">
              {routeStatuses.map((route) => (
                <div key={route.route} className="border border-retro-text/10 rounded px-2 py-1">
                  <div className="flex items-center justify-between gap-2">
                    <div className="text-retro-text truncate">{route.label}</div>
                    <div className="text-retro-text/40 uppercase tracking-wider">
                      {formatSurfaceLabel(route.status)}
                    </div>
                  </div>
                  <div className="text-retro-text/40">{route.summary}</div>
                  {(route.selected_transport || route.repair_hint) && (
                    <div className="text-retro-text/30 truncate">
                      {route.selected_transport
                        ? `via ${formatSurfaceLabel(route.selected_transport)}`
                        : "no active route"}
                      {route.repair_hint ? ` · ${route.repair_hint}` : ""}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="text-[9px] text-retro-text/50">
          <div className="flex items-center justify-between gap-2 mb-1">
            <div className="text-retro-text/30 uppercase tracking-wider">Deferred bundle items</div>
            <div className="text-retro-text/40">{queuedInsights.length}</div>
          </div>
          {queuedInsights.length === 0 ? (
            <div className="text-retro-text/40">No deferred bundle items.</div>
          ) : (
            <div className="flex flex-col gap-1">
              {queuedInsights.map((item) => (
                <div key={item.id} className="border border-retro-text/10 rounded px-2 py-1">
                  <div className="flex items-center justify-between gap-2">
                    <div className="text-retro-text truncate">{item.intervention_type}</div>
                    <div className="text-retro-text/40 uppercase tracking-wider">urgency {item.urgency}</div>
                  </div>
                  <div className="text-retro-text/40 truncate">{item.content_excerpt}</div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="text-[9px] text-retro-text/50">
          <div className="flex items-center justify-between gap-2 mb-1">
            <div className="text-retro-text/30 uppercase tracking-wider">Recent guardian continuity</div>
            <div className="text-retro-text/40">{recentInterventions.length}</div>
          </div>
          {recentInterventions.length === 0 ? (
            <div className="text-retro-text/40">No recent cross-surface guardian state yet.</div>
          ) : (
            <div className="flex flex-col gap-1">
              {recentInterventions.slice(0, 4).map((item) => (
                <div key={item.id} className="border border-retro-text/10 rounded px-2 py-1">
                  <div className="flex items-center justify-between gap-2">
                    <div className="text-retro-text truncate">{item.intervention_type}</div>
                    <div className="text-retro-text/40 uppercase tracking-wider">
                      {formatSurfaceLabel(item.continuity_surface)}
                    </div>
                  </div>
                  <div className="text-retro-text/40 truncate">{item.content_excerpt}</div>
                  <div className="text-retro-text/30 truncate">
                    {formatSurfaceLabel(item.latest_outcome)}
                    {item.feedback_type ? ` · feedback ${formatSurfaceLabel(item.feedback_type)}` : ""}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
    {children}
    </AccountCard>
  );
}

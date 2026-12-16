import type { AttentionGoalFocus } from "../hooks/useAttentionGoalFocus";
import type { SettingsOpenSectionEvent } from "./settingsNavigation";

/**
 * The payload contract of every live app-event channel. `on`, `off` and `emit`
 * only accept keys of this map and check the payload type; the runtime bus is
 * unchanged. Add a channel here before emitting or subscribing to a new name.
 */
export interface AppEventMap {
  /** A resume message to send after an approval decision (session + message). */
  "approval-resume": { sessionId: string | null; message: string };
  /** Home asks Goals to confirm the originating goal in the current operator scope. */
  "attention:inspect-goal": AttentionGoalFocus;
  /** Diagnostics asks Settings to open the cost-ledger deep link for one owner scope. */
  "settings:inspect-accounting": { principalId: string; sessionId: string };
  /** A deep link opens the Settings panel on one section. */
  "settings:open-section": SettingsOpenSectionEvent;
}

type EventHandler<T = unknown> = (payload: T) => void;

class AppEventBus {
  private listeners = new Map<string, Set<EventHandler>>();

  on<K extends keyof AppEventMap>(event: K, handler: EventHandler<AppEventMap[K]>): void {
    const next = this.listeners.get(event) ?? new Set<EventHandler>();
    next.add(handler as EventHandler);
    this.listeners.set(event, next);
  }

  off<K extends keyof AppEventMap>(event: K, handler: EventHandler<AppEventMap[K]>): void {
    const next = this.listeners.get(event);
    if (!next) {
      return;
    }
    next.delete(handler as EventHandler);
    if (next.size === 0) {
      this.listeners.delete(event);
    }
  }

  emit<K extends keyof AppEventMap>(event: K, payload?: AppEventMap[K]): void {
    const handlers = Array.from(this.listeners.get(event) ?? []);
    for (const handler of handlers) {
      (handler as EventHandler)(payload);
    }
  }
}

export const appEventBus = new AppEventBus();
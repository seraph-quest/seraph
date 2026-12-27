import {
  AudioOwnership,
  CompanionState,
  DEFAULT_EDGE_STATUS,
  HostPlatform,
  MessageKind,
  SettingsSection,
  StreamVerificationState,
  ThemeMode,
  type ActionApprovalCardPayload,
  type ChatSnapshot,
  type EdgeRuntimeStatus,
  type HudConfig,
  type PixelMessage,
  type RuntimeStatusSummary,
  type SeraphHostBridge,
} from "@seraph/pixel-ui";
import { API_URL } from "../config/constants";
import { useChatStore, type ThemePreference } from "../stores/chatStore";
import type { ChatMessage } from "../types";
import type { VoiceModeState, VoiceSettingsPatch } from "../hooks/useVoiceMode";
import { apiFetch } from "./api";

export interface WebBridgeDeps {
  sendMessage: (message: string) => Promise<boolean>;
  onOpenSettings?: (section?: SettingsSection | string, focusTarget?: string) => void;
  voice: {
    voiceState: VoiceModeState;
    speakEnabled: boolean;
    ttsVoice: string;
    ttsSpeed: number;
    voiceLanguage: string;
    voiceError: string | null;
    toggleMic: () => void;
    toggleSpeak: () => void;
    setVoiceSettings: (patch: VoiceSettingsPatch) => void;
    bargeIn: () => void;
  };
}

function mapVoiceState(state: VoiceModeState): CompanionState {
  switch (state) {
    case "listening":
      return CompanionState.Listening;
    case "transcribing":
    case "thinking":
      return CompanionState.Thinking;
    case "speaking":
      return CompanionState.Speaking;
    case "idle":
    default:
      return CompanionState.Idle;
  }
}

function mapTheme(pref: ThemePreference): ThemeMode {
  switch (pref) {
    case "light":
      return ThemeMode.Paper;
    case "dark":
      return ThemeMode.Night;
    case "system":
    default:
      return ThemeMode.System;
  }
}

function mapThemeBack(mode: ThemeMode): ThemePreference {
  switch (mode) {
    case ThemeMode.Paper:
      return "light";
    case ThemeMode.Night:
      return "dark";
    case ThemeMode.System:
    default:
      return "system";
  }
}

const STREAM_VERIFICATION_VALUES: ReadonlySet<string> = new Set(Object.values(StreamVerificationState));

function parseVerificationState(raw: string | null | undefined): StreamVerificationState | null {
  return typeof raw === "string" && STREAM_VERIFICATION_VALUES.has(raw)
    ? (raw as StreamVerificationState)
    : null;
}

function mapMessage(msg: ChatMessage): PixelMessage {
  if (msg.role === "step") {
    return {
      id: msg.id,
      kind: MessageKind.Tool,
      content: msg.content,
      timestamp: msg.timestamp,
      sessionId: msg.sessionId,
      toolCard: {
        id: msg.id,
        toolName: msg.toolUsed || "tool",
        summary: msg.content.slice(0, 96),
        stepNumber: msg.stepNumber,
        status: "done",
      },
    };
  }
  const kindMap: Record<ChatMessage["role"], MessageKind> = {
    user: MessageKind.User,
    agent: MessageKind.Agent,
    step: MessageKind.Tool,
    status: MessageKind.Status,
    error: MessageKind.Error,
    proactive: MessageKind.Proactive,
    approval: MessageKind.Approval,
    clarification: MessageKind.Clarification,
  };
  return {
    id: msg.id,
    kind: kindMap[msg.role] ?? MessageKind.Agent,
    content: msg.content,
    timestamp: msg.timestamp,
    sessionId: msg.sessionId,
    toolName: msg.toolUsed,
    actionKind: msg.actionKind,
    payloadDigest: msg.payloadDigest ?? null,
    expectedPayloadDigest: msg.expectedPayloadDigest ?? null,
    requireExactPayloadDigest: msg.requireExactPayloadDigest,
    actionApprovalCard: msg.actionApprovalCard
      ? (msg.actionApprovalCard as unknown as ActionApprovalCardPayload)
      : undefined,
    approvalId: msg.approvalId,
    riskLevel: msg.riskLevel,
    requiredPermissions: msg.requiredPermissions,
    code: msg.code,
    recoveryAction: msg.recoveryAction,
    settingsSection: msg.settingsSection,
    verificationState: parseVerificationState(msg.verificationState),
  };
}

const WEB_SETUP_COMPLETED_STORAGE_KEY = "seraph.web.setup_completed";

function readWebSetupCompleted(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return window.localStorage.getItem(WEB_SETUP_COMPLETED_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

function writeWebSetupCompleted(completed: boolean): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(WEB_SETUP_COMPLETED_STORAGE_KEY, completed ? "true" : "false");
  } catch {
    // Storage unavailable (private/restricted context).
  }
}

function modelFabricHasConfiguredSlot(payload: unknown): boolean {
  if (!payload || typeof payload !== "object") return false;
  const data = payload as {
    own_server?: {
      status?: string;
      slots?: Record<string, { enabled?: boolean; status?: string } | null | undefined>;
    } | null;
    near_tee?: {
      status?: string;
      slots?: Record<string, { enabled?: boolean; status?: string } | null | undefined>;
    } | null;
  };
  const checkSlots = (slots?: Record<string, { enabled?: boolean; status?: string } | null | undefined>) =>
    Boolean(
      slots
      && Object.values(slots).some(
        (slot) =>
          slot
          && slot.enabled === true
          && slot.status !== "blocked"
          && slot.status !== "error"
          && slot.status !== "configuration_required",
      ),
    );
  return (
    data.own_server?.status === "ready"
    || data.near_tee?.status === "ready"
    || checkSlots(data.own_server?.slots)
    || checkSlots(data.near_tee?.slots)
  );
}

export function createPixelWebBridge(depsRef: { current: WebBridgeDeps }): {
  bridge: SeraphHostBridge;
  notify: () => void;
} {
  let runtimeStatus: RuntimeStatusSummary = { ready: true, label: "Checking..." };
  let cachedRawMessages: ChatMessage[] | null = null;
  let cachedMappedMessages: PixelMessage[] = [];
  let cachedRawSessions: ReturnType<typeof useChatStore.getState>["sessions"] | null = null;
  let cachedMappedSessions: ChatSnapshot["sessions"] = [];
  let cachedSnapshot: ChatSnapshot | null = null;
  let lastNotifiedSnapshot: ChatSnapshot | null = null;
  let unsubStore: (() => void) | null = null;

  const listeners = new Set<() => void>();

  const computeSnapshot = (): ChatSnapshot => {
    const store = useChatStore.getState();
    const { voice } = depsRef.current;

    if (store.messages !== cachedRawMessages) {
      cachedRawMessages = store.messages;
      cachedMappedMessages = Array.isArray(store.messages) ? store.messages.map(mapMessage) : [];
    }

    if (store.sessions !== cachedRawSessions) {
      cachedRawSessions = store.sessions;
      cachedMappedSessions = Array.isArray(store.sessions)
        ? store.sessions.map((s) => ({
            id: s.id,
            title: s.title,
            updated_at: s.updated_at,
            last_message: s.last_message,
          }))
        : [];
    }

    const mappedVoiceState = mapVoiceState(voice.voiceState);
    const connected = store.connectionStatus === "connected";
    const busy = store.isAgentBusy;
    const theme = mapTheme(store.themePreference);
    const voiceRms =
      mappedVoiceState === CompanionState.Listening || mappedVoiceState === CompanionState.Speaking
        ? 0.35
        : 0;
    const partialTranscript = "";

    if (
      cachedSnapshot
      && cachedSnapshot.messages === cachedMappedMessages
      && cachedSnapshot.sessions === cachedMappedSessions
      && cachedSnapshot.sessionId === store.sessionId
      && cachedSnapshot.connected === connected
      && cachedSnapshot.busy === busy
      && cachedSnapshot.runtimeStatus === runtimeStatus
      && cachedSnapshot.theme === theme
      && cachedSnapshot.speakEnabled === voice.speakEnabled
      && cachedSnapshot.voiceState === mappedVoiceState
      && cachedSnapshot.voiceRms === voiceRms
      && cachedSnapshot.partialTranscript === partialTranscript
      && cachedSnapshot.voiceError === voice.voiceError
      && cachedSnapshot.ttsVoice === voice.ttsVoice
      && cachedSnapshot.ttsSpeed === voice.ttsSpeed
      && cachedSnapshot.voiceLanguage === voice.voiceLanguage
    ) {
      return cachedSnapshot;
    }

    cachedSnapshot = {
      messages: cachedMappedMessages,
      sessions: cachedMappedSessions,
      sessionId: store.sessionId,
      connected,
      busy,
      runtimeStatus,
      theme,
      speakEnabled: voice.speakEnabled,
      voiceState: mappedVoiceState,
      voiceRms,
      partialTranscript,
      voiceError: voice.voiceError,
      ttsVoice: voice.ttsVoice,
      ttsSpeed: voice.ttsSpeed,
      voiceLanguage: voice.voiceLanguage,
    };
    return cachedSnapshot;
  };

  const notify = () => {
    const next = computeSnapshot();
    if (next === lastNotifiedSnapshot) {
      return;
    }
    lastNotifiedSnapshot = next;
    for (const listener of listeners) {
      listener();
    }
  };

  const refreshRuntimeStatus = async () => {
    try {
      const resp = await apiFetch(`${API_URL}/api/runtime/status`, {
        authRequired: false,
        cache: "no-store",
      });
      if (!resp.ok) {
        runtimeStatus = { ready: false, label: `Status ${resp.status}` };
        notify();
        return;
      }
      const data = (await resp.json()) as {
        effective_runtime?: {
          inference_ready?: boolean;
          model?: string;
          model_label?: string;
          inference_readiness?: {
            status?: string;
            reasons?: string[];
          };
        };
        chat_runtime?: { loop?: string };
        management_only?: { active?: boolean };
      };
      const eff = data.effective_runtime;
      const managementOnly = data.management_only?.active === true;
      const chatBlocked = data.chat_runtime?.loop === "blocked";
      const ready = eff?.inference_ready === true && !managementOnly && !chatBlocked;
      const label = managementOnly ? "Management Only" : ready ? "Seraph Ready" : "Setup Needed";
      const detail =
        eff?.model_label
        || eff?.model
        || eff?.inference_readiness?.reasons?.[0];
      runtimeStatus = {
        ready,
        label,
        detail,
      };
      notify();
    } catch {
      runtimeStatus = { ready: false, label: "Offline" };
      notify();
    }
  };

  const bridge: SeraphHostBridge = {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,

    apiFetch: (path: string, init?: RequestInit) => {
      const resolved = path.startsWith("http") ? path : `${API_URL}${path}`;
      return apiFetch(resolved, init);
    },

    getSnapshot: computeSnapshot,

    subscribe: (listener: () => void) => {
      if (lastNotifiedSnapshot === null) {
        lastNotifiedSnapshot = computeSnapshot();
      }
      listeners.add(listener);
      if (!unsubStore) {
        unsubStore = useChatStore.subscribe(() => {
          notify();
        });
      }
      return () => {
        listeners.delete(listener);
        if (listeners.size === 0) {
          lastNotifiedSnapshot = null;
          if (unsubStore) {
            unsubStore();
            unsubStore = null;
          }
        }
      };
    },

    sendMessage: async (text: string) => {
      await depsRef.current.sendMessage(text);
    },

    selectSession: async (sessionId: string) => {
      await useChatStore.getState().switchSession(sessionId);
    },

    newSession: () => {
      useChatStore.getState().newSession();
    },

    refreshRuntimeStatus,

    setTheme: (theme: ThemeMode) => {
      useChatStore.getState().setThemePreference(mapThemeBack(theme));
    },

    startVoiceInput: async () => {
      const { voice } = depsRef.current;
      if (voice.voiceState === "idle") {
        voice.toggleMic();
      }
    },

    stopVoiceInput: async () => {
      const { voice } = depsRef.current;
      if (voice.voiceState === "listening") {
        voice.toggleMic();
      }
    },

    bargeIn: async () => {
      depsRef.current.voice.bargeIn();
    },

    setSpeakEnabled: async (enabled: boolean) => {
      const { voice } = depsRef.current;
      if (voice.speakEnabled !== enabled) {
        voice.toggleSpeak();
      }
    },

    setVoiceSettings: async (settings: VoiceSettingsPatch) => {
      depsRef.current.voice.setVoiceSettings(settings);
      notify();
    },

    openSettings: (section?: SettingsSection | string, focusTarget?: string) => {
      depsRef.current.onOpenSettings?.(section, focusTarget);
      useChatStore.getState().setSettingsPanelOpen(true);
    },

    getEdgeStatus: async (): Promise<EdgeRuntimeStatus> => {
      let setupCompleted = readWebSetupCompleted();
      if (!setupCompleted) {
        try {
          const resp = await apiFetch(`${API_URL}/api/settings/model-fabric`, {
            cache: "no-store",
          });
          if (resp.ok) {
            const payload = await resp.json().catch(() => null);
            if (modelFabricHasConfiguredSlot(payload)) {
              setupCompleted = true;
            }
          }
        } catch {
          // Leave setupCompleted false when readiness cannot be verified.
        }
      }
      return {
        ...DEFAULT_EDGE_STATUS,
        platform: HostPlatform.Web,
        audioOwnership: AudioOwnership.WebFallback,
        backendOrigin: typeof window !== "undefined" ? window.location.origin : "",
        setupCompleted,
        hasOperatorSession: true,
      };
    },

    updateHudConfig: async (config: Partial<HudConfig>): Promise<EdgeRuntimeStatus> => {
      if (typeof config.setupCompleted === "boolean") {
        writeWebSetupCompleted(config.setupCompleted);
      }
      const next: EdgeRuntimeStatus = {
        ...DEFAULT_EDGE_STATUS,
        platform: HostPlatform.Web,
        audioOwnership: AudioOwnership.WebFallback,
        backendOrigin: typeof window !== "undefined" ? window.location.origin : "",
        setupCompleted: readWebSetupCompleted(),
        hasOperatorSession: true,
      };
      if (typeof window !== "undefined") {
        window.dispatchEvent(new Event("seraph:config-changed"));
      }
      return next;
    },
  };

  return { bridge, notify };
}

import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  MessageKind,
  ThemeMode,
  type ChatSnapshot,
  type PixelMessage,
  type RuntimeStatusSummary,
  type SeraphHostBridge,
} from "@seraph/pixel-ui";
import { API_URL } from "../config/constants";
import { useChatStore, type ThemePreference } from "../stores/chatStore";
import type { ChatMessage } from "../types";
import type { VoiceModeState, VoiceSettingsPatch } from "../hooks/useVoiceMode";
import { apiFetch } from "./api";
import { openSettingsSection, settingsSectionFrom } from "./settingsNavigation";

export interface WebBridgeDeps {
  sendMessage: (message: string) => Promise<boolean>;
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
    approvalId: msg.approvalId,
    riskLevel: msg.riskLevel,
    requiredPermissions: msg.requiredPermissions,
    code: msg.code,
    recoveryAction: msg.recoveryAction,
    settingsSection: msg.settingsSection,
  };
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

    openSettings: (section?: string) => {
      const aliasMap: Record<string, string> = {
        integrations: "forgejo",
        security: "policies",
        devices: "native",
        grants: "accounts",
        checkup: "diagnostics",
        model: "model",
      };
      const normalized = section ? (aliasMap[section] ?? section) : undefined;
      const target = settingsSectionFrom(normalized);
      if (target) {
        openSettingsSection(target);
      }
      useChatStore.getState().setSettingsPanelOpen(true);
    },
  };

  return { bridge, notify };
}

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
  const listeners = new Set<() => void>();
  const notify = () => {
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

    getSnapshot: (): ChatSnapshot => {
      const store = useChatStore.getState();
      const { voice } = depsRef.current;
      const mappedVoiceState = mapVoiceState(voice.voiceState);
      return {
        messages: Array.isArray(store.messages) ? store.messages.map(mapMessage) : [],
        sessions: Array.isArray(store.sessions)
          ? store.sessions.map((s) => ({
              id: s.id,
              title: s.title,
              updated_at: s.updated_at,
              last_message: s.last_message,
            }))
          : [],
        sessionId: store.sessionId,
        connected: store.connectionStatus === "connected",
        busy: store.isAgentBusy,
        runtimeStatus,
        theme: mapTheme(store.themePreference),
        speakEnabled: voice.speakEnabled,
        voiceState: mappedVoiceState,
        voiceRms: mappedVoiceState === CompanionState.Listening || mappedVoiceState === CompanionState.Speaking ? 0.35 : 0,
        partialTranscript: "",
        voiceError: voice.voiceError,
        ttsVoice: voice.ttsVoice,
        ttsSpeed: voice.ttsSpeed,
        voiceLanguage: voice.voiceLanguage,
      };
    },

    subscribe: (listener: () => void) => {
      listeners.add(listener);
      const unsubStore = useChatStore.subscribe(() => listener());
      return () => {
        listeners.delete(listener);
        unsubStore();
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

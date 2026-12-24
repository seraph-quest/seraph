import { beforeEach, describe, expect, it, vi } from "vitest";
import { CompanionState, SettingsSection, ThemeMode } from "@seraph/pixel-ui";
import { createPixelWebBridge, type WebBridgeDeps } from "./pixelWebBridge";
import { useChatStore } from "../stores/chatStore";

function makeDeps(overrides: Partial<WebBridgeDeps["voice"]> = {}): { current: WebBridgeDeps } {
  return {
    current: {
      sendMessage: vi.fn(async () => true),
      voice: {
        voiceState: "idle",
        speakEnabled: false,
        ttsVoice: "af_heart",
        ttsSpeed: 1.0,
        voiceLanguage: "auto",
        voiceError: null,
        toggleMic: vi.fn(),
        toggleSpeak: vi.fn(),
        setVoiceSettings: vi.fn(),
        bargeIn: vi.fn(),
        ...overrides,
      },
    },
  };
}

describe("createPixelWebBridge snapshot memoization", () => {
  beforeEach(() => {
    useChatStore.setState({
      messages: [],
      sessions: [],
      sessionId: "sess-1",
      connectionStatus: "connected",
      isAgentBusy: false,
      themePreference: "dark",
      settingsPanelOpen: false,
      chatPanelOpen: true,
      questPanelOpen: false,
      ambientTooltip: "",
    });
  });

  it("returns stable snapshot references and skips listener notifications on unrelated store mutations", () => {
    const depsRef = makeDeps();
    const { bridge } = createPixelWebBridge(depsRef);

    const snap1 = bridge.getSnapshot();
    const snap2 = bridge.getSnapshot();
    expect(snap2).toBe(snap1);

    const listener = vi.fn();
    const unsubscribe = bridge.subscribe(listener);

    // Mutate unrelated store fields (e.g. toggling settings modal or ambient tooltip)
    useChatStore.getState().setSettingsPanelOpen(true);
    useChatStore.getState().setQuestPanelOpen(true);
    useChatStore.getState().setAmbientTooltip("updated tooltip");

    expect(listener).not.toHaveBeenCalled();
    expect(bridge.getSnapshot()).toBe(snap1);

    unsubscribe();
  });

  it("returns a new snapshot and notifies listeners when relevant store or voice fields change", () => {
    const depsRef = makeDeps();
    const { bridge, notify } = createPixelWebBridge(depsRef);

    const initial = bridge.getSnapshot();
    const listener = vi.fn();
    const unsubscribe = bridge.subscribe(listener);

    // Relevant store mutation: busy state
    useChatStore.getState().setAgentBusy(true);
    expect(listener).toHaveBeenCalledTimes(1);
    const afterBusy = bridge.getSnapshot();
    expect(afterBusy).not.toBe(initial);
    expect(afterBusy.busy).toBe(true);
    // Unchanged array references stay memoized
    expect(afterBusy.messages).toBe(initial.messages);
    expect(afterBusy.sessions).toBe(initial.sessions);

    // Relevant store mutation: messages update keeps sessions reference stable
    useChatStore.getState().setMessages([
      {
        id: "m-1",
        role: "user",
        content: "hello",
        timestamp: 1000,
        sessionId: "sess-1",
      },
    ]);
    expect(listener).toHaveBeenCalledTimes(2);
    const afterMsg = bridge.getSnapshot();
    expect(afterMsg.messages).not.toBe(afterBusy.messages);
    expect(afterMsg.messages).toHaveLength(1);
    expect(afterMsg.sessions).toBe(afterBusy.sessions);

    // Relevant store mutation: theme change
    useChatStore.getState().setThemePreference("light");
    expect(listener).toHaveBeenCalledTimes(3);
    expect(bridge.getSnapshot().theme).toBe(ThemeMode.Paper);

    // Calling notify() with no voice changes is a no-op
    notify();
    expect(listener).toHaveBeenCalledTimes(3);

    // Updating voice ref and calling notify() emits a new snapshot
    depsRef.current.voice.voiceState = "listening";
    notify();
    expect(listener).toHaveBeenCalledTimes(4);
    const afterVoice = bridge.getSnapshot();
    expect(afterVoice.voiceState).toBe(CompanionState.Listening);
    expect(afterVoice.voiceRms).toBe(0.35);

    unsubscribe();
  });

  it("forwards openSettings(section, focusTarget) directly to onOpenSettings and opens settingsPanelOpen", () => {
    const onOpenSettings = vi.fn();
    const depsRef = makeDeps();
    depsRef.current.onOpenSettings = onOpenSettings;
    const { bridge } = createPixelWebBridge(depsRef);

    expect(useChatStore.getState().settingsPanelOpen).toBe(false);
    bridge.openSettings?.(SettingsSection.Security, "account-recovery");

    expect(onOpenSettings).toHaveBeenCalledWith(SettingsSection.Security, "account-recovery");
    expect(useChatStore.getState().settingsPanelOpen).toBe(true);
  });
});

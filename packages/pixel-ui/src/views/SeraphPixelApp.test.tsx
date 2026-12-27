import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  AttentionSourceKind,
  AudioOwnership,
  CockpitOverlayMode,
  CompanionState,
  HostPlatform,
  MessageKind,
  RpgView,
  SettingsSection,
  StreamVerificationState,
  SttBackendMode,
  ThemeMode,
  VpnConnectivityState,
} from "../types";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import { SeraphPixelApp, deriveCompanionActivityLabel } from "./SeraphPixelApp";
import { deriveCompanionState, isCompanionVoiceActive } from "./SanctumView";

function createMemoryStorage(): Storage {
  const store = new Map<string, string>();
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, String(value));
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
    clear: () => {
      store.clear();
    },
    key: (index: number) => Array.from(store.keys())[index] ?? null,
    get length() {
      return store.size;
    },
  };
}

function createMockBridge(overrides: Partial<SeraphHostBridge> = {}): {
  bridge: SeraphHostBridge;
  snapshot: ChatSnapshot;
  sendMessage: ReturnType<typeof vi.fn>;
  startVoiceInput: ReturnType<typeof vi.fn>;
  stopVoiceInput: ReturnType<typeof vi.fn>;
  bargeIn: ReturnType<typeof vi.fn>;
  expandToConsole: ReturnType<typeof vi.fn>;
  updateHudConfig: ReturnType<typeof vi.fn>;
} {
  const sendMessage = vi.fn(async () => {});
  const startVoiceInput = vi.fn(async () => {});
  const stopVoiceInput = vi.fn(async () => {});
  const bargeIn = vi.fn(async () => {});
  const expandToConsole = vi.fn(async () => {});
  let currentHotkey = "Option+Space";
  let currentOrigin = "https://jupyter.tailc2cf6a.ts.net";
  const updateHudConfig = vi.fn(async (cfg: { hotkey?: string; backendOrigin?: string }) => {
    if (cfg.hotkey) currentHotkey = cfg.hotkey;
    if (cfg.backendOrigin) currentOrigin = cfg.backendOrigin;
    return {
      platform: HostPlatform.TauriMacos,
      audioOwnership: AudioOwnership.Native,
      sttMode: SttBackendMode.WhisperKitAne,
      whisperkitAvailable: true,
      appleSpeechAvailable: true,
      edgePaired: true,
      edgeDaemonRunning: true,
      mcpBridgeRunning: true,
      backendOrigin: currentOrigin,
      hotkey: currentHotkey,
      lastHudPopMs: 4.2,
    };
  });

  const snapshot: ChatSnapshot = {
    messages: [
      {
        id: "m1",
        kind: MessageKind.User,
        content: "Plan my sprint",
        timestamp: 1_700_000_000_000,
      },
      {
        id: "t1",
        kind: MessageKind.Tool,
        content: "Loaded 2 active goals",
        timestamp: 1_700_000_001_000,
        toolCard: {
          id: "tc1",
          toolName: "get_goals",
          summary: "2 active quests",
          status: "done",
        },
      },
      {
        id: "m2",
        kind: MessageKind.Agent,
        content: "Here is your focused sprint plan.",
        timestamp: 1_700_000_002_000,
      },
    ],
    sessions: [{ id: "s1", title: "Sprint Session", updated_at: "2026-12-18", last_message: null }],
    sessionId: "s1",
    connected: true,
    busy: false,
    runtimeStatus: { ready: true, label: "Hangar Ready" },
    theme: ThemeMode.Night,
    speakEnabled: true,
    voiceState: CompanionState.Idle,
    voiceRms: 0.25,
    partialTranscript: "",
    voiceError: null,
  };

  const apiFetch = vi.fn(async (path: string) => {
    if (path.startsWith("/api/approvals/pending")) {
      return new Response(
        JSON.stringify([
          {
            id: "apr-1",
            tool_name: "shell_execute",
            risk_level: "medium",
            summary: "Run cargo test",
          },
          {
            id: "apr-2",
            tool_name: "connector.send",
            risk_level: "high",
            summary: "Send draft email",
          },
        ]),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/approvals/apr-1/approve")) {
      return new Response(JSON.stringify({ status: "approved", resume_message: "Continue cargo check" }), { status: 200 });
    }
    if (path.startsWith("/api/goals/tree")) {
      return new Response(
        JSON.stringify([
          {
            id: "g1",
            title: "Ship Phase 3 Pixel UI",
            level: "weekly",
            domain: "productivity",
            status: "active",
            children: [],
          },
        ]),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/goals/dashboard")) {
      return new Response(JSON.stringify({ active_count: 1, completed_count: 0 }), { status: 200 });
    }
    if (path.startsWith("/api/guardian/opportunities")) {
      return new Response(JSON.stringify([]), { status: 200 });
    }
    if (path.startsWith("/api/coach/journal/rhythm")) {
      return new Response(
        JSON.stringify({ rules: { morning: { per: "day", times: null } }, rest_days: [], started: "2026-12-01", since: {} }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/coach/journal/checkins/morning/focus")) {
      return new Response(
        JSON.stringify({ record_id: "prin-hud", kind: "principle", title: "Finish Tauri NSPanel HUD" }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/user/profile")) {
      return new Response(
        JSON.stringify({
          name: "Nat",
          onboarding_completed: true,
          soul_sections: {
            Identity: "- Name: Nat\n- Focus: **AI Research**",
            Values: "Clarity and autonomy",
          },
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/records")) {
      return new Response(
        JSON.stringify({
          records: [{ id: "mem-1", kind: "fact", summary: "Hangar runs qwen4-35b-a3b on jupyter", status: "active" }],
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/providers")) {
      return new Response(
        JSON.stringify({
          providers: [
            {
              name: "obsidian_vault",
              provider_kind: "mcp_memory",
              runtime_state: "ready",
              capabilities: ["retrieval"],
            },
          ],
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/fact-proposals")) {
      return new Response(
        JSON.stringify({
          proposals: [
            {
              id: "fp-1",
              entity_name: "Seraph",
              predicate: "hotkey",
              value_text: "Option+Space",
              revision: 1,
              preview_digest: "abc",
              status: "proposed",
            },
          ],
          next_cursor: null,
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/coach/journal/records")) {
      return new Response(
        JSON.stringify([
          {
            record: {
              id: "jr-1",
              type: "reflection",
              title: "Weekly Focus Check-In",
              status: "active",
            },
          },
        ]),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/reports/end-of-day")) {
      return new Response(JSON.stringify({ items: [{ episode_id: "ep-1", date: "2026-12-17" }] }), { status: 200 });
    }
    if (path.startsWith("/api/mcp/servers")) {
      return new Response(
        JSON.stringify({ servers: { github: { enabled: true, connected: true, tool_count: 12 } } }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/mcp/plugins-config")) {
      return new Response(
        JSON.stringify({
          exists: true,
          config: { mcp_servers: { linear: { location: "hub", enabled: true } } },
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/skills")) {
      return new Response(JSON.stringify([{ name: "coach", enabled: true, description: "Coach skill" }]), { status: 200 });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  });

  const bridge: SeraphHostBridge = {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch,
    getSnapshot: () => snapshot,
    subscribe: () => () => {},
    sendMessage,
    selectSession: vi.fn(async () => {}),
    newSession: vi.fn(),
    refreshRuntimeStatus: vi.fn(async () => {}),
    setTheme: vi.fn(),
    startVoiceInput,
    stopVoiceInput,
    bargeIn,
    setSpeakEnabled: vi.fn(async () => {}),
    expandToConsole,
    hideHud: vi.fn(async () => {}),
    getEdgeStatus: vi.fn(async () => ({
      platform: HostPlatform.TauriMacos,
      audioOwnership: AudioOwnership.Native,
      sttMode: SttBackendMode.WhisperKitAne,
      whisperkitAvailable: true,
      appleSpeechAvailable: true,
      edgePaired: true,
      edgeDaemonRunning: true,
      mcpBridgeRunning: true,
      backendOrigin: "https://jupyter.tailc2cf6a.ts.net",
      hotkey: "Option+Space",
      lastHudPopMs: 4.2,
    })),
    updateHudConfig,
    getVocabulary: vi.fn(async () => ({ terms: ["Seraph", "Hangar"], replacements: { sarah: "Seraph" } })),
    saveVocabulary: vi.fn(async (vocab) => vocab),
    openSettings: vi.fn(),
    ...overrides,
  };

  return { bridge, snapshot, sendMessage, startVoiceInput, stopVoiceInput, bargeIn, expandToConsole, updateHudConfig };
}

describe("SeraphPixelApp 4-view cockpit and Floating HUD", () => {
  let originalStorageDesc: PropertyDescriptor | undefined;

  beforeEach(() => {
    originalStorageDesc = Object.getOwnPropertyDescriptor(window, "localStorage");
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      value: createMemoryStorage(),
    });
  });

  afterEach(() => {
    if (originalStorageDesc) {
      Object.defineProperty(window, "localStorage", originalStorageDesc);
    }
  });

  it("enforces true single chat in Sanctum without any Coach dual input or WebView getUserMedia", async () => {
    const getUserMediaSpy = vi.fn();
    Object.defineProperty(globalThis.navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia: getUserMediaSpy },
    });

    const { bridge, sendMessage, startVoiceInput } = createMockBridge();
    render(<SeraphPixelApp bridge={bridge} />);

    expect(screen.getByTestId("sanctum-view")).toBeInTheDocument();
    // Single chat invariant: exactly one message textbox in Sanctum.
    const textboxes = screen.getAllByRole("textbox");
    expect(textboxes).toHaveLength(1);
    expect(screen.getByTestId("tool-stream-card")).toHaveTextContent("Read goals — 2 active quests");
    expect(screen.getByTestId("tool-stream-card")).toHaveTextContent("Action ID: get_goals");

    await waitFor(() => {
      expect(screen.getByTestId("pending-approvals-bar")).toHaveTextContent("shell_execute");
    });
    expect(screen.getByTestId("pending-approvals-bar")).toHaveTextContent("connector.send");

    fireEvent.click(screen.getByRole("button", { name: "Review in Settings" }));
    expect(bridge.openSettings).toHaveBeenCalledWith("connectors");

    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith("Continue cargo check");
    });

    // Single ready badge in topbar only (no duplicate Hangar Ready badge in Sanctum sidebar).
    expect(screen.getAllByText("Hangar Ready")).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Speak" }));
    expect(startVoiceInput).toHaveBeenCalledTimes(1);
    expect(getUserMediaSpy).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Mute Speech Output" })).toHaveTextContent("Speak: ON");

    fireEvent.change(textboxes[0], { target: { value: "Check my goals" } });
    fireEvent.submit(textboxes[0].closest("form")!);
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith("Check my goals");
    });
  });

  it("navigates across Quest Log, Codex, and Armory views and starts check-in in Sanctum", async () => {
    const { bridge, sendMessage, updateHudConfig } = createMockBridge();
    render(<SeraphPixelApp bridge={bridge} initialView={RpgView.QuestLog} />);

    await waitFor(() => {
      expect(screen.getByText("Ship Phase 3 Pixel UI")).toBeInTheDocument();
    });
    expect(screen.queryByText(/NaN%/)).not.toBeInTheDocument();
    expect(screen.getByText("Finish Tauri NSPanel HUD")).toBeInTheDocument();

    // Clicking Start Check-In routes to Chat single thread rather than opening a second input.
    fireEvent.click(screen.getByRole("button", { name: /Start Check-In in Chat/i }));
    await waitFor(() => {
      expect(screen.getByTestId("sanctum-view")).toBeInTheDocument();
    });
    expect(sendMessage).toHaveBeenCalled();

    fireEvent.click(screen.getByRole("tab", { name: /Memory/i }));
    await waitFor(() => {
      expect(screen.getByText("Hangar runs qwen4-35b-a3b on jupyter")).toBeInTheDocument();
    });
    expect(screen.getByTestId("memory-soul-card")).toHaveTextContent("AI Research");
    expect(screen.getByTestId("memory-plugins-card")).toHaveTextContent("Built-in Guardian Memory (Canonical)");
    expect(screen.getByTestId("memory-plugins-card")).toHaveTextContent("obsidian_vault");
    expect(screen.getByTestId("memory-journal-card")).toHaveTextContent("Weekly Focus Check-In");
    expect(screen.getByText("Option+Space")).toBeInTheDocument();
    expect(screen.getByText("2026-12-17")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: /System/i }));
    await waitFor(() => {
      expect(screen.getByTestId("native-edge-panel")).toHaveTextContent("Last HUD pop: 4.2ms");
    });
    expect(screen.queryByTestId("ios-sidestore-controls")).not.toBeInTheDocument();
    expect(screen.getByTestId("active-talk-key")).toHaveTextContent("Option+Space");

    fireEvent.change(screen.getByLabelText("Talk Key Preset"), { target: { value: "Option+S" } });
    await waitFor(() => {
      expect(updateHudConfig).toHaveBeenCalledWith({ hotkey: "Option+S" });
    });
    expect(screen.getByTestId("active-talk-key")).toHaveTextContent("Option+S");

    fireEvent.click(screen.getByRole("button", { name: "Record Key" }));
    fireEvent.keyDown(window, { code: "KeyK", key: "k", ctrlKey: true });
    await waitFor(() => {
      expect(updateHudConfig).toHaveBeenCalledWith({ hotkey: "Ctrl+K" });
    });
    expect(screen.getByTestId("active-talk-key")).toHaveTextContent("Ctrl+K");

    const hostInput = screen.getByLabelText("Backend Host URL");
    fireEvent.change(hostInput, { target: { value: "https://mac-mini.tail123.ts.net" } });
    fireEvent.submit(hostInput.closest("form")!);
    await waitFor(() => {
      expect(updateHudConfig).toHaveBeenCalledWith({ backendOrigin: "https://mac-mini.tail123.ts.net" });
    });

    fireEvent.click(screen.getByRole("button", { name: "Save Vocabulary" }));
    await waitFor(() => {
      expect(bridge.saveVocabulary).toHaveBeenCalledWith({
        terms: ["Seraph", "Hangar"],
        replacements: { sarah: "Seraph" },
      });
    });

    fireEvent.click(screen.getByTestId("system-tab-mcp"));
    await waitFor(() => {
      expect(screen.getByText("linear")).toBeInTheDocument();
    });
  });

  it("renders minimal Utter-style FloatingHudView, toggles voice on sprite, and reveals type drawer on demand", async () => {
    const { bridge, snapshot, sendMessage, startVoiceInput, expandToConsole } = createMockBridge();
    snapshot.partialTranscript = "Check today's";
    render(<SeraphPixelApp bridge={bridge} mode="hud" />);

    expect(screen.getByTestId("floating-hud-view")).toBeInTheDocument();
    // Ultra-minimal resting HUD: no web-form title, no status badge spam, and no always-open textbox.
    expect(screen.queryByText("Seraph HUD")).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(screen.getByTestId("hud-partial-transcript")).toHaveTextContent("Check today's");
    expect(screen.getByText("Here is your focused sprint plan.")).toBeInTheDocument();

    // Floating HUD keeps Seraph centered and animated in place (no horizontal left-right patrol).
    const hudPortrait = screen.getByTestId("floating-hud-view").querySelector("[data-companion-state]");
    expect(hudPortrait).toHaveAttribute("data-companion-activity", "stand");
    expect(hudPortrait?.getAttribute("style") ?? "").not.toContain("translateX");
    const hudSvg = screen.getByRole("img", { name: /Seraph companion/i });
    expect(hudSvg).toHaveAttribute("width", "72");
    expect(hudSvg).toHaveAttribute("height", "72");
    expect(hudSvg.querySelector('[data-layer="angel-body"]')).not.toBeNull();
    expect(hudSvg.querySelector('[data-layer="angel-body"] [data-layer="wing-rays"]')).not.toBeNull();
    expect(hudSvg.querySelector('[data-layer="angel-body"] [data-layer="solar-core"]')).not.toBeNull();
    expect(hudSvg.querySelector(".px-angel-core-spin")).not.toBeNull();

    // Clicking the animated Seraph angel starts push-to-talk.
    fireEvent.click(screen.getByRole("button", { name: "Push to Talk" }));
    expect(startVoiceInput).toHaveBeenCalledTimes(1);

    // Optional compact Type drawer opens only when requested.
    fireEvent.click(screen.getByRole("button", { name: "Type to Seraph" }));
    const hudInput = screen.getByRole("textbox", { name: "Ask Seraph from HUD" });
    fireEvent.change(hudInput, { target: { value: "Summarize blockers" } });
    fireEvent.submit(hudInput.closest("form")!);
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith("Summarize blockers");
    });

    fireEvent.click(screen.getByRole("button", { name: "Expand to Full RPG Console" }));
    expect(expandToConsole).toHaveBeenCalledTimes(1);
  });

  it("shows actionable voice error, inline Sign In form, and clickable Sign In Needed routing to Armory", async () => {
    const clearVoiceError = vi.fn();
    const desktopLogin = vi.fn(async () => true);
    const { bridge, snapshot, startVoiceInput } = createMockBridge({ clearVoiceError, desktopLogin });
    snapshot.runtimeStatus = { ready: false, label: "Sign In Needed" };
    snapshot.voiceError = "Microphone permission requested — approve access in the macOS prompt.";
    render(<SeraphPixelApp bridge={bridge} />);

    expect(screen.getByTestId("sanctum-voice-error")).toHaveTextContent(
      "Microphone permission requested — approve access in the macOS prompt.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Try Again" }));
    expect(clearVoiceError).toHaveBeenCalledTimes(1);
    expect(startVoiceInput).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(clearVoiceError).toHaveBeenCalledTimes(2);

    const pwInput = screen.getByLabelText("Operator Password");
    fireEvent.change(pwInput, { target: { value: "secret-pass" } });
    fireEvent.submit(pwInput.closest("form")!);
    await waitFor(() => {
      expect(desktopLogin).toHaveBeenCalledWith("secret-pass");
      expect(bridge.refreshRuntimeStatus).toHaveBeenCalled();
    });

    const signInButtons = screen.getAllByRole("button", { name: "Sign In Needed" });
    expect(signInButtons).toHaveLength(1);
    fireEvent.click(signInButtons[0]);
    await waitFor(() => {
      expect(screen.getByTestId("armory-view")).toBeInTheDocument();
    });
  });

  it("shows Try Again without Open Console for mic errors in HUD, Open Console for socket errors, and Listening cue in Sanctum", () => {
    const clearVoiceError = vi.fn();
    const { bridge: micBridge, snapshot: micSnap, startVoiceInput: micRetry } = createMockBridge({ clearVoiceError });
    micSnap.voiceError = "Microphone permission requested — approve access in the macOS prompt and try again.";
    const { unmount } = render(<SeraphPixelApp bridge={micBridge} mode="hud" />);

    expect(screen.getByRole("alert")).toHaveTextContent("Microphone permission requested");
    expect(screen.getByRole("button", { name: "Try Again" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dismiss error" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open Console" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Try Again" }));
    expect(micRetry).toHaveBeenCalledTimes(1);
    unmount();

    const { bridge: sockBridge, snapshot: sockSnap, expandToConsole } = createMockBridge();
    sockSnap.voiceError = "Voice socket failed: Connection refused";
    const sockRender = render(<SeraphPixelApp bridge={sockBridge} mode="hud" />);
    expect(screen.getByRole("button", { name: "Open Console" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dismiss error" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open Console" }));
    expect(expandToConsole).toHaveBeenCalledTimes(1);
    sockRender.unmount();

    const { bridge: authBridge, snapshot: authSnap, expandToConsole: openArmory } = createMockBridge();
    authSnap.voiceError = "Sign in required — click Open System and enter your Operator Password.";
    const authRender = render(<SeraphPixelApp bridge={authBridge} mode="hud" />);
    fireEvent.click(screen.getByRole("button", { name: "Open System" }));
    expect(openArmory).toHaveBeenCalledWith(RpgView.Armory);
    authRender.unmount();

    const { bridge: sanctumBridge, snapshot: sanctumSnap, stopVoiceInput: sanctumStop, bargeIn: sanctumBarge } = createMockBridge();
    sanctumSnap.voiceState = CompanionState.Listening;
    sanctumSnap.partialTranscript = "";
    const listenRender = render(<SeraphPixelApp bridge={sanctumBridge} />);
    expect(screen.getByTestId("voice-listening-cue")).toHaveTextContent("Listening");
    fireEvent.click(screen.getByRole("button", { name: "Send Voice" }));
    expect(sanctumStop).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Cancel Voice" }));
    expect(sanctumBarge).toHaveBeenCalledTimes(1);
    listenRender.unmount();

    const { bridge: speakBridge, snapshot: speakSnap, bargeIn: speakStop } = createMockBridge();
    speakSnap.voiceState = CompanionState.Speaking;
    render(<SeraphPixelApp bridge={speakBridge} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(speakStop).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "Stop" })).toHaveTextContent("Stop Audio");
  });

  it("gates disallowed desktop-only routes cleanly when mobile pairing is active", async () => {
    const calledPaths: string[] = [];
    const { bridge } = createMockBridge({
      getMobilePairingStatus: vi.fn(async () => ({
        configured: true,
        origin: "https://jupyter.tailc2cf6a.ts.net",
        pairing_id_prefix: "pairing-12345678",
      })),
      apiFetch: vi.fn(async (path: string) => {
        calledPaths.push(path);
        if (path.startsWith("/api/coach/journal/rhythm")) {
          return new Response(
            JSON.stringify({ rules: { morning: { per: "day", times: null } }, rest_days: [], started: "2026-12-01", since: {} }),
            { status: 200 },
          );
        }
        if (path.startsWith("/api/coach/journal/checkins/morning/focus")) {
          return new Response(
            JSON.stringify({ record_id: "prin-mob", kind: "principle", title: "Mobile focus ready" }),
            { status: 200 },
          );
        }
        if (path.startsWith("/api/coach/journal/records")) {
          return new Response(
            JSON.stringify([{ record: { id: "jr-m1", type: "checkin", title: "Phone Entry", status: "active" } }]),
            { status: 200 },
          );
        }
        throw new Error(`Unexpected disallowed route called: ${path}`);
      }),
    });

    render(<SeraphPixelApp bridge={bridge} initialView={RpgView.QuestLog} />);
    await waitFor(() => {
      expect(screen.getByTestId("quest-mobile-scope-note")).toBeInTheDocument();
      expect(screen.getByText("Mobile focus ready")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("tab", { name: /Memory/i }));
    await waitFor(() => {
      expect(screen.getByTestId("memory-mobile-scope-note")).toBeInTheDocument();
      expect(screen.getByText("Phone Entry")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("tab", { name: /System/i }));
    await waitFor(() => {
      expect(screen.getByTestId("armory-view")).toHaveTextContent("mobile pairing and voice settings are active below");
    });

    expect(calledPaths.some((p) => p.startsWith("/api/goals/"))).toBe(false);
    expect(calledPaths.some((p) => p.startsWith("/api/memory/"))).toBe(false);
    expect(calledPaths.some((p) => p.startsWith("/api/mcp/"))).toBe(false);
    expect(calledPaths.some((p) => p.startsWith("/api/skills"))).toBe(false);
    expect(calledPaths.some((p) => p.startsWith("/api/approvals/"))).toBe(false);
  });

  it("renders Tailscale/SideStore VPN displacement banner and iOS Action Button + SideStore controls in Armory", async () => {
    const refreshVpnConnectivity = vi.fn(async () => ({
      state: VpnConnectivityState.SidestoreRefreshSuspected,
      tailscale_interface_up: false,
      other_vpn_active: true,
      backend_reachable: false,
      detail: "SideStore local VPN displaced Tailscale. Turn Tailscale back on.",
    }));
    const saveMobilePairing = vi.fn(async () => ({
      configured: true,
      origin: "https://jupyter.tailc2cf6a.ts.net",
      pairing_id_prefix: "pairing-01234567",
    }));
    const getMobilePairingStatus = vi.fn(async () => ({
      configured: false,
      origin: null,
      pairing_id_prefix: null,
    }));
    const scheduleLocalReminder = vi.fn(async () => true);
    const startVoiceInput = vi.fn(async () => {});
    const actionListeners: Array<() => void> = [];

    const { bridge, snapshot } = createMockBridge({
      platform: HostPlatform.TauriIos,
      refreshVpnConnectivity,
      getMobilePairingStatus,
      saveMobilePairing,
      scheduleLocalReminder,
      startVoiceInput,
      onActionButtonVoice: (listener) => {
        actionListeners.push(listener);
        return () => {
          const idx = actionListeners.indexOf(listener);
          if (idx >= 0) actionListeners.splice(idx, 1);
        };
      },
      getEdgeStatus: vi.fn(async () => ({
        platform: HostPlatform.TauriIos,
        audioOwnership: AudioOwnership.Native,
        sttMode: SttBackendMode.AppleSpeechOnDevice,
        whisperkitAvailable: false,
        appleSpeechAvailable: true,
        edgePaired: false,
        edgeDaemonRunning: false,
        mcpBridgeRunning: false,
        backendOrigin: "https://jupyter.tailc2cf6a.ts.net",
        hotkey: "Action Button",
        lastHudPopMs: null,
      })),
    });
    snapshot.vpnStatus = {
      state: VpnConnectivityState.SidestoreRefreshSuspected,
      tailscale_interface_up: false,
      other_vpn_active: true,
      backend_reachable: false,
      detail: "SideStore local VPN displaced Tailscale. Turn Tailscale back on.",
    };

    render(<SeraphPixelApp bridge={bridge} />);
    const banner = screen.getByTestId("vpn-connectivity-banner");
    expect(banner).toHaveTextContent("SideStore VPN Displaced Tailscale");
    expect(banner).toHaveTextContent("SideStore local VPN displaced Tailscale");

    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
    await waitFor(() => {
      expect(refreshVpnConnectivity).toHaveBeenCalled();
      expect(bridge.refreshRuntimeStatus).toHaveBeenCalled();
    });

    fireEvent.click(screen.getByRole("tab", { name: /System/i }));
    await waitFor(() => {
      expect(screen.getByTestId("ios-sidestore-controls")).toBeInTheDocument();
    });
    expect(screen.getByTestId("ios-sidestore-controls")).toHaveTextContent("Action Button");

    const pairingInput = screen.getByLabelText("Tailscale Pairing JSON");
    fireEvent.change(pairingInput, { target: { value: '{"origin":"https://jupyter.tailc2cf6a.ts.net"}' } });
    fireEvent.submit(pairingInput.closest("form")!);
    await waitFor(() => {
      expect(saveMobilePairing).toHaveBeenCalled();
    });

    fireEvent.click(screen.getByRole("button", { name: "Enable 09:00 Reminder" }));
    await waitFor(() => {
      expect(scheduleLocalReminder).toHaveBeenCalledWith(9, 0, true);
    });

    // Action Button event switches to Sanctum without double-starting native voice capture.
    for (const listener of actionListeners) listener();
    await waitFor(() => {
      expect(screen.getByTestId("sanctum-view")).toBeInTheDocument();
    });
    expect(startVoiceInput).not.toHaveBeenCalled();
  });

  it("renders full-bleed Astrolabe System Map in Companion mode, navigates via floating inspector, and keeps Floating HUD stage-free", async () => {
    const { bridge } = createMockBridge();
    const { unmount } = render(<SeraphPixelApp bridge={bridge} />);
    expect(screen.getByTestId("companion-ambient-backdrop")).toBeInTheDocument();
    expect(screen.getByTestId("companion-astrolabe-layer")).toBeInTheDocument();
    expect(screen.getByTestId("system-map-canvas")).toHaveAttribute("data-variant", "companion_canvas");
    expect(screen.getByTestId("sysmap-astrolabe")).toBeInTheDocument();
    expect(screen.queryByTestId("seraph-village-world")).not.toBeInTheDocument();
    expect(screen.queryByTestId("seraph-village-caption")).not.toBeInTheDocument();

    // Verify 4 clean tab labels and crisp SVG icons (no PNG img inside nav tabs).
    const chatTab = screen.getByRole("tab", { name: /Chat/i });
    const workTab = screen.getByRole("tab", { name: /Work/i });
    const memoryTab = screen.getByRole("tab", { name: /Memory/i });
    const systemTab = screen.getByRole("tab", { name: /System/i });
    for (const tab of [chatTab, workTab, memoryTab, systemTab]) {
      expect(tab.querySelector("svg")).toBeInTheDocument();
      expect(tab.querySelector("img")).not.toBeInTheDocument();
    }

    // Click center Seraph node to open floating inspector, then click Open Controls -> System view.
    fireEvent.click(screen.getByTestId("sysmap-node-seraph-core"));
    expect(screen.getByTestId("sysmap-inspector")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("sysmap-inspector-controls"));
    await waitFor(() => {
      expect(screen.getByTestId("armory-view")).toBeInTheDocument();
      expect(screen.getByTestId("system-tab-nodes")).toHaveAttribute("aria-selected", "true");
    });
    expect(screen.queryByTestId("companion-astrolabe-layer")).not.toBeInTheDocument();

    // Keyboard shortcuts Alt+1..4 navigate between views; plain Alt+4 lands on Nodes & Hardware subtab.
    fireEvent.keyDown(window, { key: "2", altKey: true });
    await waitFor(() => {
      expect(screen.getByTestId("quest-log-view")).toBeInTheDocument();
    });
    fireEvent.keyDown(window, { key: "3", altKey: true });
    await waitFor(() => {
      expect(screen.getByTestId("codex-view")).toBeInTheDocument();
    });
    fireEvent.keyDown(window, { key: "4", altKey: true });
    await waitFor(() => {
      expect(screen.getByTestId("armory-view")).toBeInTheDocument();
      expect(screen.getByTestId("system-tab-nodes")).toHaveAttribute("aria-selected", "true");
    });
    fireEvent.keyDown(window, { key: "1", altKey: true });
    await waitFor(() => {
      expect(screen.getByTestId("sanctum-view")).toBeInTheDocument();
    });
    unmount();

    render(<SeraphPixelApp bridge={bridge} mode="hud" />);
    expect(screen.getByTestId("floating-hud-view")).toBeInTheDocument();
    expect(screen.queryByTestId("companion-astrolabe-layer")).not.toBeInTheDocument();
    expect(screen.queryByTestId("companion-ambient-backdrop")).not.toBeInTheDocument();
    expect(screen.queryByTestId("seraph-village-world")).not.toBeInTheDocument();
  });

  it("renders HUD TTS warning toast and inline approval cards (including settings-only routing)", async () => {
    const clearTtsWarning = vi.fn();
    const expandToConsole = vi.fn(async () => {});
    const { bridge, snapshot } = createMockBridge({ clearTtsWarning, expandToConsole });
    snapshot.ttsWarning = "Kokoro offline — text only";
    snapshot.messages = [
      {
        id: "apr-msg-1",
        kind: MessageKind.Approval,
        content: "Run cleanup script?",
        timestamp: 1_700_000_003_000,
        approvalId: "apr-1",
        toolName: "shell_execute",
        riskLevel: "high",
      },
    ];
    const { rerender } = render(<SeraphPixelApp bridge={bridge} mode="hud" />);

    expect(screen.getByTestId("hud-tts-warning")).toHaveTextContent("Kokoro offline — text only");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss playback warning" }));
    expect(clearTtsWarning).toHaveBeenCalledTimes(1);

    expect(screen.getByTestId("hud-approval-card")).toHaveTextContent("shell_execute");
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    await waitFor(() => {
      expect(bridge.apiFetch).toHaveBeenCalledWith(
        "/api/approvals/apr-1/approve",
        expect.objectContaining({ method: "POST" }),
      );
    });

    snapshot.messages = [
      {
        id: "apr-msg-2",
        kind: MessageKind.Approval,
        content: "Send external message?",
        timestamp: 1_700_000_004_000,
        approvalId: "apr-2",
        toolName: "connector.send",
        riskLevel: "high",
      },
    ];
    rerender(<SeraphPixelApp bridge={bridge} mode="hud" />);
    fireEvent.click(screen.getByRole("button", { name: "Review in Settings" }));
    await waitFor(() => {
      expect(expandToConsole).toHaveBeenCalledWith(RpgView.Sanctum);
    });
    expect(expandToConsole).not.toHaveBeenCalledWith(RpgView.Armory);

    // Digest-bearing approval must never POST {} to /approve
    snapshot.messages = [
      {
        id: "apr-msg-3",
        kind: MessageKind.Approval,
        content: "Write file?",
        timestamp: 1_700_000_005_000,
        approvalId: "apr-3",
        toolName: "custom.write",
        payloadDigest: "a".repeat(64),
        riskLevel: "high",
      },
    ];
    rerender(<SeraphPixelApp bridge={bridge} mode="hud" />);
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review in Settings" })).toBeInTheDocument();
  });

  it("renders Sanctum TTS banner, proactive/clarification cards, and user bubble edit-retry", async () => {
    const clearTtsWarning = vi.fn();
    const { bridge, snapshot, sendMessage } = createMockBridge({ clearTtsWarning });
    snapshot.ttsWarning = "Playback degraded";
    snapshot.messages = [
      ...snapshot.messages,
      {
        id: "pro-1",
        kind: MessageKind.Proactive,
        content: "Time for your evening reflection.",
        category: "coach_checkin",
        timestamp: 1_700_000_005_000,
      },
      {
        id: "clr-1",
        kind: MessageKind.Clarification,
        content: "Which target?",
        question: "Which target environment?",
        reason: "Both exist",
        options: ["dev", "prod"],
        timestamp: 1_700_000_006_000,
      },
    ];
    const { rerender } = render(<SeraphPixelApp bridge={bridge} />);

    // Strictly 1 resting textbox before Edit is clicked.
    expect(screen.getAllByRole("textbox")).toHaveLength(1);
    expect(screen.getByTestId("sanctum-tts-warning")).toHaveTextContent("Playback degraded");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(clearTtsWarning).toHaveBeenCalledTimes(1);

    expect(screen.getByTestId("proactive-card")).toHaveTextContent("Time for your evening reflection.");
    fireEvent.click(screen.getByRole("button", { name: "prod" }));
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith("prod");
    });

    // Click Edit on user bubble -> inline input mounts -> submit calls sendMessage.
    fireEvent.click(screen.getByRole("button", { name: "Edit message" }));
    const editInput = screen.getByRole("textbox", { name: "Edit user message" });
    fireEvent.change(editInput, { target: { value: "Plan my week instead" } });
    fireEvent.submit(editInput.closest("form")!);
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledWith("Plan my week instead");
    });
    expect(screen.queryByRole("textbox", { name: "Edit user message" })).not.toBeInTheDocument();

    // Hidden while busy.
    snapshot.busy = true;
    rerender(<SeraphPixelApp bridge={bridge} />);
    expect(screen.queryByRole("button", { name: "Edit message" })).not.toBeInTheDocument();
  });

  it("fails closed on mobilePaired approvals in Sanctum and HUD and hides resolved inline approvals", async () => {
    const expandToConsole = vi.fn(async () => {});
    const onOpenArmory = vi.fn();
    const getMobilePairingStatus = vi.fn(async () => ({
      configured: true,
      origin: "https://jupyter.tailc2cf6a.ts.net",
      pairing_id_prefix: "pair-1",
    }));
    const { bridge: pairedBridge, snapshot: pairedSnap } = createMockBridge({
      expandToConsole,
      getMobilePairingStatus,
    });
    pairedSnap.messages = [
      {
        id: "apr-m1",
        kind: MessageKind.Approval,
        content: "Run shell?",
        timestamp: 1_700_000_007_000,
        approvalId: "apr-mob-1",
        toolName: "shell_execute",
        riskLevel: "high",
      },
    ];
    const { unmount } = render(<SeraphPixelApp bridge={pairedBridge} />);
    await waitFor(() => {
      expect(screen.getByTestId("inline-approval-card")).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Review in Settings" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Deny" })).not.toBeInTheDocument();
    unmount();

    const { unmount: unmountHud } = render(<SeraphPixelApp bridge={pairedBridge} mode="hud" />);
    await waitFor(() => {
      expect(screen.getByTestId("hud-approval-card")).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Review in Settings" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Deny" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Review in Settings" }));
    await waitFor(() => {
      expect(expandToConsole).toHaveBeenCalledWith(RpgView.Sanctum);
    });
    unmountHud();

    // Desktop Sanctum inline approval hides after Approve resolves and routes forgejo forms to Settings.
    void onOpenArmory;
    const { bridge: desktopBridge, snapshot: desktopSnap } = createMockBridge();
    desktopSnap.messages = [
      {
        id: "apr-d1",
        kind: MessageKind.Approval,
        content: "Clean cache?",
        timestamp: 1_700_000_008_000,
        approvalId: "apr-desk-1",
        toolName: "shell_execute",
        riskLevel: "high",
      },
    ];
    const { rerender } = render(<SeraphPixelApp bridge={desktopBridge} />);
    const inlineCard = await screen.findByTestId("inline-approval-card");
    fireEvent.click(within(inlineCard).getByRole("button", { name: "Approve" }));
    await waitFor(() => {
      expect(screen.queryByTestId("inline-approval-card")).not.toBeInTheDocument();
    });

    desktopSnap.messages = [
      {
        id: "apr-d2",
        kind: MessageKind.Approval,
        content: "Submit Forgejo form?",
        timestamp: 1_700_000_009_000,
        approvalId: "apr-desk-2",
        toolName: "browser.forgejo-forms.v1",
        riskLevel: "high",
      },
    ];
    rerender(<SeraphPixelApp bridge={desktopBridge} />);
    const forgejoCard = await screen.findByTestId("inline-approval-card");
    expect(within(forgejoCard).getByRole("button", { name: "Review in Settings" })).toBeInTheDocument();
  });

  it("prioritizes Alert over stale Thinking on voiceError and hides Try Again on 403/502/connection refused", () => {
    const { bridge, snapshot, expandToConsole } = createMockBridge();
    snapshot.voiceState = CompanionState.Thinking;
    snapshot.voiceError = "Voice socket failed: websocket error: HTTP error: 403 Forbidden";
    expect(deriveCompanionState(snapshot)).toBe(CompanionState.Alert);
    expect(isCompanionVoiceActive(snapshot)).toBe(false);

    const { unmount } = render(<SeraphPixelApp bridge={bridge} mode="hud" />);
    expect(screen.getByTestId("floating-hud-view")).toHaveTextContent("Needs You");
    expect(screen.queryByRole("button", { name: "Try Again" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Open System" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open System" }));
    expect(expandToConsole).toHaveBeenCalledWith(RpgView.Armory);
    unmount();

    for (const msg of [
      "Voice socket failed: websocket error: HTTP error: 502 Bad Gateway",
      "Voice socket failed: Connection refused",
    ]) {
      const next = createMockBridge();
      next.snapshot.voiceState = CompanionState.Thinking;
      next.snapshot.voiceError = msg;
      const rendered = render(<SeraphPixelApp bridge={next.bridge} mode="hud" />);
      expect(screen.queryByRole("button", { name: "Try Again" })).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Open Console" })).toBeInTheDocument();
      rendered.unmount();
    }
  });

  it("renders Proactive Inbox, settles check-ins honestly, discusses without auto-send, and excludes mobile pairing", async () => {
    const calls: Array<{ path: string; method?: string; body?: unknown }> = [];
    let sendAccepted = false;
    let finishSettled = true;
    const { bridge, sendMessage } = createMockBridge({
      sendConfirmedMessage: vi.fn(async (text: string) => {
        if (!sendAccepted) {
          return false;
        }
        calls.push({ path: "ws:sendConfirmed", body: text });
        return true;
      }),
      apiFetch: vi.fn(async (path: string, init?: RequestInit) => {
        const parsedBody = typeof init?.body === "string" ? JSON.parse(init.body) : undefined;
        calls.push({ path, method: init?.method, body: parsedBody });
        if (path.startsWith("/api/guardian/inbox/attention")) {
          return new Response(
            JSON.stringify({
              items: [
                {
                  id: "inbox-1",
                  source_kind: AttentionSourceKind.GuardianInbox,
                  title: "Review backup alert",
                  summary: "Disk check finished.",
                  state: "open",
                  revision: 3,
                  available_actions: ["accept_followup", "snooze", "dismiss"],
                },
                {
                  id: "inbox-readonly",
                  source_kind: AttentionSourceKind.GuardianInbox,
                  title: "Read only alert",
                  summary: "Stale authority.",
                  state: "snoozed",
                  revision: 2,
                  available_actions: [],
                },
                {
                  id: "coach-checkin-1",
                  source_kind: AttentionSourceKind.CoachCheckin,
                  kind: "morning",
                  day: "2026-12-19",
                  title: "Morning check-in due",
                  summary: "Due check-in ready for Sanctum.",
                  state: "due",
                  revision: 1,
                  available_actions: ["discuss"],
                },
              ],
              unread_count: 3,
              counts_by_source: { guardian_inbox: 2, coach_checkin: 1 },
              degraded_sources: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (path === "/api/guardian/inbox/checkins/claim") {
          return new Response(
            JSON.stringify({ claim: { kind: "morning", day: "2026-12-19", receipt: "rcpt-99" } }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (path === "/api/guardian/inbox/checkins/finish") {
          return new Response(JSON.stringify({ settled: finishSettled }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (path === "/api/guardian/inbox/inbox-1/actions") {
          return new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } });
      }),
    });

    const { unmount } = render(<SeraphPixelApp bridge={bridge} initialView={RpgView.QuestLog} />);
    const inboxCard = await screen.findByTestId("guardian-inbox-card");
    expect(within(inboxCard).getByText("Review backup alert")).toBeInTheDocument();
    const readonlyItem = within(inboxCard).getByText("Read only alert").closest("li")!;
    expect(within(readonlyItem).queryByRole("button", { name: "Accept" })).not.toBeInTheDocument();
    expect(within(readonlyItem).queryByRole("button", { name: "Snooze" })).not.toBeInTheDocument();
    expect(within(readonlyItem).queryByRole("button", { name: "Dismiss" })).not.toBeInTheDocument();

    fireEvent.click(within(inboxCard).getByRole("button", { name: "Accept" }));
    await waitFor(() => {
      const actionCall = calls.find((c) => c.path === "/api/guardian/inbox/inbox-1/actions");
      expect(actionCall?.body).toMatchObject({
        action: "accept_followup",
        expected_revision: 3,
      });
      expect(typeof (actionCall?.body as { idempotency_key?: unknown })?.idempotency_key).toBe("string");
    });

    // When sendConfirmedMessage returns false, claim passes kind/day and finish settles not_started.
    fireEvent.click(within(inboxCard).getByRole("button", { name: "Start Check-In" }));
    await waitFor(() => {
      const claimCall = calls.find((c) => c.path === "/api/guardian/inbox/checkins/claim");
      expect(claimCall?.body).toEqual({ kind: "morning", day: "2026-12-19" });
      const finishCall = calls.find((c) => c.path === "/api/guardian/inbox/checkins/finish");
      expect(finishCall?.body).toEqual({
        kind: "morning",
        day: "2026-12-19",
        receipt: "rcpt-99",
        outcome: "not_started",
      });
    });

    // When finish returns settled: false, surface explicit recovery error and remain on Quest Log.
    sendAccepted = true;
    finishSettled = false;
    fireEvent.click(within(inboxCard).getByRole("button", { name: "Start Check-In" }));
    await waitFor(() => {
      expect(screen.getByText("Check-in reservation could not be settled — refresh and retry.")).toBeInTheDocument();
    });

    const refreshedCard = await screen.findByTestId("guardian-inbox-card");
    const reviewItem = within(refreshedCard).getByText("Review backup alert").closest("li")!;
    fireEvent.click(within(reviewItem).getByRole("button", { name: "Discuss in Chat" }));
    await waitFor(() => {
      expect(screen.getByTestId("sanctum-view")).toBeInTheDocument();
    });
    expect(screen.getByLabelText("Message Seraph")).toHaveValue('Let\'s discuss "Review backup alert": Disk check finished.');
    expect(sendMessage).not.toHaveBeenCalled();
    unmount();

    const mobileCalls: string[] = [];
    const { bridge: mobileBridge } = createMockBridge({
      getMobilePairingStatus: vi.fn(async () => ({
        configured: true,
        origin: "https://jupyter.tailc2cf6a.ts.net",
        pairing_id_prefix: "pair",
      })),
      apiFetch: vi.fn(async (path: string) => {
        mobileCalls.push(path);
        return new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } });
      }),
    });
    render(<SeraphPixelApp bridge={mobileBridge} initialView={RpgView.QuestLog} />);
    await screen.findByTestId("quest-mobile-scope-note");
    expect(screen.queryByTestId("guardian-inbox-card")).not.toBeInTheDocument();
    expect(mobileCalls.some((p) => p.startsWith("/api/guardian/inbox"))).toBe(false);
  });

  it("supports capture preview/discard/upload, manual offline draft replay, and validated notification deep links", async () => {
    const confirmCaptureUpload = vi.fn(async () => "uploaded");
    const discardCapturePreview = vi.fn(async () => true);
    const captureRegionPreview = vi.fn(async () => ({
      capture_token: "cap-tok-1",
      app_name: "Terminal",
      window_title: "zsh",
      byte_len: 2048,
      data_url: "data:image/png;base64,iVBORw0KGgo=",
    }));
    const replayOfflineDraft = vi.fn(async (_id: string) => true);
    const discardOfflineDraft = vi.fn(async (_id: string) => true);
    let drafts = [
      {
        client_msg_id: "draft-1",
        session_id: "s-1",
        text: "Queued offline note",
        created_at_epoch: 1700000000,
      },
    ];
    let notifyHandler: ((deepLink: string) => void) | null = null;
    const { bridge, snapshot } = createMockBridge({
      captureRegionPreview,
      confirmCaptureUpload,
      discardCapturePreview,
      listOfflineDrafts: vi.fn(async () => drafts),
      replayOfflineDraft: vi.fn(async (id: string) => {
        drafts = drafts.filter((d) => d.client_msg_id !== id);
        return replayOfflineDraft(id);
      }),
      discardOfflineDraft: vi.fn(async (id: string) => {
        drafts = drafts.filter((d) => d.client_msg_id !== id);
        return discardOfflineDraft(id);
      }),
      onNotificationClicked: vi.fn((listener) => {
        notifyHandler = listener;
        return () => {
          notifyHandler = null;
        };
      }),
    });
    snapshot.connected = false;

    const { rerender } = render(<SeraphPixelApp bridge={bridge} />);
    await screen.findByTestId("offline-drafts-panel");
    expect(replayOfflineDraft).not.toHaveBeenCalled();

    // Reconnecting MUST NOT auto-replay offline drafts.
    snapshot.connected = true;
    rerender(<SeraphPixelApp bridge={bridge} />);
    expect(replayOfflineDraft).not.toHaveBeenCalled();

    // Explicit tap sends draft.
    fireEvent.click(screen.getByRole("button", { name: "Send Now" }));
    await waitFor(() => {
      expect(replayOfflineDraft).toHaveBeenCalledWith("draft-1");
    });

    // Capture preview -> discard -> capture again -> upload.
    fireEvent.click(screen.getByRole("button", { name: "Capture Region" }));
    const sheet = await screen.findByTestId("capture-preview-sheet");
    expect(sheet).toHaveTextContent("Terminal");
    fireEvent.click(within(sheet).getByRole("button", { name: "Discard" }));
    await waitFor(() => {
      expect(discardCapturePreview).toHaveBeenCalledWith("cap-tok-1");
      expect(screen.queryByTestId("capture-preview-sheet")).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "Capture Region" }));
    const sheet2 = await screen.findByTestId("capture-preview-sheet");
    fireEvent.click(within(sheet2).getByRole("button", { name: "Upload" }));
    await waitFor(() => {
      expect(confirmCaptureUpload).toHaveBeenCalledWith("cap-tok-1");
    });

    // Notification deep-link routing ignores malformed links and navigates valid ones.
    expect(notifyHandler).not.toBeNull();
    notifyHandler!("https://evil.example/steal");
    expect(screen.getByTestId("sanctum-view")).toBeInTheDocument();
    notifyHandler!("seraph://view/armory");
    await waitFor(() => {
      expect(screen.getByTestId("armory-view")).toBeInTheDocument();
    });
    notifyHandler!("seraph://inbox/item-42");
    await waitFor(() => {
      expect(screen.getByTestId("quest-log-view")).toBeInTheDocument();
    });
  });

  it("surfaces offline draft decrypt/read errors instead of silently showing an empty queue", async () => {
    const { bridge } = createMockBridge({
      listOfflineDrafts: vi.fn(async () => {
        throw new Error("offline_drafts_decrypt_failed");
      }),
    });
    render(<SeraphPixelApp bridge={bridge} />);
    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent("Could not unlock offline drafts");
    });
  });

  it("supports Companion and Focus overlay modes with persistence, Alt+Z, Option+Z, and legacy zen fallback", async () => {
    const { bridge, snapshot } = createMockBridge();
    snapshot.voiceError = "Microphone permission denied";
    const { unmount } = render(<SeraphPixelApp bridge={bridge} />);

    // Default mode is Companion with ambient backdrop, Astrolabe canvas, and single chat textbox.
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.Companion);
    expect(screen.getByTestId("companion-ambient-backdrop")).toBeInTheDocument();
    expect(screen.getByTestId("companion-astrolabe-layer")).toBeInTheDocument();
    expect(screen.queryByTestId("overlay-mode-zen")).not.toBeInTheDocument();
    expect(screen.getByTestId("overlay-mode-companion")).toHaveTextContent("Companion");
    expect(screen.getByTestId("overlay-mode-deep_work")).toHaveTextContent("Focus");
    expect(screen.getByRole("log")).toBeInTheDocument();
    expect(screen.getAllByRole("textbox", { name: "Message Seraph" })).toHaveLength(1);

    // Switch to Focus: hides Astrolabe canvas, keeps single composer and critical alert visible.
    fireEvent.click(screen.getByTestId("overlay-mode-deep_work"));
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.DeepWork);
    expect(screen.queryByTestId("companion-astrolabe-layer")).not.toBeInTheDocument();
    expect(screen.getAllByRole("textbox", { name: "Message Seraph" })).toHaveLength(1);
    expect(screen.getByTestId("sanctum-voice-error")).toBeInTheDocument();
    expect(window.localStorage.getItem("seraph.cockpit_overlay_mode")).toBe(CockpitOverlayMode.DeepWork);

    // Alt+Z ignored while focused in composer input.
    const input = screen.getByRole("textbox", { name: "Message Seraph" });
    input.focus();
    fireEvent.keyDown(input, { key: "z", altKey: true });
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.DeepWork);

    // Alt+Z outside input toggles back to Companion.
    fireEvent.keyDown(window, { key: "z", altKey: true });
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.Companion);
    expect(screen.getByTestId("companion-astrolabe-layer")).toBeInTheDocument();

    // macOS Option+Z emits key="Ω" with code="KeyZ" and toggles to Focus.
    fireEvent.keyDown(window, { key: "Ω", code: "KeyZ", altKey: true });
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.DeepWork);

    // Navigating tabs keeps current mode intact.
    fireEvent.click(screen.getByRole("tab", { name: /Work/i }));
    await waitFor(() => expect(screen.getByTestId("quest-log-view")).toBeInTheDocument());
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.DeepWork);
    unmount();

    // Legacy stored "zen" maps cleanly to Companion.
    window.localStorage.setItem("seraph.cockpit_overlay_mode", CockpitOverlayMode.Zen);
    const zenFallback = render(<SeraphPixelApp bridge={bridge} />);
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.Companion);
    zenFallback.unmount();

    // Invalid stored mode falls back safely to Companion.
    window.localStorage.setItem("seraph.cockpit_overlay_mode", "bogus_mode");
    render(<SeraphPixelApp bridge={bridge} />);
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-overlay-mode", CockpitOverlayMode.Companion);
  });

  it("handles mode hud/console toggle without hook-order issues and renders ambient backdrop", async () => {
    const { bridge } = createMockBridge();

    // Hook order safety: toggle mode "hud" -> "console" on the same mounted instance.
    const { rerender } = render(<SeraphPixelApp bridge={bridge} mode="hud" />);
    expect(screen.getByTestId("floating-hud-view")).toBeInTheDocument();
    rerender(<SeraphPixelApp bridge={bridge} mode="console" />);
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-view", RpgView.Sanctum);
    expect(screen.getByTestId("companion-ambient-backdrop")).toBeInTheDocument();
    expect(screen.getByTestId("companion-astrolabe-layer")).toBeInTheDocument();
    expect(screen.queryByTestId("seraph-village-caption")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: /Work/i }));
    await waitFor(() => expect(screen.getByTestId("quest-log-view")).toBeInTheDocument());
    expect(screen.getByTestId("seraph-pixel-app")).toHaveAttribute("data-view", RpgView.QuestLog);
    fireEvent.click(screen.getByRole("tab", { name: /Chat/i }));
    await waitFor(() => expect(screen.getByTestId("sanctum-view")).toBeInTheDocument());
  });

  it("renders desktop-only TopBar HUD toggle without village camera controls", () => {
    const toggleHud = vi.fn(async () => {});
    const { bridge } = createMockBridge({ toggleHud });
    render(<SeraphPixelApp bridge={bridge} />);

    expect(screen.queryByTestId("village-camera-controls")).not.toBeInTheDocument();
    const hudBtn = screen.getByTestId("topbar-hud-toggle");
    fireEvent.click(hudBtn);
    expect(toggleHud).toHaveBeenCalledTimes(1);
  });

  it("derives companion activity labels with escalation priority matching telemetry projection", () => {
    const { snapshot } = createMockBridge();
    // Base companion states (non-redundant when idle & ready)
    expect(deriveCompanionActivityLabel(snapshot, CompanionState.Idle, 0, 0)).toBe("Standing by");
    expect(deriveCompanionActivityLabel(snapshot, CompanionState.Listening, 0, 0)).toBe("Listening");
    expect(deriveCompanionActivityLabel(snapshot, CompanionState.Thinking, 0, 0)).toBe("Thinking");
    expect(deriveCompanionActivityLabel(snapshot, CompanionState.Speaking, 0, 0)).toBe("Speaking");
    expect(deriveCompanionActivityLabel(snapshot, CompanionState.Alert, 0, 0)).toBe("Needs you");

    const runningTool = {
      ...snapshot,
      messages: [
        {
          id: "tool-1",
          kind: MessageKind.Tool,
          content: "",
          timestamp: 1_700_000_005_000,
          toolCard: { id: "tc-1", toolName: "get_goals", summary: "Running", status: "running" as const },
        },
      ],
    };
    const runningToolOffline = { ...runningTool, connected: false };
    const runningToolSignIn = {
      ...runningTool,
      connected: false,
      runtimeStatus: { ready: false, label: "Sign In Needed" },
    };
    const notReadySnapshot = {
      ...snapshot,
      connected: true,
      runtimeStatus: { ready: false, label: "Setup Needed", detail: "Select a model route" },
    };
    const runningToolVoiceErr = { ...runningTool, voiceError: "Mic denied" };

    // Priority: (1) approvals > (2) voiceError > (3) Alert > (4) offline > (5) runtime not ready > (6) running tool > (7) unread > (8) state
    expect(deriveCompanionActivityLabel(runningToolVoiceErr, CompanionState.Alert, 1, 2)).toBe("1 pending approval");
    expect(deriveCompanionActivityLabel(runningToolVoiceErr, CompanionState.Alert, 3, 2)).toBe("3 pending approvals");
    expect(deriveCompanionActivityLabel(runningToolVoiceErr, CompanionState.Alert, 0, 2)).toBe("Voice needs attention");
    expect(deriveCompanionActivityLabel(runningToolOffline, CompanionState.Alert, 0, 2)).toBe("Needs you");
    expect(deriveCompanionActivityLabel(runningToolOffline, CompanionState.Thinking, 0, 2)).toBe("Host disconnected");
    expect(deriveCompanionActivityLabel(runningToolSignIn, CompanionState.Idle, 0, 2)).toBe("Sign In Needed");
    expect(deriveCompanionActivityLabel(notReadySnapshot, CompanionState.Idle, 0, 2)).toBe("Select a model route");
    expect(deriveCompanionActivityLabel(runningTool, CompanionState.Thinking, 0, 2)).toBe("Using Read goals");
    expect(deriveCompanionActivityLabel(snapshot, CompanionState.Idle, 0, 2)).toBe("2 unread in Work");
  });

  it("never shows Ready on Astrolabe canvas or Sanctum header when host is disconnected", () => {
    const { bridge, snapshot } = createMockBridge();
    snapshot.connected = false;
    snapshot.runtimeStatus = { ready: false, label: "Backend Offline" };
    render(<SeraphPixelApp bridge={bridge} />);

    const layer = screen.getByTestId("companion-astrolabe-layer");
    expect(within(layer).getByTestId("sysmap-center-badge")).toHaveTextContent("Offline");
    expect(within(layer).queryByText("Ready")).not.toBeInTheDocument();

    const sanctum = screen.getByTestId("sanctum-view");
    expect(within(sanctum).getByText("Offline")).toBeInTheDocument();
    expect(within(sanctum).queryByText("Ready")).not.toBeInTheDocument();
  });

  it("shows Companion | Focus switch only on Chat and wires ArmoryView bento + System Map inspector CTAs", async () => {
    const openSettings = vi.fn();
    const { bridge } = createMockBridge({ openSettings });
    render(<SeraphPixelApp bridge={bridge} />);

    // Chat (Sanctum) shows Companion | Focus mode switch
    expect(screen.getByTestId("overlay-mode-companion")).toBeInTheDocument();
    expect(screen.getByTestId("overlay-mode-deep_work")).toBeInTheDocument();

    // Navigating to Work hides Companion | Focus switch
    fireEvent.click(screen.getByRole("tab", { name: /Work/i }));
    await waitFor(() => expect(screen.getByTestId("quest-log-view")).toBeInTheDocument());
    expect(screen.queryByTestId("overlay-mode-companion")).not.toBeInTheDocument();
    expect(screen.queryByTestId("overlay-mode-deep_work")).not.toBeInTheDocument();

    // Navigating to System (Armory) keeps Companion | Focus hidden and uses focused subtabs
    fireEvent.click(screen.getByRole("tab", { name: /System/i }));
    await waitFor(() => expect(screen.getByTestId("armory-view")).toBeInTheDocument());
    expect(screen.queryByTestId("overlay-mode-companion")).not.toBeInTheDocument();
    const armoryView = screen.getByTestId("armory-view");
    expect(armoryView).toHaveClass("px-armory-shell");
    const nodesPanel = document.getElementById("system-panel-nodes");
    expect(nodesPanel).toHaveClass("px-armory-panel");
    expect(nodesPanel?.style.display).not.toBe("contents");
    expect(screen.getByTestId("system-tab-starter-packs")).toBeInTheDocument();
    expect(screen.getByTestId("system-tab-mcp")).toBeInTheDocument();
    expect(screen.getByTestId("system-tab-skills")).toBeInTheDocument();
    expect(screen.getByTestId("system-tab-specialists")).toBeInTheDocument();

    // Switch to System Map sub-tab and verify inspector CTAs work
    fireEvent.click(screen.getByTestId("system-tab-map"));
    await waitFor(() => expect(screen.getByTestId("system-map-canvas")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("sysmap-node-model-route"));
    const settingsBtn = screen.getByTestId("sysmap-inspector-settings");
    fireEvent.click(settingsBtn);
    expect(openSettings).toHaveBeenCalledWith(SettingsSection.Model, "model-route");

    const controlsBtn = screen.getByTestId("sysmap-inspector-controls");
    fireEvent.click(controlsBtn);
    await waitFor(() => expect(document.getElementById("system-panel-nodes")).toBeInTheDocument());

    // Returning to Chat restores Companion | Focus switch
    fireEvent.click(screen.getByRole("tab", { name: /Chat/i }));
    await waitFor(() => expect(screen.getByTestId("sanctum-view")).toBeInTheDocument());
    expect(screen.getByTestId("overlay-mode-companion")).toBeInTheDocument();
  });

  it("renders named MCP servers from array /api/mcp/servers payloads instead of numeric indices", async () => {
    const { bridge } = createMockBridge();
    const baseFetch = bridge.apiFetch;
    bridge.apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path.startsWith("/api/mcp/servers")) {
        return new Response(
          JSON.stringify({
            servers: [
              { name: "github", enabled: true, connected: true, tool_count: 12, description: "GitHub MCP" },
              { name: "http-request", enabled: true, connected: false, tool_count: 0, description: "HTTP adapter" },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (path.startsWith("/api/mcp/plugins-config")) {
        return new Response(JSON.stringify({ exists: true, config: { mcp_servers: {} } }), { status: 200 });
      }
      return baseFetch(path, init);
    });

    render(<SeraphPixelApp bridge={bridge} initialView={RpgView.Armory} />);
    fireEvent.click(screen.getByTestId("system-tab-mcp"));
    const panel = await waitFor(() => {
      const el = document.getElementById("system-panel-mcp");
      expect(el).toBeTruthy();
      return el!;
    });
    await waitFor(() => {
      expect(within(panel).getByText("github")).toBeInTheDocument();
      expect(within(panel).getByText("http-request")).toBeInTheDocument();
    });
    const strongLabels = Array.from(panel.querySelectorAll("li strong")).map((el) => el.textContent);
    expect(strongLabels).toContain("github");
    expect(strongLabels).toContain("http-request");
    expect(strongLabels).not.toContain("0");
    expect(strongLabels).not.toContain("1");
  });

  it("routes CommandSearchModal clicks for Routines and Tools (including when already on Armory)", async () => {
    const openSettings = vi.fn();
    const { bridge } = createMockBridge({ openSettings });
    const baseFetch = bridge.apiFetch;
    bridge.apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path.startsWith("/api/catalog/search")) {
        return new Response(
          JSON.stringify({
            total: 3,
            items: [
              {
                id: "routine:morning-briefing",
                kind: "routine",
                title: "Morning Briefing",
                target_view: "quest_log",
                focus_target: "routine:morning-briefing",
              },
              {
                id: "tool:github.search",
                kind: "tool",
                title: "GitHub Search Tool",
                target_view: "armory",
                focus_target: "tool:github.search",
              },
              {
                id: "pack:research-pack",
                kind: "pack",
                title: "Research Pack",
                target_section: "extensions",
                focus_target: "pack:research-pack",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return baseFetch(path, init);
    });

    render(<SeraphPixelApp bridge={bridge} />);

    // 1. Routine search result -> navigates to Work -> Routines tab
    fireEvent.click(screen.getByTestId("topbar-search-button"));
    const routineResult = await screen.findByTestId("search-result-routine:morning-briefing");
    fireEvent.click(within(routineResult).getByRole("button"));
    await waitFor(() => expect(screen.getByTestId("quest-log-view")).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /Routines/i })).toHaveAttribute("aria-selected", "true");

    // 2. Navigate to System (Armory, default Nodes & Hardware subtab), then click Tool search result -> switches to MCP & Tools
    fireEvent.click(screen.getByRole("tab", { name: /System/i }));
    await waitFor(() => expect(screen.getByTestId("system-tab-nodes")).toHaveAttribute("aria-selected", "true"));

    fireEvent.click(screen.getByTestId("topbar-search-button"));
    const toolResult = await screen.findByTestId("search-result-tool:github.search");
    fireEvent.click(within(toolResult).getByRole("button"));
    await waitFor(() => expect(screen.getByTestId("system-tab-mcp")).toHaveAttribute("aria-selected", "true"));

    // 3. Pack search result -> opens Settings Extensions with pack focus target
    fireEvent.click(screen.getByTestId("topbar-search-button"));
    const packResult = await screen.findByTestId("search-result-pack:research-pack");
    fireEvent.click(within(packResult).getByRole("button"));
    expect(openSettings).toHaveBeenCalledWith(SettingsSection.Extensions, "pack:research-pack");
  });

  it("hides retracted plaintext when StreamVerificationState is ReceiptFailed and gates missing-toolName HUD approvals", async () => {
    const { bridge, snapshot } = createMockBridge();
    snapshot.messages = [
      {
        id: "msg-retracted",
        kind: MessageKind.Agent,
        content: "SECRET_UNVERIFIED_PLAINTEXT_MUST_NOT_RENDER",
        timestamp: 1_700_000_010_000,
        verificationState: StreamVerificationState.ReceiptFailed,
      },
    ];
    const { unmount } = render(<SeraphPixelApp bridge={bridge} />);
    expect(await screen.findByTestId("stream-verification-badge")).toHaveTextContent(
      "Verification failed — retracted",
    );
    expect(screen.getByTestId("retracted-stream-message")).toBeInTheDocument();
    expect(screen.queryByText(/SECRET_UNVERIFIED_PLAINTEXT_MUST_NOT_RENDER/)).not.toBeInTheDocument();
    unmount();

    // HUD must also suppress retracted plaintext on ReceiptFailed
    const { unmount: unmountHudRetracted } = render(<SeraphPixelApp bridge={bridge} mode="hud" />);
    expect(await screen.findByTestId("hud-retracted-stream-message")).toHaveAttribute("role", "alert");
    expect(screen.getByTestId("hud-retracted-stream-message")).toHaveTextContent(
      "Verification failed — retracted",
    );
    expect(screen.queryByText(/SECRET_UNVERIFIED_PLAINTEXT_MUST_NOT_RENDER/)).not.toBeInTheDocument();
    unmountHudRetracted();

    // Missing toolName approval in HUD must fail closed to Review in Settings
    snapshot.messages = [
      {
        id: "apr-missing-tool",
        kind: MessageKind.Approval,
        content: "Unknown action",
        timestamp: 1_700_000_011_000,
        approvalId: "apr-unk-1",
        riskLevel: "high",
      },
    ];
    render(<SeraphPixelApp bridge={bridge} mode="hud" />);
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Review in Settings" })).toBeInTheDocument();
  });
});

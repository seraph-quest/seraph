import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { useChatStore } from "./stores/chatStore";

vi.mock("./hooks/useWebSocket", () => ({
  useWebSocket: () => ({
    sendMessage: vi.fn(async () => true),
    skipOnboarding: vi.fn(async () => true),
  }),
  resolveWebSocketUrl: (url: string) => url,
}));

vi.mock("./hooks/useVoiceMode", () => ({
  useVoiceMode: () => ({
    voiceState: "idle",
    speakEnabled: true,
    ttsVoice: "af_heart",
    ttsSpeed: 1.0,
    voiceLanguage: "auto",
    voiceError: null,
    micSupported: false,
    isPlayingAudio: false,
    toggleSpeak: vi.fn(),
    setVoiceSettings: vi.fn(),
    toggleMic: vi.fn(),
    bargeIn: vi.fn(),
  }),
}));

vi.mock("./components/auth/OperatorAuthGate", () => ({
  OperatorAuthGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useOptionalOperatorAuth: () => null,
  isLocalNoLoginSession: () => false,
  LocalNoLoginBadge: () => null,
}));

vi.mock("./components/SettingsPanel", () => ({
  SettingsPanel: () => {
    const open = useChatStore((s) => s.settingsPanelOpen);
    return open ? <div data-testid="mock-settings-panel">Settings Open</div> : null;
  },
}));

describe("Consolidated Pixel-UI Web App", () => {
  beforeEach(() => {
    useChatStore.setState({
      messages: [],
      sessionId: null,
      sessions: [],
      connectionStatus: "connected",
      isAgentBusy: false,
      settingsPanelOpen: false,
      themePreference: "dark",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/sessions")) {
          return new Response(JSON.stringify([]), { status: 200 });
        }
        if (url.includes("/api/runtime/status")) {
          return new Response(
            JSON.stringify({
              effective_runtime: {
                inference_ready: false,
                inference_readiness: { status: "configuration_required", reasons: ["No model configured"] },
              },
              chat_runtime: { loop: "ready" },
              management_only: { active: false },
            }),
            { status: 200 },
          );
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.history.replaceState({}, "", "/");
  });

  it("renders @seraph/pixel-ui 4-view console with single chat and Settings trigger", async () => {
    render(<App />);
    expect(screen.getByTestId("seraph-pixel-app")).toBeInTheDocument();
    expect(screen.getByTestId("sanctum-view")).toBeInTheDocument();
    expect(screen.getAllByRole("textbox")).toHaveLength(1);

    expect(screen.getByRole("tab", { name: /Chat/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Work/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Memory/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /System/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Settings/i }));
    await waitFor(() => {
      expect(screen.getByTestId("settings-drawer")).toBeInTheDocument();
    });
    expect(screen.queryByTestId("mock-settings-panel")).not.toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getAllByText("Setup Needed").length).toBeGreaterThan(0);
    });
  });

  it("opens unified SettingsDrawer on Connectors when ?settings=connectors is set and ignores ?settings=invalid", async () => {
    window.history.replaceState({}, "", "/?settings=connectors");
    const { unmount } = render(<App />);
    await waitFor(() => {
      expect(screen.getByTestId("settings-drawer")).toBeInTheDocument();
      expect(screen.getByTestId("connectors-tab")).toBeInTheDocument();
    });
    unmount();

    useChatStore.setState({ settingsPanelOpen: false });
    window.history.replaceState({}, "", "/?settings=invalid");
    render(<App />);
    expect(screen.getByTestId("seraph-pixel-app")).toBeInTheDocument();
    expect(screen.queryByTestId("settings-drawer")).not.toBeInTheDocument();
  });

  it("renders FloatingHudView when ?mode=hud is set without chrome leak", () => {
    window.history.replaceState({}, "", "/?mode=hud");
    const { unmount } = render(<App />);
    expect(screen.getByTestId("floating-hud-view")).toBeInTheDocument();
    expect(document.documentElement).toHaveClass("px-hud-document");
    unmount();
    expect(document.documentElement).not.toHaveClass("px-hud-document");
  });
});

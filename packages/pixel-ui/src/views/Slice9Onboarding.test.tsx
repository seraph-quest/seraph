import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CheckupActionKind,
  CheckupStatus,
  CompanionState,
  HostPlatform,
  SttBackendMode,
  ThemeMode,
  type EdgeRuntimeStatus,
} from "../types";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import { SanctumView } from "./SanctumView";
import { SeraphPixelApp } from "./SeraphPixelApp";
import { CheckupPanel } from "../components/CheckupPanel";
import { SetupWizardModal } from "../components/SetupWizardModal";

afterEach(() => {
  cleanup();
});

function baseSnapshot(overrides: Partial<ChatSnapshot> = {}): ChatSnapshot {
  return {
    messages: [],
    sessions: [],
    sessionId: null,
    connected: true,
    busy: false,
    runtimeStatus: { ready: true, label: "Seraph Ready" },
    theme: ThemeMode.Night,
    speakEnabled: true,
    voiceState: CompanionState.Idle,
    voiceRms: 0,
    partialTranscript: "",
    voiceError: null,
    ttsVoice: "af_heart",
    ttsSpeed: 1.0,
    voiceLanguage: "auto",
    ...overrides,
  };
}

function baseEdgeStatus(overrides: Partial<EdgeRuntimeStatus> = {}): EdgeRuntimeStatus {
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    sttMode: SttBackendMode.AppleSpeechOnDevice,
    whisperkitAvailable: false,
    appleSpeechAvailable: true,
    edgePaired: false,
    edgeDaemonRunning: false,
    mcpBridgeRunning: false,
    backendOrigin: "https://jupyter.tailc2cf6a.ts.net",
    hotkey: "Option+Space",
    lastHudPopMs: null,
    setupCompleted: true,
    hotkeyRegistered: true,
    hotkeyError: null,
    micPermission: "granted",
    speechPermission: "granted",
    ...overrides,
  };
}

function makeBridge(overrides: Partial<SeraphHostBridge> = {}): SeraphHostBridge {
  const snap = baseSnapshot();
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch: vi.fn(async () => new Response(JSON.stringify([]), { status: 200 })),
    getSnapshot: () => snap,
    subscribe: () => () => {},
    sendMessage: vi.fn(async () => {}),
    selectSession: vi.fn(async () => {}),
    newSession: vi.fn(),
    refreshRuntimeStatus: vi.fn(async () => {}),
    setTheme: vi.fn(),
    startVoiceInput: vi.fn(async () => {}),
    stopVoiceInput: vi.fn(async () => {}),
    bargeIn: vi.fn(async () => {}),
    setSpeakEnabled: vi.fn(async () => {}),
    setVoiceSettings: vi.fn(async () => {}),
    ...overrides,
  };
}

describe("Slice 9 onboarding, checkup, voice catalog & pairing link UX", () => {
  it("renders friendly voice labels, mismatch warning, and gates Hear sample on sidecar availability", async () => {
    const previewVoiceSample = vi.fn(async () => {});
    let voiceAvailable = false;
    const apiFetch = vi.fn(async (path: string) => {
      if (path.includes("/api/voice/status")) {
        return new Response(
          JSON.stringify({
            available: voiceAvailable,
            voices: ["af_heart", "ff_siwis"],
            voice_metadata: [
              {
                id: "af_heart",
                label: "Heart (Warm US)",
                accent: "American",
                tone: "Warm & expressive",
                primary_locale: "en",
                supported_locales: ["en"],
              },
              {
                id: "ff_siwis",
                label: "Siwis (French)",
                accent: "French",
                tone: "Natural & smooth",
                primary_locale: "fr",
                supported_locales: ["fr"],
              },
            ],
          }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify([]), { status: 200 });
    });

    const bridge = makeBridge({ apiFetch, previewVoiceSample });
    const { rerender } = render(
      <SanctumView
        bridge={bridge}
        snapshot={baseSnapshot({ ttsVoice: "af_heart", voiceLanguage: "fr" })}
      />,
    );

    // Voice tray starts collapsed with warning dot badge; expand to tune voice & hear sample.
    expect(screen.queryByTestId("voice-settings-tray")).toBeNull();
    expect(screen.getByTestId("voice-warning-dot")).toBeTruthy();
    fireEvent.click(screen.getByTestId("voice-tray-toggle"));
    expect(screen.getByTestId("voice-settings-tray")).toBeTruthy();

    expect(await screen.findByRole("option", { name: "Heart (Warm US) — Warm & expressive" })).toBeTruthy();
    expect(screen.getByTestId("voice-language-mismatch").textContent).toContain("EN");
    expect(screen.getByTestId("voice-language-mismatch").textContent).toContain("FR");

    const sampleBtn = screen.getByRole("button", { name: "Hear sample" }) as HTMLButtonElement;
    expect(sampleBtn.disabled).toBe(true);
    expect(previewVoiceSample).not.toHaveBeenCalled();

    // Flip sidecar to available and re-trigger via connected toggle
    voiceAvailable = true;
    rerender(
      <SanctumView
        bridge={bridge}
        snapshot={baseSnapshot({ ttsVoice: "af_heart", voiceLanguage: "fr", connected: false })}
      />,
    );
    rerender(
      <SanctumView
        bridge={bridge}
        snapshot={baseSnapshot({ ttsVoice: "af_heart", voiceLanguage: "fr", connected: true })}
      />,
    );

    await waitFor(() => {
      expect((screen.getByRole("button", { name: "Hear sample" }) as HTMLButtonElement).disabled).toBe(false);
    });
    // Never auto-plays before click.
    expect(previewVoiceSample).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Hear sample" }));
    await waitFor(() => {
      expect(previewVoiceSample).toHaveBeenCalledTimes(1);
    });
    expect(previewVoiceSample).toHaveBeenCalledWith(
      expect.objectContaining({ voice: "af_heart", speed: 1.0, language: "fr" }),
    );
  });

  it("walks SetupWizardModal 4 steps with zero inference calls and persists setupCompleted", async () => {
    const updateHudConfig = vi.fn(async () => baseEdgeStatus({ setupCompleted: true }));
    const openSystemSettings = vi.fn(async () => true);
    const apiFetch = vi.fn(async (path: string) => {
      if (path.includes("/api/runtime/status")) {
        return new Response(
          JSON.stringify({ effective_runtime: { inference_ready: false } }),
          { status: 200 },
        );
      }
      if (path.includes("/api/model-fabric/local-packs")) {
        return new Response(
          JSON.stringify({
            default_provider: "near_tee",
            default_slots_disabled: true,
            opt_in_only: true,
            silent_fallback_to_near_ai: false,
            packs: [],
            local_onnx_bundles: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (path.includes("/api/voice/status")) {
        return new Response(JSON.stringify({ available: false, voices: [] }), { status: 200 });
      }
      throw new Error(`Unexpected call: ${path}`);
    });
    const bridge = makeBridge({
      apiFetch,
      updateHudConfig,
      openSystemSettings,
      desktopLogin: vi.fn(async () => true),
    });

    const onClose = vi.fn();
    render(
      <SetupWizardModal
        bridge={bridge}
        snapshot={baseSnapshot({ connected: true })}
        edgeStatus={baseEdgeStatus({
          setupCompleted: false,
          hotkeyError: "Option+Space conflict",
          speechPermission: "denied",
        })}
        open
        onClose={onClose}
      />,
    );

    expect(screen.getByTestId("wizard-step-host")).toBeTruthy();
    expect(screen.getByTestId("wizard-already-signed-in")).toBeTruthy();
    expect(screen.queryByLabelText("Your Seraph password")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with a different password" }));
    expect(screen.getByLabelText("Your Seraph password")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByTestId("wizard-step-ai")).toBeTruthy();
    expect(screen.getByText("Private Cloud (NEAR AI)")).toBeTruthy();
    expect(screen.getByText("My Own Server")).toBeTruthy();
    expect(await screen.findByTestId("local-model-pack-card")).toBeTruthy();
    expect(screen.getByTestId("local-model-pack-default-notice")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(await screen.findByTestId("wizard-step-voice")).toBeTruthy();
    expect(screen.getByText("Option+Space conflict")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Open System Settings" }));
    expect(openSystemSettings).toHaveBeenCalledWith("speech");
    expect((screen.getByRole("button", { name: "Hear sample" }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByTestId("wizard-step-pair")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Finish Setup" }));
    await waitFor(() => {
      expect(updateHudConfig).toHaveBeenCalledWith({ setupCompleted: true });
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(apiFetch.mock.calls.some((call) => String(call[0]).includes("/tts"))).toBe(false);
    expect(apiFetch.mock.calls.some((call) => String(call[0]).includes("/chat"))).toBe(false);
    expect(apiFetch.mock.calls.some((call) => String(call[0]).includes("/install"))).toBe(false);
    expect(apiFetch.mock.calls.some((call) => String(call[0]).includes("/start"))).toBe(false);
  });

  it("renders CheckupPanel calm rows, collapsed technical details, and respects mobile lockout", async () => {
    const onOpenModelSettings = vi.fn();
    const bridge = makeBridge({
      apiFetch: vi.fn(async () =>
        new Response(
          JSON.stringify({
            overall_status: CheckupStatus.Warn,
            generated_at: "2026-12-19T06:00:00Z",
            rows: [
              {
                id: "host",
                label: "Host & Session",
                status: CheckupStatus.Ok,
                summary: "Connected and signed in.",
                action: CheckupActionKind.None,
              },
              {
                id: "ai_route",
                label: "AI Model Route",
                status: CheckupStatus.Warn,
                summary: "Choose an AI route.",
                action: CheckupActionKind.OpenModelSettings,
                action_label: "Open Model Settings",
              },
            ],
            technical_details: { host: { version: "2026.12.2" } },
          }),
          { status: 200 },
        ),
      ),
    });

    render(<CheckupPanel bridge={bridge} onOpenModelSettings={onOpenModelSettings} />);
    expect(await screen.findByTestId("checkup-row-host")).toBeTruthy();
    expect(screen.getByTestId("checkup-row-ai_route")).toBeTruthy();
    const details = screen.getByTestId("checkup-technical-details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Open Model Settings" }));
    expect(onOpenModelSettings).toHaveBeenCalledTimes(1);

    cleanup();
    const mobileBridge = makeBridge({
      getMobilePairingStatus: vi.fn(async () => ({
        configured: true,
        origin: "https://jupyter.tailc2cf6a.ts.net",
        pairing_id_prefix: "pairing-1234",
      })),
    });
    render(<CheckupPanel bridge={mobileBridge} />);
    expect(await screen.findByTestId("checkup-mobile-lockout")).toBeTruthy();
  });

  it("shows hotkey-conflict banner, auto-opens wizard when unauthenticated and setupCompleted=false, and confirms seraph://pair#", async () => {
    const holder: { listener: ((link: string) => void) | null } = { listener: null };
    const saveMobilePairing = vi.fn(async () => ({
      configured: true,
      origin: "https://jupyter.tailc2cf6a.ts.net",
      pairing_id_prefix: "pairing-abcd",
    }));
    const disconnected = baseSnapshot({ connected: false });
    const bridge = makeBridge({
      getSnapshot: () => disconnected,
      getEdgeStatus: vi.fn(async () =>
        baseEdgeStatus({
          setupCompleted: false,
          hasOperatorSession: false,
          hotkeyError: "Talk key Option+Space is busy.",
        }),
      ),
      onPairingLink: (listener) => {
        holder.listener = listener;
        return () => {
          holder.listener = null;
        };
      },
      previewMobilePairingInput: vi.fn(async () => ({
        configured: true,
        origin: "https://jupyter.tailc2cf6a.ts.net",
        pairing_id_prefix: "pairing-abcd",
      })),
      saveMobilePairing,
    });

    render(<SeraphPixelApp bridge={bridge} mode="console" />);

    expect(await screen.findByTestId("hotkey-conflict-banner")).toBeTruthy();
    expect(await screen.findByTestId("setup-wizard-modal")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTestId("setup-wizard-modal")).toBeNull();

    expect(holder.listener).not.toBeNull();
    holder.listener?.("seraph://pair#v=1&data=fake");
    expect(await screen.findByTestId("pairing-link-confirm-modal")).toBeTruthy();
    expect(screen.getByText("Pair with https://jupyter.tailc2cf6a.ts.net?")).toBeTruthy();
    expect(saveMobilePairing).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Confirm Pairing" }));
    await waitFor(() => {
      expect(saveMobilePairing).toHaveBeenCalledWith("seraph://pair#v=1&data=fake");
    });
    expect(screen.queryByTestId("pairing-link-confirm-modal")).toBeNull();
  });

  it("does not auto-open SetupWizardModal when already signed in and persists setupCompleted on Close", async () => {
    const bridge = makeBridge({
      getEdgeStatus: vi.fn(async () =>
        baseEdgeStatus({ setupCompleted: false, hasOperatorSession: true }),
      ),
    });
    const { unmount } = render(<SeraphPixelApp bridge={bridge} mode="console" />);
    await waitFor(() => {
      expect(bridge.getEdgeStatus).toHaveBeenCalled();
    });
    expect(screen.queryByTestId("setup-wizard-modal")).toBeNull();
    unmount();

    const updateHudConfig = vi.fn(async () => baseEdgeStatus({ setupCompleted: true }));
    const onClose = vi.fn();
    render(
      <SetupWizardModal
        bridge={makeBridge({ updateHudConfig })}
        snapshot={baseSnapshot({ connected: true })}
        edgeStatus={baseEdgeStatus({ setupCompleted: false, hasOperatorSession: true })}
        open
        onClose={onClose}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => {
      expect(updateHudConfig).toHaveBeenCalledWith({ setupCompleted: true });
    });
    expect(onClose).toHaveBeenCalledTimes(1);

    cleanup();
    const escUpdate = vi.fn(async () => baseEdgeStatus({ setupCompleted: true }));
    const escClose = vi.fn();
    render(
      <SetupWizardModal
        bridge={makeBridge({ updateHudConfig: escUpdate })}
        snapshot={baseSnapshot({ connected: true })}
        edgeStatus={baseEdgeStatus({ setupCompleted: false, hasOperatorSession: true })}
        open
        onClose={escClose}
      />,
    );
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(escUpdate).toHaveBeenCalledWith({ setupCompleted: true });
      expect(escClose).toHaveBeenCalledTimes(1);
    });

    cleanup();
    const failingUpdate = vi.fn(async () => {
      throw new Error("disk full");
    });
    const failClose = vi.fn();
    render(
      <SetupWizardModal
        bridge={makeBridge({ updateHudConfig: failingUpdate })}
        snapshot={baseSnapshot({ connected: true })}
        edgeStatus={baseEdgeStatus({ setupCompleted: false, hasOperatorSession: true })}
        open
        onClose={failClose}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => {
      expect(failingUpdate).toHaveBeenCalledWith({ setupCompleted: true });
      expect(failClose).toHaveBeenCalledTimes(1);
    });
  });

  it("drops an in-flight pairing QR response if window blurs before it resolves", async () => {
    let resolvePost!: (resp: Response) => void;
    const bridge = makeBridge({
      apiFetch: vi.fn(async (path: string) => {
        if (path.includes("/api/nodes/pairings/coach-phone")) {
          return new Promise<Response>((resolve) => {
            resolvePost = resolve;
          });
        }
        return new Response(JSON.stringify({}), { status: 200 });
      }),
    });

    render(
      <SetupWizardModal
        bridge={bridge}
        snapshot={baseSnapshot()}
        edgeStatus={baseEdgeStatus({ backendOrigin: "https://jupyter.tailc2cf6a.ts.net" })}
        open
        onClose={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: /Pair iPhone/i }));
    fireEvent.click(await screen.findByRole("button", { name: "Generate iPhone QR" }));
    fireEvent.blur(window);
    resolvePost(
      new Response(
        JSON.stringify({ pairing_id: "pairing-late", credential: "late-secret" }),
        { status: 200 },
      ),
    );
    await Promise.resolve();
    await Promise.resolve();
    expect(screen.queryByTestId("wizard-pairing-qr")).toBeNull();
    expect((screen.getByRole("button", { name: "Generate iPhone QR" }) as HTMLButtonElement).disabled).toBe(false);
  });
});

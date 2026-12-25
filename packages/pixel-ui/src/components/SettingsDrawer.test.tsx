// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  SettingsSection,
  ThemeMode,
  type ChatSnapshot,
  type SeraphHostBridge,
} from "../index";
import { SettingsDrawer } from "./SettingsDrawer";

afterEach(cleanup);

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeBridge(overrides: Partial<SeraphHostBridge> = {}): SeraphHostBridge {
  const snapshot: ChatSnapshot = {
    messages: [],
    sessions: [],
    sessionId: "sess-1",
    connected: true,
    busy: false,
    runtimeStatus: { ready: true, label: "Ready" },
    theme: ThemeMode.Night,
    speakEnabled: false,
    voiceState: CompanionState.Idle,
    voiceRms: 0,
    partialTranscript: "",
    voiceError: null,
  };
  return {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,
    apiFetch: vi.fn(async () => jsonResp({})),
    getSnapshot: () => snapshot,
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
    ...overrides,
  };
}

describe("SettingsDrawer unified parity sections", () => {
  it("navigates from GitHub ownership_required CTA in Connectors directly to AccountRecoverySection in Security", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/capabilities/github/activity") {
        return jsonResp({
          ownership_required: true,
          message: "No ownership identity linked",
          source: { state: "off" },
        });
      }
      if (path === "/api/auth/session") {
        return jsonResp({ session_id: "s-1", operator_identity_id: null, local_no_login: false });
      }
      if (path.startsWith("/api/approvals/pending")) return jsonResp([]);
      if (path === "/api/vault/keys") return jsonResp([]);
      if (path === "/api/connectors") return jsonResp({ connectors: [] });
      if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
      if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
      if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0 });
      if (path === "/api/telegram/status") return jsonResp({ configured: false });
      if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
      return jsonResp({});
    });

    function Harness() {
      const [section, setSection] = useState<SettingsSection>(SettingsSection.Connectors);
      return (
        <SettingsDrawer
          bridge={makeBridge({ apiFetch })}
          open={true}
          section={section}
          onSectionChange={setSection}
          onClose={vi.fn()}
        />
      );
    }

    render(<Harness />);
    await waitFor(() => expect(screen.getByTestId("github-setup-ownership-btn")).toBeTruthy());
    fireEvent.click(screen.getByTestId("github-setup-ownership-btn"));

    await waitFor(() => expect(screen.getByTestId("account-recovery-section")).toBeTruthy());
    expect(screen.getByTestId("account-recovery-section").getAttribute("data-focused")).toBe("true");
  });

  it("creates Mac/Linux Node and iPhone pairings from the Devices tab", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/nodes/pairings/desktop-daemon" && method === "POST") {
        return jsonResp({
          pairing_id: "pair-mac-1",
          device_id: "dev-mac-1",
          label: "Mac",
          credential: "cred-mac-secret",
        });
      }
      if (path === "/api/nodes/pairings/coach-phone" && method === "POST") {
        return jsonResp({
          pairing_id: "pair-ios-1",
          label: "iPhone",
          credential: "cred-ios-secret",
        });
      }
      if (path === "/api/nodes/mesh") return jsonResp({ nodes: [] });
      return jsonResp({ pairings: [] });
    });

    render(
      <SettingsDrawer
        bridge={makeBridge({
          apiFetch,
          getEdgeStatus: vi.fn(async () => ({
            platform: HostPlatform.TauriMacos,
            audioOwnership: AudioOwnership.Native,
            sttMode: "jupyter_remote_ws" as never,
            whisperkitAvailable: false,
            appleSpeechAvailable: false,
            edgePaired: true,
            edgeDaemonRunning: true,
            mcpBridgeRunning: false,
            backendOrigin: "https://seraph.tail.ts.net",
            hotkey: "Option+Space",
            lastHudPopMs: null,
          })),
        })}
        open={true}
        section={SettingsSection.Devices}
        onSectionChange={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    await waitFor(() => expect(screen.getByTestId("device-pairing-cards")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: /Pair Mac \/ Linux Node/i }));
    await waitFor(() => expect(screen.getByTestId("fresh-node-credential").textContent).toBe("cred-mac-secret"));

    fireEvent.click(screen.getByRole("button", { name: /Pair iPhone/i }));
    await waitFor(() => expect(screen.getByTestId("fresh-iphone-code").textContent).toContain("cred-ios-secret"));

    expect(calls.some((c) => c.path === "/api/nodes/pairings/desktop-daemon" && c.method === "POST")).toBe(true);
    expect(calls.some((c) => c.path === "/api/nodes/pairings/coach-phone" && c.method === "POST")).toBe(true);
  });

  it("refuses iPhone pairing on non-HTTPS origin and drops in-flight node credential if window blurs", async () => {
    let resolveNodePost!: (resp: Response) => void;
    const nodePostPromise = new Promise<Response>((resolve) => {
      resolveNodePost = resolve;
    });
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/nodes/pairings/desktop-daemon" && init?.method === "POST") {
        return nodePostPromise;
      }
      if (path === "/api/nodes/mesh") return jsonResp({ nodes: [] });
      return jsonResp({ pairings: [] });
    });

    render(
      <SettingsDrawer
        bridge={makeBridge({
          apiFetch,
          getEdgeStatus: vi.fn(async () => ({
            platform: HostPlatform.TauriMacos,
            audioOwnership: AudioOwnership.Native,
            sttMode: "jupyter_remote_ws" as never,
            whisperkitAvailable: false,
            appleSpeechAvailable: false,
            edgePaired: true,
            edgeDaemonRunning: true,
            mcpBridgeRunning: false,
            backendOrigin: "http://127.0.0.1:8004",
            hotkey: "Option+Space",
            lastHudPopMs: null,
          })),
        })}
        open={true}
        section={SettingsSection.Devices}
        onSectionChange={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    await waitFor(() => expect(screen.getByTestId("device-pairing-cards")).toBeTruthy());

    // Non-HTTPS origin must refuse iPhone pairing without calling POST
    fireEvent.click(screen.getByRole("button", { name: /Pair iPhone/i }));
    await waitFor(() =>
      expect(screen.getByTestId("device-pairing-error").textContent).toContain("HTTPS Seraph host origin"),
    );
    expect(screen.queryByTestId("fresh-iphone-pairing")).toBeNull();

    // Blur while node pairing POST is in flight must drop the freshly minted credential
    fireEvent.click(screen.getByRole("button", { name: /Pair Mac \/ Linux Node/i }));
    fireEvent(window, new Event("blur"));
    resolveNodePost(
      jsonResp({
        pairing_id: "pair-mac-blur",
        device_id: "dev-mac-blur",
        label: "Mac",
        credential: "cred-should-be-dropped",
      }),
    );
    await waitFor(() =>
      expect((screen.getByRole("button", { name: /Pair Mac \/ Linux Node/i }) as HTMLButtonElement).disabled).toBe(false),
    );
    expect(screen.queryByTestId("fresh-node-pairing")).toBeNull();
  });

  it("renders Open protected review button for connector.send approval when handler is provided", async () => {
    const onOpenProtectedReview = vi.fn();
    const apiFetch = vi.fn(async (path: string) => {
      if (path.startsWith("/api/approvals/pending")) {
        return jsonResp([
          { id: "ap-1", tool_name: "connector.send", risk_level: "high", summary: "Send email" },
        ]);
      }
      if (path === "/api/vault/keys") return jsonResp([]);
      if (path === "/api/auth/session") return jsonResp({ session_id: "s-1", operator_identity_id: "op_1" });
      return jsonResp({});
    });

    render(
      <SettingsDrawer
        bridge={makeBridge({ apiFetch })}
        open={true}
        section={SettingsSection.Security}
        onSectionChange={vi.fn()}
        onClose={vi.fn()}
        onOpenProtectedReview={onOpenProtectedReview}
      />,
    );

    const btn = await screen.findByTestId("open-protected-review-btn");
    fireEvent.click(btn);
    expect(onOpenProtectedReview).toHaveBeenCalledTimes(1);
    expect(onOpenProtectedReview.mock.calls[0]?.[0]?.id).toBe("ap-1");
  });

  it("resets .px-drawer-body scrollTop to 0 when switching settings tabs", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/runtime/status") {
        return jsonResp({ effective_runtime: { inference_ready: true, model_label: "test-model" } });
      }
      if (path === "/api/settings/model-fabric") {
        return jsonResp({
          configuration_status: "ready",
          egress_revision: 1,
          own_server: { status: "not_configured", base_url: "" },
          near_tee: { configured: false, key_present: false, slots: {} },
        });
      }
      return jsonResp({ mode: "balanced" });
    });

    function Harness() {
      const [section, setSection] = useState<SettingsSection>(SettingsSection.General);
      return (
        <SettingsDrawer
          bridge={makeBridge({ apiFetch })}
          open={true}
          section={section}
          onSectionChange={(next) => setSection(next)}
          onClose={vi.fn()}
        />
      );
    }

    const { container } = render(<Harness />);
    const drawerBody = container.querySelector(".px-drawer-body") as HTMLDivElement;
    expect(drawerBody).toBeTruthy();

    drawerBody.scrollTop = 240;
    expect(drawerBody.scrollTop).toBe(240);

    fireEvent.click(screen.getByRole("tab", { name: "Model" }));
    await waitFor(() => expect(screen.getByTestId("settings-model-tab")).toBeTruthy());
    expect(drawerBody.scrollTop).toBe(0);
  });
});

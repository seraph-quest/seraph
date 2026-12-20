import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DeviceMeshGrid } from "./DeviceMeshGrid";
import { SettingsDrawer } from "./SettingsDrawer";
import { ArmoryView } from "../views/ArmoryView";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  MeshNodeKind,
  MeshNodeStatus,
  MeshPlatform,
  SettingsSection,
  ThemeMode,
} from "../types";

const SNAPSHOT: ChatSnapshot = {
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

function makeBridge(
  apiFetch: SeraphHostBridge["apiFetch"],
  overrides: Partial<SeraphHostBridge> = {},
): SeraphHostBridge {
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch,
    getSnapshot: () => SNAPSHOT,
    subscribe: () => () => {},
    sendMessage: async () => {},
    selectSession: async () => {},
    newSession: () => {},
    refreshRuntimeStatus: async () => {},
    setTheme: () => {},
    startVoiceInput: async () => {},
    stopVoiceInput: async () => {},
    bargeIn: async () => {},
    setSpeakEnabled: async () => {},
    ...overrides,
  };
}

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("DeviceMeshGrid", () => {
  it("renders nothing and fires zero fetches when mobileLocked is not false", () => {
    const apiFetch = vi.fn();
    const { container, rerender } = render(
      <DeviceMeshGrid bridge={makeBridge(apiFetch)} mobileLocked={null} />,
    );
    expect(container.firstChild).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();

    rerender(<DeviceMeshGrid bridge={makeBridge(apiFetch)} mobileLocked={true} />);
    expect(container.firstChild).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("renders nodes, pings dispatchable nodes, revokes desktop with pairing_id and phones, and retries on error", async () => {
    let failFirst = true;
    const posts: Array<{ path: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push({ path, body: JSON.parse(String(init.body ?? "{}")) });
        if (path.endsWith("/dispatch")) {
          return jsonResp({
            node_id: "mac-1",
            action: "ping",
            status: "completed",
            checked_at: "2026-12-19T22:00:00Z",
            node_status: "online",
            tool_name: null,
            server_name: null,
            output: null,
            capabilities: ["media.ingest"],
            mcp_servers: ["apple-edge"],
            reason_code: null,
          });
        }
        return jsonResp({ revoked: true });
      }
      if (failFirst) {
        failFirst = false;
        return jsonResp({ detail: "temporary error" }, 503);
      }
      return jsonResp({
        generated_at: "2026-12-19T22:00:00Z",
        online_count: 2,
        total_count: 3,
        nodes: [
          {
            node_id: "core-host",
            label: "Seraph Core Host",
            kind: MeshNodeKind.CoreHost,
            platform: MeshPlatform.Linux,
            status: MeshNodeStatus.Online,
            paired: true,
            revoked: false,
            can_dispatch: true,
            can_revoke: false,
            action_authority: true,
            capabilities: ["chat", "mcp.core"],
            mcp_servers: ["github"],
            last_seen_at: "2026-12-19T22:00:00Z",
            degraded_state: null,
            spool_count: 0,
            spool_bytes: 0,
            extension_id: null,
            reference: null,
            pairing_id: null,
          },
          {
            node_id: "mac-1",
            label: "Work Mac",
            kind: MeshNodeKind.DesktopDaemon,
            platform: MeshPlatform.Macos,
            status: MeshNodeStatus.Online,
            paired: true,
            revoked: false,
            can_dispatch: true,
            can_revoke: true,
            action_authority: true,
            capabilities: ["media.ingest"],
            mcp_servers: ["apple-edge"],
            last_seen_at: "2026-12-19T21:59:00Z",
            degraded_state: "capture_paused",
            spool_count: 2,
            spool_bytes: 2048,
            extension_id: "seraph.openclaw-device-bridge",
            reference: "connectors/nodes/device.yaml",
            pairing_id: "pair-mac-1",
          },
          {
            node_id: "phone:pair-ph-1",
            label: "Pawel iPhone",
            kind: MeshNodeKind.CoachPhone,
            platform: MeshPlatform.Ios,
            status: MeshNodeStatus.Offline,
            paired: true,
            revoked: false,
            can_dispatch: false,
            can_revoke: true,
            action_authority: false,
            capabilities: ["coach.use"],
            mcp_servers: [],
            last_seen_at: null,
            degraded_state: null,
            spool_count: 0,
            spool_bytes: 0,
            extension_id: null,
            reference: null,
            pairing_id: "pair-ph-1",
          },
        ],
      });
    });

    render(<DeviceMeshGrid bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

    expect(await screen.findByText("2/3 online")).toBeTruthy();
    expect(screen.getByText(/Degraded: capture_paused/)).toBeTruthy();
    expect(screen.getByText(/Spool: 2 queued \(2.0 KiB\)/)).toBeTruthy();

    const macCard = screen.getByTestId("mesh-node-mac-1");
    const macButtons = macCard.querySelectorAll("button");
    expect(macButtons.length).toBe(2);
    fireEvent.click(macButtons[0]);
    await waitFor(() => {
      expect(screen.getByTestId("device-mesh-notice").textContent).toContain("Pinged 'Work Mac': online.");
    });
    expect(posts[0]).toEqual({
      path: "/api/nodes/mesh/mac-1/dispatch",
      body: { action: "ping" },
    });

    // Desktop revoke passes exact pairing_id
    fireEvent.click(macButtons[1]);
    await waitFor(() => {
      expect(posts[1]).toEqual({
        path: "/api/nodes/pairings/desktop-daemon/revoke",
        body: { pairing_id: "pair-mac-1" },
      });
    });

    const phoneCard = screen.getByTestId("mesh-node-phone:pair-ph-1");
    const phoneButtons = phoneCard.querySelectorAll("button");
    expect(phoneButtons.length).toBe(1);
    expect(phoneButtons[0].textContent).toContain("Revoke");
    fireEvent.click(phoneButtons[0]);
    await waitFor(() => {
      expect(posts[2]).toEqual({
        path: "/api/nodes/pairings/coach-phone/pair-ph-1/revoke",
        body: {},
      });
    });
  });

  it("SettingsDrawer holds checking state and never fetches /api/nodes/mesh before pairing resolves or when paired", async () => {
    const apiFetch = vi.fn(async () => jsonResp({}));
    type PairingStatus = {
      configured: boolean;
      origin: string | null;
      pairing_id_prefix: string | null;
      paired_at: string | null;
    };
    let resolvePairing!: (value: PairingStatus) => void;
    const getMobilePairingStatus = vi.fn(
      () => new Promise<PairingStatus>((res) => { resolvePairing = res; }),
    );
    const bridge = makeBridge(apiFetch, { getMobilePairingStatus });

    render(
      <SettingsDrawer
        bridge={bridge}
        open={true}
        section={SettingsSection.Devices}
        onSectionChange={() => {}}
        onClose={() => {}}
      />,
    );

    expect(screen.getByTestId("settings-checking-device")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();

    resolvePairing({
      configured: true,
      origin: "https://jupyter.tail.ts.net",
      pairing_id_prefix: "pair-",
      paired_at: "2026-12-19T12:00:00Z",
    });
    expect(await screen.findByTestId("settings-mobile-lockout")).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("ArmoryView fails closed and hides DeviceMeshGrid when getMobilePairingStatus rejects on non-web host", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path.includes("/api/nodes/mesh")) {
        throw new Error("should never fetch mesh when pairing check fails");
      }
      return jsonResp({});
    });
    const bridge = makeBridge(apiFetch, {
      platform: HostPlatform.TauriMacos,
      getMobilePairingStatus: vi.fn(async () => {
        throw new Error("keychain unavailable");
      }),
    });

    render(<ArmoryView bridge={bridge} currentTheme={ThemeMode.Night} />);
    await waitFor(() => {
      expect(bridge.getMobilePairingStatus).toHaveBeenCalled();
    });
    expect(screen.queryByTestId("device-mesh-grid")).toBeNull();
    expect(apiFetch.mock.calls.some(([p]) => String(p).includes("/api/nodes/mesh"))).toBe(false);
  });
});

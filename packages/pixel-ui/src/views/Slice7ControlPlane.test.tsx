// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  McpHostSyncState,
  SettingsSection,
  ThemeMode,
  VpnConnectivityState,
  type ChatSnapshot,
  type SeraphHostBridge,
} from "../index";
import { SettingsDrawer } from "../components/SettingsDrawer";
import { ArmoryView } from "./ArmoryView";
import { QuestLogView } from "./QuestLogView";
import { SanctumView } from "./SanctumView";

afterEach(cleanup);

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
    ttsWarning: null,
    hudVisible: false,
    vpnStatus: null,
  };
  return {
    platform: HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    apiFetch: vi.fn(async () => new Response(JSON.stringify({}), { status: 200 })),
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

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Slice 7 control plane", () => {
  it("SettingsDrawer loads all 5 tabs, executes mutations, and closes on Escape", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/settings/interruption-mode" && method === "GET") return jsonResp({ mode: "balanced" });
      if (path === "/api/settings/tool-policy-mode" && method === "GET") return jsonResp({ mode: "balanced" });
      if (path === "/api/settings/approval-mode" && method === "GET") return jsonResp({ mode: "high_risk" });
      if (path === "/api/settings/mcp-policy-mode" && method === "GET") return jsonResp({ mode: "approval" });
      if (path.startsWith("/api/settings/") && method === "PUT") return jsonResp({ mode: "focus" });
      if (path === "/api/approvals/pending?limit=20") {
        return jsonResp([
          { id: "ap-1", tool_name: "shell.run", risk_level: "high", summary: "Run echo" },
          { id: "ap-2", tool_name: "connector.send", risk_level: "high", summary: "Send email" },
        ]);
      }
      if (path === "/api/approvals/ap-1/approve" && method === "POST") return jsonResp({ ok: true });
      if (path === "/api/vault/keys" && method === "GET") return jsonResp([{ key: "demo_key" }]);
      if (path === "/api/vault/keys/demo_key" && method === "DELETE") return jsonResp({ status: "ok" });
      if (path === "/api/audit/events?limit=25") {
        return jsonResp([{ id: "ev-1", event_type: "integration_updated", tool_name: "plugins_config", summary: "Updated" }]);
      }
      if (path === "/api/extensions/effective-grants") {
        return jsonResp({
          grants: [
            { grant_id: "g-1", label: "Calendar read", kind: "calendar", revision: 3, controls: ["revoke"] },
          ],
          truncated: false,
          unavailable: [],
        });
      }
      if (path === "/api/extensions/effective-grants/revoke" && method === "POST") {
        return jsonResp({ status: "revoked" });
      }
      if (path === "/api/nodes/pairings/coach-phone") {
        return jsonResp({ pairings: [{ pairing_id: "p-1", label: "Nat iPhone", device_id: "dev-1", revoked: false }] });
      }
      if (path === "/api/nodes/pairings/desktop-daemon") return jsonResp({ pairings: [] });
      if (path === "/api/nodes/pairings") return jsonResp({ pairings: [] });
      if (path === "/api/nodes/pairings/coach-phone/p-1/revoke" && method === "POST") return jsonResp({ ok: true });
      return jsonResp({}, 404);
    });

    const onClose = vi.fn();
    let currentSection = SettingsSection.General;
    const bridge = makeBridge({ apiFetch });
    const { rerender } = render(
      <SettingsDrawer
        bridge={bridge}
        open
        section={currentSection}
        onSectionChange={(next) => {
          currentSection = next;
          rerender(
            <SettingsDrawer
              bridge={bridge}
              open
              section={currentSection}
              onSectionChange={(n) => {
                currentSection = n;
              }}
              onClose={onClose}
            />,
          );
        }}
        onClose={onClose}
      />,
    );

    await waitFor(() => expect(screen.getByLabelText("Interruption Mode")).toBeTruthy());
    fireEvent.change(screen.getByLabelText("Interruption Mode"), { target: { value: "focus" } });
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/api/settings/interruption-mode" && c.method === "PUT")).toBe(true),
    );

    // Security tab: ordinary approval gets Approve, connector.send does NOT; vault key deletes.
    fireEvent.click(screen.getByRole("tab", { name: "Security" }));
    await waitFor(() => expect(screen.getByText("shell.run")).toBeTruthy());
    const connectorRow = screen.getByText("connector.send").closest("li")!;
    expect(within(connectorRow).queryByRole("button", { name: "Approve" })).toBeNull();
    const shellRow = screen.getByText("shell.run").closest("li")!;
    fireEvent.click(within(shellRow).getByRole("button", { name: "Approve" }));
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/api/approvals/ap-1/approve" && c.method === "POST")).toBe(true),
    );
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/api/vault/keys/demo_key" && c.method === "DELETE")).toBe(true),
    );

    // Audit tab.
    rerender(
      <SettingsDrawer
        bridge={bridge}
        open
        section={SettingsSection.Audit}
        onSectionChange={() => {}}
        onClose={onClose}
      />,
    );
    await waitFor(() => expect(screen.getByText("integration_updated")).toBeTruthy());

    // Grants tab: revokes with expected_revision + idempotency_key.
    rerender(
      <SettingsDrawer
        bridge={bridge}
        open
        section={SettingsSection.Grants}
        onSectionChange={() => {}}
        onClose={onClose}
      />,
    );
    await waitFor(() => expect(screen.getByText("Calendar read")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    await waitFor(() => {
      const revokeCall = calls.find((c) => c.path === "/api/extensions/effective-grants/revoke");
      expect(revokeCall).toBeTruthy();
      const body = JSON.parse(revokeCall!.body!);
      expect(body.grant_id).toBe("g-1");
      expect(body.expected_revision).toBe(3);
      expect(typeof body.idempotency_key).toBe("string");
    });

    // Devices tab: revokes paired phone.
    rerender(
      <SettingsDrawer
        bridge={bridge}
        open
        section={SettingsSection.Devices}
        onSectionChange={() => {}}
        onClose={onClose}
      />,
    );
    await waitFor(() => expect(screen.getByText("Nat iPhone")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    await waitFor(() =>
      expect(calls.some((c) => c.path === "/api/nodes/pairings/coach-phone/p-1/revoke")).toBe(true),
    );

    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).toHaveBeenCalled();
  });

  it("SettingsDrawer opens the real Connectors tab and locks it on mobile pairing", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/connectors") return jsonResp({ connectors: [] });
      if (path === "/api/connectors/mcp") return jsonResp({ cards: [] });
      if (path === "/api/capabilities/mail/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/mail/read-consents") return jsonResp({ consents: [] });
      if (path === "/api/calendar/connections") return jsonResp({ connections: [] });
      if (path === "/api/capabilities/github/activity") return jsonResp({ source: { state: "stopped", revision: 0 } });
      if (path === "/api/capabilities/forgejo/connection") return jsonResp({ configured: false, revision: 0, state: "configured" });
      if (path === "/api/telegram/status") return jsonResp({ configured: false, pairing_state: "unpaired" });
      if (path === "/api/telegram/outbox") return jsonResp({ outbox: [] });
      return jsonResp({}, 404);
    });
    let currentSection = SettingsSection.General;
    const bridge = makeBridge({ apiFetch });
    const { rerender } = render(
      <SettingsDrawer
        bridge={bridge}
        open
        section={currentSection}
        onSectionChange={(next) => {
          currentSection = next;
          rerender(
            <SettingsDrawer
              bridge={bridge}
              open
              section={currentSection}
              onSectionChange={() => {}}
              onClose={() => {}}
            />,
          );
        }}
        onClose={() => {}}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: "Connectors" }));
    await waitFor(() => expect(screen.getByTestId("connectors-tab")).toBeTruthy());

    // Fresh mount directly on SettingsSection.Connectors with mobile pairing makes zero calls and never mounts ConnectorsTab
    cleanup();
    const lockedFetch = vi.fn(async () => jsonResp({}));
    render(
      <SettingsDrawer
        bridge={makeBridge({
          platform: HostPlatform.TauriIos,
          apiFetch: lockedFetch,
          getMobilePairingStatus: async () => ({
            configured: true,
            origin: "https://host.ts.net",
            pairing_id_prefix: "pair-",
          }),
        })}
        open
        section={SettingsSection.Connectors}
        onSectionChange={() => {}}
        onClose={() => {}}
      />,
    );
    expect(screen.queryByTestId("connectors-tab")).toBeNull();
    await waitFor(() => expect(screen.getByTestId("settings-mobile-lockout")).toBeTruthy());
    expect(screen.queryByTestId("connectors-tab")).toBeNull();
    expect(lockedFetch).not.toHaveBeenCalled();
  });

  it("SettingsDrawer makes zero admin calls when mobile pairing is active", async () => {
    const apiFetch = vi.fn(async () => jsonResp({}));
    const bridge = makeBridge({
      platform: HostPlatform.TauriIos,
      apiFetch,
      getMobilePairingStatus: async () => ({
        configured: true,
        origin: "https://host.ts.net",
        pairing_id_prefix: "pair-",
      }),
    });
    render(
      <SettingsDrawer
        bridge={bridge}
        open
        section={SettingsSection.General}
        onSectionChange={() => {}}
        onClose={() => {}}
      />,
    );
    await waitFor(() => expect(screen.getByTestId("settings-mobile-lockout")).toBeTruthy());
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("SanctumView maps Forgejo review to SettingsSection.Forgejo and falls back to Armory when openSettings absent", async () => {
    const openSettings = vi.fn();
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/approvals/pending?limit=10") {
        return jsonResp([
          { id: "ap-f", tool_name: "browser.forgejo-forms.v1", risk_level: "high", summary: "Submit PR" },
        ]);
      }
      return jsonResp({});
    });
    const bridgeWithSettings = makeBridge({ apiFetch, openSettings });
    const { unmount } = render(<SanctumView bridge={bridgeWithSettings} snapshot={bridgeWithSettings.getSnapshot()} />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Review in Settings" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Review in Settings" }));
    expect(openSettings).toHaveBeenCalledWith(SettingsSection.Forgejo);
    unmount();

    const onOpenArmory = vi.fn();
    const bridgeWithoutSettings = makeBridge({ apiFetch });
    render(
      <SanctumView
        bridge={bridgeWithoutSettings}
        snapshot={bridgeWithoutSettings.getSnapshot()}
        onOpenArmory={onOpenArmory}
      />,
    );
    await waitFor(() => expect(screen.getByRole("button", { name: "Review in Settings" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Review in Settings" }));
    expect(onOpenArmory).toHaveBeenCalled();
  });

  it("ArmoryView shows sync badge, edits MCP config with 409 handling, edits/toggles skills, and refreshes VPN badge", async () => {
    let putStatus = 409;
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (path === "/api/mcp/servers") return jsonResp({ servers: {} });
      if (path === "/api/mcp/plugins-config" && method === "GET") {
        return jsonResp({
          exists: true,
          revision: "rev-1",
          sync_status: { state: McpHostSyncState.Connected, configured: true },
          config: {
            version: 1,
            mcp_servers: {
              notes: {
                enabled: true,
                transport: "streamable-http",
                location: "core",
                url: "https://example.com/mcp",
                args: [],
                headers: {},
                env: {},
              },
            },
          },
        });
      }
      if (path === "/api/mcp/plugins-config/validate" && method === "POST") {
        return jsonResp({ valid: true, issues: [], warnings: [] });
      }
      if (path === "/api/mcp/plugins-config" && method === "PUT") {
        if (putStatus === 409) {
          putStatus = 200;
          return jsonResp({ detail: { code: "plugins_config_revision_conflict" } }, 409);
        }
        const body = JSON.parse(String(init?.body));
        expect(body.expected_revision).toBe("rev-1");
        return jsonResp({ saved: true, revision: "rev-2" });
      }
      if (path === "/api/skills") return jsonResp({ skills: [{ name: "alpha", enabled: true }] });
      if (path === "/api/skills/diagnostics") {
        return jsonResp({
          skills: [{ name: "alpha", description: "Alpha skill", enabled: true }],
          load_errors: [{ file_path: "broken.md", message: "Bad YAML" }],
          loaded_count: 1,
          error_count: 1,
        });
      }
      if (path === "/api/skills/alpha" && method === "PUT") return jsonResp({ status: "updated" });
      if (path === "/api/skills/alpha/source") {
        return jsonResp({ name: "alpha", file_path: "/ws/skills/alpha.md", content: "---\nname: alpha\n---", valid: true, errors: [] });
      }
      if (path === "/api/skills/validate" && method === "POST") {
        return jsonResp({ valid: false, errors: [{ file_path: "broken.md", message: "Missing description" }] });
      }
      if (path === "/api/skills/save" && method === "POST") return jsonResp({ status: "saved" });
      return jsonResp({});
    });

    const refreshVpnConnectivity = vi
      .fn()
      .mockResolvedValueOnce({
        state: VpnConnectivityState.TailscaleOffline,
        tailscale_interface_up: false,
        other_vpn_active: false,
        backend_reachable: false,
        detail: "Down",
      })
      .mockResolvedValueOnce({
        state: VpnConnectivityState.Connected,
        tailscale_interface_up: true,
        other_vpn_active: false,
        backend_reachable: true,
        detail: "OK",
      });

    const bridge = makeBridge({
      platform: HostPlatform.TauriIos,
      apiFetch,
      refreshVpnConnectivity,
      getEdgeStatus: async () => ({
        platform: HostPlatform.TauriIos,
        audioOwnership: AudioOwnership.Native,
        sttMode: "apple_speech_on_device" as never,
        whisperkitAvailable: false,
        appleSpeechAvailable: true,
        edgePaired: false,
        edgeDaemonRunning: false,
        mcpBridgeRunning: false,
        backendOrigin: "https://host.ts.net",
        hotkey: "Option+Space",
        lastHudPopMs: null,
      }),
    });
    render(<ArmoryView bridge={bridge} currentTheme={ThemeMode.Night} />);

    // VPN refresh on default Nodes & Hardware subtab updates local badge directly from tailscale_offline -> connected.
    const iosPanel = await screen.findByTestId("ios-sidestore-controls");
    await waitFor(() => expect(within(iosPanel).getByText("tailscale_offline")).toBeTruthy());
    fireEvent.click(within(iosPanel).getByRole("button", { name: "Check Tailscale VPN" }));
    await waitFor(() => expect(within(iosPanel).getByText("connected")).toBeTruthy());
    expect(refreshVpnConnectivity).toHaveBeenCalledTimes(2);

    // Switch to MCP & Tools subtab: sync badge + editor validate + 409 conflict + retry save.
    fireEvent.click(screen.getByTestId("system-tab-mcp"));
    await waitFor(() => expect(screen.getByTestId("mcp-host-sync-badge").textContent).toContain("connected"));
    const notesRow = screen.getByText("notes").closest("li")!;
    fireEvent.click(within(notesRow).getByRole("button", { name: "Edit" }));
    await waitFor(() => expect(screen.getByTestId("mcp-server-editor")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Validate" }));
    await waitFor(() => expect(screen.getByTestId("mcp-validation-result").textContent).toContain("Validation passed."));
    fireEvent.click(screen.getByRole("button", { name: "Save Config" }));
    await waitFor(() => expect(screen.getByText(/changed on disk/i)).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Save Config" }));
    await waitFor(() => expect(screen.getByText(/Saved plugin configuration/i)).toBeTruthy());

    // Switch to Skills subtab: errors badge + skill toggle + edit + save.
    fireEvent.click(screen.getByTestId("system-tab-skills"));
    expect(screen.getByTestId("skill-errors-badge").textContent).toContain("1 error");
    fireEvent.click(screen.getByRole("button", { name: "Disable" }));
    await waitFor(() => expect(screen.getByText(/Disabled skill 'alpha'/i)).toBeTruthy());
    const alphaRow = screen.getByText("alpha").closest("li")!;
    fireEvent.click(within(alphaRow).getByRole("button", { name: "Edit" }));
    await waitFor(() => expect(screen.getByTestId("skill-editor")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Validate" }));
    await waitFor(() =>
      expect(screen.getByTestId("skill-validation-result").textContent).toContain("broken.md: Missing description"),
    );
    expect(screen.getByTestId("skill-validation-result").textContent).not.toContain("[object Object]");
    fireEvent.click(screen.getByRole("button", { name: "Save Skill" }));
    await waitFor(() => expect(screen.getByText(/Saved skill and reloaded/i)).toBeTruthy());
  });

  it("QuestLogView WorkBoard tab creates/acts on tasks and skips API when mobile paired", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/goals/tree") {
        return jsonResp([{ id: "goal-1", title: "Ship v1", level: "weekly", domain: "productivity", status: "active", revision: 4 }]);
      }
      if (path === "/api/goals/dashboard") return jsonResp({ active_count: 1, completed_count: 0 });
      if (path.startsWith("/api/guardian/opportunities")) return jsonResp({ items: [] });
      if (path.startsWith("/api/guardian/inbox/attention")) return jsonResp({ items: [], unread_count: 0 });
      if (path === "/api/coach/journal/rhythm") return jsonResp({});
      if (path === "/api/coach/journal/checkins/morning/focus") return jsonResp(null);
      if (path.startsWith("/api/work-board/tasks?")) {
        return jsonResp({
          tasks: [
            { task_id: "t-1", title: "Verify backups", goal_id: "goal-1", status: "triage", task_revision: 2, recovered_read_only: false },
            { task_id: "t-2", title: "Recovered item", goal_id: "goal-1", status: "blocked", task_revision: 5, recovered_read_only: true },
          ],
        });
      }
      if (path === "/api/work-board/tasks" && method === "POST") return jsonResp({ task_id: "t-3" }, 201);
      if (path === "/api/work-board/tasks/t-1/actions" && method === "POST") return jsonResp({ status: "ok" });
      return jsonResp({});
    });

    const { unmount } = render(
      <QuestLogView bridge={makeBridge({ apiFetch })} onStartCheckInInSanctum={async () => true} />,
    );
    await waitFor(() => expect(screen.getByText("Ship v1")).toBeTruthy());
    fireEvent.click(screen.getByRole("tab", { name: "WorkBoard" }));
    await waitFor(() => expect(screen.getByText("Verify backups")).toBeTruthy());

    // Read-only recovered task hides actions.
    const readonlyRow = screen.getByText("Recovered item").closest("li")!;
    expect(within(readonlyRow).queryByRole("button", { name: "Retry" })).toBeNull();

    // Create task with goal_id, goal_revision, and idempotency_key.
    fireEvent.change(screen.getByLabelText("WorkBoard Task Title"), { target: { value: "Audit logs" } });
    fireEvent.click(screen.getByRole("button", { name: "Add Task" }));
    await waitFor(() => {
      const createCall = calls.find((c) => c.path === "/api/work-board/tasks" && c.method === "POST");
      expect(createCall).toBeTruthy();
      const body = JSON.parse(createCall!.body!);
      expect(body.goal_id).toBe("goal-1");
      expect(body.goal_revision).toBe(4);
      expect(typeof body.idempotency_key).toBe("string");
    });

    // Promote triage task with expected_revision.
    fireEvent.click(screen.getByRole("button", { name: "Promote" }));
    await waitFor(() => {
      const actCall = calls.find((c) => c.path === "/api/work-board/tasks/t-1/actions");
      expect(actCall).toBeTruthy();
      expect(JSON.parse(actCall!.body!)).toEqual({ action: "promote", expected_revision: 2 });
    });
    unmount();

    // Mobile paired skips all /api/work-board/* requests.
    const mobileFetch = vi.fn(async (_path: string, _init?: RequestInit) => jsonResp({}));
    const mobileBridge = makeBridge({
      platform: HostPlatform.TauriIos,
      apiFetch: mobileFetch,
      getMobilePairingStatus: async () => ({
        configured: true,
        origin: "https://host.ts.net",
        pairing_id_prefix: "pair-",
      }),
    });
    render(<QuestLogView bridge={mobileBridge} onStartCheckInInSanctum={async () => true} />);
    await waitFor(() => expect(screen.getByTestId("quest-mobile-scope-note")).toBeTruthy());
    fireEvent.click(screen.getByRole("tab", { name: "WorkBoard" }));
    await waitFor(() => expect(screen.getByTestId("workboard-mobile-scope-note")).toBeTruthy());
    expect(mobileFetch.mock.calls.some(([p]) => String(p).startsWith("/api/work-board/"))).toBe(false);
  });
});

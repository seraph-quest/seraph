import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DedicatedBrowserProfileCard } from "./DedicatedBrowserProfileCard";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import { AudioOwnership, CompanionState, HostPlatform, ThemeMode } from "../types";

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

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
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
  };
}

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("DedicatedBrowserProfileCard", () => {
  it("renders nothing and fires zero fetches when mobileLocked is not false", () => {
    const apiFetch = vi.fn();
    const { container, rerender } = render(
      <DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={null} />,
    );
    expect(container.firstChild).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();

    rerender(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={true} />);
    expect(container.firstChild).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("configures, activates kill switch, resets, and revokes with exact payloads", async () => {
    const posts: Array<{ path: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        posts.push({ path, body });
        if (path.endsWith("/configure")) {
          return jsonResp({
            configured: true,
            profile_slug: "work",
            profile_dir: "/ws/browser-profiles/abc/work",
            state: "active",
            revision: 1,
            allowed_origins: ["https://example.com"],
            kill_switch_active: false,
            active_session_id: "sess-b",
            cookie_import_blocked: true,
            exact_approval_required_actions: ["submit", "purchase", "post"],
            created_at: "2026-12-19T12:00:00Z",
            updated_at: "2026-12-19T12:00:00Z",
            revoked_at: null,
          });
        }
        if (path.endsWith("/kill-switch")) {
          return jsonResp({
            configured: true,
            profile_slug: "work",
            profile_dir: "/ws/browser-profiles/abc/work",
            state: "ready",
            revision: 2,
            allowed_origins: ["https://example.com"],
            kill_switch_active: true,
            active_session_id: null,
            cookie_import_blocked: true,
            exact_approval_required_actions: ["submit"],
            created_at: "2026-12-19T12:00:00Z",
            updated_at: "2026-12-19T12:01:00Z",
            revoked_at: null,
          });
        }
        if (path.endsWith("/revoke")) {
          return jsonResp({
            configured: true,
            profile_slug: "work",
            profile_dir: "/ws/browser-profiles/abc/work",
            state: "revoked",
            revision: 3,
            allowed_origins: ["https://example.com"],
            kill_switch_active: true,
            active_session_id: null,
            cookie_import_blocked: true,
            exact_approval_required_actions: ["submit"],
            created_at: "2026-12-19T12:00:00Z",
            updated_at: "2026-12-19T12:02:00Z",
            revoked_at: "2026-12-19T12:02:00Z",
          });
        }
      }
      return jsonResp({
        configured: false,
        profile_slug: null,
        profile_dir: null,
        state: "disabled",
        revision: 0,
        allowed_origins: [],
        kill_switch_active: false,
        active_session_id: null,
        cookie_import_blocked: true,
        exact_approval_required_actions: ["submit"],
        created_at: null,
        updated_at: null,
        revoked_at: null,
      });
    });

    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    expect(await screen.findByText("Never imports main browser cookies")).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Dedicated Profile Name"), { target: { value: "work" } });
    fireEvent.change(screen.getByLabelText("Allowed HTTPS Origins"), {
      target: { value: "https://example.com" },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Enable Dedicated Profile" }));

    expect(await screen.findByText(/Profile path: \/ws\/browser-profiles\/abc\/work/)).toBeTruthy();
    expect(posts[0]).toEqual({
      path: "/api/browser/dedicated-profile/configure",
      body: {
        profile_slug: "work",
        allowed_origins: ["https://example.com"],
        acknowledge_dedicated_only: true,
      },
    });

    fireEvent.click(screen.getByRole("button", { name: "Kill Switch (Close Session)" }));
    expect(await screen.findByRole("button", { name: "Reset Kill Switch" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Revoke Profile" }));
    await waitFor(() => {
      expect(screen.getByText("Dedicated browser profile revoked.")).toBeTruthy();
    });
  });

  it("disables submit when slug is empty, recovers via Retry after load failure, and sends expected_revision on reconfigure", async () => {
    let failInitial = true;
    const posts: Array<{ path: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        const body = JSON.parse(String(init.body ?? "{}"));
        posts.push({ path, body });
        return jsonResp({
          configured: true,
          profile_slug: "work",
          profile_dir: "/ws/browser-profiles/abc/work",
          state: "ready",
          revision: 3,
          allowed_origins: ["https://example.org"],
          kill_switch_active: false,
          active_session_id: null,
          cookie_import_blocked: true,
          exact_approval_required_actions: ["submit"],
          created_at: "2026-12-19T12:00:00Z",
          updated_at: "2026-12-19T12:02:00Z",
          revoked_at: null,
        });
      }
      if (failInitial) {
        failInitial = false;
        return jsonResp({ detail: "temporary failure" }, 503);
      }
      return jsonResp({
        configured: true,
        profile_slug: "work",
        profile_dir: "/ws/browser-profiles/abc/work",
        state: "ready",
        revision: 2,
        allowed_origins: ["https://example.com"],
        kill_switch_active: false,
        active_session_id: null,
        cookie_import_blocked: true,
        exact_approval_required_actions: ["submit"],
        created_at: "2026-12-19T12:00:00Z",
        updated_at: "2026-12-19T12:01:00Z",
        revoked_at: null,
      });
    });

    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    const retryBtn = await screen.findByRole("button", { name: "Retry" });
    fireEvent.click(retryBtn);

    expect(await screen.findByText(/Profile path: \/ws\/browser-profiles\/abc\/work/)).toBeTruthy();

    fireEvent.click(screen.getByRole("checkbox"));
    const slugInput = screen.getByLabelText("Dedicated Profile Name");
    fireEvent.change(slugInput, { target: { value: "   " } });
    const saveBtn = screen.getByRole("button", { name: "Save Dedicated Profile" }) as HTMLButtonElement;
    expect(saveBtn.disabled).toBe(true);

    fireEvent.change(slugInput, { target: { value: "work" } });
    fireEvent.change(screen.getByLabelText("Allowed HTTPS Origins"), {
      target: { value: "https://example.org" },
    });
    expect(saveBtn.disabled).toBe(false);
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(screen.getByText("Dedicated browser profile saved.")).toBeTruthy();
    });
    expect(posts[0]).toEqual({
      path: "/api/browser/dedicated-profile/configure",
      body: {
        profile_slug: "work",
        allowed_origins: ["https://example.org"],
        acknowledge_dedicated_only: true,
        expected_revision: 2,
      },
    });
  });

  it("shows Retry Close Session and hides Reset Kill Switch when unclosed_session_id is set", async () => {
    const posts: Array<{ path: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        posts.push({ path, body: JSON.parse(String(init.body ?? "{}")) });
        return jsonResp({
          configured: true,
          profile_slug: "work",
          profile_dir: "/ws/browser-profiles/abc/work",
          state: "ready",
          revision: 4,
          allowed_origins: ["https://example.com"],
          kill_switch_active: true,
          active_session_id: null,
          unclosed_session_id: null,
          cookie_import_blocked: true,
          exact_approval_required_actions: ["submit"],
          created_at: "2026-12-19T12:00:00Z",
          updated_at: "2026-12-19T12:03:00Z",
          revoked_at: null,
        });
      }
      return jsonResp({
        configured: true,
        profile_slug: "work",
        profile_dir: "/ws/browser-profiles/abc/work",
        state: "ready",
        revision: 3,
        allowed_origins: ["https://example.com"],
        kill_switch_active: true,
        active_session_id: null,
        unclosed_session_id: "sess-stuck-1",
        cookie_import_blocked: true,
        exact_approval_required_actions: ["submit"],
        created_at: "2026-12-19T12:00:00Z",
        updated_at: "2026-12-19T12:02:00Z",
        revoked_at: null,
      });
    });

    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    const retryClose = await screen.findByRole("button", { name: "Retry Close Session" });
    expect(screen.queryByRole("button", { name: "Reset Kill Switch" })).toBeNull();
    expect(screen.getByTestId("dedicated-browser-profile-unclosed").textContent).toContain("sess-stuck-1");

    fireEvent.click(retryClose);
    expect(await screen.findByRole("button", { name: "Reset Kill Switch" })).toBeTruthy();
    expect(posts[0]).toEqual({
      path: "/api/browser/dedicated-profile/kill-switch",
      body: { expected_revision: 3 },
    });
  });

  it("displays paused 2FA paired-phone handoff and resolves Mark Cleared & Resume or Cancel", async () => {
    const posts: Array<{ path: string; body: unknown }> = [];
    const activeHandoff = {
      handoff_id: "handoff-0123456789abcdef0123456789abcdef",
      profile_slug: "work",
      origin: "https://accounts.example.com",
      reason: "two_factor_auth",
      status: "pending_operator",
      challenge_digest: "c".repeat(64),
      phone_node_id: "phone:pairing-1",
      phone_label: "Work iPhone",
      created_at: "2026-12-20T08:00:00Z",
      expires_at: "2026-12-20T08:05:00Z",
      auto_solve_attempted: false,
    };

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === "POST" && path.includes("/handoffs/")) {
        const body = JSON.parse(String(init.body ?? "{}"));
        posts.push({ path, body });
        return jsonResp({
          ...activeHandoff,
          status: body.resolution === "cleared" ? "resumed" : "cancelled",
          resolution: body.resolution,
          profile: {
            configured: true,
            profile_slug: "work",
            profile_dir: "/ws/browser-profiles/abc/work",
            state: "active",
            revision: 3,
            allowed_origins: ["https://accounts.example.com"],
            kill_switch_active: false,
            active_session_id: "sess-1",
            paused_handoff_id: null,
            cookie_import_blocked: true,
            exact_approval_required_actions: ["submit"],
            created_at: "2026-12-20T08:00:00Z",
            updated_at: "2026-12-20T08:01:00Z",
            revoked_at: null,
          },
        });
      }
      if (path === "/api/browser/dedicated-profile/handoffs") {
        return jsonResp({ handoffs: [activeHandoff] });
      }
      return jsonResp({
        configured: true,
        profile_slug: "work",
        profile_dir: "/ws/browser-profiles/abc/work",
        state: "active",
        revision: 2,
        allowed_origins: ["https://accounts.example.com"],
        kill_switch_active: false,
        active_session_id: "sess-1",
        paused_handoff_id: activeHandoff.handoff_id,
        cookie_import_blocked: true,
        exact_approval_required_actions: ["submit"],
        created_at: "2026-12-20T08:00:00Z",
        updated_at: "2026-12-20T08:00:00Z",
        revoked_at: null,
      });
    });

    const { unmount } = render(
      <DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />,
    );
    expect(await screen.findByText("Paused for 2FA on paired phone")).toBeTruthy();
    expect(screen.getByText(/Work iPhone/)).toBeTruthy();
    expect(screen.getByText(/never solves or bypasses 2FA\/CAPTCHA/i)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Mark Cleared & Resume" }));
    expect(await screen.findByText("Phone handoff cleared and browser profile resumed.")).toBeTruthy();
    expect(posts[0]).toEqual({
      path: `/api/browser/dedicated-profile/handoffs/${activeHandoff.handoff_id}/resolve`,
      body: {
        resolution: "cleared",
        expected_challenge_digest: "c".repeat(64),
      },
    });
    expect(screen.queryByTestId("dedicated-browser-profile-handoffs")).toBeNull();
    unmount();

    // Verify Cancel path as well.
    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    expect(await screen.findByText("Paused for 2FA on paired phone")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByText("Phone handoff cancelled.")).toBeTruthy();
    expect(posts[1]).toEqual({
      path: `/api/browser/dedicated-profile/handoffs/${activeHandoff.handoff_id}/resolve`,
      body: {
        resolution: "cancelled",
        expected_challenge_digest: "c".repeat(64),
      },
    });
  });

  it("surfaces handoff fetch errors instead of silently hiding active handoffs", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/browser/dedicated-profile/handoffs") {
        return jsonResp({ detail: { code: "browser_handoff_storage_corrupt" } }, 500);
      }
      return jsonResp({
        configured: true,
        profile_slug: "work",
        profile_dir: "/ws/browser-profiles/abc/work",
        state: "active",
        revision: 2,
        allowed_origins: ["https://accounts.example.com"],
        kill_switch_active: false,
        active_session_id: "sess-1",
        paused_handoff_id: "handoff-0123456789abcdef0123456789abcdef",
        cookie_import_blocked: true,
        exact_approval_required_actions: ["submit"],
        created_at: "2026-12-20T08:00:00Z",
        updated_at: "2026-12-20T08:00:00Z",
        revoked_at: null,
      });
    });

    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    expect(await screen.findByTestId("dedicated-browser-profile-error")).toBeTruthy();
  });

  it("renders exact-approval badges, Mac Edge Relay browser node status, and Open Session button", async () => {
    const posts: Array<{ path: string; body: unknown }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (init?.method === "POST" && path === "/api/browser/dedicated-profile/session/open") {
        posts.push({ path, body: JSON.parse(String(init.body ?? "{}")) });
        return jsonResp({
          configured: true,
          profile_slug: "work",
          profile_dir: "/ws/browser-profiles/abc/work",
          state: "active",
          revision: 2,
          allowed_origins: ["https://example.com"],
          kill_switch_active: false,
          active_session_id: "ded-sess-1",
          cookie_import_blocked: true,
          exact_approval_required_actions: ["delete", "payment", "post", "purchase", "submit"],
          created_at: "2026-12-26T12:00:00Z",
          updated_at: "2026-12-26T12:01:00Z",
          revoked_at: null,
        });
      }
      if (path === "/api/browser/edge-relay") {
        return jsonResp({
          available: true,
          server_name: "dsh-browser-agent",
          paired_browser_nodes: [
            {
              node_id: "mac-edge-1",
              label: "MacBook Pro",
              status: "online",
              platform: "macos",
              paired: true,
              revoked: false,
              can_dispatch: true,
              browser_capability_state: "ready",
              mcp_servers: ["dsh-browser-agent"],
              has_dsh_browser_agent: true,
            },
          ],
          kill_switch_active: false,
          profile_revoked: false,
          profile_state: "ready",
          blocked_reason: null,
          site_policy_note: "site_policy.py blocks loopback and private network addresses.",
        });
      }
      if (path === "/api/browser/dedicated-profile/handoffs") {
        return jsonResp({ handoffs: [] });
      }
      return jsonResp({
        configured: true,
        profile_slug: "work",
        profile_dir: "/ws/browser-profiles/abc/work",
        state: "ready",
        revision: 1,
        allowed_origins: ["https://example.com"],
        kill_switch_active: false,
        active_session_id: null,
        cookie_import_blocked: true,
        exact_approval_required_actions: ["delete", "payment", "post", "purchase", "submit"],
        created_at: "2026-12-26T12:00:00Z",
        updated_at: "2026-12-26T12:00:00Z",
        revoked_at: null,
      });
    });

    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);

    const badges = await screen.findByTestId("dedicated-browser-exact-approval-actions");
    for (const action of ["submit", "purchase", "post", "payment", "delete"]) {
      expect(badges.textContent).toContain(action);
    }

    const relay = await screen.findByTestId("dedicated-browser-edge-relay");
    expect(relay.textContent).toContain("MacBook Pro (mac-edge-1)");
    expect(relay.textContent).toContain("dsh-browser-agent");
    expect(relay.textContent).toContain("site_policy.py");

    fireEvent.click(await screen.findByRole("button", { name: "Open Session" }));
    expect(await screen.findByText("Dedicated browser session opened.")).toBeTruthy();
    expect(posts[0]).toEqual({
      path: "/api/browser/dedicated-profile/session/open",
      body: {},
    });
  });

  it("shows honest degraded state when Mac Edge Relay status fails to load", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/browser/edge-relay") {
        return jsonResp({ detail: { code: "node_offline" } }, 503);
      }
      return jsonResp({
        configured: false,
        profile_slug: null,
        profile_dir: null,
        state: "disabled",
        revision: 0,
        allowed_origins: [],
        kill_switch_active: false,
        active_session_id: null,
        cookie_import_blocked: true,
        exact_approval_required_actions: ["delete", "payment", "post", "purchase", "submit"],
        created_at: null,
        updated_at: null,
        revoked_at: null,
      });
    });

    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    const relayError = await screen.findByTestId("dedicated-browser-edge-relay-error");
    expect(relayError.getAttribute("role")).toBe("alert");
  });

  it("refreshes edge relay status after kill switch and revoke mutations", async () => {
    let relayFetchCount = 0;
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/browser/edge-relay") {
        relayFetchCount += 1;
        return jsonResp({
          available: false,
          server_name: "dsh-browser-agent",
          paired_browser_nodes: [],
          kill_switch_active: relayFetchCount > 1,
          profile_revoked: relayFetchCount > 2,
          profile_state: relayFetchCount > 2 ? "revoked" : "ready",
          blocked_reason: relayFetchCount > 2
            ? "browser_profile_revoked"
            : relayFetchCount > 1
              ? "browser_profile_kill_switch_active"
              : "no_paired_browser_edge_node",
          site_policy_note: "Seraph checks URL-bearing dispatch arguments with site_policy.py.",
        });
      }
      if (path === "/api/browser/dedicated-profile/handoffs") {
        return jsonResp({ handoffs: [] });
      }
      if (init?.method === "POST" && path.endsWith("/kill-switch")) {
        return jsonResp({
          configured: true,
          profile_slug: "work",
          profile_dir: "/ws/browser-profiles/abc/work",
          state: "ready",
          revision: 2,
          allowed_origins: ["https://example.com"],
          kill_switch_active: true,
          active_session_id: null,
          cookie_import_blocked: true,
          exact_approval_required_actions: ["submit"],
          created_at: "2026-12-26T12:00:00Z",
          updated_at: "2026-12-26T12:01:00Z",
          revoked_at: null,
        });
      }
      if (init?.method === "POST" && path.endsWith("/revoke")) {
        return jsonResp({
          configured: true,
          profile_slug: "work",
          profile_dir: "/ws/browser-profiles/abc/work",
          state: "revoked",
          revision: 3,
          allowed_origins: ["https://example.com"],
          kill_switch_active: true,
          active_session_id: null,
          cookie_import_blocked: true,
          exact_approval_required_actions: ["submit"],
          created_at: "2026-12-26T12:00:00Z",
          updated_at: "2026-12-26T12:02:00Z",
          revoked_at: "2026-12-26T12:02:00Z",
        });
      }
      return jsonResp({
        configured: true,
        profile_slug: "work",
        profile_dir: "/ws/browser-profiles/abc/work",
        state: "ready",
        revision: 1,
        allowed_origins: ["https://example.com"],
        kill_switch_active: false,
        active_session_id: null,
        cookie_import_blocked: true,
        exact_approval_required_actions: ["submit"],
        created_at: "2026-12-26T12:00:00Z",
        updated_at: "2026-12-26T12:00:00Z",
        revoked_at: null,
      });
    });

    render(<DedicatedBrowserProfileCard bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    await screen.findByText("No paired browser node");
    expect(relayFetchCount).toBe(1);

    fireEvent.click(screen.getByRole("button", { name: "Kill Switch (Close Session)" }));
    await screen.findByText("Kill switch active");
    expect(relayFetchCount).toBe(2);

    fireEvent.click(screen.getByRole("button", { name: "Revoke Profile" }));
    await screen.findByText("Profile revoked");
    expect(relayFetchCount).toBe(3);
  });
});

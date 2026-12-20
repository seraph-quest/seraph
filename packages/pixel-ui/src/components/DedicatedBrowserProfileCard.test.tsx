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
});

// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  ThemeMode,
  type ChatSnapshot,
  type SeraphHostBridge,
} from "../index";
import { AccountRecoverySection } from "./AccountRecoverySection";

afterEach(cleanup);

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"], platform = HostPlatform.TauriMacos): SeraphHostBridge {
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
    platform,
    audioOwnership: AudioOwnership.Native,
    apiFetch,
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
  };
}

describe("AccountRecoverySection", () => {
  it("enrolls account ownership in 1 click, displays one-time recovery code, rotates, and revokes", async () => {
    let identityId: string | null = null;
    const calls: Array<{ path: string; method: string }> = [];

    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method });

      if (path === "/api/auth/session" && method === "GET") {
        return jsonResp({ session_id: "s-1", operator_identity_id: identityId, local_no_login: false });
      }
      if (path === "/api/auth/ownership/enroll" && method === "POST") {
        identityId = "op_ident_123";
        return jsonResp({ operator_identity_id: identityId, recovery_code: "SERAPH-ONCE-1111" });
      }
      if (path === "/api/auth/ownership/recovery-code" && method === "POST") {
        return jsonResp({ recovery_code: "SERAPH-ROTATED-2222", one_time_redemption: true });
      }
      if (path === "/api/auth/ownership/revoke" && method === "POST") {
        identityId = null;
        return new Response(null, { status: 204 });
      }
      return jsonResp({}, 404);
    });

    const onRevoked = vi.fn();
    render(<AccountRecoverySection bridge={makeBridge(apiFetch)} onRevoked={onRevoked} />);

    // Initial state: Not Set Up
    await waitFor(() => expect(screen.getByText("Not Set Up")).toBeTruthy());

    // 1-click enroll
    fireEvent.click(screen.getByRole("button", { name: /Set up account ownership/i }));
    await waitFor(() => expect(screen.getByTestId("recovery-code-value").textContent).toBe("SERAPH-ONCE-1111"));
    expect(screen.getByText(/Save this code now/i)).toBeTruthy();
    expect(screen.getByText("Enrolled")).toBeTruthy();

    // Copy recovery code
    fireEvent.click(screen.getByRole("button", { name: /Copy Recovery Code/i }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("SERAPH-ONCE-1111"));

    // Rotate recovery code
    fireEvent.click(screen.getByRole("button", { name: /Rotate recovery code/i }));
    await waitFor(() => expect(screen.getByTestId("recovery-code-value").textContent).toBe("SERAPH-ROTATED-2222"));

    // Revoke requires explicit checkbox confirmation
    const revokeBtn = screen.getByRole("button", { name: /^Revoke$/i }) as HTMLButtonElement;
    expect(revokeBtn.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText("Confirm revoke account ownership"));
    expect(revokeBtn.disabled).toBe(false);
    fireEvent.click(revokeBtn);

    await waitFor(() => expect(screen.getByTestId("account-recovery-notice").textContent).toContain("revoked"));
    expect(onRevoked).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId("recovery-code-box")).toBeNull();
    expect(calls.map((c) => `${c.method} ${c.path}`)).toEqual([
      "GET /api/auth/session",
      "POST /api/auth/ownership/enroll",
      "GET /api/auth/session",
      "POST /api/auth/ownership/recovery-code",
      "POST /api/auth/ownership/revoke",
    ]);
  });

  it("displays fail-closed error on rate-limited enroll and skips calls when mobileLocked", async () => {
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/auth/session") {
        return jsonResp({ session_id: "s-1", operator_identity_id: null, local_no_login: false });
      }
      if (path === "/api/auth/ownership/enroll" && init?.method === "POST") {
        return jsonResp({ detail: { code: "login_rate_limited" } }, 429);
      }
      return jsonResp({}, 404);
    });

    const { rerender } = render(<AccountRecoverySection bridge={makeBridge(apiFetch)} mobileLocked={true} />);
    expect(apiFetch).not.toHaveBeenCalled();

    rerender(<AccountRecoverySection bridge={makeBridge(apiFetch)} mobileLocked={false} />);
    await waitFor(() => expect(screen.getByRole("button", { name: /Set up account ownership/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: /Set up account ownership/i }));
    await waitFor(() => expect(screen.getByTestId("account-recovery-error").textContent).toContain("Too many ownership attempts"));
  });

  it("maps local_no_login_active error code to plain-English message", async () => {
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === "/api/auth/session") {
        return jsonResp({ session_id: "s-1", operator_identity_id: null, local_no_login: false });
      }
      if (path === "/api/auth/ownership/enroll" && init?.method === "POST") {
        return jsonResp({ detail: { code: "local_no_login_active" } }, 409);
      }
      return jsonResp({}, 404);
    });

    render(<AccountRecoverySection bridge={makeBridge(apiFetch)} />);
    await waitFor(() => expect(screen.getByRole("button", { name: /Set up account ownership/i })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: /Set up account ownership/i }));
    await waitFor(() =>
      expect(screen.getByTestId("account-recovery-error").textContent).toContain(
        "Account ownership changes are disabled in local no-login mode.",
      ),
    );
  });
});

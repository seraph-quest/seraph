import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { DesktopControlLaneCard } from "./DesktopControlLaneCard";

function jsonResp(data: unknown, ok = true, status = 200): Response {
  return { ok, status, json: async () => data } as unknown as Response;
}

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"], mobilePaired = false): SeraphHostBridge {
  return {
    apiFetch,
    getMobilePairingStatus: mobilePaired ? async () => ({ configured: true }) : undefined,
  } as unknown as SeraphHostBridge;
}

const baseStatus = {
  enabled: false,
  lane_state: "idle",
  active_holder: null,
  adapter_available: false,
  grants: [{ app_id: "com.example.notes", allowed_actions: ["read_tree"] }],
  recent_ledger_count: 1,
  in_doubt_count: 0,
};

const sampleEntry = {
  idempotency_key: "k-1",
  app_id: "com.example.notes",
  action_kind: "click",
  element_id: "btn-ok",
  text_sha256: "a".repeat(64),
  status: "executed",
  created_at: "2026-12-19T00:00:00Z",
};

describe("DesktopControlLaneCard", () => {
  it("displays lane state, grants, ledger summary, toggles, revokes, and resets", async () => {
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      if (url === "/api/desktop-control/status") return jsonResp(baseStatus);
      if (url.startsWith("/api/desktop-control/ledger")) return jsonResp({ entries: [sampleEntry] });
      if (url === "/api/desktop-control/toggle" && init?.method === "POST") {
        return jsonResp({ ...baseStatus, enabled: true });
      }
      if (url === "/api/desktop-control/revoke" && init?.method === "POST") {
        return jsonResp({ ...baseStatus, enabled: false, lane_state: "revoked", grants: [] });
      }
      if (url === "/api/desktop-control/reset" && init?.method === "POST") {
        return jsonResp({ ...baseStatus, enabled: false, lane_state: "idle", grants: [] });
      }
      return jsonResp({}, false, 404);
    });

    render(<DesktopControlLaneCard bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Lane: idle")).toBeInTheDocument();
    expect(screen.getByText(/com.example.notes: read_tree/)).toBeInTheDocument();
    expect(screen.getByTestId("desktop-control-ledger-summary")).toHaveTextContent("executed");

    fireEvent.click(screen.getByRole("button", { name: "Turn On" }));
    expect(await screen.findByText("Enabled")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Revoke & Stop/i }));
    await waitFor(() => expect(screen.getByText("Lane: revoked")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Reset Lane" }));
    await waitFor(() => expect(screen.getByText("Lane: idle")).toBeInTheDocument());
  });

  it("handles mobile pairing lockout and malformed status/ledger responses cleanly", async () => {
    const apiFetch = vi.fn();
    const { unmount } = render(<DesktopControlLaneCard bridge={makeBridge(apiFetch, true)} />);
    expect(await screen.findByTestId("desktop-control-mobile-note")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Refresh" })).toBeDisabled();
    expect(apiFetch).not.toHaveBeenCalled();
    unmount();

    const badStatus: SeraphHostBridge["apiFetch"] = vi.fn(async () => jsonResp({}));
    const { unmount: u2 } = render(<DesktopControlLaneCard bridge={makeBridge(badStatus)} />);
    expect(await screen.findByText(/metadata is currently unavailable/)).toBeInTheDocument();
    u2();

    // Malformed ledger entry ([null]) must not crash render and keeps Revoke & Stop visible.
    const badLedger: SeraphHostBridge["apiFetch"] = vi.fn(async (input) => {
      const url = String(input);
      if (url === "/api/desktop-control/status") return jsonResp(baseStatus);
      if (url.startsWith("/api/desktop-control/ledger")) return jsonResp({ entries: [null] });
      return jsonResp({}, false, 404);
    });
    render(<DesktopControlLaneCard bridge={makeBridge(badLedger)} />);
    expect(await screen.findByText(/ledger metadata is currently unavailable/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Revoke & Stop/i })).toBeInTheDocument();
  });

  it("clears stale state on 401/403 and preserves Revoke & Stop on transient 500", async () => {
    let phase: "ok" | "ledger401" | "toggle500" | "toggle403" = "ok";
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input) => {
      const url = String(input);
      if (url === "/api/desktop-control/status") return jsonResp(baseStatus);
      if (url.startsWith("/api/desktop-control/ledger")) {
        return phase === "ledger401" ? jsonResp({}, false, 401) : jsonResp({ entries: [sampleEntry] });
      }
      if (url === "/api/desktop-control/toggle") {
        if (phase === "toggle500") return jsonResp({}, false, 500);
        if (phase === "toggle403") return jsonResp({}, false, 403);
        return jsonResp({ ...baseStatus, enabled: true });
      }
      return jsonResp({}, false, 404);
    });

    render(<DesktopControlLaneCard bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Lane: idle")).toBeInTheDocument();

    // Transient 500 on toggle keeps status & Revoke & Stop visible.
    phase = "toggle500";
    fireEvent.click(screen.getByRole("button", { name: "Turn On" }));
    expect(await screen.findByText(/HTTP 500/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Revoke & Stop/i })).toBeInTheDocument();

    // 403 on toggle clears stale status/ledger.
    phase = "toggle403";
    fireEvent.click(screen.getByRole("button", { name: "Turn On" }));
    expect(await screen.findByText(/Operator sign-in required/)).toBeInTheDocument();
    expect(screen.queryByText("Lane: idle")).not.toBeInTheDocument();
    expect(screen.queryByTestId("desktop-control-ledger-summary")).not.toBeInTheDocument();

    // 401 on ledger after Refresh clears stale status/ledger.
    phase = "ledger401";
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText(/Operator sign-in required/)).toBeInTheDocument();
    expect(screen.queryByText("Lane: idle")).not.toBeInTheDocument();
  });

  it("aborts in-flight requests cleanly on unmount", async () => {
    let capturedSignal: AbortSignal | null | undefined;
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(
      async (_input, init) =>
        new Promise<Response>(() => {
          capturedSignal = init?.signal;
        }),
    );
    const { unmount } = render(<DesktopControlLaneCard bridge={makeBridge(apiFetch)} />);
    await waitFor(() => expect(capturedSignal).toBeTruthy());
    unmount();
    expect(capturedSignal?.aborted).toBe(true);
  });

  it("clears loading flag when Revoke & Stop supersedes an in-flight Refresh", async () => {
    let statusCalls = 0;
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input) => {
      const url = String(input);
      if (url === "/api/desktop-control/status") {
        statusCalls += 1;
        if (statusCalls === 2) {
          return new Promise<Response>(() => {});
        }
        return jsonResp(baseStatus);
      }
      if (url.startsWith("/api/desktop-control/ledger")) return jsonResp({ entries: [sampleEntry] });
      if (url === "/api/desktop-control/revoke") {
        return jsonResp({ ...baseStatus, enabled: false, lane_state: "revoked", grants: [] });
      }
      return jsonResp({}, false, 404);
    });

    render(<DesktopControlLaneCard bridge={makeBridge(apiFetch)} />);
    expect(await screen.findByText("Lane: idle")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(screen.getByRole("button", { name: "Refresh" })).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: /Revoke & Stop/i }));
    await waitFor(() => expect(screen.getByText("Lane: revoked")).toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Refresh" })).not.toBeDisabled();
  });
});

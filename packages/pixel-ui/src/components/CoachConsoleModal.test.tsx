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
import { CoachConsoleModal } from "./CoachConsoleModal";

afterEach(cleanup);

function jsonResp(data: unknown, status = 200, headers?: Record<string, string>): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function makeBridge(apiFetch: SeraphHostBridge["apiFetch"]): SeraphHostBridge {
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

describe("CoachConsoleModal", () => {
  it("renders real backend Coach schemas and submits exact CoachTurnInput with X-Coach-Thread-Revision", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/coach/journal/records") {
        return jsonResp([{ record: { id: "rec-1", type: "win", title: "Shipped clean UI", status: "logged" } }]);
      }
      if (path === "/api/coach/journal/rhythm") {
        return jsonResp({
          rules: {
            morning: { per: "day", times: null },
            weekly: { per: "week", times: 2 },
          },
          rest_days: [5, 6],
          started: "2026-12-01",
          since: { morning: "2026-12-01" },
        });
      }
      if (path === "/api/coach/journal/checkins/morning/focus") {
        return jsonResp({
          record_id: "prin-1",
          kind: "principle",
          title: "Protect deep work before noon",
        });
      }
      if (path === "/api/coach/conversation/status") {
        return jsonResp({ available: true, reason: null, privacy: "own_server" });
      }
      if (path.startsWith("/api/coach/journal/threads?limit=")) {
        return jsonResp([
          {
            id: "thr-1",
            title: "Morning Reflection",
            created_at: 100,
            updated_at: 200,
            mode: "morning",
            about_record: null,
          },
        ]);
      }
      if (path === "/api/coach/journal/threads/thr-1") {
        return jsonResp({ id: "thr-1", messages: [] }, 200, { "X-Coach-Thread-Revision": "3" });
      }
      if (path === "/api/coach/conversation/turns" && method === "POST") {
        return jsonResp({
          thread_id: "thr-1",
          message_id: "msg_1",
          revision: 4,
          mode: "morning",
          reply: "Logged your check-in reflection.",
        });
      }
      return jsonResp({}, 404);
    });

    render(<CoachConsoleModal bridge={makeBridge(apiFetch)} open onClose={vi.fn()} />);

    expect(await screen.findByText("Shipped clean UI")).toBeTruthy();
    expect(screen.getByTestId("coach-status-badge").textContent).toBe("Available");

    fireEvent.click(screen.getByRole("tab", { name: "Rhythm" }));
    expect(await screen.findByText("Daily")).toBeTruthy();
    expect(screen.getByText("2x / week")).toBeTruthy();
    expect(screen.getByText("Sat, Sun")).toBeTruthy();
    expect(screen.getByText("2026-12-01")).toBeTruthy();
    expect(screen.getByText("Since 2026-12-01")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "Check-ins" }));
    expect(await screen.findByText("Protect deep work before noon")).toBeTruthy();
    expect(screen.getByText("principle")).toBeTruthy();
    expect(screen.getByText("Record: prin-1")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "Coach Turn" }));
    fireEvent.change(screen.getByLabelText("Coach thread"), { target: { value: "thr-1" } });
    await waitFor(() => {
      expect(calls.some((c) => c.path === "/api/coach/journal/threads/thr-1")).toBe(true);
    });

    fireEvent.change(screen.getByLabelText("Coach message"), {
      target: { value: "Feeling focused this morning." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() =>
      expect(screen.getByTestId("coach-turn-reply").textContent).toContain("Logged your check-in reflection."),
    );
    const postCall = calls.find((c) => c.path === "/api/coach/conversation/turns" && c.method === "POST");
    const sent = JSON.parse(postCall!.body!);
    expect(sent.thread_id).toBe("thr-1");
    expect(sent.expected_revision).toBe(3);
    expect(sent.text).toBe("Feeling focused this morning.");
    expect(typeof sent.message_id).toBe("string");
    expect(sent.message_id.length).toBeGreaterThan(0);
    expect(Object.keys(sent).sort()).toEqual(["expected_revision", "message_id", "text", "thread_id"]);
  });

  it("disables Coach Turn send and shows reason when CoachConversationStatus.available is false", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/coach/conversation/status") {
        return jsonResp({ available: false, reason: "coach_near_attestation_required", privacy: "unverified" });
      }
      if (path === "/api/coach/journal/records" || path.startsWith("/api/coach/journal/threads?limit=")) {
        return jsonResp([]);
      }
      if (path === "/api/coach/journal/rhythm") {
        return jsonResp({ rules: {}, rest_days: [], started: null, since: {} });
      }
      return jsonResp(null);
    });

    render(<CoachConsoleModal bridge={makeBridge(apiFetch)} open onClose={vi.fn()} />);
    expect(await screen.findByTestId("coach-status-badge")).toBeTruthy();
    expect(screen.getByTestId("coach-status-badge").textContent).toBe("coach_near_attestation_required");

    fireEvent.click(screen.getByRole("tab", { name: "Coach Turn" }));
    expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(true);
  });
});

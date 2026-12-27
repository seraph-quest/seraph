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

function jsonResp(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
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
  it("renders Journal, Rhythm, Check-ins, and sends Coach turns via /api/coach/*", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });
      if (path === "/api/coach/journal/records") {
        return jsonResp([{ record: { id: "rec-1", type: "win", title: "Shipped clean UI", status: "kept" } }]);
      }
      if (path === "/api/coach/journal/rhythm") {
        return jsonResp({ morning_checkin_time: "08:30", evening_checkin_time: "20:00", paused: false });
      }
      if (path === "/api/coach/journal/checkins/morning/focus") {
        return jsonResp({ headline: "Focus Today", focus: "Finish onboarding track" });
      }
      if (path === "/api/coach/conversation/status") {
        return jsonResp({ status: "active" });
      }
      if (path === "/api/coach/conversation/turns" && method === "POST") {
        return jsonResp({ reply: "Logged your check-in reflection." });
      }
      return jsonResp({}, 404);
    });

    render(<CoachConsoleModal bridge={makeBridge(apiFetch)} open onClose={vi.fn()} />);

    expect(await screen.findByText("Shipped clean UI")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "Rhythm" }));
    expect(await screen.findByText("08:30")).toBeTruthy();
    expect(screen.getByText("20:00")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "Check-ins" }));
    expect(await screen.findByText("Focus Today")).toBeTruthy();

    fireEvent.click(screen.getByRole("tab", { name: "Coach Turn" }));
    fireEvent.change(screen.getByLabelText("Coach message"), {
      target: { value: "Feeling focused this morning." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    await waitFor(() => expect(screen.getByTestId("coach-turn-reply").textContent).toContain("Logged your check-in reflection."));
    const postCall = calls.find((c) => c.path === "/api/coach/conversation/turns" && c.method === "POST");
    expect(JSON.parse(postCall!.body!)).toEqual({ message: "Feeling focused this morning." });
  });
});

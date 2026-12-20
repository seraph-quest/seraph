import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TodayStrip } from "./TodayStrip";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  ThemeMode,
} from "../types";

const BASE_SNAPSHOT: ChatSnapshot = {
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
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,
    apiFetch,
    getSnapshot: () => BASE_SNAPSHOT,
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

describe("TodayStrip", () => {
  it("renders nothing and fires zero fetches when mobileLocked is not false", () => {
    const apiFetch = vi.fn();
    const { container, rerender } = render(
      <TodayStrip bridge={makeBridge(apiFetch)} mobileLocked={null} activeWorkCount={2} />,
    );
    expect(container.firstChild).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();

    rerender(<TodayStrip bridge={makeBridge(apiFetch)} mobileLocked={true} activeWorkCount={2} />);
    expect(container.firstChild).toBeNull();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("summarizes WorkBoard and connector status pills and deep-links to Sanctum", async () => {
    const onDiscuss = vi.fn();
    const apiFetch = vi.fn(async (path: string) => {
      switch (path) {
        case "/api/capabilities/mail/connections":
          return jsonResp({ connections: [{ state: "ready" }, { state: "revoked" }] });
        case "/api/calendar/connections":
          return jsonResp({ connections: [] });
        case "/api/capabilities/github/activity":
          return jsonResp({ source: { state: "active", identity_login: "octocat" } });
        case "/api/capabilities/forgejo/connection":
          return jsonResp({ detail: "unavailable" }, 503);
        default:
          return jsonResp({}, 404);
      }
    });

    render(
      <TodayStrip
        bridge={makeBridge(apiFetch)}
        mobileLocked={false}
        activeWorkCount={3}
        onDiscussInSanctum={onDiscuss}
      />,
    );

    expect(await screen.findByText(/WorkBoard: 3 active/i)).toBeTruthy();
    expect(await screen.findByText(/Mail: 1\/2 ready/i)).toBeTruthy();
    expect(await screen.findByText(/Calendar: Off/i)).toBeTruthy();
    expect(await screen.findByText(/GitHub: octocat/i)).toBeTruthy();
    // 503 on Forgejo degrades silently without crashing or showing an error pill
    expect(screen.queryByText(/Forgejo:/i)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Ask Seraph about Mail" }));
    expect(onDiscuss).toHaveBeenCalledWith(
      "Summarize what needs attention in my connected email today.",
    );
  });
});

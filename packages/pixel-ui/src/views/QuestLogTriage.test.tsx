// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AttentionSourceKind,
  AudioOwnership,
  CompanionState,
  GuardianInboxActionKind,
  HostPlatform,
  ThemeMode,
  type ChatSnapshot,
  type MobilePairingSummary,
  type SeraphHostBridge,
} from "../index";
import { QuestLogView } from "./QuestLogView";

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

describe("QuestLogView P3 Routines tab and Proactive Triage Desk", () => {
  it("filters proactive inbox items, promotes to WorkBoard, drafts replies, and opens Routines tab", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const onDiscussInSanctum = vi.fn();

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });

      if (path === "/api/goals/tree") {
        return jsonResp([
          { id: "g-done", title: "Done Goal", level: "weekly", domain: "productivity", status: "completed", revision: 1, children: [] },
          { id: "g-1", title: "Ship P3", level: "weekly", domain: "productivity", status: "active", revision: 4, children: [] },
        ]);
      }
      if (path === "/api/goals/dashboard") return jsonResp({ active_count: 1, completed_count: 0 });
      if (path === "/api/guardian/opportunities") return jsonResp({ opportunities: [] });
      if (path === "/api/coach/rhythm") return jsonResp({ paused: false });
      if (path === "/api/coach/morning-focus") return jsonResp({});
      if (path === "/api/guardian/inbox/attention?limit=20") {
        return jsonResp({
          unread_count: 2,
          items: [
            {
              id: "ib-1",
              source_kind: AttentionSourceKind.GuardianInbox,
              title: "Reply to Alice",
              summary: "Needs launch date confirmation",
              state: "open",
              revision: 2,
              available_actions: [GuardianInboxActionKind.Snooze, GuardianInboxActionKind.Dismiss],
            },
            {
              id: "ci-1",
              source_kind: AttentionSourceKind.CoachCheckin,
              title: "Morning Check-In",
              summary: "Quick daily alignment",
              state: "open",
              revision: 1,
              kind: "morning",
              day: "2026-12-19",
              available_actions: [],
            },
          ],
        });
      }
      if (path === "/api/work-board/tasks" && method === "POST") {
        return jsonResp({ task_id: "t-new" }, 201);
      }
      if (path.startsWith("/api/work-board/tasks")) return jsonResp({ tasks: [] });
      if (path === "/api/capabilities/routines") return jsonResp({ routines: [] });
      if (path === "/api/capabilities/source-watches") return jsonResp([]);
      if (path === "/api/governed-schedules") return jsonResp({ bindings: [] });
      return jsonResp({}, 404);
    });

    render(
      <QuestLogView
        bridge={makeBridge({ apiFetch })}
        onStartCheckInInSanctum={vi.fn(async () => true)}
        onDiscussInSanctum={onDiscussInSanctum}
      />,
    );

    const inbox = await screen.findByTestId("guardian-inbox-card");
    await waitFor(() => expect(within(inbox).getByText("Reply to Alice")).toBeTruthy());
    expect(within(inbox).getByText("Morning Check-In")).toBeTruthy();

    // Filter pills
    const pills = within(inbox).getByTestId("inbox-filter-pills");
    fireEvent.click(within(pills).getByRole("button", { name: "Check-Ins (1)" }));
    expect(within(inbox).queryByText("Reply to Alice")).toBeNull();
    expect(within(inbox).getByText("Morning Check-In")).toBeTruthy();

    fireEvent.click(within(pills).getByRole("button", { name: "Inbox (1)" }));
    expect(within(inbox).getByText("Reply to Alice")).toBeTruthy();
    expect(within(inbox).queryByText("Morning Check-In")).toBeNull();

    // 1-click Promote to WorkBoard
    fireEvent.click(within(inbox).getByRole("button", { name: "Promote to WorkBoard" }));
    await waitFor(() => {
      const post = calls.find((c) => c.path === "/api/work-board/tasks" && c.method === "POST");
      expect(post).toBeTruthy();
      const parsed = JSON.parse(post!.body!);
      expect(parsed.title).toBe("Reply to Alice");
      expect(parsed.goal_id).toBe("g-1");
      expect(parsed.goal_revision).toBe(4);
      expect(typeof parsed.idempotency_key).toBe("string");
    });
    await waitFor(() => expect(within(inbox).getByTestId("inbox-notice")).toBeTruthy());

    // 1-click Draft Reply
    fireEvent.click(within(inbox).getByRole("button", { name: "Draft Reply" }));
    expect(onDiscussInSanctum).toHaveBeenCalledWith(
      expect.stringContaining('Draft a concise reply for "Reply to Alice"'),
    );

    // Routines tab mounts RoutinesTab
    fireEvent.click(screen.getByRole("tab", { name: "Routines" }));
    await waitFor(() => expect(screen.getByTestId("routines-tab")).toBeTruthy());
  });

  it("gates RoutinesTab mount explicitly on mobileLocked === false while pairing resolves and when paired", async () => {
    const routinePaths: string[] = [];
    let resolvePairing!: (value: MobilePairingSummary) => void;
    const pairingPromise = new Promise<MobilePairingSummary>((resolve) => {
      resolvePairing = resolve;
    });

    const apiFetch = vi.fn(async (path: string) => {
      if (
        path === "/api/capabilities/routines" ||
        path === "/api/capabilities/source-watches" ||
        path === "/api/governed-schedules"
      ) {
        routinePaths.push(path);
      }
      if (path === "/api/coach/journal/rhythm") return jsonResp({ paused: false });
      if (path === "/api/coach/journal/checkins/morning/focus") return jsonResp({});
      if (path === "/api/goals/tree") return jsonResp([]);
      if (path === "/api/goals/dashboard") return jsonResp({ active_count: 0, completed_count: 0 });
      if (path === "/api/guardian/opportunities") return jsonResp({ opportunities: [] });
      if (path === "/api/coach/rhythm") return jsonResp({ paused: false });
      if (path === "/api/coach/morning-focus") return jsonResp({});
      if (path === "/api/guardian/inbox/attention?limit=20") return jsonResp({ unread_count: 0, items: [] });
      if (path.startsWith("/api/work-board/tasks")) return jsonResp({ tasks: [] });
      if (path === "/api/capabilities/routines") return jsonResp({ routines: [] });
      if (path === "/api/capabilities/source-watches") return jsonResp([]);
      if (path === "/api/governed-schedules") return jsonResp({ bindings: [] });
      return jsonResp({}, 404);
    });

    render(
      <QuestLogView
        bridge={makeBridge({
          platform: HostPlatform.TauriIos,
          apiFetch,
          getMobilePairingStatus: () => pairingPromise,
        })}
        onStartCheckInInSanctum={vi.fn(async () => true)}
      />,
    );

    // While mobileLocked is still null (pairing status pending), switching to Routines must not mount RoutinesTab.
    fireEvent.click(screen.getByRole("tab", { name: "Routines" }));
    expect(screen.queryByTestId("routines-tab")).toBeNull();
    expect(screen.queryByTestId("routines-mobile-scope-note")).toBeNull();
    expect(routinePaths).toEqual([]);

    // Once mobile pairing resolves as active, show the scope note and never mount RoutinesTab.
    resolvePairing({ configured: true, origin: "https://seraph.ts.net", pairing_id_prefix: "pair-1" });
    await waitFor(() => expect(screen.getByTestId("routines-mobile-scope-note")).toBeTruthy());
    expect(screen.queryByTestId("routines-tab")).toBeNull();
    expect(routinePaths).toEqual([]);

    // Unpaired mobile resolves mobileLocked === false and mounts RoutinesTab normally.
    cleanup();
    render(
      <QuestLogView
        bridge={makeBridge({
          platform: HostPlatform.TauriIos,
          apiFetch,
          getMobilePairingStatus: async () => ({ configured: false, origin: null, pairing_id_prefix: null }),
        })}
        onStartCheckInInSanctum={vi.fn(async () => true)}
      />,
    );
    fireEvent.click(screen.getByRole("tab", { name: "Routines" }));
    await waitFor(() => expect(screen.getByTestId("routines-tab")).toBeTruthy());
  });
});

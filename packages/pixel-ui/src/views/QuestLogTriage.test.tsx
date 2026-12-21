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

  it("renders Standing Goals card on desktop, supports create/evaluate/pause/resume/cancel, and hides on paired mobile", async () => {
    const calls: Array<{ path: string; method: string; body?: Record<string, unknown> }> = [];
    let contracts = [
      {
        contract_id: "sgc-1",
        goal_id: "g-1",
        title: "Keep README green",
        exit_gates: [{ gate_id: "gate-1", kind: "file_exists", relative_path: "README.md" }],
        max_iterations: 5,
        max_wall_clock_seconds: 3600,
        status: "active",
        iteration_count: 1,
        revision: 2,
        checkpoints: [
          {
            iteration: 1,
            recorded_at: "2026-12-21T09:00:00Z",
            elapsed_seconds: 12,
            all_gates_passed: false,
            status_after: "active",
            checkpoint_digest: "a".repeat(64),
          },
        ],
      },
    ];

    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
      calls.push({ path, method, body });

      if (path === "/api/goals/tree") {
        return jsonResp([
          { id: "g-1", title: "Ship C2", level: "weekly", domain: "productivity", status: "active", revision: 1, children: [] },
        ]);
      }
      if (path === "/api/goals/dashboard") return jsonResp({ active_count: 1, completed_count: 0 });
      if (path === "/api/guardian/opportunities?limit=10") return jsonResp({ opportunities: [] });
      if (path === "/api/coach/journal/rhythm") return jsonResp({ paused: false });
      if (path === "/api/coach/journal/checkins/morning/focus") return jsonResp({});
      if (path === "/api/guardian/inbox/attention?limit=20") return jsonResp({ unread_count: 0, items: [] });
      if (path === "/api/work-board/standing-goals" && method === "GET") {
        return jsonResp({ contracts });
      }
      if (path === "/api/work-board/standing-goals" && method === "POST") {
        contracts = [
          ...contracts,
          {
            contract_id: "sgc-2",
            goal_id: "g-1",
            title: "Docs gate",
            exit_gates: [{ gate_id: "gate-1", kind: "file_exists", relative_path: "docs/done.md" }],
            max_iterations: 4,
            max_wall_clock_seconds: 3600,
            status: "active",
            iteration_count: 0,
            revision: 1,
            checkpoints: [],
          },
        ];
        return jsonResp({ contract: contracts[1] });
      }
      if (path === "/api/work-board/standing-goals/sgc-1/evaluate") {
        return jsonResp({ contract: contracts[0] });
      }
      if (path === "/api/work-board/standing-goals/sgc-1/pause") {
        contracts = contracts.map((c) => (c.contract_id === "sgc-1" ? { ...c, status: "paused" } : c));
        return jsonResp({ contract: contracts[0] });
      }
      if (path === "/api/work-board/standing-goals/sgc-1/resume") {
        contracts = contracts.map((c) => (c.contract_id === "sgc-1" ? { ...c, status: "active" } : c));
        return jsonResp({ contract: contracts[0] });
      }
      if (path === "/api/work-board/standing-goals/sgc-1/cancel") {
        contracts = contracts.map((c) => (c.contract_id === "sgc-1" ? { ...c, status: "cancelled" } : c));
        return jsonResp({ contract: contracts[0] });
      }
      return jsonResp({}, 404);
    });

    render(
      <QuestLogView
        bridge={makeBridge({ apiFetch })}
        onStartCheckInInSanctum={vi.fn(async () => true)}
      />,
    );

    const card = await screen.findByTestId("standing-goals-card");
    await waitFor(() => expect(within(card).getByText("Keep README green")).toBeTruthy());
    expect(within(card).getByText(/Iterations: 1\/5/)).toBeTruthy();

    fireEvent.click(within(card).getByRole("button", { name: "New Contract" }));
    fireEvent.change(within(card).getByLabelText("Standing Goal Title"), { target: { value: "Docs gate" } });
    fireEvent.change(within(card).getByLabelText("Exit Gate Path"), { target: { value: "docs/done.md" } });
    fireEvent.change(within(card).getByLabelText("Max Iterations"), { target: { value: "4" } });
    fireEvent.click(within(card).getByRole("button", { name: "Add Standing Goal" }));
    await waitFor(() => expect(within(card).getByText("Docs gate")).toBeTruthy());
    expect(calls.find((c) => c.path === "/api/work-board/standing-goals" && c.method === "POST")?.body).toMatchObject({
      goal_id: "g-1",
      title: "Docs gate",
      max_iterations: 4,
      exit_gates: [{ gate_id: "gate-1", kind: "file_exists", relative_path: "docs/done.md" }],
    });

    const firstItem = within(card).getByText("Keep README green").closest("li") as HTMLElement;
    fireEvent.click(within(firstItem).getByRole("button", { name: "Evaluate" }));
    await waitFor(() => expect(calls.some((c) => c.path === "/api/work-board/standing-goals/sgc-1/evaluate")).toBe(true));

    fireEvent.click(within(firstItem).getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(within(firstItem).getByRole("button", { name: "Resume" })).toBeTruthy());

    fireEvent.click(within(firstItem).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(within(firstItem).getByRole("button", { name: "Pause" })).toBeTruthy());

    fireEvent.click(within(firstItem).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(within(firstItem).getByText("cancelled")).toBeTruthy());

    // Paired mobile hides Standing Goals card and never requests standing-goals endpoint.
    cleanup();
    calls.length = 0;
    render(
      <QuestLogView
        bridge={makeBridge({
          platform: HostPlatform.TauriIos,
          apiFetch,
          getMobilePairingStatus: async () => ({
            configured: true,
            origin: "https://seraph.ts.net",
            pairing_id_prefix: "pair-1",
          }),
        })}
        onStartCheckInInSanctum={vi.fn(async () => true)}
      />,
    );
    await screen.findByTestId("quest-mobile-scope-note");
    expect(screen.queryByTestId("standing-goals-card")).toBeNull();
    expect(calls.some((c) => c.path.includes("standing-goals"))).toBe(false);
  });

  it("shows standing goal error notice when GET /api/work-board/standing-goals fails", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/goals/tree") return jsonResp([]);
      if (path === "/api/goals/dashboard") return jsonResp({ active_count: 0, completed_count: 0 });
      if (path === "/api/guardian/opportunities?limit=10") return jsonResp({ opportunities: [] });
      if (path === "/api/coach/journal/rhythm") return jsonResp({ paused: false });
      if (path === "/api/coach/journal/checkins/morning/focus") return jsonResp({});
      if (path === "/api/guardian/inbox/attention?limit=20") return jsonResp({ unread_count: 0, items: [] });
      if (path === "/api/work-board/standing-goals") return jsonResp({ detail: "boom" }, 500);
      return jsonResp({}, 404);
    });

    render(
      <QuestLogView
        bridge={makeBridge({ apiFetch })}
        onStartCheckInInSanctum={vi.fn(async () => true)}
      />,
    );

    const card = await screen.findByTestId("standing-goals-card");
    await waitFor(() =>
      expect(within(card).getByTestId("standing-goal-notice").textContent).toContain("HTTP 500"),
    );
  });
});

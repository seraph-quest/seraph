// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  GovernedScheduleState,
  HostPlatform,
  RoutineLifecycleState,
  SourceWatchState,
  ThemeMode,
  type ChatSnapshot,
  type SeraphHostBridge,
} from "../index";
import { RoutinesTab } from "./RoutinesTab";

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

describe("RoutinesTab", () => {
  it("loads routines, bare-array source watches, and governed schedules and runs exact mutations", async () => {
    const calls: Array<{ path: string; method: string; body?: string }> = [];
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      calls.push({ path, method, body: typeof init?.body === "string" ? init.body : undefined });

      if (path === "/api/capabilities/routines" && method === "GET") {
        return jsonResp({
          routines: [
            {
              id: "rt-1",
              name: "Daily Digest",
              state: RoutineLifecycleState.Active,
              revision: 3,
              current_version: 2,
              package: { status: "installed" },
            },
            {
              id: "rt-ro",
              name: "Recovered Routine",
              state: RoutineLifecycleState.Active,
              revision: 1,
              current_version: 1,
              ownership_access: "recovered_read_only",
            },
          ],
        });
      }
      if (path === "/api/capabilities/source-watches" && method === "GET") {
        return jsonResp([
          {
            id: "sw-1",
            goal_id: "g-1",
            state: SourceWatchState.Active,
            capability_id: "guardian.research-watch.v1",
            plan_revision: 4,
            write_mode: "approval_each_run",
            sources: [{ label: "Docs" }],
            active_job_id: "job-9",
            active_job_fence: 7,
            last_status: "ok",
          },
          {
            id: "sw-2",
            goal_id: "g-1",
            state: SourceWatchState.Paused,
            capability_id: "guardian.research-watch.v1",
            plan_revision: 2,
            write_mode: "approval_each_run",
            sources: [],
          },
        ]);
      }
      if (path === "/api/governed-schedules" && method === "GET") {
        return jsonResp({
          bindings: [
            {
              binding_id: "gs-1",
              capability_id: "calendar.observe_due_events.v1",
              action_type: "calendar.observe_due_events.v1",
              goal_id: "g-1",
              cadence: { kind: "daily", timezone: "UTC", daily_hour: 9, daily_minute: 5 },
              binding_revision: 6,
              state: GovernedScheduleState.Active,
              latest_occurrence: { state: "completed" },
            },
            {
              binding_id: "gs-2",
              capability_id: "mail.watch.v1",
              action_type: "mail.watch.v1",
              goal_id: "g-1",
              cadence: { kind: "5min", timezone: "UTC" },
              binding_revision: 2,
              state: GovernedScheduleState.Paused,
            },
          ],
        });
      }
      return jsonResp({ ok: true });
    });

    render(<RoutinesTab bridge={makeBridge({ apiFetch })} />);

    await waitFor(() => expect(screen.getByText("Daily Digest")).toBeTruthy());
    expect(screen.getByText("Recovered Routine")).toBeTruthy();
    expect(screen.getByTestId("watch-item-sw-1")).toBeTruthy();
    expect(screen.getByText(/daily · 09:05 UTC/)).toBeTruthy();
    expect(screen.getByText(/Latest run: completed/)).toBeTruthy();

    // Read-only routine keeps Pause & Revoke disabled
    const roItem = screen.getByTestId("routine-item-rt-ro");
    expect(within(roItem).getByText("Read-only")).toBeTruthy();
    expect((within(roItem).getByRole("button", { name: "Pause" }) as HTMLButtonElement).disabled).toBe(true);
    expect((within(roItem).getByRole("button", { name: "Revoke" }) as HTMLButtonElement).disabled).toBe(true);

    // Routine Pause & Revoke
    const rtItem = screen.getByTestId("routine-item-rt-1");
    fireEvent.click(within(rtItem).getByRole("button", { name: "Pause" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/routines/rt-1/pause");
      expect(call?.method).toBe("POST");
      expect(JSON.parse(call!.body!)).toEqual({
        expected_routine_revision: 3,
        reason: "Paused from Quest Log",
      });
    });

    fireEvent.click(within(rtItem).getByRole("button", { name: "Revoke" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/routines/rt-1/revoke");
      expect(call?.method).toBe("POST");
      expect(JSON.parse(call!.body!)).toEqual({
        expected_routine_revision: 3,
        reason: "Revoked from Quest Log",
      });
    });

    // Source watch Run, Pause, Cancel Job, Resume
    const sw1 = screen.getByTestId("watch-item-sw-1");
    fireEvent.click(within(sw1).getByRole("button", { name: "Run Now" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/source-watches/sw-1/run");
      expect(JSON.parse(call!.body!)).toEqual({ expected_plan_revision: 4 });
    });

    fireEvent.click(within(sw1).getByRole("button", { name: "Pause" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/source-watches/sw-1" && c.method === "PATCH");
      expect(JSON.parse(call!.body!)).toEqual({ expected_plan_revision: 4, state: "paused" });
    });

    fireEvent.click(within(sw1).getByRole("button", { name: "Cancel Job" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/source-watches/sw-1/cancel");
      expect(JSON.parse(call!.body!)).toEqual({
        job_id: "job-9",
        expected_plan_revision: 4,
        expected_fencing_token: 7,
      });
    });

    const sw2 = screen.getByTestId("watch-item-sw-2");
    fireEvent.click(within(sw2).getByRole("button", { name: "Resume" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/capabilities/source-watches/sw-2" && c.method === "PATCH");
      expect(JSON.parse(call!.body!)).toEqual({ expected_plan_revision: 2, state: "active" });
    });

    // Governed Schedule Pause, Resume, Revoke
    const gs1 = screen.getByTestId("schedule-item-gs-1");
    fireEvent.click(within(gs1).getByRole("button", { name: "Pause" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/governed-schedules/gs-1" && c.method === "PATCH");
      const parsed = JSON.parse(call!.body!);
      expect(parsed.expected_binding_revision).toBe(6);
      expect(parsed.action).toBe("pause");
      expect(typeof parsed.idempotency_key).toBe("string");
    });

    fireEvent.click(within(gs1).getByRole("button", { name: "Revoke" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/governed-schedules/gs-1/revoke");
      const parsed = JSON.parse(call!.body!);
      expect(parsed.expected_binding_revision).toBe(6);
      expect(typeof parsed.idempotency_key).toBe("string");
      expect(parsed.reason).toBe("Revoked from Quest Log");
    });

    const gs2 = screen.getByTestId("schedule-item-gs-2");
    fireEvent.click(within(gs2).getByRole("button", { name: "Resume" }));
    await waitFor(() => {
      const call = calls.find((c) => c.path === "/api/governed-schedules/gs-2" && c.method === "PATCH");
      expect(JSON.parse(call!.body!).action).toBe("resume");
    });
  });

  it("isolates per-section errors using humanized copy", async () => {
    const apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/capabilities/source-watches") {
        return jsonResp({ detail: "connection refused" }, 503);
      }
      if (path === "/api/capabilities/routines") return jsonResp({ routines: [] });
      if (path === "/api/governed-schedules") return jsonResp({ bindings: [] });
      return jsonResp({}, 404);
    });

    render(<RoutinesTab bridge={makeBridge({ apiFetch })} />);
    await waitFor(() => expect(screen.getByTestId("source-watches-error")).toBeTruthy());
    expect(screen.getByTestId("source-watches-error").textContent).toMatch(/Seraph server is starting up or unreachable/i);
    expect(screen.queryByText("No source watches configured.")).toBeNull();
    expect(screen.getByText("No reusable routines saved yet.")).toBeTruthy();
    expect(screen.getByText("No governed schedules configured.")).toBeTruthy();
  });

  it("isolates malformed/null HTTP 200 JSON responses and surfaces 200 blocked/deferred mutation outcomes", async () => {
    const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
      const method = (init?.method ?? "GET").toUpperCase();
      if (path === "/api/capabilities/routines" && method === "GET") {
        return new Response("<html>proxy error</html>", { status: 200, headers: { "Content-Type": "text/html" } });
      }
      if (path === "/api/capabilities/source-watches" && method === "GET") {
        return jsonResp([
          {
            id: "sw-block",
            goal_id: "g-1",
            state: SourceWatchState.Active,
            capability_id: "guardian.research-watch.v1",
            plan_revision: 1,
            write_mode: "approval_each_run",
            sources: [],
          },
        ]);
      }
      if (path === "/api/governed-schedules" && method === "GET") {
        return jsonResp(null);
      }
      if (path === "/api/capabilities/source-watches/sw-block/run" && method === "POST") {
        return jsonResp({ status: "blocked", reason_code: "goal_quiet_hours" }, 200);
      }
      if (path === "/api/capabilities/source-watches/sw-block" && method === "PATCH") {
        return jsonResp({ cancellation: { status: "blocked", reason_code: "cancel_raced" } }, 200);
      }
      return jsonResp({ ok: true });
    });

    render(<RoutinesTab bridge={makeBridge({ apiFetch })} />);
    await waitFor(() => expect(screen.getByTestId("routines-error")).toBeTruthy());
    expect(screen.getByTestId("governed-schedules-error")).toBeTruthy();
    expect(screen.getByTestId("watch-item-sw-block")).toBeTruthy();

    fireEvent.click(within(screen.getByTestId("watch-item-sw-block")).getByRole("button", { name: "Run Now" }));
    await waitFor(() => expect(screen.getByTestId("source-watches-error").textContent).toMatch(/goal_quiet_hours/));
    expect(screen.getByTestId("watch-item-sw-block")).toBeTruthy();
    expect(screen.queryByTestId("routines-notice")).toBeNull();
  });

  it("makes zero API calls when mobile pairing is active", async () => {
    const apiFetch = vi.fn(async () => jsonResp({}));
    render(
      <RoutinesTab
        bridge={makeBridge({
          platform: HostPlatform.TauriIos,
          apiFetch,
          getMobilePairingStatus: async () => ({
            configured: true,
            origin: "https://host.ts.net",
            pairing_id_prefix: "pair-",
          }),
        })}
      />,
    );
    await waitFor(() => expect(screen.getByTestId("routines-mobile-lockout")).toBeTruthy());
    expect(apiFetch).not.toHaveBeenCalled();
  });
});

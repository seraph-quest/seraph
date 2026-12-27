import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CodexView,
  CompanionState,
  DreamingSuggestionDisposition,
  HostPlatform,
  ThemeMode,
  type SeraphHostBridge,
} from "../index";

function makeBridge(opts: {
  paired?: boolean;
  dreamingRunOutcome?: string;
  dreamingRunReason?: string;
  auditStatus?: number;
  detailContent?: string;
  detailTruncated?: boolean;
  pinned?: boolean;
} = {}) {
  const paired = Boolean(opts.paired);
  const fetchCalls: Array<{ path: string; method: string; body?: string }> = [];
  const digest = "a".repeat(64);
  const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = typeof init?.body === "string" ? init.body : undefined;
    fetchCalls.push({ path, method, body });

    if (path.startsWith("/api/user/profile")) {
      return new Response(JSON.stringify({ name: "Pawel", soul_sections: { goals: "Build Seraph" } }), { status: 200 });
    }
    if (path === "/api/memory/records/mem-1") {
      return new Response(
        JSON.stringify({
          id: "mem-1",
          kind: "fact",
          summary: "Prefers concise summaries",
          content: opts.detailContent ?? "Prefers concise morning summaries in full detail",
          content_truncated: Boolean(opts.detailTruncated),
          status: "active",
          pinned: Boolean(opts.pinned),
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/records")) {
      return new Response(
        JSON.stringify({
          records: [
            {
              id: "mem-1",
              kind: "fact",
              summary: "Prefers concise summaries",
              status: "active",
              pinned: Boolean(opts.pinned),
            },
          ],
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/fact-proposals")) {
      return new Response(JSON.stringify({ proposals: [] }), { status: 200 });
    }
    if (path.startsWith("/api/coach/journal/records")) {
      return new Response(
        JSON.stringify([{ record: { id: "cj-1", type: "check_in", title: "Morning note", status: "active" } }]),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/providers")) {
      return new Response(JSON.stringify({ providers: [] }), { status: 200 });
    }
    if (path.startsWith("/api/reports/end-of-day")) {
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }
    if (path === "/api/memory/dreaming/status") {
      return new Response(
        JSON.stringify({
          has_run: true,
          episode_id: "ep-1",
          last_run_at: "2026-12-19T00:00:00+00:00",
          summary: "Synthesized 1 memory across 2 sources",
          sources: { goals: 1, sessions: 1 },
          stored_count: 1,
          created_count: 1,
          merged_count: 0,
          capability_suggestions: [
            {
              target_type: "skill",
              objective: "Summarize PR queue",
              rationale: "Matches daily routine",
              suggestion_digest: digest,
              disposition: DreamingSuggestionDisposition.Pending,
            },
          ],
        }),
        { status: 200 },
      );
    }
    if (path === "/api/memory/dreaming/run") {
      return new Response(
        JSON.stringify({
          outcome: opts.dreamingRunOutcome ?? "succeeded",
          reason: opts.dreamingRunReason ?? null,
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/dreaming/suggestions/ep-1/disposition")) {
      return new Response(JSON.stringify({ disposition: "drafted", proposal_id: "prop-1", draft_handle: "evolution/drafts/skill/prop-1.json" }), { status: 200 });
    }
    if (path === "/api/memory/task-proposals") {
      return new Response(
        JSON.stringify({
          proposals: [
            {
              proposal_id: "tp-1",
              schema_version: "procedure_recommendation.v1",
              status: "proposed",
              preview_text: "Reuse verified deploy checklist",
            },
          ],
        }),
        { status: 200 },
      );
    }
    if (path.startsWith("/api/memory/audit")) {
      if (opts.auditStatus && opts.auditStatus >= 400) {
        return new Response(JSON.stringify({ detail: "boom" }), { status: opts.auditStatus });
      }
      return new Response(
        JSON.stringify({
          events: [{ id: "aud-1", event_type: "memory_pinned", summary: "Pinned by operator" }],
        }),
        { status: 200 },
      );
    }
    if (
      path === "/api/memory/mem-1/pin"
      || path === "/api/memory/mem-1/forget"
      || path === "/api/memory/corrections"
    ) {
      return new Response(JSON.stringify({ status: "ok" }), { status: 200 });
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });

  const bridge: SeraphHostBridge = {
    platform: paired ? HostPlatform.TauriIos : HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    getSnapshot: () => ({
      messages: [],
      sessions: [],
      sessionId: null,
      connected: true,
      busy: false,
      runtimeStatus: { ready: true, label: "Ready" },
      theme: ThemeMode.Night,
      speakEnabled: false,
      voiceState: CompanionState.Idle,
      voiceRms: 0,
      partialTranscript: "",
      voiceError: null,
    }),
    subscribe: () => () => {},
    sendMessage: async () => {},
    newSession: () => {},
    selectSession: async () => {},
    setTheme: () => {},
    setSpeakEnabled: async () => {},
    startVoiceInput: async () => {},
    stopVoiceInput: async () => {},
    bargeIn: async () => {},
    expandToConsole: async () => {},
    hideHud: async () => {},
    apiFetch,
    refreshRuntimeStatus: async () => {},
    ...(paired
      ? {
          getMobilePairingStatus: async () => ({
            configured: true,
            origin: "https://jupyter.tailc2cf6a.ts.net",
            pairing_id_prefix: "pair1",
          }),
        }
      : {}),
  };

  return { bridge, fetchCalls, digest };
}

describe("CodexView Memory, Dreaming, and Lessons controls", () => {
  it("renders dreaming status, runs dreaming, drafts suggestion, handles memory controls, and shows lessons on desktop", async () => {
    const { bridge, fetchCalls, digest } = makeBridge({ paired: false });
    render(<CodexView bridge={bridge} />);

    const dreamingCard = await screen.findByTestId("memory-dreaming-card");
    expect(within(dreamingCard).getByText(/Synthesized 1 memory across 2 sources/)).toBeInTheDocument();
    expect(within(dreamingCard).getByText("Summarize PR queue")).toBeInTheDocument();

    const lessonsCard = await screen.findByTestId("memory-lessons-card");
    expect(within(lessonsCard).getByText("Reuse verified deploy checklist")).toBeInTheDocument();

    fireEvent.click(within(dreamingCard).getByRole("button", { name: "Run Now" }));
    await waitFor(() => {
      expect(fetchCalls.some((c) => c.path === "/api/memory/dreaming/run" && c.method === "POST")).toBe(true);
    });

    fireEvent.click(within(dreamingCard).getByRole("button", { name: "Draft" }));
    await waitFor(() => {
      const hit = fetchCalls.find((c) => c.path === "/api/memory/dreaming/suggestions/ep-1/disposition" && c.method === "POST");
      expect(hit).toBeTruthy();
      expect(JSON.parse(hit!.body || "{}")).toMatchObject({ action: "draft", suggestion_digest: digest });
    });

    const memCard = await screen.findByTestId("memory-record-mem-1");
    fireEvent.click(within(memCard).getByRole("button", { name: "Pin" }));
    await waitFor(() => {
      expect(fetchCalls.some((c) => c.path === "/api/memory/mem-1/pin" && c.method === "POST")).toBe(true);
    });

    fireEvent.click(within(memCard).getByRole("button", { name: "Audit" }));
    const auditBox = await screen.findByTestId("memory-audit-mem-1");
    expect(within(auditBox).getByText(/memory_pinned/)).toBeInTheDocument();

    fireEvent.click(within(memCard).getByRole("button", { name: "Correct" }));
    const editInput = await within(memCard).findByLabelText("Corrected memory content");
    expect((editInput as HTMLInputElement).value).toBe("Prefers concise morning summaries in full detail");
    fireEvent.change(editInput, {
      target: { value: "Prefers crisp bullet summaries" },
    });
    fireEvent.click(within(memCard).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(fetchCalls.some((c) => c.path === "/api/memory/corrections" && c.method === "POST")).toBe(true);
    });

    fireEvent.click(within(memCard).getByRole("button", { name: "Forget" }));
    await waitFor(() => {
      expect(fetchCalls.some((c) => c.path === "/api/memory/mem-1/forget" && c.method === "POST")).toBe(true);
    });
  });

  it("hides dreaming, memory controls, and lessons on paired mobile and does not fetch excluded endpoints", async () => {
    const { bridge, fetchCalls } = makeBridge({ paired: true });
    render(<CodexView bridge={bridge} />);

    await screen.findByTestId("memory-mobile-scope-note");
    expect(screen.queryByTestId("memory-dreaming-card")).not.toBeInTheDocument();
    expect(screen.queryByTestId("memory-lessons-card")).not.toBeInTheDocument();
    expect(screen.queryByTestId("memory-record-mem-1")).not.toBeInTheDocument();
    expect(screen.getByTestId("memory-journal-card")).toBeInTheDocument();

    expect(fetchCalls.some((c) => c.path.includes("/api/memory/dreaming"))).toBe(false);
    expect(fetchCalls.some((c) => c.path.includes("/api/memory/task-proposals"))).toBe(false);
    expect(fetchCalls.some((c) => c.path.includes("/api/coach/journal/records"))).toBe(true);
  });

  it("surfaces non-succeeded dreaming outcomes, blocks truncated inline edits, shows Pinned badge, and renders audit fetch errors honestly", async () => {
    const { bridge } = makeBridge({
      dreamingRunOutcome: "timed_out",
      dreamingRunReason: "llm_timeout",
      auditStatus: 500,
      detailTruncated: true,
      pinned: true,
    });
    render(<CodexView bridge={bridge} />);

    const memCard = await screen.findByTestId("memory-record-mem-1");
    expect(within(memCard).getByText("Pinned")).toBeInTheDocument();

    const dreamingCard = await screen.findByTestId("memory-dreaming-card");
    fireEvent.click(within(dreamingCard).getByRole("button", { name: "Run Now" }));
    await waitFor(() => {
      expect(within(dreamingCard).getByText(/Learned rules timed out \(llm_timeout\)/)).toBeInTheDocument();
    });
    expect(within(dreamingCard).queryByText(/completed/i)).not.toBeInTheDocument();

    fireEvent.click(within(memCard).getByRole("button", { name: "Audit" }));
    const auditBox = await screen.findByTestId("memory-audit-mem-1");
    await waitFor(() => {
      expect(within(auditBox).getByText(/Could not load audit receipts \(500\)/)).toBeInTheDocument();
    });
    expect(within(auditBox).queryByText(/No audit receipts recorded yet/)).not.toBeInTheDocument();

    fireEvent.click(within(memCard).getByRole("button", { name: "Correct" }));
    await waitFor(() => {
      expect(screen.getByText(/truncated and cannot be safely overwritten/i)).toBeInTheDocument();
    });
    expect(within(memCard).queryByLabelText("Corrected memory content")).not.toBeInTheDocument();
  });
});

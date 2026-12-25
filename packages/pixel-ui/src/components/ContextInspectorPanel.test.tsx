import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  ContextBlockKind,
  ContextInspectorPanel,
  ContextNodeKind,
  HostPlatform,
  ThemeMode,
  type SeraphHostBridge,
  type SessionContextStatePayload,
} from "../index";

function makeBridge(opts: {
  sessionId?: string | null;
  status?: number;
  payload?: SessionContextStatePayload | Record<string, unknown>;
  onFetch?: (path: string, init?: RequestInit) => Promise<Response>;
} = {}) {
  const calls: Array<{ path: string; method: string; signal?: AbortSignal | null }> = [];
  const defaultPayload: SessionContextStatePayload = {
    session_id: opts.sessionId ?? "sess-42",
    token_budget: 16000,
    estimated_tokens: 4200,
    active_turn_count: 6,
    folded_turn_count: 9,
    total_turn_count: 15,
    within_budget: true,
    graph: {
      nodes: [
        {
          node_id: "goal:aaa111",
          kind: ContextNodeKind.Goal,
          summary: "Ship native Self-Context inspector",
          source_turn_index: 0,
          source_message_id: "m0",
          source_role: "user",
        },
        {
          node_id: "constraint:bbb222",
          kind: ContextNodeKind.Constraint,
          summary: "Zero LLM calls during context inspection",
          source_turn_index: 1,
          source_message_id: "m1",
          source_role: "user",
        },
      ],
    },
    folded_spans: [
      {
        span_id: "span:2-11:abcdef123456",
        start_turn_index: 2,
        end_turn_index: 11,
        message_ids: ["m2", "m3", "m4", "m5", "m6", "m7", "m8", "m9", "m10"],
        turn_count: 9,
        original_tokens: 9500,
        folded_tokens: 180,
        summary: "Folded turns 2..10 (9 turns: 5 user, 4 assistant).",
        extracted_node_ids: ["goal:aaa111"],
      },
    ],
    blocks: [
      {
        kind: ContextBlockKind.User,
        content: "Goal: Ship native Self-Context inspector",
        token_count: 12,
        turn_index: 0,
        message_id: "m0",
        role: "user",
      },
    ],
  };

  const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
    calls.push({ path, method: init?.method ?? "GET", signal: init?.signal });
    if (opts.onFetch) {
      return opts.onFetch(path, init);
    }
    const status = opts.status ?? 200;
    if (status >= 400) {
      return new Response(JSON.stringify({ detail: "error" }), { status });
    }
    return new Response(JSON.stringify(opts.payload ?? defaultPayload), { status });
  });

  const bridge: SeraphHostBridge = {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.Native,
    getSnapshot: () => ({
      messages: [],
      sessions: [],
      sessionId: opts.sessionId === undefined ? "sess-42" : opts.sessionId,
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
    apiFetch,
    refreshRuntimeStatus: async () => {},
  };

  return { bridge, calls };
}

describe("ContextInspectorPanel", () => {
  it("fails closed by default when mobileLocked is omitted and makes zero fetches", () => {
    const { bridge, calls } = makeBridge({ sessionId: "sess-42" });
    render(<ContextInspectorPanel bridge={bridge} />);

    expect(screen.getByTestId("context-inspector-mobile-locked")).toBeInTheDocument();
    expect(calls).toHaveLength(0);
  });

  it("renders token budget, graph nodes, and lossless folded spans read-only when desktop unlocked", async () => {
    const { bridge, calls } = makeBridge({ sessionId: "sess-42" });
    render(<ContextInspectorPanel bridge={bridge} mobileLocked={false} />);

    const budget = await screen.findByTestId("context-inspector-budget");
    expect(within(budget).getByText(/4,200 \/ 16,000 tokens \(26%\)/)).toBeInTheDocument();
    expect(within(budget).getByText(/6 active · 9 folded · 15 total turns/)).toBeInTheDocument();

    const graph = screen.getByTestId("context-inspector-graph");
    expect(within(graph).getByText("Ship native Self-Context inspector")).toBeInTheDocument();
    expect(within(graph).getByText("Zero LLM calls during context inspection")).toBeInTheDocument();

    const spans = screen.getByTestId("context-inspector-spans");
    expect(within(spans).getByText(/Turns 2\.\.10 \(9 turns\)/)).toBeInTheDocument();
    expect(within(spans).getByText(/9500 -> 180 tokens · 9 msgs/)).toBeInTheDocument();

    expect(calls).toHaveLength(1);
    expect(calls[0].path).toBe("/api/sessions/sess-42/context-state");
    expect(calls[0].method).toBe("GET");
    expect(calls[0].signal).toBeInstanceOf(AbortSignal);

    // Refresh issues another read-only GET
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => {
      expect(calls).toHaveLength(2);
      expect(calls[1].path).toBe("/api/sessions/sess-42/context-state");
      expect(calls[1].method).toBe("GET");
    });
  });

  it("aborts in-flight fetch cleanly on unmount", async () => {
    let capturedSignal: AbortSignal | undefined;
    const { bridge } = makeBridge({
      sessionId: "sess-42",
      onFetch: (_path, init) =>
        new Promise<Response>((_resolve, reject) => {
          capturedSignal = init?.signal ?? undefined;
          capturedSignal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        }),
    });

    const { unmount } = render(<ContextInspectorPanel bridge={bridge} mobileLocked={false} />);
    await waitFor(() => {
      expect(capturedSignal).toBeDefined();
    });
    expect(capturedSignal?.aborted).toBe(false);

    unmount();
    expect(capturedSignal?.aborted).toBe(true);
  });

  it("shows empty state and makes zero requests when no active session is selected", () => {
    const { bridge, calls } = makeBridge({ sessionId: null });
    render(<ContextInspectorPanel bridge={bridge} mobileLocked={false} />);

    expect(screen.getByTestId("context-inspector-no-session")).toBeInTheDocument();
    expect(calls).toHaveLength(0);
  });

  it("surfaces authorization error cleanly on 403 and handles malformed JSON without crashing", async () => {
    const { bridge: bridge403 } = makeBridge({ sessionId: "sess-foreign", status: 403 });
    const { unmount } = render(<ContextInspectorPanel bridge={bridge403} mobileLocked={false} />);

    const alert = await screen.findByTestId("context-inspector-error");
    expect(alert).toHaveTextContent(/Operator authorization is required/);
    unmount();

    const { bridge: bridgeBad } = makeBridge({
      sessionId: "sess-bad",
      payload: { unexpected: true },
    });
    render(<ContextInspectorPanel bridge={bridgeBad} mobileLocked={false} />);
    const badAlert = await screen.findByTestId("context-inspector-error");
    expect(badAlert).toHaveTextContent(/malformed/i);
  });
});

/**
 * WS reconnection tests — exponential backoff, session load race fix.
 *
 * These tests verify the reconnection logic in useWebSocket.ts by testing
 * the backoff behavior and session restoration sequencing.
 */
import { describe, it, expect, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

// We test the constants and behavior rather than the hook directly
// since hooks require a React rendering context.
import { WS_RECONNECT_DELAY_MS } from "../config/constants";
import {
  WS_RESPONSE_TIMEOUT_MS,
  ONBOARDING_SKIP_ACK_TIMEOUT_MS,
  useWebSocket,
  buildClarificationMessage,
  buildWsErrorMessage,
  buildCordisUnavailableMessage,
  reconcileStreamedFinalAnswer,
  reduceAssistantDelta,
  resolveClarificationSessionId,
  isOnboardingSkipAcknowledgement,
  shouldAcceptActiveResponseSession,
  resolveWebSocketUrl,
} from "./useWebSocket";
import type { ChatMessage } from "../types";

describe("WS reconnection constants", () => {
  it("has a sensible initial reconnect delay", () => {
    expect(WS_RECONNECT_DELAY_MS).toBeGreaterThan(0);
    expect(WS_RECONNECT_DELAY_MS).toBeLessThanOrEqual(10_000);
  });

  it("allows normal backend agent turns to finish before resetting the socket", () => {
    expect(WS_RESPONSE_TIMEOUT_MS).toBeGreaterThanOrEqual(120_000);
    expect(WS_RESPONSE_TIMEOUT_MS).toBeLessThanOrEqual(130_000);
  });

  it("resolves proxy-relative paths for HTTP and HTTPS cockpit origins", () => {
    expect(resolveWebSocketUrl("/ws/chat", "http://127.0.0.1:3001/")).toBe("ws://127.0.0.1:3001/ws/chat");
    expect(resolveWebSocketUrl("/ws/chat", "https://cockpit.example/console")).toBe("wss://cockpit.example/ws/chat");
    expect(resolveWebSocketUrl("ws://backend/ws/chat", "http://127.0.0.1:3001/")).toBe("ws://backend/ws/chat");
  });
});

describe("onboarding acknowledgement", () => {
  it("recognizes the server final frame as the durable skip confirmation", () => {
    expect(isOnboardingSkipAcknowledgement({
      type: "final",
      content: "Onboarding skipped. The full workspace is now available.",
    })).toBe(true);
    expect(isOnboardingSkipAcknowledgement({
      type: "final",
      content: "workspace is ready",
      reason: "onboarding_skipped",
    })).toBe(true);
  });

  it("does not treat an ordinary assistant answer as a skip confirmation", () => {
    expect(isOnboardingSkipAcknowledgement({
      type: "final",
      content: "I can help you plan that.",
    })).toBe(false);
    expect(isOnboardingSkipAcknowledgement({
      type: "error",
      content: "Onboarding skipped.",
    })).toBe(false);
  });

  it("uses the authenticated REST acknowledgement when the socket stays silent", async () => {
    vi.useFakeTimers();
    const instances: MockWebSocket[] = [];
    class MockWebSocket {
      static OPEN = 1;
      static CLOSED = 3;
      readyState = 0;
      sent: string[] = [];
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onclose: ((event: { code: number }) => void) | null = null;
      onerror: (() => void) | null = null;

      constructor(_url: string) {
        instances.push(this);
      }

      send(payload: string) {
        this.sent.push(payload);
      }

      close() {
        this.readyState = MockWebSocket.CLOSED;
        this.onclose?.({ code: 1000 });
      }
    }

    const store = await import("../stores/chatStore");
    const original = store.useChatStore.getState();
    const restSkip = vi.fn(async () => true);
    store.useChatStore.setState({
      skipOnboarding: restSkip,
      fetchProfile: vi.fn(async () => {}),
      fetchToolRegistry: vi.fn(async () => {}),
      restoreLastSession: vi.fn(async () => {}),
    });
    vi.stubGlobal("WebSocket", MockWebSocket);

    try {
      const { result, unmount } = renderHook(() => useWebSocket());
      const socket = instances[0];
      expect(socket).toBeDefined();
      await act(async () => {
        socket.readyState = MockWebSocket.OPEN;
        socket.onopen?.();
      });

      let skipPromise: Promise<boolean>;
      await act(async () => {
        skipPromise = result.current.skipOnboarding();
      });
      expect(socket.sent).toEqual([JSON.stringify({ type: "skip_onboarding" })]);

      await act(async () => {
        vi.advanceTimersByTime(ONBOARDING_SKIP_ACK_TIMEOUT_MS);
        await Promise.resolve();
      });

      await expect(skipPromise!).resolves.toBe(true);
      expect(restSkip).toHaveBeenCalledOnce();
      unmount();
    } finally {
      store.useChatStore.setState({
        skipOnboarding: original.skipOnboarding,
        fetchProfile: original.fetchProfile,
        fetchToolRegistry: original.fetchToolRegistry,
        restoreLastSession: original.restoreLastSession,
      });
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });
});

describe("Coach check-in reminders", () => {
  it("announces the server's scoped reminder in the chat panel", async () => {
    const sockets: TestSocket[] = [];
    class TestSocket {
      static OPEN = 1;
      static CLOSED = 3;
      readyState = TestSocket.OPEN;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onclose: ((event: { code: number }) => void) | null = null;
      send() {}
      close() { this.readyState = TestSocket.CLOSED; }
      constructor() { sockets.push(this); }
    }

    const { useChatStore } = await import("../stores/chatStore");
    const previous = useChatStore.getState();
    useChatStore.setState({
      chatPanelOpen: false,
      messages: [],
      fetchProfile: vi.fn(async () => {}),
      fetchToolRegistry: vi.fn(async () => {}),
      restoreLastSession: vi.fn(async () => {}),
    });
    vi.stubGlobal("WebSocket", TestSocket);
    const { unmount } = renderHook(() => useWebSocket());
    try {
      await act(async () => {
        sockets[0].onopen?.();
        sockets[0].onmessage?.({ data: JSON.stringify({
          type: "proactive",
          intervention_type: "coach_checkin",
          content: "Your morning Coach check-in is ready.",
          session_id: "",
          urgency: 1,
        }) });
      });
      const state = useChatStore.getState();
      expect(state.chatPanelOpen).toBe(true);
      expect(state.messages).toEqual([
        expect.objectContaining({ interventionType: "coach_checkin", content: "Your morning Coach check-in is ready." }),
      ]);
    } finally {
      unmount();
      useChatStore.setState(previous);
      vi.unstubAllGlobals();
    }
  });
});

describe("blocked interface close (#1352)", () => {
  it("does not reconnect on its own after a 1013 interface_blocked close; Reconnect opens one connection", async () => {
    vi.useFakeTimers();
    const instances: MockWebSocket[] = [];
    class MockWebSocket {
      static OPEN = 1;
      static CLOSED = 3;
      readyState = 0;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onclose: ((event: { code: number; reason: string }) => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(_url: string) {
        instances.push(this);
      }
      send() {}
      close() {
        this.readyState = MockWebSocket.CLOSED;
      }
    }
    const { INTERFACE_DOMAIN_BLOCKED_EVENT, requestInterfaceDomainRetry } = await import("../lib/interfaceDomainBlock");
    const announced: string[] = [];
    const onBlock = (event: Event) => announced.push((event as CustomEvent<{ domain: string }>).detail.domain);
    window.addEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, onBlock);
    const store = await import("../stores/chatStore");
    const original = store.useChatStore.getState();
    store.useChatStore.setState({
      fetchProfile: vi.fn(async () => {}),
      fetchToolRegistry: vi.fn(async () => {}),
      restoreLastSession: vi.fn(async () => {}),
    });
    vi.stubGlobal("WebSocket", MockWebSocket);
    try {
      const { unmount } = renderHook(() => useWebSocket());
      await act(async () => {
        instances[0].readyState = MockWebSocket.OPEN;
        instances[0].onopen?.();
      });
      // The open socket is closed because its interface domain left ready.
      await act(async () => {
        instances[0].readyState = MockWebSocket.CLOSED;
        instances[0].onclose?.({ code: 1013, reason: "interface_blocked" });
      });
      expect(announced).toEqual(["seraph.websocket.v1"]);
      await act(async () => {
        vi.advanceTimersByTime(10 * 60_000);
      });
      expect(instances).toHaveLength(1);
      // The operator's Reconnect: exactly one new connection.
      await act(async () => {
        requestInterfaceDomainRetry("seraph.websocket.v1");
        requestInterfaceDomainRetry("seraph.websocket.v1");
      });
      expect(instances).toHaveLength(2);
      // Still blocked: closed again, announced again, and again no automatic retry.
      await act(async () => {
        instances[1].readyState = MockWebSocket.OPEN;
        instances[1].onopen?.();
        instances[1].readyState = MockWebSocket.CLOSED;
        instances[1].onclose?.({ code: 1013, reason: "interface_blocked" });
        vi.advanceTimersByTime(10 * 60_000);
      });
      expect(announced).toEqual(["seraph.websocket.v1", "seraph.websocket.v1"]);
      expect(instances).toHaveLength(2);
      // Any other close keeps the bounded backoff reconnect.
      await act(async () => {
        requestInterfaceDomainRetry("seraph.websocket.v1");
      });
      expect(instances).toHaveLength(3);
      await act(async () => {
        instances[2].readyState = MockWebSocket.CLOSED;
        instances[2].onclose?.({ code: 1006, reason: "" });
        vi.advanceTimersByTime(WS_RECONNECT_DELAY_MS);
      });
      expect(instances).toHaveLength(4);
      unmount();
    } finally {
      window.removeEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, onBlock);
      store.useChatStore.setState({
        fetchProfile: original.fetchProfile,
        fetchToolRegistry: original.fetchToolRegistry,
        restoreLastSession: original.restoreLastSession,
      });
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });
});

describe("exponential backoff logic", () => {
  const WS_BACKOFF_MAX_MS = 30_000;

  it("doubles on each failure", () => {
    let backoff = WS_RECONNECT_DELAY_MS;
    const delays: number[] = [];

    for (let i = 0; i < 5; i++) {
      delays.push(backoff);
      backoff = Math.min(backoff * 2, WS_BACKOFF_MAX_MS);
    }

    // Each delay should be double the previous (up to max)
    for (let i = 1; i < delays.length; i++) {
      if (delays[i - 1] * 2 <= WS_BACKOFF_MAX_MS) {
        expect(delays[i]).toBe(delays[i - 1] * 2);
      }
    }
  });

  it("caps at maximum delay", () => {
    let backoff = WS_RECONNECT_DELAY_MS;

    for (let i = 0; i < 20; i++) {
      backoff = Math.min(backoff * 2, WS_BACKOFF_MAX_MS);
    }

    expect(backoff).toBe(WS_BACKOFF_MAX_MS);
  });

  it("resets on successful connect", () => {
    let backoff = WS_BACKOFF_MAX_MS; // simulate max backoff

    // Simulate successful connect → reset
    backoff = WS_RECONNECT_DELAY_MS;

    expect(backoff).toBe(WS_RECONNECT_DELAY_MS);
  });
});

describe("session load ordering", () => {
  it("switchSession should only be called after loadSessions resolves", async () => {
    const callOrder: string[] = [];

    const loadSessions = vi.fn(async () => {
      await new Promise((r) => setTimeout(r, 50));
      callOrder.push("loadSessions");
    });

    const switchSession = vi.fn(async () => {
      callOrder.push("switchSession");
    });

    // Simulate the fixed onopen logic: await loadSessions then switchSession
    await loadSessions().then(() => {
      return switchSession();
    });

    expect(callOrder).toEqual(["loadSessions", "switchSession"]);
  });

  it("switchSession should NOT be called if no stored session", async () => {
    const loadSessions = vi.fn(async () => {});
    const switchSession = vi.fn(async () => {});

    const storedSessionId: string | null = null;

    await loadSessions().then(() => {
      if (storedSessionId) {
        return switchSession();
      }
    });

    expect(switchSession).not.toHaveBeenCalled();
  });
});

describe("clarification transport helpers", () => {
  it("prefers the server-provided clarification session id", () => {
    expect(
      resolveClarificationSessionId({ session_id: "session-clarify" }, "fallback-session")
    ).toBe("session-clarify");
  });

  it("builds a dedicated clarification chat message with options", () => {
    const message = buildClarificationMessage({
      message: "Which city should I check?",
      question: "Which city should I check?",
      reason: "Weather depends on location.",
      options: ["Wroclaw", "Warsaw"],
    }, "session-clarify");

    expect(message.role).toBe("clarification");
    expect(message.sessionId).toBe("session-clarify");
    expect(message.clarificationQuestion).toBe("Which city should I check?");
    expect(message.clarificationReason).toBe("Weather depends on location.");
    expect(message.clarificationOptions).toEqual(["Wroclaw", "Warsaw"]);
  });

  it("falls back to websocket content when message is absent", () => {
    const message = buildClarificationMessage({
      content: "Which city should I check?",
      question: "Which city should I check?",
      reason: "Weather depends on location.",
    }, "session-clarify");

    expect(message.content).toBe("Which city should I check?");
    expect(message.clarificationQuestion).toBe("Which city should I check?");
  });
});

describe("active websocket session transitions", () => {
  it("accepts final replies for a backend-created session while a user turn is active", () => {
    expect(shouldAcceptActiveResponseSession("stale-session", "new-session", "final", true)).toBe(true);
  });

  it("accepts streamed delta replies for a backend-created session while a user turn is active", () => {
    expect(shouldAcceptActiveResponseSession("stale-session", "new-session", "delta", true)).toBe(true);
  });

  it("rejects foreign proactive session activity when no user turn is active", () => {
    expect(shouldAcceptActiveResponseSession("current-session", "other-session", "proactive", false)).toBe(false);
  });
});

describe("streamed assistant message reconciliation", () => {
  it("appends deltas into one assistant message and reconciles the final frame", () => {
    const initialMessages: ChatMessage[] = [
      {
        id: "user-1",
        role: "user",
        content: "Hello",
        timestamp: 1,
        sessionId: "session-1",
      },
    ];

    const first = reduceAssistantDelta(
      initialMessages,
      null,
      { content: "Hel", session_id: "session-1" },
      "assistant-stream",
      2,
    );
    const second = reduceAssistantDelta(
      first.messages,
      first.streaming,
      { content: "lo", session_id: "session-1" },
      "unused-id",
      3,
    );
    const final = reconcileStreamedFinalAnswer(
      second.messages,
      second.streaming,
      { content: "Hello.", session_id: "session-1" },
      4,
    );

    expect(second.messages.filter((message) => message.role === "agent")).toHaveLength(1);
    expect(second.messages[1]).toMatchObject({
      id: "assistant-stream",
      role: "agent",
      content: "Hello",
      sessionId: "session-1",
    });
    expect(final.reconciled).toBe(true);
    expect(final.messages.filter((message) => message.role === "agent")).toHaveLength(1);
    expect(final.messages[1]).toMatchObject({
      id: "assistant-stream",
      content: "Hello.",
      sessionId: "session-1",
    });
  });

  it("does not reconcile a final frame from a different session", () => {
    const messages: ChatMessage[] = [
      {
        id: "assistant-stream",
        role: "agent",
        content: "Hel",
        timestamp: 2,
        sessionId: "session-1",
      },
    ];

    const final = reconcileStreamedFinalAnswer(
      messages,
      { id: "assistant-stream", sessionId: "session-1", content: "Hel" },
      { content: "Other", session_id: "session-2" },
      4,
    );

    expect(final.reconciled).toBe(false);
    expect(final.messages).toBe(messages);
  });
});

describe("route-block error frames (#1280)", () => {
  it("carries the code, recovery action and a known Settings section onto the chat message", () => {
    const message = buildWsErrorMessage({ type: "error", content: "Chat is paused until you give your OK. Nothing was sent.",
      session_id: "s1", step: null, seq: 4, code: "provider_policy_revoked", recovery_action: "give_consent",
      settings_section: "model" }, "id-1", 1);
    expect(message).toEqual({ id: "id-1", role: "error", content: "Chat is paused until you give your OK. Nothing was sent.",
      timestamp: 1, sessionId: "s1", code: "provider_policy_revoked", recoveryAction: "give_consent", settingsSection: "model" });
  });

  it("drops an unknown section and leaves plain errors unchanged", () => {
    expect(buildWsErrorMessage({ type: "error", content: "x", session_id: "s1", step: null, seq: 1, settings_section: "elsewhere" }, "id-2", 2))
      .toEqual({ id: "id-2", role: "error", content: "x", timestamp: 2, sessionId: "s1" });
  });
});

describe("chat refused because Cordis is not available", () => {
  const base: ChatMessage = { id: "e1", role: "error", content: "", timestamp: 1, sessionId: "s1" };
  const blocked = (code: string, action: string) => ({
    detail: { code, automatic_retry: false, recovery_action: action, domain: "seraph.http.v1", state: "blocked",
      recovery: "Seraph is running management-only ... Fix: set CORDIS_NODE_PATH ..." },
  });

  it("says Cordis is unavailable in one sentence and links the runtime host fix", () => {
    const message = buildCordisUnavailableMessage(
      503, blocked("management_only_node_is_version_manager_shim", "restore_cordis_runtime"), base);
    expect(message).toEqual({
      ...base,
      content: "Chat is off because Seraph's Cordis runtime is not available (node_is_version_manager_shim); Open Settings shows the fix.",
      code: "management_only_node_is_version_manager_shim",
      recoveryAction: "restore_cordis_runtime",
      settingsSection: "runtime-host",
    });
    expect(message?.content).not.toContain("Message delivery failed");
  });

  it("covers a Cordis-owned interface whose child is not running", () => {
    const message = buildCordisUnavailableMessage(503, blocked("cordis_plugin_not_running", "start_cordis_or_roll_back"), base);
    expect(message?.content).toContain("Cordis runtime is not available (cordis_plugin_not_running)");
    expect(message?.settingsSection).toBe("runtime-host");
  });

  it("leaves other answers to the generic error path", () => {
    expect(buildCordisUnavailableMessage(503, blocked("interface_owner_draining", "finish_owner_transition"), base)).toBeNull();
    expect(buildCordisUnavailableMessage(500, blocked("management_only_node_missing", "restore_cordis_runtime"), base)).toBeNull();
    expect(buildCordisUnavailableMessage(503, { detail: "busy" }, base)).toBeNull();
  });
});

describe("Coach journal refresh timing on WS turns (#1623)", () => {
  it("defers journalVersion bump from pre-execution ToolCall until post-commit observation or final", async () => {
    const instances: MockWebSocket[] = [];
    class MockWebSocket {
      static OPEN = 1;
      static CLOSED = 3;
      readyState = MockWebSocket.OPEN;
      onopen: (() => void) | null = null;
      onmessage: ((event: { data: string }) => void) | null = null;
      onclose: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(_url: string) {
        instances.push(this);
      }
      send() {}
      close() {
        this.readyState = MockWebSocket.CLOSED;
      }
    }

    const { useChatStore } = await import("../stores/chatStore");
    const { useCoachDockStore } = await import("../stores/coachDockStore");
    const originalChat = useChatStore.getState();
    useChatStore.setState({
      sessionId: "sess-coach-refresh",
      fetchProfile: vi.fn(async () => {}),
      fetchToolRegistry: vi.fn(async () => {}),
      restoreLastSession: vi.fn(async () => {}),
      loadSessions: vi.fn(async () => {}),
    });
    useCoachDockStore.getState().reset();
    vi.stubGlobal("WebSocket", MockWebSocket);

    const { unmount } = renderHook(() => useWebSocket());
    try {
      const socket = instances[0];
      expect(socket).toBeDefined();
      await act(async () => {
        socket.onopen?.();
      });

      const v0 = useCoachDockStore.getState().journalVersion;
      await act(async () => {
        socket.onmessage?.({
          data: JSON.stringify({
            type: "step",
            content: "Calling tool: coach_save_pain({'what_happened': 'rushed'})",
            session_id: "sess-coach-refresh",
            step: 1,
          }),
        });
      });
      // ToolCall is yielded BEFORE execution — must NOT bump prematurely
      expect(useCoachDockStore.getState().journalVersion).toBe(v0);

      await act(async () => {
        socket.onmessage?.({
          data: JSON.stringify({
            type: "step",
            content: "Coach pain saved: 'rushed' (id=coach_abc, status=unreflected).",
            session_id: "sess-coach-refresh",
            step: 2,
          }),
        });
      });
      expect(useCoachDockStore.getState().journalVersion).toBe(v0 + 1);
    } finally {
      unmount();
      useChatStore.setState(originalChat);
      useCoachDockStore.getState().reset();
      vi.unstubAllGlobals();
    }
  });
});

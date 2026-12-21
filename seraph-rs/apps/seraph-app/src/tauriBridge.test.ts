import { beforeEach, describe, expect, it, vi } from "vitest";
import { CompanionState, MessageKind, ThemeMode } from "@seraph/pixel-ui";

type EventHandler = (event: { payload: unknown }) => void;

const listeners = new Map<string, EventHandler[]>();
const invokeMock = vi.fn();

vi.mock("@tauri-apps/api/core", () => ({
  invoke: (...args: unknown[]) => invokeMock(...args),
}));

vi.mock("@tauri-apps/api/event", () => ({
  listen: async (eventName: string, handler: EventHandler) => {
    const existing = listeners.get(eventName) ?? [];
    existing.push(handler);
    listeners.set(eventName, existing);
    return () => {
      const current = listeners.get(eventName);
      if (!current) return;
      listeners.set(
        eventName,
        current.filter((cb) => cb !== handler),
      );
    };
  },
}));

function emitEvent(eventName: string, payload: unknown): void {
  for (const handler of listeners.get(eventName) ?? []) {
    handler({ payload });
  }
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 6; i += 1) {
    await Promise.resolve();
  }
}

describe("createTauriHostBridge", () => {
  beforeEach(() => {
    listeners.clear();
    invokeMock.mockReset();
    const store = new Map<string, string>();
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      value: {
        getItem: (key: string) => store.get(key) ?? null,
        setItem: (key: string, val: string) => {
          store.set(key, String(val));
        },
        removeItem: (key: string) => {
          store.delete(key);
        },
        clear: () => {
          store.clear();
        },
      },
    });
    document.documentElement.removeAttribute("data-theme");
    invokeMock.mockImplementation(async (cmd: string) => {
      switch (cmd) {
        case "get_desktop_status":
          return {
            platform: "tauri-macos",
            stt_mode: "apple_speech_on_device",
            whisperkit_available: false,
            apple_speech_available: true,
            edge_paired: false,
            edge_daemon_enabled: false,
            edge_daemon_running: false,
            mcp_bridge_running: false,
            backend_origin: "https://jupyter.tailc2cf6a.ts.net",
            hotkey: "Option+Space",
            last_hud_pop_ms: null,
            auto_speak: true,
            tts_voice: "af_heart",
            tts_speed: 1.0,
            voice_language: "auto",
          };
        case "save_desktop_config":
          return {
            platform: "tauri-macos",
            stt_mode: "apple_speech_on_device",
            whisperkit_available: false,
            apple_speech_available: true,
            edge_paired: false,
            edge_daemon_enabled: true,
            edge_daemon_running: false,
            mcp_bridge_running: false,
            backend_origin: "https://jupyter.tailc2cf6a.ts.net",
            hotkey: "Option+Space",
            last_hud_pop_ms: null,
            auto_speak: true,
            tts_voice: "af_heart",
            tts_speed: 1.0,
            voice_language: "auto",
          };
        case "get_mobile_pairing_status":
          return { configured: false, origin: null, pairing_id_prefix: null };
        case "backend_proxy_request":
          return { status: 200, body: "[]", contentType: "application/json" };
        case "get_vpn_connectivity_status":
          return {
            state: "connected",
            tailscale_interface_up: true,
            other_vpn_active: false,
            backend_reachable: true,
            detail: "ok",
          };
        case "set_active_session":
          return 1;
        default:
          return undefined;
      }
    });
  });

  it("deduplicates local client_msg_id and skips null-session echoed transcripts on active session", async () => {
    const { createTauriHostBridge } = await import("./tauriBridge");
    const { bridge, dispose } = createTauriHostBridge();
    try {
      await flushMicrotasks();

      invokeMock.mockImplementation(async (cmd: string) => {
        if (cmd === "backend_proxy_request") {
          return {
            status: 200,
            body: JSON.stringify([{ id: "m1", role: "user", content: "Existing" }]),
            contentType: "application/json",
          };
        }
        if (cmd === "set_active_session") return 2;
        return undefined;
      });
      await bridge.selectSession("sess-1");
      expect(bridge.getSnapshot().sessionId).toBe("sess-1");
      expect(bridge.getSnapshot().messages).toHaveLength(1);

      await bridge.sendMessage("Hello world");
      const sendCall = invokeMock.mock.calls.find((call: unknown[]) => call[0] === "send_voice_text");
      expect(sendCall).toBeTruthy();
      const sentClientMsgId = (sendCall?.[1] as { clientMsgId: string }).clientMsgId;
      expect(sentClientMsgId).toBeTruthy();
      expect(bridge.getSnapshot().messages).toHaveLength(2);

      // Duplicate echo matching local client_msg_id is dropped.
      emitEvent("seraph://voice-transcript", {
        text: "Hello world",
        client_msg_id: sentClientMsgId,
        session_id: "sess-1",
      });
      expect(bridge.getSnapshot().messages).toHaveLength(2);

      // Echo with null session_id and a client_msg_id while viewing an active session is dropped.
      emitEvent("seraph://voice-transcript", {
        text: "Other window text",
        client_msg_id: "other-window-uuid",
        session_id: null,
      });
      expect(bridge.getSnapshot().messages).toHaveLength(2);

      // Transcript belonging to the active session from another window is appended.
      emitEvent("seraph://voice-transcript", {
        text: "Voice from HUD",
        client_msg_id: "hud-uuid-2",
        session_id: "sess-1",
      });
      expect(bridge.getSnapshot().messages).toHaveLength(3);
      expect(bridge.getSnapshot().messages[2]?.content).toBe("Voice from HUD");
      expect(bridge.getSnapshot().messages[2]?.kind).toBe(MessageKind.User);
    } finally {
      dispose();
    }
  });

  it("enforces monotonic session_seq ordering on seraph://session-changed", async () => {
    const { createTauriHostBridge } = await import("./tauriBridge");
    const { bridge, dispose } = createTauriHostBridge();
    try {
      await flushMicrotasks();

      invokeMock.mockImplementation(async (cmd: string) => {
        if (cmd === "backend_proxy_request") {
          return { status: 200, body: "[]", contentType: "application/json" };
        }
        return undefined;
      });

      emitEvent("seraph://session-changed", { session_id: "sess-new", seq: 5 });
      await flushMicrotasks();
      expect(bridge.getSnapshot().sessionId).toBe("sess-new");

      // Stale seq <= 5 is ignored.
      emitEvent("seraph://session-changed", { session_id: "sess-old", seq: 4 });
      await flushMicrotasks();
      expect(bridge.getSnapshot().sessionId).toBe("sess-new");

      emitEvent("seraph://session-changed", { session_id: null, seq: 5 });
      await flushMicrotasks();
      expect(bridge.getSnapshot().sessionId).toBe("sess-new");

      // Newer seq applies.
      emitEvent("seraph://session-changed", { session_id: null, seq: 6 });
      await flushMicrotasks();
      expect(bridge.getSnapshot().sessionId).toBeNull();
    } finally {
      dispose();
    }
  });

  it("handles theme-changed system mode, hud-visibility, setHudHeight, and voice-error-cleared", async () => {
    const { createTauriHostBridge } = await import("./tauriBridge");
    const { bridge, dispose } = createTauriHostBridge();
    try {
      await flushMicrotasks();

      emitEvent("seraph://theme-changed", "system");
      expect(bridge.getSnapshot().theme).toBe(ThemeMode.System);
      expect(window.localStorage.getItem("seraph_desktop_theme")).toBe(ThemeMode.System);

      expect(bridge.getSnapshot().hudVisible).toBe(true);
      emitEvent("seraph://hud-visibility", false);
      expect(bridge.getSnapshot().hudVisible).toBe(false);
      emitEvent("seraph://hud-visibility", true);
      expect(bridge.getSnapshot().hudVisible).toBe(true);

      await bridge.setHudHeight?.(280);
      expect(invokeMock).toHaveBeenCalledWith("set_hud_height", { height: 280 });

      emitEvent("seraph://voice-error", { message: "Mic busy" });
      expect(bridge.getSnapshot().voiceError).toBe("Mic busy");
      expect(bridge.getSnapshot().voiceState).toBe(CompanionState.Alert);

      emitEvent("seraph://voice-error-cleared", {});
      expect(bridge.getSnapshot().voiceError).toBeNull();
      expect(bridge.getSnapshot().voiceState).toBe(CompanionState.Idle);
    } finally {
      dispose();
    }
  });

  it("handles voice-tool, voice-tts-error, approval, clarification, proactive, and double-echo dedup", async () => {
    const { createTauriHostBridge } = await import("./tauriBridge");
    const { bridge, dispose } = createTauriHostBridge();
    try {
      await flushMicrotasks();

      // Double-echo client_msg_id dedup: both immediate and backend echoes are ignored.
      await bridge.sendMessage("Ping");
      const sendCall = invokeMock.mock.calls.find((call: unknown[]) => call[0] === "send_voice_text");
      const sentId = (sendCall?.[1] as { clientMsgId: string }).clientMsgId;
      emitEvent("seraph://voice-transcript", { text: "Ping", client_msg_id: sentId, session_id: null });
      emitEvent("seraph://voice-transcript", { text: "Ping", client_msg_id: sentId, session_id: null });
      expect(bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.User)).toHaveLength(1);

      // Tool call -> tool result updates running card to done.
      emitEvent("seraph://voice-tool", {
        phase: "call",
        turn_id: "t1",
        tool_name: "read_file",
        summary: "Reading notes",
        step: 1,
      });
      emitEvent("seraph://voice-tool", {
        phase: "result",
        turn_id: "t1",
        tool_name: "read_file",
        content: "Loaded 4 lines",
        step: 2,
      });
      const tools = bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.Tool);
      expect(tools).toHaveLength(1);
      expect(tools[0]?.toolCard?.status).toBe("done");
      expect(tools[0]?.content).toBe("Loaded 4 lines");

      // TTS warning does not clobber voice-final or voiceState.
      emitEvent("seraph://voice-delta", { content: "Answer" });
      emitEvent("seraph://voice-tts-error", { code: "tts_down", message: "Kokoro offline" });
      expect(bridge.getSnapshot().ttsWarning).toBe("Kokoro offline");
      expect(bridge.getSnapshot().voiceState).not.toBe(CompanionState.Alert);
      emitEvent("seraph://voice-final", { content: "Answer text." });
      expect(bridge.getSnapshot().ttsWarning).toBe("Kokoro offline");
      expect(bridge.getSnapshot().messages.some((m) => m.kind === MessageKind.Agent && m.content === "Answer text.")).toBe(true);
      bridge.clearTtsWarning?.();
      expect(bridge.getSnapshot().ttsWarning).toBeNull();

      // Approval requested (deduped by approval_id).
      emitEvent("seraph://approval-requested", {
        approval_id: "apr-1",
        tool_name: "shell_execute",
        risk_level: "high",
        summary: "Run script",
        content: "Approve?",
        required_permissions: ["exec"],
      });
      emitEvent("seraph://approval-requested", {
        approval_id: "apr-1",
        tool_name: "shell_execute",
        risk_level: "high",
        summary: "Run script",
        content: "Approve?",
      });
      expect(bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.Approval)).toHaveLength(1);

      // Clarification requested.
      emitEvent("seraph://clarification-requested", {
        content: "Pick one",
        question: "Which env?",
        reason: "Both exist",
        options: ["dev", "prod"],
      });
      const clr = bridge.getSnapshot().messages.find((m) => m.kind === MessageKind.Clarification);
      expect(clr?.question).toBe("Which env?");
      expect(clr?.options).toEqual(["dev", "prod"]);

      // Proactive event.
      emitEvent("seraph://proactive", { content: "Evening check-in", category: "coach_checkin" });
      const pro = bridge.getSnapshot().messages.find((m) => m.kind === MessageKind.Proactive);
      expect(pro?.content).toBe("Evening check-in");
      expect(pro?.category).toBe("coach_checkin");

      // Sibling-window double-echo dedup: foreign client_msg_id emitted twice renders once.
      const usersBefore = bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.User).length;
      emitEvent("seraph://voice-transcript", {
        text: "From sibling",
        client_msg_id: "foreign-uuid-77",
        session_id: null,
      });
      emitEvent("seraph://voice-transcript", {
        text: "From sibling",
        client_msg_id: "foreign-uuid-77",
        session_id: null,
      });
      expect(bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.User)).toHaveLength(
        usersBefore + 1,
      );

      // Fallback short-window dedup when client_msg_id is absent.
      emitEvent("seraph://voice-transcript", {
        text: "No id spoken turn",
        client_msg_id: null,
        session_id: null,
      });
      emitEvent("seraph://voice-transcript", {
        text: "No id spoken turn",
        client_msg_id: null,
        session_id: null,
      });
      expect(
        bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.User && m.content === "No id spoken turn"),
      ).toHaveLength(1);

      // Stale streamingId clears cleanly on voice-state: idle (prevents composer lockout)
      // and on new voice-transcript / approval-requested (prevents cross-turn text splicing).
      emitEvent("seraph://voice-delta", { content: "Interrupted ", session_id: null });
      emitEvent("seraph://voice-state", { state: "idle" });
      expect(bridge.getSnapshot().busy).toBe(false);
      emitEvent("seraph://voice-delta", { content: "Fresh reply.", session_id: null });
      const freshAgent = bridge
        .getSnapshot()
        .messages.filter((m) => m.kind === MessageKind.Agent && m.content === "Fresh reply.");
      expect(freshAgent).toHaveLength(1);
      emitEvent("seraph://voice-final", { content: "Fresh reply.", session_id: null });

      // Theme sync + HUD controls.
      bridge.setTheme(ThemeMode.Night);
      expect(invokeMock).toHaveBeenCalledWith("set_theme", { theme: ThemeMode.Night });
      emitEvent("seraph://theme-changed", ThemeMode.Paper);
      expect(bridge.getSnapshot().theme).toBe(ThemeMode.Paper);
      await bridge.toggleHud?.();
      expect(invokeMock).toHaveBeenCalledWith("toggle_hud");
      await bridge.focusHudPanel?.();
      expect(invokeMock).toHaveBeenCalledWith("focus_hud_panel");

      // Running tool card settles to error on voice-error.
      emitEvent("seraph://voice-tool", {
        phase: "call",
        turn_id: "t-err",
        tool_name: "shell_execute",
        summary: "Running cmd",
        step: 1,
      });
      emitEvent("seraph://voice-error", { message: "Disconnected" });
      const lastTool = [...bridge.getSnapshot().messages]
        .reverse()
        .find((m) => m.kind === MessageKind.Tool && m.turnId === "t-err");
      expect(lastTool?.toolCard?.status).toBe("error");
    } finally {
      dispose();
    }
  });

  it("validates notification deep links, maps edgeDaemonEnabled, and proxies capture/draft commands", async () => {
    const { createTauriHostBridge } = await import("./tauriBridge");
    const { bridge, dispose } = createTauriHostBridge();
    try {
      await flushMicrotasks();
      expect(listeners.has("seraph://notification-clicked")).toBe(true);
      const seenLinks: string[] = [];
      bridge.onNotificationClicked?.((link) => seenLinks.push(link));
      emitEvent("seraph://notification-clicked", "javascript:alert(1)");
      emitEvent("seraph://notification-clicked", "seraph://inbox/bad id");
      emitEvent("seraph://notification-clicked", "seraph://inbox/item-42");
      emitEvent("seraph://notification-clicked", "seraph://view/armory");
      expect(seenLinks).toEqual(["seraph://inbox/item-42", "seraph://view/armory"]);

      await bridge.updateHudConfig?.({ edgeDaemonEnabled: true });
      expect(invokeMock).toHaveBeenCalledWith(
        "save_desktop_config",
        expect.objectContaining({
          patch: expect.objectContaining({ edge_daemon_enabled: true }),
        }),
      );

      await bridge.captureRegionPreview?.();
      expect(invokeMock).toHaveBeenCalledWith("capture_region_preview");
      await bridge.replayOfflineDraft?.("draft-99");
      expect(invokeMock).toHaveBeenCalledWith("replay_offline_draft", { clientMsgId: "draft-99" });

      const userCountBefore = bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.User).length;
      const okSend = await bridge.sendConfirmedMessage?.("Morning check-in");
      expect(okSend).toBe(true);
      expect(invokeMock).toHaveBeenCalledWith(
        "send_voice_text",
        expect.objectContaining({ text: "Morning check-in", requireConnected: true }),
      );
      expect(bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.User)).toHaveLength(
        userCountBefore + 1,
      );

      invokeMock.mockImplementationOnce(async () => {
        throw new Error("voice_socket_offline");
      });
      const failedSend = await bridge.sendConfirmedMessage?.("Should not append");
      expect(failedSend).toBe(false);
      expect(bridge.getSnapshot().messages.filter((m) => m.kind === MessageKind.User)).toHaveLength(
        userCountBefore + 1,
      );
    } finally {
      dispose();
    }
  });

  it("wires openSettings only when onOpenSettings option is supplied", async () => {
    const { createTauriHostBridge } = await import("./tauriBridge");
    const defaultCreated = createTauriHostBridge();
    try {
      expect(defaultCreated.bridge.openSettings).toBeUndefined();
    } finally {
      defaultCreated.dispose();
    }

    const onOpenSettings = vi.fn();
    const withDrawer = createTauriHostBridge({ onOpenSettings });
    try {
      withDrawer.bridge.openSettings?.("forgejo");
      expect(onOpenSettings).toHaveBeenCalledWith("forgejo");
      withDrawer.bridge.openSettings?.("connectors", "slack");
      expect(onOpenSettings).toHaveBeenLastCalledWith("connectors", "slack");
    } finally {
      withDrawer.dispose();
    }
  });

  it("maps Slice 9 status fields, validates seraph://pair# links, and forwards new commands", async () => {
    invokeMock.mockImplementation(async (cmd: string) => {
      switch (cmd) {
        case "get_desktop_status":
          return {
            platform: "tauri-macos",
            stt_mode: "apple_speech_on_device",
            whisperkit_available: false,
            apple_speech_available: true,
            edge_paired: false,
            edge_daemon_enabled: false,
            edge_daemon_running: false,
            mcp_bridge_running: false,
            backend_origin: "https://jupyter.tailc2cf6a.ts.net",
            hotkey: "Option+Space",
            last_hud_pop_ms: null,
            auto_speak: true,
            tts_voice: "af_heart",
            tts_speed: 1.0,
            voice_language: "auto",
            setup_completed: false,
            has_operator_session: true,
            hotkey_registered: false,
            hotkey_error: "Option+Space already in use",
            mic_permission: "granted",
            speech_permission: "denied",
          };
        case "save_desktop_config":
          return {
            platform: "tauri-macos",
            stt_mode: "apple_speech_on_device",
            whisperkit_available: false,
            apple_speech_available: true,
            edge_paired: false,
            edge_daemon_enabled: false,
            edge_daemon_running: false,
            mcp_bridge_running: false,
            backend_origin: "https://jupyter.tailc2cf6a.ts.net",
            hotkey: "Option+Space",
            last_hud_pop_ms: null,
            auto_speak: true,
            tts_voice: "af_heart",
            tts_speed: 1.0,
            voice_language: "auto",
            setup_completed: true,
            has_operator_session: true,
            hotkey_registered: true,
            hotkey_error: null,
            mic_permission: "granted",
            speech_permission: "granted",
          };
        case "open_system_settings":
          return true;
        case "preview_mobile_pairing_input":
          return { configured: true, origin: "https://jupyter.tailc2cf6a.ts.net", pairing_id_prefix: "pairing-1234" };
        case "get_mobile_pairing_status":
          return { configured: false, origin: null, pairing_id_prefix: null };
        case "backend_proxy_request":
          return { status: 200, body: "[]", contentType: "application/json" };
        case "get_vpn_connectivity_status":
          return { state: "connected", tailscale_interface_up: true, other_vpn_active: false, backend_reachable: true, detail: "ok" };
        default:
          return undefined;
      }
    });

    const { createTauriHostBridge } = await import("./tauriBridge");
    const { bridge, dispose } = createTauriHostBridge();
    try {
      await flushMicrotasks();
      const status = await bridge.getEdgeStatus?.();
      expect(status?.setupCompleted).toBe(false);
      expect(status?.hasOperatorSession).toBe(true);
      expect(status?.hotkeyRegistered).toBe(false);
      expect(status?.hotkeyError).toBe("Option+Space already in use");
      expect(status?.micPermission).toBe("granted");
      expect(status?.speechPermission).toBe("denied");

      const updated = await bridge.updateHudConfig?.({ setupCompleted: true });
      expect(invokeMock).toHaveBeenCalledWith(
        "save_desktop_config",
        expect.objectContaining({ patch: expect.objectContaining({ setup_completed: true }) }),
      );
      expect(updated?.setupCompleted).toBe(true);

      const received: string[] = [];
      const unsub = bridge.onPairingLink?.((link) => received.push(link));
      emitEvent("seraph://pairing-link", "javascript:alert(1)");
      emitEvent("seraph://pairing-link", "https://evil.example/pair#v=1");
      emitEvent("seraph://pairing-link", "seraph://pair#v=1&data=abc123");
      expect(received).toEqual(["seraph://pair#v=1&data=abc123"]);
      unsub?.();

      expect(await bridge.openSystemSettings?.("microphone")).toBe(true);
      expect(invokeMock).toHaveBeenCalledWith("open_system_settings", { pane: "microphone" });

      const preview = await bridge.previewMobilePairingInput?.("seraph://pair#v=1&data=abc123");
      expect(invokeMock).toHaveBeenCalledWith("preview_mobile_pairing_input", { pairingInput: "seraph://pair#v=1&data=abc123" });
      expect(preview?.origin).toBe("https://jupyter.tailc2cf6a.ts.net");

      await bridge.previewVoiceSample?.({ text: "Hello", voice: "af_heart", speed: 1.0, language: "en" });
      expect(invokeMock).toHaveBeenCalledWith("preview_voice_sample", {
        text: "Hello",
        voice: "af_heart",
        speed: 1.0,
        language: "en",
      });
    } finally {
      dispose();
    }
  });

  it("decodes safe binary responses via backend_proxy_binary and rejects SVG/HTML/invalid base64", async () => {
    const { createTauriHostBridge } = await import("./tauriBridge");
    const { bridge, dispose } = createTauriHostBridge();
    try {
      const pngBytes = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
      const pngB64 = btoa(String.fromCharCode(...pngBytes));

      invokeMock.mockImplementationOnce(async (cmd: string, args: unknown) => {
        expect(cmd).toBe("backend_proxy_binary");
        expect(args).toEqual({
          path: "/api/observer/screen-artifacts/obs-1/image",
          method: "GET",
          headers: { Accept: "image/png" },
        });
        return {
          status: 200,
          body_base64: pngB64,
          contentType: "image/png",
          contentDisposition: 'inline; filename="obs-1.png"',
          byteLength: pngBytes.length,
        };
      });

      const resp = await bridge.apiFetchBinary?.("/api/observer/screen-artifacts/obs-1/image", {
        headers: { Accept: "image/png" },
      });
      expect(resp?.status).toBe(200);
      expect(resp?.headers.get("Content-Type")).toBe("image/png");
      expect(resp?.headers.get("Content-Disposition")).toBe('inline; filename="obs-1.png"');
      expect(resp?.headers.get("X-Content-Type-Options")).toBe("nosniff");
      const receivedBytes = new Uint8Array(await resp!.arrayBuffer());
      expect(Array.from(receivedBytes)).toEqual(Array.from(pngBytes));

      await expect(
        bridge.apiFetchBinary?.("/api/documents/builds/b1/outputs/pdf", { method: "POST" }),
      ).rejects.toThrow(/GET or HEAD/i);

      invokeMock.mockImplementationOnce(async () => ({
        status: 200,
        body_base64: btoa("<svg onload=alert(1)></svg>"),
        contentType: "image/svg+xml; charset=utf-8",
        byteLength: 27,
      }));
      await expect(
        bridge.apiFetchBinary?.("/api/observer/screen-artifacts/obs-2/image"),
      ).rejects.toThrow(/Blocked unsafe binary content type/i);

      invokeMock.mockImplementationOnce(async () => ({
        status: 200,
        body_base64: "!!!not-base64!!!",
        contentType: "application/pdf",
        byteLength: 16,
      }));
      await expect(
        bridge.apiFetchBinary?.("/api/documents/builds/b1/outputs/pdf"),
      ).rejects.toThrow();

      // Non-allowlisted XML rejected by strict allowlist
      invokeMock.mockImplementationOnce(async () => ({
        status: 200,
        body_base64: btoa("<xml/>"),
        contentType: "text/xml",
        byteLength: 6,
      }));
      await expect(
        bridge.apiFetchBinary?.("/api/documents/builds/b1/outputs/pdf"),
      ).rejects.toThrow(/Blocked unsafe binary content type/i);

      // byteLength mismatch rejected
      invokeMock.mockImplementationOnce(async () => ({
        status: 200,
        body_base64: pngB64,
        contentType: "image/png",
        byteLength: 999,
      }));
      await expect(
        bridge.apiFetchBinary?.("/api/observer/screen-artifacts/obs-1/image"),
      ).rejects.toThrow(/length mismatch/i);

      // 304 Not Modified returns null-body Response without crashing
      invokeMock.mockImplementationOnce(async () => ({
        status: 304,
        body_base64: "",
        contentType: "",
        byteLength: 0,
      }));
      const notMod = await bridge.apiFetchBinary?.("/api/observer/screen-artifacts/obs-1/image");
      expect(notMod?.status).toBe(304);
      expect(await notMod?.text()).toBe("");
    } finally {
      dispose();
    }
  });
});

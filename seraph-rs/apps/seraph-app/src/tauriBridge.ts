import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import {
  ALLOWED_BINARY_ERROR_MIME_TYPES,
  ALLOWED_BINARY_MIME_TYPES,
  AudioOwnership,
  CompanionState,
  HostPlatform,
  MessageKind,
  RpgView,
  SttBackendMode,
  ThemeMode,
  VpnConnectivityState,
  humanizeReadinessReason,
  type ActionApprovalCardPayload,
  type CapturePreview,
  type ChatSnapshot,
  type EdgeRuntimeStatus,
  type HudConfig,
  type MobilePairingSummary,
  type OfflineVoiceDraft,
  type PixelMessage,
  type SeraphHostBridge,
  type SessionSummary,
  type VocabularyConfig,
  type VpnConnectivityStatus,
} from "@seraph/pixel-ui";

interface ProxyResponsePayload {
  status: number;
  body: string;
  contentType?: string;
}

interface ProxyBinaryResponsePayload {
  status: number;
  body_base64: string;
  contentType?: string;
  contentDisposition?: string;
  byteLength: number;
}

const NULL_BODY_STATUSES = new Set([204, 205, 304]);

function decodeBase64Bytes(encoded: string): Uint8Array {
  if (!encoded) {
    return new Uint8Array(0);
  }
  const binary = atob(encoded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function normalizeMime(raw: string | undefined): string {
  if (!raw) return "";
  return raw.split(";", 1)[0]?.trim().toLowerCase() ?? "";
}

interface DesktopStatusPayload {
  platform: string;
  stt_mode: string;
  whisperkit_available: boolean;
  apple_speech_available: boolean;
  edge_paired: boolean;
  edge_daemon_enabled: boolean;
  edge_daemon_running: boolean;
  mcp_bridge_running: boolean;
  backend_origin: string;
  hotkey: string;
  last_hud_pop_ms: number | null;
  auto_speak: boolean;
  tts_voice: string;
  tts_speed: number;
  voice_language: string;
  setup_completed?: boolean;
  has_operator_session?: boolean;
  hotkey_registered?: boolean;
  hotkey_error?: string | null;
  mic_permission?: string;
  speech_permission?: string;
}

function parsePlatform(raw: string): HostPlatform {
  if (raw === "tauri-macos") return HostPlatform.TauriMacos;
  if (raw === "tauri-ios") return HostPlatform.TauriIos;
  if (raw === "tauri-linux") return HostPlatform.TauriLinux;
  return HostPlatform.Web;
}

function parseSttMode(raw: string): SttBackendMode {
  if (raw === "whisperkit_ane") return SttBackendMode.WhisperKitAne;
  if (raw === "apple_speech_on_device") return SttBackendMode.AppleSpeechOnDevice;
  return SttBackendMode.JupyterRemoteWs;
}

function parseCompanionState(raw: string): CompanionState {
  switch (raw) {
    case "listening":
      return CompanionState.Listening;
    case "thinking":
      return CompanionState.Thinking;
    case "speaking":
      return CompanionState.Speaking;
    case "alert":
      return CompanionState.Alert;
    case "idle":
    default:
      return CompanionState.Idle;
  }
}

function applyThemeToDom(mode: ThemeMode): void {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  if (mode === ThemeMode.Paper) {
    root.setAttribute("data-theme", "light");
  } else if (mode === ThemeMode.Night) {
    root.setAttribute("data-theme", "dark");
  } else {
    const prefersLight =
      typeof window !== "undefined"
      && typeof window.matchMedia === "function"
      && window.matchMedia("(prefers-color-scheme: light)").matches;
    root.setAttribute("data-theme", prefersLight ? "light" : "dark");
  }
}

function readSavedTheme(): ThemeMode {
  if (typeof window === "undefined") return ThemeMode.Paper;
  try {
    const raw = window.localStorage?.getItem("seraph_desktop_theme");
    if (raw === ThemeMode.Night) return ThemeMode.Night;
    if (raw === ThemeMode.System) return ThemeMode.System;
  } catch {
    // Ignore storage read restrictions.
  }
  return ThemeMode.Paper;
}

function makeClientMsgId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `msg-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export interface CreateTauriHostBridgeOptions {
  onOpenSettings?: (section?: string, focusTarget?: string) => void;
}

export function createTauriHostBridge(options?: CreateTauriHostBridgeOptions): {
  bridge: SeraphHostBridge;
  dispose: () => void;
} {
  const listeners = new Set<() => void>();
  const navListeners = new Set<(view: RpgView) => void>();
  const actionButtonListeners = new Set<() => void>();
  const notificationClickListeners = new Set<(deepLink: string) => void>();
  const pairingLinkListeners = new Set<(rawLink: string) => void>();
  const DEEP_LINK_RE = /^seraph:\/\/(view\/(sanctum|quest-log|codex|armory|inbox)|inbox\/[A-Za-z0-9_-]{1,64})$/;
  let streamingId: string | null = null;
  const localClientMsgIds = new Set<string>();
  const seenTranscriptIds = new Set<string>();
  let sessionLoadSeq = 0;
  let lastSessionSeq = 0;
  let refreshInFlight: Promise<void> | null = null;
  let refreshPending = false;
  let unlistenFns: Array<() => void> = [];
  let disposed = false;
  let nextMsgSeq = 0;
  const nextId = (prefix: string) => `${prefix}-${++nextMsgSeq}`;

  const initialTheme = readSavedTheme();
  applyThemeToDom(initialTheme);

  let state: ChatSnapshot = {
    messages: [],
    sessions: [],
    sessionId: null,
    connected: false,
    busy: false,
    runtimeStatus: { ready: false, label: "Connecting..." },
    theme: initialTheme,
    speakEnabled: true,
    voiceState: CompanionState.Idle,
    voiceRms: 0,
    partialTranscript: "",
    voiceError: null,
    ttsWarning: null,
    hudVisible: true,
    vpnStatus: null,
    ttsVoice: "af_heart",
    ttsSpeed: 1.0,
    voiceLanguage: "auto",
  };

  const trackBoundedId = (set: Set<string>, id: string) => {
    set.add(id);
    if (set.size > 64) {
      const oldest = set.values().next().value;
      if (oldest) set.delete(oldest);
    }
  };

  const trackLocalClientMsgId = (id: string) => {
    trackBoundedId(localClientMsgIds, id);
  };
  let lastIdlessTranscript: { text: string; at: number; sessionId: string | null } | null = null;
  const IDLESS_TRANSCRIPT_DEDUP_MS = 5000;

  const settleRunningTools = (
    messages: PixelMessage[],
    nextStatus: "done" | "error",
  ): PixelMessage[] => {
    let changed = false;
    const out = messages.map((msg) => {
      if (msg.kind === MessageKind.Tool && msg.toolCard?.status === "running") {
        changed = true;
        return { ...msg, toolCard: { ...msg.toolCard, status: nextStatus } };
      }
      return msg;
    });
    return changed ? out : messages;
  };

  const mapEdgeStatus = (status: DesktopStatusPayload): EdgeRuntimeStatus => ({
    platform: parsePlatform(status.platform),
    audioOwnership: AudioOwnership.Native,
    sttMode: parseSttMode(status.stt_mode),
    whisperkitAvailable: status.whisperkit_available,
    appleSpeechAvailable: status.apple_speech_available,
    edgePaired: status.edge_paired,
    edgeDaemonEnabled: status.edge_daemon_enabled,
    edgeDaemonRunning: status.edge_daemon_running,
    mcpBridgeRunning: status.mcp_bridge_running,
    backendOrigin: status.backend_origin,
    hotkey: status.hotkey,
    lastHudPopMs: status.last_hud_pop_ms,
    ttsVoice: status.tts_voice,
    ttsSpeed: status.tts_speed,
    voiceLanguage: status.voice_language,
    ...(typeof status.setup_completed === "boolean" ? { setupCompleted: status.setup_completed } : {}),
    ...(typeof status.has_operator_session === "boolean" ? { hasOperatorSession: status.has_operator_session } : {}),
    ...(typeof status.hotkey_registered === "boolean" ? { hotkeyRegistered: status.hotkey_registered } : {}),
    ...(status.hotkey_error !== undefined ? { hotkeyError: status.hotkey_error } : {}),
    ...(typeof status.mic_permission === "string" ? { micPermission: status.mic_permission } : {}),
    ...(typeof status.speech_permission === "string" ? { speechPermission: status.speech_permission } : {}),
  });

  const voicePatchFromStatus = (status: DesktopStatusPayload | null): Partial<ChatSnapshot> => {
    if (!status) return {};
    const patch: Partial<ChatSnapshot> = {};
    if (typeof status.tts_voice === "string" && status.tts_voice && status.tts_voice !== state.ttsVoice) {
      patch.ttsVoice = status.tts_voice;
    }
    if (typeof status.tts_speed === "number" && Number.isFinite(status.tts_speed) && status.tts_speed !== state.ttsSpeed) {
      patch.ttsSpeed = status.tts_speed;
    }
    if (typeof status.voice_language === "string" && status.voice_language && status.voice_language !== state.voiceLanguage) {
      patch.voiceLanguage = status.voice_language;
    }
    if (typeof status.auto_speak === "boolean" && status.auto_speak !== state.speakEnabled) {
      patch.speakEnabled = status.auto_speak;
    }
    return patch;
  };

  const emit = () => {
    for (const listener of listeners) {
      listener();
    }
  };

  const updateState = (patch: Partial<ChatSnapshot>) => {
    state = { ...state, ...patch };
    emit();
  };

  const appendOrUpdateDelta = (delta: string, sessionId?: string | null) => {
    if (!delta) return;
    if (!streamingId) {
      const id = nextId("tauri-msg");
      streamingId = id;
      const msg: PixelMessage = {
        id,
        kind: MessageKind.Agent,
        content: delta,
        timestamp: Date.now(),
        sessionId: sessionId ?? state.sessionId,
      };
      updateState({ messages: [...state.messages, msg], voiceError: null });
      return;
    }
    const nextMessages = state.messages.map((msg) =>
      msg.id === streamingId ? { ...msg, content: msg.content + delta } : msg,
    );
    updateState({ messages: nextMessages, voiceError: null });
  };

  const finalizeAnswer = (content: string, sessionId?: string | null) => {
    const resolvedSessionId = sessionId ?? state.sessionId;
    const isNewSession = Boolean(
      resolvedSessionId && !state.sessions.some((s) => s.id === resolvedSessionId),
    );
    if (streamingId) {
      const id = streamingId;
      streamingId = null;
      const nextMessages = state.messages.map((msg) =>
        msg.id === id ? { ...msg, content, sessionId: resolvedSessionId } : msg,
      );
      updateState({
        messages: nextMessages,
        sessionId: resolvedSessionId,
        busy: false,
        voiceState: CompanionState.Idle,
        voiceError: null,
      });
      if (isNewSession) {
        void loadSessions();
      }
      return;
    }
    if (content) {
      updateState({
        messages: [
          ...state.messages,
          {
            id: nextId("tauri-msg"),
            kind: MessageKind.Agent,
            content,
            timestamp: Date.now(),
            sessionId: resolvedSessionId,
          },
        ],
        sessionId: resolvedSessionId,
        busy: false,
        voiceState: CompanionState.Idle,
        voiceError: null,
      });
      if (isNewSession) {
        void loadSessions();
      }
    } else {
      updateState({ busy: false, voiceState: CompanionState.Idle, voiceError: null });
    }
  };

  const apiFetch = async (path: string, init?: RequestInit): Promise<Response> => {
    const method = (init?.method || "GET").toUpperCase();
    const headers: Record<string, string> = {};
    if (init?.headers && !(init.headers instanceof Headers) && !Array.isArray(init.headers)) {
      Object.assign(headers, init.headers);
    }
    const body = typeof init?.body === "string" ? init.body : null;
    const result = await invoke<ProxyResponsePayload>("backend_proxy_request", {
      path,
      method,
      headers,
      body,
    });
    return new Response(result.body, {
      status: result.status,
      headers: {
        "Content-Type": result.contentType || "application/json",
      },
    });
  };

  const apiFetchBinary = async (path: string, init?: RequestInit): Promise<Response> => {
    const method = (init?.method || "GET").toUpperCase();
    if (method !== "GET" && method !== "HEAD") {
      throw new Error("Binary proxy only permits GET or HEAD requests.");
    }
    const headers: Record<string, string> = {};
    if (init?.headers instanceof Headers) {
      init.headers.forEach((value, key) => {
        headers[key] = value;
      });
    } else if (Array.isArray(init?.headers)) {
      for (const [key, value] of init.headers) {
        headers[key] = value;
      }
    } else if (init?.headers) {
      Object.assign(headers, init.headers);
    }
    const result = await invoke<ProxyBinaryResponsePayload>("backend_proxy_binary", {
      path,
      method,
      headers,
    });
    const mime = normalizeMime(result.contentType);
    const isSuccess = result.status >= 200 && result.status < 300;
    if (isSuccess) {
      if (!ALLOWED_BINARY_MIME_TYPES.has(mime)) {
        throw new Error(`Blocked unsafe binary content type: ${mime || "unknown"}`);
      }
    } else if (!ALLOWED_BINARY_ERROR_MIME_TYPES.has(mime)) {
      throw new Error(`Blocked unsafe binary error content type: ${mime}`);
    }
    const isNullBody = method === "HEAD" || NULL_BODY_STATUSES.has(result.status);
    const bodyBytes = isNullBody ? null : decodeBase64Bytes(result.body_base64);
    if (bodyBytes !== null && bodyBytes.length !== result.byteLength) {
      throw new Error(`Binary response length mismatch (expected ${result.byteLength}, got ${bodyBytes.length}).`);
    }
    const respHeaders: Record<string, string> = {
      "Content-Type": result.contentType || (isSuccess ? "application/octet-stream" : "text/plain"),
      "X-Content-Type-Options": "nosniff",
    };
    if (result.contentDisposition) {
      respHeaders["Content-Disposition"] = result.contentDisposition;
    }
    return new Response(bodyBytes as BodyInit | null, {
      status: result.status,
      headers: respHeaders,
    });
  };

  const loadSessions = async () => {
    try {
      const resp = await apiFetch("/api/sessions");
      if (!resp.ok) return;
      const list = (await resp.json()) as SessionSummary[];
      if (Array.isArray(list)) {
        updateState({ sessions: list });
      }
    } catch {
      // Non-fatal startup session list failure.
    }
  };

  const loadSessionMessages = async (sessionId: string): Promise<boolean> => {
    const seq = ++sessionLoadSeq;
    const resp = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}/messages?limit=100`);
    if (!resp.ok || disposed || seq !== sessionLoadSeq) return false;
    const rows = (await resp.json()) as Array<{ id?: string; role?: string; content?: string; created_at?: string }>;
    if (disposed || seq !== sessionLoadSeq) return false;
    const mapped: PixelMessage[] = Array.isArray(rows)
      ? rows.map((row, idx) => {
          let kind = MessageKind.Agent;
          if (row.role === "user") kind = MessageKind.User;
          else if (row.role === "tool") kind = MessageKind.Tool;
          else if (row.role === "error") kind = MessageKind.Error;
          return {
            id: row.id || `hist-${idx}`,
            kind,
            content: row.content || "",
            timestamp: row.created_at ? Date.parse(row.created_at) : Date.now(),
            sessionId,
          };
        })
      : [];
    streamingId = null;
    updateState({ sessionId, messages: mapped, busy: false });
    return true;
  };

  const runSingleRuntimeRefresh = async (): Promise<void> => {
    if (disposed) return;
    try {
      const [status, pairing] = await Promise.all([
        invoke<DesktopStatusPayload>("get_desktop_status").catch(() => null),
        invoke<MobilePairingSummary>("get_mobile_pairing_status").catch(() => null),
      ]);
      if (disposed) return;
      const voicePatch = voicePatchFromStatus(status);
      const platform = status ? parsePlatform(status.platform) : HostPlatform.Web;

      if (pairing?.configured) {
        const resp = await apiFetch("/api/voice/status");
        if (disposed) return;
        if (!resp.ok) {
          const authError = resp.status === 401 || resp.status === 403;
          updateState({
            ...voicePatch,
            connected: false,
            runtimeStatus: {
              ready: false,
              label: authError ? "Pairing Expired" : `Backend ${resp.status}`,
              detail: authError
                ? "Open System and paste a fresh Tailscale Pairing code from Seraph Settings."
                : undefined,
            },
          });
          return;
        }
        updateState({
          ...voicePatch,
          connected: true,
          runtimeStatus: {
            ready: true,
            label: "Tailscale Paired",
            detail: pairing.origin ?? undefined,
          },
        });
        return;
      }

      if (platform === HostPlatform.TauriIos) {
        updateState({
          ...voicePatch,
          connected: false,
          runtimeStatus: {
            ready: false,
            label: "Pairing Needed",
            detail: "Open System and paste a Tailscale Pairing code from Seraph Settings.",
          },
        });
        return;
      }

      const resp = await apiFetch("/api/runtime/status");
      if (disposed) return;
      if (!resp.ok) {
        const authRequired = resp.status === 401 || resp.status === 403;
        updateState({
          ...voicePatch,
          connected: false,
          runtimeStatus: {
            ready: false,
            label: authRequired ? "Sign In Needed" : `Backend ${resp.status}`,
            detail: authRequired
              ? "Open System and enter your Operator Password to sign in."
              : undefined,
          },
        });
        return;
      }
      const data = (await resp.json()) as {
        effective_runtime?: {
          inference_ready?: boolean;
          model?: string;
          model_label?: string;
          inference_readiness?: {
            status?: string;
            reasons?: string[];
          };
        };
        chat_runtime?: { loop?: string };
        management_only?: { active?: boolean };
      };
      if (disposed) return;
      const eff = data.effective_runtime;
      const managementOnly = data.management_only?.active === true;
      const chatBlocked = data.chat_runtime?.loop === "blocked";
      const ready = eff?.inference_ready === true && !managementOnly && !chatBlocked;
      updateState({
        ...voicePatch,
        connected: true,
        runtimeStatus: {
          ready,
          label: managementOnly ? "Management Only" : ready ? "Seraph Ready" : "Setup Needed",
          detail:
            eff?.model_label
            || eff?.model
            || (eff?.inference_readiness?.reasons?.[0]
              ? humanizeReadinessReason(eff.inference_readiness.reasons[0])
              : undefined),
        },
      });
    } catch {
      if (disposed) return;
      updateState({
        connected: false,
        runtimeStatus: { ready: false, label: "Backend Offline" },
      });
    }
  };

  const refreshRuntimeStatus = async () => {
    if (disposed) return;
    if (refreshInFlight) {
      refreshPending = true;
      return refreshInFlight;
    }
    refreshInFlight = (async () => {
      try {
        do {
          refreshPending = false;
          await runSingleRuntimeRefresh();
        } while (refreshPending && !disposed);
      } finally {
        refreshPending = false;
        refreshInFlight = null;
      }
    })();
    return refreshInFlight;
  };

  const handleStorageSync = (ev: StorageEvent) => {
    if (ev.key === "seraph_desktop_theme") {
      const synced = readSavedTheme();
      applyThemeToDom(synced);
      updateState({ theme: synced });
    }
  };
  if (typeof window !== "undefined") {
    window.addEventListener("storage", handleStorageSync);
  }

  void (async () => {
    const subs = await Promise.all([
      listen<{ rms: number }>("seraph://voice-rms", (ev) => {
        updateState({ voiceRms: ev.payload?.rms ?? 0 });
      }),
      listen<{ state: string }>("seraph://voice-state", (ev) => {
        const nextState = parseCompanionState(ev.payload?.state ?? "idle");
        if (
          nextState === CompanionState.Listening
          || nextState === CompanionState.Thinking
          || nextState === CompanionState.Speaking
        ) {
          updateState({ voiceState: nextState, voiceError: null });
        } else if (nextState === CompanionState.Idle && state.busy) {
          streamingId = null;
          updateState({
            voiceState: nextState,
            busy: false,
            messages: settleRunningTools(state.messages, "done"),
          });
        } else {
          updateState({ voiceState: nextState });
        }
      }),
      listen<{ text: string }>("seraph://voice-partial", (ev) => {
        updateState({ partialTranscript: ev.payload?.text ?? "" });
      }),
      listen<{ text: string; client_msg_id?: string | null; session_id?: string | null }>(
        "seraph://voice-transcript",
        (ev) => {
          const text = (ev.payload?.text ?? "").trim();
          if (!text) return;
          const clientMsgId = ev.payload?.client_msg_id;
          if (clientMsgId) {
            if (localClientMsgIds.has(clientMsgId) || seenTranscriptIds.has(clientMsgId)) {
              updateState({ voiceError: null });
              return;
            }
            trackBoundedId(seenTranscriptIds, clientMsgId);
          }
          const rawSid = ev.payload?.session_id;
          const incomingSessionId = typeof rawSid === "string" && rawSid.trim() ? rawSid.trim() : null;
          if (incomingSessionId && state.sessionId && incomingSessionId !== state.sessionId) {
            return;
          }
          if (incomingSessionId === null && state.sessionId !== null && Boolean(clientMsgId)) {
            return;
          }
          if (!clientMsgId) {
            const now = Date.now();
            if (
              lastIdlessTranscript
              && lastIdlessTranscript.text === text
              && lastIdlessTranscript.sessionId === incomingSessionId
              && now - lastIdlessTranscript.at < IDLESS_TRANSCRIPT_DEDUP_MS
            ) {
              updateState({ voiceError: null });
              return;
            }
            lastIdlessTranscript = { text, at: now, sessionId: incomingSessionId };
          }
          streamingId = null;
          updateState({
            partialTranscript: "",
            busy: true,
            voiceError: null,
            ttsWarning: null,
            messages: [
              ...state.messages,
              {
                id: nextId("tauri-usr"),
                kind: MessageKind.User,
                content: text,
                timestamp: Date.now(),
                sessionId: incomingSessionId ?? state.sessionId,
              },
            ],
          });
        },
      ),
      listen<{ session_id?: string | null; seq?: number }>("seraph://session-changed", (ev) => {
        const seq = ev.payload?.seq;
        if (typeof seq === "number") {
          if (seq <= lastSessionSeq) return;
          lastSessionSeq = seq;
        }
        const rawSid = ev.payload?.session_id;
        const nextSessionId = typeof rawSid === "string" && rawSid.trim() ? rawSid.trim() : null;
        if (nextSessionId === null) {
          if (state.sessionId !== null || state.messages.length > 0 || state.busy) {
            sessionLoadSeq += 1;
            streamingId = null;
            updateState({ sessionId: null, messages: [], busy: false });
          }
          return;
        }
        if (nextSessionId !== state.sessionId) {
          streamingId = null;
          void loadSessionMessages(nextSessionId);
        }
      }),
      listen<boolean>("seraph://speak-changed", (ev) => {
        if (typeof ev.payload === "boolean" && ev.payload !== state.speakEnabled) {
          updateState({ speakEnabled: ev.payload });
        }
      }),
      listen("seraph://voice-error-cleared", () => {
        if (
          state.voiceError !== null
          || state.ttsWarning !== null
          || state.voiceState === CompanionState.Alert
        ) {
          updateState({
            voiceError: null,
            ttsWarning: null,
            voiceState: state.voiceState === CompanionState.Alert ? CompanionState.Idle : state.voiceState,
          });
        }
      }),
      listen<{
        phase?: string;
        turn_id?: string | null;
        session_id?: string | null;
        tool_name?: string;
        summary?: string;
        content?: string;
        step?: number;
      }>("seraph://voice-tool", (ev) => {
        const p = ev.payload;
        if (!p) return;
        if (p.phase !== "result" && !p.tool_name) return;
        const toolName = p.tool_name || "tool";
        const turnId = p.turn_id ?? null;
        const incomingSid = p.session_id ?? state.sessionId;
        if (p.phase === "result") {
          let updated = false;
          const nextMessages = [...state.messages];
          for (let i = nextMessages.length - 1; i >= 0; i -= 1) {
            const msg = nextMessages[i];
            if (
              msg.kind === MessageKind.Tool
              && msg.toolCard?.status === "running"
              && (!p.tool_name || msg.toolCard.toolName === toolName)
              && (!turnId || !msg.turnId || msg.turnId === turnId)
            ) {
              nextMessages[i] = {
                ...msg,
                content: p.content ?? msg.content,
                toolCard: { ...msg.toolCard, status: "done" },
              };
              updated = true;
              break;
            }
          }
          if (!updated) {
            nextMessages.push({
              id: nextId("tauri-tool"),
              kind: MessageKind.Tool,
              content: p.content ?? "",
              timestamp: Date.now(),
              sessionId: incomingSid,
              turnId,
              step: p.step,
              toolName,
              toolCard: {
                id: nextId("tc"),
                toolName,
                summary: p.summary || toolName,
                stepNumber: p.step,
                status: "done",
              },
            });
          }
          updateState({ messages: nextMessages });
          return;
        }
        updateState({
          messages: [
            ...state.messages,
            {
              id: nextId("tauri-tool"),
              kind: MessageKind.Tool,
              content: "",
              timestamp: Date.now(),
              sessionId: incomingSid,
              turnId,
              step: p.step,
              toolName,
              toolCard: {
                id: nextId("tc"),
                toolName,
                summary: p.summary || toolName,
                stepNumber: p.step,
                status: "running",
              },
            },
          ],
        });
      }),
      listen<{ turn_id?: string | null; code?: string; message?: string }>(
        "seraph://voice-tts-error",
        (ev) => {
          updateState({
            ttsWarning: ev.payload?.message || "Voice playback unavailable — showing text reply.",
          });
        },
      ),
      listen<{
        turn_id?: string | null;
        session_id?: string | null;
        approval_id?: string;
        tool_name?: string;
        risk_level?: string;
        summary?: string;
        content?: string;
        required_permissions?: string[];
        payload_digest?: string | null;
        expected_payload_digest?: string | null;
        require_exact_payload_digest?: boolean;
        action_kind?: string;
        action_approval_card?: ActionApprovalCardPayload | null;
      }>("seraph://approval-requested", (ev) => {
        const p = ev.payload;
        if (!p?.approval_id) return;
        streamingId = null;
        if (state.messages.some((msg) => msg.kind === MessageKind.Approval && msg.approvalId === p.approval_id)) {
          updateState({ busy: false });
          return;
        }
        updateState({
          busy: false,
          messages: [
            ...state.messages,
            {
              id: nextId("tauri-apr"),
              kind: MessageKind.Approval,
              content: p.content || p.summary || "Approval required.",
              timestamp: Date.now(),
              sessionId: p.session_id ?? state.sessionId,
              turnId: p.turn_id ?? null,
              approvalId: p.approval_id,
              toolName: p.tool_name,
              riskLevel: p.risk_level,
              requiredPermissions: Array.isArray(p.required_permissions) ? p.required_permissions : undefined,
              payloadDigest: typeof p.payload_digest === "string" ? p.payload_digest : null,
              expectedPayloadDigest: typeof p.expected_payload_digest === "string" ? p.expected_payload_digest : null,
              requireExactPayloadDigest: p.require_exact_payload_digest === true,
              actionKind: typeof p.action_kind === "string" ? p.action_kind : undefined,
              actionApprovalCard: p.action_approval_card ?? undefined,
            },
          ],
        });
      }),
      listen<{
        turn_id?: string | null;
        session_id?: string | null;
        content?: string;
        question?: string;
        reason?: string | null;
        options?: string[];
      }>("seraph://clarification-requested", (ev) => {
        const p = ev.payload;
        if (!p) return;
        streamingId = null;
        updateState({
          busy: false,
          messages: [
            ...state.messages,
            {
              id: nextId("tauri-clr"),
              kind: MessageKind.Clarification,
              content: p.content || p.question || "Please clarify.",
              timestamp: Date.now(),
              sessionId: p.session_id ?? state.sessionId,
              turnId: p.turn_id ?? null,
              question: p.question,
              reason: p.reason ?? null,
              options: Array.isArray(p.options) ? p.options : [],
            },
          ],
        });
      }),
      listen<{ session_id?: string | null; content?: string; category?: string }>(
        "seraph://proactive",
        (ev) => {
          const p = ev.payload;
          if (!p?.content) return;
          updateState({
            messages: [
              ...state.messages,
              {
                id: nextId("tauri-pro"),
                kind: MessageKind.Proactive,
                content: p.content,
                timestamp: Date.now(),
                sessionId: p.session_id ?? state.sessionId,
                category: p.category || "proactive",
              },
            ],
          });
        },
      ),
      listen<{ content: string; session_id?: string | null }>("seraph://voice-delta", (ev) => {
        appendOrUpdateDelta(ev.payload?.content ?? "", ev.payload?.session_id);
      }),
      listen<{ content: string; session_id?: string | null }>("seraph://voice-final", (ev) => {
        lastIdlessTranscript = null;
        finalizeAnswer(ev.payload?.content ?? "", ev.payload?.session_id);
        const settled = settleRunningTools(state.messages, "done");
        if (settled !== state.messages) {
          updateState({ messages: settled });
        }
      }),
      listen<{ message: string }>("seraph://voice-error", (ev) => {
        streamingId = null;
        updateState({
          busy: false,
          voiceState: CompanionState.Alert,
          voiceError: ev.payload?.message || "Voice error",
          messages: settleRunningTools(state.messages, "error"),
        });
      }),
      listen<string>("seraph://theme-changed", (ev) => {
        const nextTheme =
          ev.payload === ThemeMode.Night
            ? ThemeMode.Night
            : ev.payload === ThemeMode.System
              ? ThemeMode.System
              : ThemeMode.Paper;
        applyThemeToDom(nextTheme);
        try {
          window.localStorage?.setItem("seraph_desktop_theme", nextTheme);
        } catch {
          // Ignore storage write restrictions.
        }
        updateState({ theme: nextTheme });
      }),
      listen<boolean>("seraph://hud-visibility", (ev) => {
        if (typeof ev.payload === "boolean" && ev.payload !== state.hudVisible) {
          updateState({ hudVisible: ev.payload });
        }
      }),
      listen("seraph://config-changed", () => {
        void refreshRuntimeStatus();
        if (typeof window !== "undefined") {
          window.dispatchEvent(new CustomEvent("seraph:config-changed"));
        }
      }),
      listen<boolean>("seraph://auth-changed", (ev) => {
        if (ev.payload) {
          updateState({
            voiceError: null,
            voiceState: state.voiceState === CompanionState.Alert ? CompanionState.Idle : state.voiceState,
          });
          void refreshRuntimeStatus();
          void loadSessions();
        }
      }),
      listen<string>("seraph://navigate-view", (ev) => {
        const raw = ev.payload;
        if (
          raw === RpgView.Sanctum
          || raw === RpgView.QuestLog
          || raw === RpgView.Codex
          || raw === RpgView.Armory
        ) {
          for (const listener of navListeners) {
            listener(raw);
          }
        }
      }),
      listen<VpnConnectivityStatus>("seraph://vpn-status", (ev) => {
        if (ev.payload) {
          updateState({ vpnStatus: ev.payload });
        }
      }),
      listen("seraph://action-button-voice", () => {
        for (const listener of actionButtonListeners) {
          listener();
        }
      }),
      listen<string>("seraph://notification-clicked", (ev) => {
        const raw = typeof ev.payload === "string" ? ev.payload.trim() : "";
        if (!DEEP_LINK_RE.test(raw)) return;
        for (const listener of notificationClickListeners) {
          listener(raw);
        }
      }),
      listen<string>("seraph://pairing-link", (ev) => {
        const raw = typeof ev.payload === "string" ? ev.payload.trim() : "";
        if (!raw.toLowerCase().startsWith("seraph://pair#")) return;
        for (const listener of pairingLinkListeners) {
          listener(raw);
        }
      }),
    ]);
    if (disposed) {
      for (const unlisten of subs) {
        unlisten();
      }
      return;
    }
    unlistenFns = subs;
    void refreshRuntimeStatus();
    void loadSessions();
    void invoke<VpnConnectivityStatus>("get_vpn_connectivity_status")
      .then((vpnStatus) => updateState({ vpnStatus }))
      .catch(() => {});
  })();

  const bridge: SeraphHostBridge = {
    platform:
      typeof navigator !== "undefined" && /iPhone|iPad|iPod/i.test(navigator.userAgent)
        ? HostPlatform.TauriIos
        : typeof navigator !== "undefined" && navigator.userAgent.includes("Mac")
          ? HostPlatform.TauriMacos
          : HostPlatform.TauriLinux,
    audioOwnership: AudioOwnership.Native,
    apiFetch,
    apiFetchBinary,
    getSnapshot: () => state,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    sendMessage: async (text: string) => {
      const trimmed = text.trim();
      if (!trimmed) return;
      streamingId = null;
      const clientMsgId = makeClientMsgId();
      trackLocalClientMsgId(clientMsgId);
      updateState({
        busy: true,
        voiceError: null,
        ttsWarning: null,
        messages: [
          ...state.messages,
          {
            id: nextId("tauri-usr"),
            kind: MessageKind.User,
            content: trimmed,
            timestamp: Date.now(),
            sessionId: state.sessionId,
          },
        ],
      });
      try {
        await invoke("send_voice_text", {
          text: trimmed,
          sessionId: state.sessionId,
          speak: state.speakEnabled,
          clientMsgId,
        });
      } catch (err) {
        localClientMsgIds.delete(clientMsgId);
        updateState({
          busy: false,
          voiceError: err instanceof Error ? err.message : "Failed sending message.",
        });
      }
    },
    sendConfirmedMessage: async (text: string): Promise<boolean> => {
      const trimmed = text.trim();
      if (!trimmed) return false;
      streamingId = null;
      const clientMsgId = makeClientMsgId();
      trackLocalClientMsgId(clientMsgId);
      try {
        await invoke("send_voice_text", {
          text: trimmed,
          sessionId: state.sessionId,
          speak: state.speakEnabled,
          clientMsgId,
          requireConnected: true,
        });
        updateState({
          busy: true,
          voiceError: null,
          ttsWarning: null,
          messages: [
            ...state.messages,
            {
              id: nextId("tauri-usr"),
              kind: MessageKind.User,
              content: trimmed,
              timestamp: Date.now(),
              sessionId: state.sessionId,
            },
          ],
        });
        return true;
      } catch (err) {
        localClientMsgIds.delete(clientMsgId);
        updateState({
          busy: false,
          voiceError: err instanceof Error ? err.message : "Voice connection offline — message not sent.",
        });
        return false;
      }
    },
    selectSession: async (sessionId: string) => {
      const ok = await loadSessionMessages(sessionId);
      if (!ok) return;
      void invoke<number>("set_active_session", { sessionId })
        .then((seq) => {
          if (typeof seq === "number" && seq > lastSessionSeq) {
            lastSessionSeq = seq;
          }
        })
        .catch(() => {});
    },
    newSession: () => {
      sessionLoadSeq += 1;
      streamingId = null;
      updateState({ sessionId: null, messages: [], busy: false });
      void invoke<number>("set_active_session", { sessionId: null })
        .then((seq) => {
          if (typeof seq === "number" && seq > lastSessionSeq) {
            lastSessionSeq = seq;
          }
        })
        .catch(() => {});
    },
    refreshRuntimeStatus,
    setTheme: (theme: ThemeMode) => {
      applyThemeToDom(theme);
      try {
        window.localStorage?.setItem("seraph_desktop_theme", theme);
      } catch {
        // Ignore storage write restrictions.
      }
      updateState({ theme });
      void invoke("set_theme", { theme }).catch(() => {});
    },
    startVoiceInput: async () => {
      updateState({ voiceError: null, partialTranscript: "" });
      await invoke("start_voice_input");
    },
    stopVoiceInput: async () => {
      await invoke("stop_voice_input");
    },
    bargeIn: async () => {
      streamingId = null;
      updateState({
        busy: false,
        voiceState: CompanionState.Idle,
        partialTranscript: "",
        voiceError: null,
        messages: settleRunningTools(state.messages, "done"),
      });
      await invoke("voice_barge_in");
    },
    clearVoiceError: () => {
      updateState({
        voiceError: null,
        voiceState: state.voiceState === CompanionState.Alert ? CompanionState.Idle : state.voiceState,
      });
      void invoke("clear_voice_error").catch(() => {});
    },
    clearTtsWarning: () => {
      updateState({ ttsWarning: null });
    },
    setSpeakEnabled: async (enabled: boolean) => {
      updateState({ speakEnabled: enabled });
      await invoke("set_speak_enabled", { enabled });
    },
    setVoiceSettings: async (settings: { ttsVoice?: string; ttsSpeed?: number; voiceLanguage?: string }) => {
      await bridge.updateHudConfig?.({
        ttsVoice: settings.ttsVoice,
        ttsSpeed: settings.ttsSpeed,
        voiceLanguage: settings.voiceLanguage,
      });
    },
    onNavigateView: (listener) => {
      navListeners.add(listener);
      return () => {
        navListeners.delete(listener);
      };
    },
    expandToConsole: async (view?: RpgView) => {
      await invoke("expand_to_console", { view: view ?? null });
    },
    toggleHud: async () => {
      await invoke("toggle_hud");
    },
    hideHud: async () => {
      await invoke("hide_hud");
    },
    focusHudPanel: async () => {
      await invoke("focus_hud_panel");
    },
    setHudHeight: async (height: number) => {
      await invoke("set_hud_height", { height });
    },
    getEdgeStatus: async (): Promise<EdgeRuntimeStatus> => {
      const status = await invoke<DesktopStatusPayload>("get_desktop_status");
      const patch = voicePatchFromStatus(status);
      if (Object.keys(patch).length > 0) {
        updateState(patch);
      }
      return mapEdgeStatus(status);
    },
    updateHudConfig: async (cfg: Partial<HudConfig>): Promise<EdgeRuntimeStatus> => {
      const status = await invoke<DesktopStatusPayload>("save_desktop_config", {
        patch: {
          hotkey: cfg.hotkey,
          stt_mode: cfg.sttMode,
          auto_speak: cfg.autoSpeak,
          backend_origin: cfg.backendOrigin,
          tts_voice: cfg.ttsVoice,
          tts_speed: cfg.ttsSpeed,
          voice_language: cfg.voiceLanguage,
          edge_daemon_enabled: cfg.edgeDaemonEnabled,
          setup_completed: cfg.setupCompleted,
        },
      });
      const patch = voicePatchFromStatus(status);
      if (Object.keys(patch).length > 0) {
        updateState(patch);
      }
      return mapEdgeStatus(status);
    },
    getVocabulary: async (): Promise<VocabularyConfig> => {
      return invoke<VocabularyConfig>("get_vocabulary");
    },
    saveVocabulary: async (vocab: VocabularyConfig): Promise<VocabularyConfig> => {
      return invoke<VocabularyConfig>("save_vocabulary", { vocab });
    },
    reloadEdgeMcpBridge: async () => {
      await invoke("reload_edge_mcp_bridge");
    },
    desktopLogin: async (password: string): Promise<boolean> => {
      return invoke<boolean>("desktop_login", { password });
    },
    refreshVpnConnectivity: async (): Promise<VpnConnectivityStatus> => {
      try {
        const status = await invoke<VpnConnectivityStatus>("get_vpn_connectivity_status");
        updateState({ vpnStatus: status });
        return status;
      } catch {
        const fallback: VpnConnectivityStatus = {
          state: VpnConnectivityState.HostUnreachable,
          tailscale_interface_up: false,
          other_vpn_active: false,
          backend_reachable: false,
          detail: "Failed checking Tailscale connectivity.",
        };
        updateState({ vpnStatus: fallback });
        return fallback;
      }
    },
    getMobilePairingStatus: async (): Promise<MobilePairingSummary> => {
      return invoke<MobilePairingSummary>("get_mobile_pairing_status");
    },
    saveMobilePairing: async (pairingJson: string): Promise<MobilePairingSummary> => {
      const summary = await invoke<MobilePairingSummary>("save_mobile_pairing", {
        pairingJson,
      });
      void refreshRuntimeStatus();
      void loadSessions();
      return summary;
    },
    clearMobilePairing: async () => {
      await invoke("clear_mobile_pairing");
      void refreshRuntimeStatus();
    },
    scheduleLocalReminder: async (hour: number, minute: number, enabled: boolean): Promise<boolean> => {
      return invoke<boolean>("schedule_local_reminder", { hour, minute, enabled });
    },
    onActionButtonVoice: (listener) => {
      actionButtonListeners.add(listener);
      return () => {
        actionButtonListeners.delete(listener);
      };
    },
    onNotificationClicked: (listener) => {
      notificationClickListeners.add(listener);
      return () => {
        notificationClickListeners.delete(listener);
      };
    },
    captureRegionPreview: async (): Promise<CapturePreview | null> => {
      return invoke<CapturePreview | null>("capture_region_preview");
    },
    confirmCaptureUpload: async (captureToken: string): Promise<string> => {
      return invoke<string>("confirm_capture_upload", { captureToken });
    },
    discardCapturePreview: async (captureToken: string): Promise<boolean> => {
      return invoke<boolean>("discard_capture_preview", { captureToken });
    },
    listOfflineDrafts: async (): Promise<OfflineVoiceDraft[]> => {
      return invoke<OfflineVoiceDraft[]>("list_offline_drafts");
    },
    enqueueOfflineDraft: async (
      text: string,
      sessionId?: string | null,
      clientMsgId?: string,
    ): Promise<OfflineVoiceDraft> => {
      return invoke<OfflineVoiceDraft>("enqueue_offline_draft", {
        text,
        sessionId: sessionId ?? null,
        clientMsgId: clientMsgId ?? null,
      });
    },
    replayOfflineDraft: async (clientMsgId: string): Promise<boolean> => {
      return invoke<boolean>("replay_offline_draft", { clientMsgId });
    },
    discardOfflineDraft: async (clientMsgId: string): Promise<boolean> => {
      return invoke<boolean>("discard_offline_draft", { clientMsgId });
    },
    ...(options?.onOpenSettings
      ? {
          openSettings: (section?: string, focusTarget?: string) => {
            if (focusTarget !== undefined) {
              options.onOpenSettings?.(section, focusTarget);
            } else {
              options.onOpenSettings?.(section);
            }
          },
        }
      : {}),
    openSystemSettings: async (pane: string): Promise<boolean> => {
      return invoke<boolean>("open_system_settings", { pane });
    },
    previewMobilePairingInput: async (input: string): Promise<MobilePairingSummary> => {
      return invoke<MobilePairingSummary>("preview_mobile_pairing_input", {
        pairingInput: input,
      });
    },
    ...(typeof navigator !== "undefined" && /iPhone|iPad|iPod/i.test(navigator.userAgent)
      ? {
          scanIosPairingQr: async (): Promise<string | null> => {
            return invoke<string | null>("scan_ios_pairing_qr");
          },
        }
      : {}),
    onPairingLink: (listener) => {
      pairingLinkListeners.add(listener);
      return () => {
        pairingLinkListeners.delete(listener);
      };
    },
    previewVoiceSample: async (params: {
      text: string;
      voice: string;
      speed: number;
      language?: string;
    }): Promise<void> => {
      await invoke("preview_voice_sample", {
        text: params.text,
        voice: params.voice,
        speed: params.speed,
        language: params.language ?? null,
      });
    },
  };

  return {
    bridge,
    dispose: () => {
      disposed = true;
      if (typeof window !== "undefined") {
        window.removeEventListener("storage", handleStorageSync);
      }
      for (const unlisten of unlistenFns) {
        unlisten();
      }
      unlistenFns = [];
    },
  };
}

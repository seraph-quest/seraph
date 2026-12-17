import { fetch } from "expo/fetch";
import { seraphURL, seraphWebSocketURL, type Pairing } from "./connection";
import { getSeraphVoiceNative, type SeraphVoiceNativeModule } from "./voiceNative";

export type MobileVoiceState = "idle" | "listening" | "transcribing" | "thinking" | "speaking";

export interface MobileSessionSummary {
  id: string;
  title: string;
  updated_at?: string | null;
  last_message?: string | null;
}

export interface MobileChatItem {
  id: string;
  role: "user" | "assistant" | "error";
  content: string;
}

export interface VoiceClientCallbacks {
  onStateChange?: (state: MobileVoiceState) => void;
  onTranscript?: (text: string) => void;
  onDelta?: (delta: string) => void;
  onFinal?: (content: string, sessionId: string | null) => void;
  onInterrupted?: () => void;
  onError?: (message: string) => void;
}

type WebSocketFactory = (
  url: string,
  protocols?: string | string[],
  options?: { headers?: Record<string, string> },
) => WebSocket;

function defaultSocketFactory(
  url: string,
  protocols?: string | string[],
  options?: { headers?: Record<string, string> },
): WebSocket {
  const WS = WebSocket as unknown as new (
    url: string,
    protocols?: string | string[],
    options?: { headers?: Record<string, string> },
  ) => WebSocket;
  return new WS(url, protocols, options);
}

export async function listSeraphSessions(pair: Pairing): Promise<MobileSessionSummary[]> {
  const url = seraphURL(pair, "/api/sessions");
  const response = await fetch(url, {
    method: "GET",
    credentials: "omit",
    redirect: "error",
    headers: {
      "authorization": `Bearer ${pair.credential}`,
      "x-seraph-coach-pairing": pair.pairing_id,
      "accept": "application/json",
    },
  });
  if (!response.ok) {
    throw new Error(`Could not load Seraph sessions (${response.status}).`);
  }
  const data = await response.json();
  return Array.isArray(data) ? data as MobileSessionSummary[] : [];
}

export async function loadSeraphSessionMessages(pair: Pairing, sessionId: string): Promise<MobileChatItem[]> {
  const safeId = encodeURIComponent(sessionId);
  const url = seraphURL(pair, `/api/sessions/${safeId}/messages?limit=50`);
  const response = await fetch(url, {
    method: "GET",
    credentials: "omit",
    redirect: "error",
    headers: {
      "authorization": `Bearer ${pair.credential}`,
      "x-seraph-coach-pairing": pair.pairing_id,
      "accept": "application/json",
    },
  });
  if (!response.ok) {
    throw new Error(`Could not load conversation messages (${response.status}).`);
  }
  const data = await response.json();
  if (!Array.isArray(data)) return [];
  return data
    .filter((row): row is { id?: string; role?: string; content?: string } => Boolean(row && typeof row === "object"))
    .filter(row => row.role === "user" || row.role === "assistant")
    .map((row, idx) => ({
      id: typeof row.id === "string" && row.id ? row.id : `hist-${idx}`,
      role: row.role as "user" | "assistant",
      content: String(row.content || ""),
    }));
}

export class SeraphVoiceClient {
  private ws: WebSocket | null = null;
  private connectPromise: Promise<WebSocket> | null = null;
  private state: MobileVoiceState = "idle";
  private nativePlaying = false;
  private nativeActivePlayback = false;
  private pendingEnqueues = 0;
  private playbackGeneration = 0;
  private turnFinalized = false;
  private activeTurnId: string | null = null;
  private readonly ignoredTurnIds = new Set<string>();
  private readonly playbackSub: { remove: () => void } | null = null;
  private readonly callbacks: VoiceClientCallbacks;
  private readonly nativeVoice: SeraphVoiceNativeModule | null;
  private readonly createSocket: WebSocketFactory;

  constructor(
    private readonly pairing: Pairing,
    callbacks: VoiceClientCallbacks = {},
    deps?: {
      nativeVoice?: SeraphVoiceNativeModule | null;
      createSocket?: WebSocketFactory;
    },
  ) {
    this.callbacks = callbacks;
    this.nativeVoice = deps?.nativeVoice !== undefined ? deps.nativeVoice : getSeraphVoiceNative();
    this.createSocket = deps?.createSocket ?? defaultSocketFactory;
    this.playbackSub = this.nativeVoice?.addListener?.("onPlaybackState", (ev) => {
      const playing = Boolean(ev?.playing);
      this.nativeActivePlayback = playing;
      if (playing) {
        this.nativePlaying = true;
        if (this.state !== "listening" && this.state !== "transcribing" && this.state !== "thinking") {
          this.setState("speaking");
        }
      } else {
        this.nativePlaying = this.pendingEnqueues > 0;
        if (!this.nativePlaying) {
          if (this.turnFinalized || !this.activeTurnId || this.state === "idle") {
            this.activeTurnId = null;
            if (this.state === "speaking") {
              this.setState("idle");
            }
          } else if (this.state === "speaking") {
            this.setState("thinking");
          }
        }
      }
    }) ?? null;
  }

  get currentState(): MobileVoiceState {
    return this.state;
  }

  setListening(active: boolean): void {
    if (active) {
      this.ignoreActiveTurn();
      this.stopNativePlayback(false);
      this.turnFinalized = false;
      this.setState("listening");
    } else if (this.state === "listening") {
      this.setState("idle");
    }
  }

  private setState(next: MobileVoiceState): void {
    this.state = next;
    this.callbacks.onStateChange?.(next);
  }

  private addIgnoredTurnId(turnId: string | null): void {
    if (!turnId) return;
    this.ignoredTurnIds.add(turnId);
    if (this.ignoredTurnIds.size > 32) {
      const oldest = this.ignoredTurnIds.values().next().value;
      if (oldest) this.ignoredTurnIds.delete(oldest);
    }
  }

  private ignoreActiveTurn(): void {
    if (this.activeTurnId) {
      this.addIgnoredTurnId(this.activeTurnId);
      this.activeTurnId = null;
    }
  }

  private stopNativePlayback(forceNativeStop = true): void {
    const hadAudio = this.nativePlaying || this.nativeActivePlayback || this.pendingEnqueues > 0;
    this.playbackGeneration += 1;
    this.pendingEnqueues = 0;
    this.nativeActivePlayback = false;
    this.nativePlaying = false;
    if (forceNativeStop || hadAudio) {
      this.nativeVoice?.bargeInStop();
    }
  }

  async connect(): Promise<WebSocket> {
    if (this.ws && this.ws.readyState === 1) {
      return this.ws;
    }
    if (this.connectPromise) {
      return this.connectPromise;
    }
    const url = seraphWebSocketURL(this.pairing, "/ws/voice");
    const headers = {
      "x-seraph-coach-pairing": this.pairing.pairing_id,
      "authorization": `Bearer ${this.pairing.credential}`,
    };

    this.connectPromise = new Promise<WebSocket>((resolve, reject) => {
      const ws = this.createSocket(url, undefined, { headers });
      this.ws = ws;

      ws.onopen = () => {
        this.connectPromise = null;
        resolve(ws);
      };

      ws.onerror = () => {
        this.connectPromise = null;
        const msg = "Could not connect to Seraph voice.";
        this.callbacks.onError?.(msg);
        reject(new Error(msg));
      };

      ws.onclose = () => {
        if (this.ws === ws) {
          this.ws = null;
        }
        this.connectPromise = null;
        this.nativePlaying = false;
        this.setState("idle");
      };

      ws.onmessage = (event) => {
        this.handleFrame(String(event.data));
      };
    });
    return this.connectPromise;
  }

  handleFrame(raw: string): void {
    let frame: Record<string, unknown>;
    try {
      frame = JSON.parse(raw) as Record<string, unknown>;
    } catch {
      return;
    }
    const type = String(frame.type || "");
    const turnId = typeof frame.turn_id === "string" && frame.turn_id ? frame.turn_id : null;
    if (turnId && this.ignoredTurnIds.has(turnId)) {
      return;
    }

    if (type === "voice.status") {
      const next = String(frame.state || "idle");
      if (next !== "idle" && this.state === "listening") {
        return;
      }
      if (next !== "idle" && turnId && !this.activeTurnId && !this.ignoredTurnIds.has(turnId)) {
        this.activeTurnId = turnId;
        this.turnFinalized = false;
      }
      if (next === "idle") {
        const matchesActive = turnId !== null && turnId === this.activeTurnId;
        if (matchesActive) {
          this.turnFinalized = true;
        }
        if (matchesActive && !this.nativePlaying && this.state !== "speaking") {
          this.activeTurnId = null;
        }
        const activeCaptureOrPending = this.state === "listening" || this.state === "transcribing" || this.state === "thinking";
        const mismatchedTurn = turnId !== null && this.activeTurnId !== null && !matchesActive;
        if (
          !this.nativePlaying
          && this.state !== "speaking"
          && !mismatchedTurn
          && (!activeCaptureOrPending || matchesActive)
        ) {
          this.setState("idle");
        }
      } else if (next === "transcribing" || next === "thinking") {
        this.turnFinalized = false;
        this.setState(next);
      }
      return;
    }
    if (type === "voice.transcript") {
      if (turnId) {
        this.activeTurnId = turnId;
        this.turnFinalized = false;
      }
      this.callbacks.onTranscript?.(String(frame.text || ""));
      return;
    }
    if (type === "voice.delta") {
      if (turnId && !this.activeTurnId) {
        this.activeTurnId = turnId;
        this.turnFinalized = false;
      }
      this.callbacks.onDelta?.(String(frame.content || ""));
      return;
    }
    if (type === "voice.audio_chunk") {
      if (this.state === "listening") {
        return;
      }
      if (turnId && !this.activeTurnId) this.activeTurnId = turnId;
      if (typeof frame.audio_base64 === "string" && frame.audio_base64 && this.nativeVoice) {
        const chunkTurnId = turnId;
        const myGen = this.playbackGeneration;
        this.pendingEnqueues += 1;
        this.nativePlaying = true;
        this.setState("speaking");
        const handleEnqueueFailure = (err: unknown) => {
          if (myGen !== this.playbackGeneration) return;
          this.pendingEnqueues = Math.max(0, this.pendingEnqueues - 1);
          this.callbacks.onError?.(err instanceof Error ? err.message : "Audio playback failed.");
          if (this.pendingEnqueues === 0 && !this.nativeActivePlayback) {
            this.nativePlaying = false;
            if (this.state === "speaking") {
              if (this.turnFinalized || !this.activeTurnId || (chunkTurnId && this.ignoredTurnIds.has(chunkTurnId))) {
                if (chunkTurnId && this.activeTurnId === chunkTurnId) this.activeTurnId = null;
                this.setState("idle");
              } else {
                this.setState("thinking");
              }
            }
          }
        };
        try {
          void Promise.resolve(this.nativeVoice.enqueueAudioChunk(frame.audio_base64))
            .then(() => {
              if (myGen === this.playbackGeneration) {
                this.pendingEnqueues = Math.max(0, this.pendingEnqueues - 1);
              }
            })
            .catch(handleEnqueueFailure);
        } catch (err) {
          handleEnqueueFailure(err);
        }
      }
      return;
    }
    if (type === "voice.interrupted") {
      this.addIgnoredTurnId(turnId);
      const reason = typeof frame.reason === "string" ? frame.reason : "";
      if (turnId && this.activeTurnId === turnId) this.activeTurnId = null;
      if (
        reason === "superseded"
        || this.state === "listening"
        || (this.activeTurnId && turnId && turnId !== this.activeTurnId)
      ) {
        return;
      }
      this.turnFinalized = false;
      this.stopNativePlayback();
      this.setState("idle");
      this.callbacks.onInterrupted?.();
      return;
    }
    if (type === "voice.final") {
      this.turnFinalized = true;
      if (turnId && this.activeTurnId === turnId && !this.nativePlaying && this.state !== "speaking") this.activeTurnId = null;
      const sessionId = typeof frame.session_id === "string" ? frame.session_id : null;
      this.callbacks.onFinal?.(String(frame.content || ""), sessionId);
      if (!this.nativePlaying && this.state !== "speaking" && this.state !== "listening") {
        this.setState("idle");
      }
      return;
    }
    if (type === "voice.error") {
      if (turnId && this.activeTurnId === turnId) this.activeTurnId = null;
      this.turnFinalized = false;
      this.stopNativePlayback();
      this.setState("idle");
      this.callbacks.onError?.(String(frame.message || "Seraph voice error."));
    }
  }

  async sendTextTurn(text: string, options?: { sessionId?: string | null; speak?: boolean }): Promise<void> {
    const clean = text.trim();
    if (!clean) return;
    const hadActive = Boolean(this.activeTurnId || this.nativePlaying);
    this.ignoreActiveTurn();
    this.stopNativePlayback(false);
    this.turnFinalized = false;
    const ws = await this.connect();
    if (hadActive && ws.readyState === 1) {
      ws.send(JSON.stringify({ type: "voice.barge_in" }));
    }
    this.setState("thinking");
    ws.send(JSON.stringify({
      type: "voice.turn",
      text: clean,
      session_id: options?.sessionId ?? null,
      speak: options?.speak ?? true,
    }));
  }

  async sendAudioTurn(
    audioBase64: string,
    options?: { sessionId?: string | null; mimeType?: string; speak?: boolean },
  ): Promise<void> {
    const hadActive = Boolean(this.activeTurnId || this.nativePlaying);
    this.ignoreActiveTurn();
    this.stopNativePlayback(false);
    this.turnFinalized = false;
    const ws = await this.connect();
    if (hadActive && ws.readyState === 1) {
      ws.send(JSON.stringify({ type: "voice.barge_in" }));
    }
    this.setState("transcribing");
    ws.send(JSON.stringify({
      type: "voice.audio",
      audio_base64: audioBase64,
      mime_type: options?.mimeType ?? "audio/wav",
      session_id: options?.sessionId ?? null,
      speak: options?.speak ?? true,
    }));
  }

  bargeIn(): void {
    this.ignoreActiveTurn();
    this.turnFinalized = false;
    this.stopNativePlayback();
    this.setState("idle");
    if (this.ws && this.ws.readyState === 1) {
      this.ws.send(JSON.stringify({ type: "voice.barge_in" }));
    }
  }

  close(): void {
    this.ignoreActiveTurn();
    this.turnFinalized = false;
    this.stopNativePlayback();
    this.playbackSub?.remove();
    if (this.ws) {
      this.ws.close();
      this.ws = null;
    }
    this.connectPromise = null;
    this.setState("idle");
  }
}

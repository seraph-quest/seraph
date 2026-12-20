import { useCallback, useEffect, useRef, useState } from "react";
import { WS_URL } from "../config/constants";
import { useChatStore } from "../stores/chatStore";
import { SharedVoicePlaybackEngine } from "../lib/voiceAudio";
import { reduceAssistantDelta, resolveWebSocketUrl, type StreamingMessageState } from "./useWebSocket";

export type VoiceModeState = "idle" | "listening" | "transcribing" | "thinking" | "speaking";

export interface VoiceSettingsPatch {
  ttsVoice?: string;
  ttsSpeed?: number;
  voiceLanguage?: string;
}

export interface UseVoiceModeResult {
  voiceState: VoiceModeState;
  speakEnabled: boolean;
  ttsVoice: string;
  ttsSpeed: number;
  voiceLanguage: string;
  voiceError: string | null;
  micSupported: boolean;
  isPlayingAudio: boolean;
  toggleSpeak: () => void;
  setVoiceSettings: (patch: VoiceSettingsPatch) => void;
  toggleMic: () => void;
  bargeIn: () => void;
}

const STORAGE_TTS_VOICE_KEY = "seraph_tts_voice";
const STORAGE_TTS_SPEED_KEY = "seraph_tts_speed";
const STORAGE_VOICE_LANGUAGE_KEY = "seraph_voice_language";

function sanitizeVoiceId(raw: string | null | undefined): string {
  const cleaned = (raw ?? "").trim();
  if (/^[A-Za-z0-9_-]{1,40}$/.test(cleaned)) {
    return cleaned;
  }
  return "af_heart";
}

function sanitizeVoiceSpeed(raw: number | string | null | undefined): number {
  const parsed = typeof raw === "number" ? raw : Number.parseFloat(String(raw ?? ""));
  if (!Number.isFinite(parsed)) {
    return 1.0;
  }
  return Math.min(2.0, Math.max(0.5, parsed));
}

function sanitizeVoiceLanguage(raw: string | null | undefined): string {
  const cleaned = (raw ?? "").trim().toLowerCase();
  if (!cleaned || cleaned === "auto") {
    return "auto";
  }
  if (/^[a-z]{2}(?:-[a-z0-9]{2,4})?$/.test(cleaned) && cleaned.length <= 8) {
    return cleaned;
  }
  return "auto";
}

function readLocalStorageValue(key: string): string | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage?.getItem(key) ?? null;
  } catch {
    return null;
  }
}

function writeLocalStorageValue(key: string, value: string): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage?.setItem(key, value);
  } catch {
    // Ignore storage write restrictions.
  }
}

function resolveVoiceWebSocketUrl(): string {
  const baseChatUrl = resolveWebSocketUrl(WS_URL);
  if (baseChatUrl.endsWith("/ws/chat")) {
    return `${baseChatUrl.slice(0, -"/ws/chat".length)}/ws/voice`;
  }
  const parsed = new URL(baseChatUrl);
  parsed.pathname = "/ws/voice";
  parsed.search = "";
  return parsed.toString();
}

function blobToBase64(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onloadend = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      const comma = result.indexOf(",");
      resolve(comma >= 0 ? result.slice(comma + 1) : result);
    };
    reader.onerror = () => reject(reader.error || new Error("Failed to encode audio"));
    reader.readAsDataURL(blob);
  });
}

function makeMessageId(): string {
  return `voice-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
}

export function useVoiceMode(): UseVoiceModeResult {
  const [voiceState, setVoiceState] = useState<VoiceModeState>("idle");
  const [speakEnabled, setSpeakEnabled] = useState(true);
  const [ttsVoice, setTtsVoice] = useState(() => sanitizeVoiceId(readLocalStorageValue(STORAGE_TTS_VOICE_KEY)));
  const [ttsSpeed, setTtsSpeed] = useState(() => sanitizeVoiceSpeed(readLocalStorageValue(STORAGE_TTS_SPEED_KEY)));
  const [voiceLanguage, setVoiceLanguage] = useState(() =>
    sanitizeVoiceLanguage(readLocalStorageValue(STORAGE_VOICE_LANGUAGE_KEY)),
  );
  const [voiceError, setVoiceError] = useState<string | null>(null);
  const [isPlayingAudio, setIsPlayingAudio] = useState(false);

  const wsRef = useRef<WebSocket | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const streamingMsgRef = useRef<StreamingMessageState>(null);
  const activeTurnIdRef = useRef<string | null>(null);
  const turnFinalizedRef = useRef(false);
  const ignoredTurnIdsRef = useRef<Set<string>>(new Set());
  const engineRef = useRef<SharedVoicePlaybackEngine | null>(null);
  const voiceStateRef = useRef<VoiceModeState>(voiceState);
  voiceStateRef.current = voiceState;
  const speakEnabledRef = useRef(speakEnabled);
  speakEnabledRef.current = speakEnabled;
  const ttsVoiceRef = useRef(ttsVoice);
  ttsVoiceRef.current = ttsVoice;
  const ttsSpeedRef = useRef(ttsSpeed);
  ttsSpeedRef.current = ttsSpeed;
  const voiceLanguageRef = useRef(voiceLanguage);
  voiceLanguageRef.current = voiceLanguage;

  const updateVoiceState = useCallback((next: VoiceModeState | ((prev: VoiceModeState) => VoiceModeState)) => {
    const resolved = typeof next === "function" ? next(voiceStateRef.current) : next;
    voiceStateRef.current = resolved;
    setVoiceState(resolved);
  }, []);

  const ignoreTurnId = useCallback((turnId: string | null) => {
    if (!turnId) return;
    ignoredTurnIdsRef.current.add(turnId);
    if (ignoredTurnIdsRef.current.size > 32) {
      const oldest = ignoredTurnIdsRef.current.values().next().value;
      if (oldest) ignoredTurnIdsRef.current.delete(oldest);
    }
  }, []);

  const micSupported = typeof navigator !== "undefined"
    && Boolean(navigator.mediaDevices?.getUserMedia)
    && typeof MediaRecorder !== "undefined";

  useEffect(() => {
    const engine = new SharedVoicePlaybackEngine({
      onPlayingChange: (playing) => {
        setIsPlayingAudio(playing);
        if (!playing) {
          if (turnFinalizedRef.current || voiceStateRef.current === "idle") {
            activeTurnIdRef.current = null;
            if (voiceStateRef.current === "speaking") {
              updateVoiceState("idle");
            }
          } else if (voiceStateRef.current === "speaking") {
            updateVoiceState("thinking");
          }
          return;
        }
        if (voiceStateRef.current === "listening" || recorderRef.current?.state === "recording") {
          engine.flush();
          return;
        }
        updateVoiceState("speaking");
      },
    });
    engineRef.current = engine;
    return () => {
      if (recorderRef.current) {
        recorderRef.current.ondataavailable = null;
        recorderRef.current.onstop = null;
        if (recorderRef.current.state !== "inactive") {
          try {
            recorderRef.current.stop();
          } catch {
            // Ignore recorder stop failures during unmount.
          }
        }
        recorderRef.current = null;
      }
      if (streamRef.current) {
        streamRef.current.getTracks().forEach((track) => track.stop());
        streamRef.current = null;
      }
      engine.dispose();
      engineRef.current = null;
      if (wsRef.current && (wsRef.current.readyState === WebSocket.OPEN || wsRef.current.readyState === WebSocket.CONNECTING)) {
        wsRef.current.close();
      }
      wsRef.current = null;
    };
  }, []);

  const ensureSocket = useCallback((): Promise<WebSocket> => {
    const existing = wsRef.current;
    if (existing && existing.readyState === WebSocket.OPEN) {
      return Promise.resolve(existing);
    }
    if (existing && existing.readyState === WebSocket.CONNECTING) {
      return new Promise((resolve, reject) => {
        existing.addEventListener("open", () => resolve(existing), { once: true });
        existing.addEventListener("error", () => reject(new Error("Voice socket failed to connect")), { once: true });
      });
    }
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(resolveVoiceWebSocketUrl());
      wsRef.current = ws;

      ws.onopen = () => {
        setVoiceError(null);
        resolve(ws);
      };

      ws.onerror = () => {
        setVoiceError("Voice connection error");
        reject(new Error("Voice socket connection error"));
      };

      ws.onclose = () => {
        if (wsRef.current === ws) {
          wsRef.current = null;
        }
        streamingMsgRef.current = null;
        activeTurnIdRef.current = null;
        turnFinalizedRef.current = false;
        useChatStore.getState().setAgentBusy(false);
        updateVoiceState((prev) => (prev === "listening" ? prev : "idle"));
      };

      ws.onmessage = (event) => {
        let data: Record<string, unknown>;
        try {
          data = JSON.parse(String(event.data));
        } catch {
          return;
        }
        const type = String(data.type || "");
        const turnId = typeof data.turn_id === "string" && data.turn_id ? data.turn_id : null;
        if (turnId && ignoredTurnIdsRef.current.has(turnId)) {
          return;
        }
        const store = useChatStore.getState();
        const isCapturing = () => voiceStateRef.current === "listening" || recorderRef.current?.state === "recording";

        if (type === "voice.status") {
          const state = String(data.state || "idle");
          if (state !== "idle" && isCapturing()) {
            return;
          }
          if (state !== "idle" && turnId && !activeTurnIdRef.current && !ignoredTurnIdsRef.current.has(turnId)) {
            activeTurnIdRef.current = turnId;
            turnFinalizedRef.current = false;
          }
          if (state === "transcribing" || state === "thinking" || state === "idle") {
            const matchesActive = turnId !== null && turnId === activeTurnIdRef.current;
            if (state === "idle" && matchesActive) {
              turnFinalizedRef.current = true;
            } else if (state !== "idle") {
              turnFinalizedRef.current = false;
            }
            if (state === "idle" && matchesActive && !engineRef.current?.isPlaying) {
              activeTurnIdRef.current = null;
            }
            updateVoiceState((prev) => {
              if (state === "idle") {
                if (prev === "listening" || recorderRef.current?.state === "recording") return prev;
                if (engineRef.current?.isPlaying) return prev === "speaking" ? "speaking" : prev;
                if (prev === "transcribing" || prev === "thinking") {
                  return matchesActive ? "idle" : prev;
                }
              }
              return state;
            });
          }
          return;
        }

        if (type === "voice.transcript") {
          if (turnId) {
            activeTurnIdRef.current = turnId;
            turnFinalizedRef.current = false;
          }
          const text = String(data.text || "").trim();
          const targetSessionId = typeof data.session_id === "string" ? data.session_id : store.sessionId;
          if (text) {
            streamingMsgRef.current = null;
            store.addMessage({
              id: makeMessageId(),
              role: "user",
              content: text,
              timestamp: Date.now(),
              sessionId: targetSessionId,
            });
            store.setAgentBusy(true);
          }
          return;
        }

        if (type === "voice.delta") {
          if (turnId && !activeTurnIdRef.current) {
            activeTurnIdRef.current = turnId;
            turnFinalizedRef.current = false;
          }
          const content = String(data.content || "");
          const targetSessionId = typeof data.session_id === "string" ? data.session_id : store.sessionId;
          if (!content) return;
          const next = reduceAssistantDelta(
            store.messages,
            streamingMsgRef.current,
            { content, session_id: targetSessionId ?? "" },
            makeMessageId(),
            Date.now(),
          );
          streamingMsgRef.current = next.streaming;
          store.setMessages(next.messages);
          return;
        }

        if (type === "voice.audio_chunk") {
          if (isCapturing()) {
            return;
          }
          if (turnId && !activeTurnIdRef.current) activeTurnIdRef.current = turnId;
          if (speakEnabledRef.current && typeof data.audio_base64 === "string" && data.audio_base64) {
            updateVoiceState("speaking");
            void engineRef.current?.enqueueWavBase64(data.audio_base64);
          }
          return;
        }

        if (type === "voice.interrupted") {
          ignoreTurnId(turnId);
          const reason = typeof data.reason === "string" ? data.reason : "";
          if (turnId && activeTurnIdRef.current === turnId) activeTurnIdRef.current = null;
          if (
            reason === "superseded"
            || isCapturing()
            || (activeTurnIdRef.current && turnId && turnId !== activeTurnIdRef.current)
          ) {
            return;
          }
          turnFinalizedRef.current = false;
          engineRef.current?.flush();
          streamingMsgRef.current = null;
          store.setAgentBusy(false);
          updateVoiceState("idle");
          return;
        }

        if (type === "voice.final") {
          turnFinalizedRef.current = true;
          if (turnId && activeTurnIdRef.current === turnId && !engineRef.current?.isPlaying) {
            activeTurnIdRef.current = null;
          }
          const finalText = String(data.content || "");
          const targetSessionId = typeof data.session_id === "string" ? data.session_id : null;
          if (targetSessionId && store.sessionId !== targetSessionId) {
            store.setSessionId(targetSessionId);
          }
          if (finalText && streamingMsgRef.current) {
            const streamingId = streamingMsgRef.current.id;
            store.setMessages(
              store.messages.map((msg) => (msg.id === streamingId ? { ...msg, content: finalText } : msg)),
            );
          } else if (finalText && !streamingMsgRef.current) {
            store.addMessage({
              id: makeMessageId(),
              role: "agent",
              content: finalText,
              timestamp: Date.now(),
              sessionId: targetSessionId ?? store.sessionId,
            });
          }
          streamingMsgRef.current = null;
          store.setAgentBusy(false);
          void store.loadSessions();
          if (!engineRef.current?.isPlaying) {
            updateVoiceState((prev) => (prev === "listening" || recorderRef.current?.state === "recording" ? prev : "idle"));
          }
          return;
        }

        if (type === "voice.error") {
          if (turnId && activeTurnIdRef.current === turnId) activeTurnIdRef.current = null;
          turnFinalizedRef.current = false;
          engineRef.current?.flush();
          streamingMsgRef.current = null;
          store.setAgentBusy(false);
          setVoiceError(String(data.message || "Voice request failed."));
          updateVoiceState((prev) => (prev === "listening" || recorderRef.current?.state === "recording" ? prev : "idle"));
        }
      };
    });
  }, [ignoreTurnId, updateVoiceState]);

  const bargeIn = useCallback(() => {
    ignoreTurnId(activeTurnIdRef.current);
    activeTurnIdRef.current = null;
    turnFinalizedRef.current = false;
    engineRef.current?.flush();
    streamingMsgRef.current = null;
    useChatStore.getState().setAgentBusy(false);
    updateVoiceState("idle");
    if (wsRef.current && wsRef.current.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "voice.barge_in" }));
    }
  }, [ignoreTurnId, updateVoiceState]);

  const toggleSpeak = useCallback(() => {
    const next = !speakEnabledRef.current;
    speakEnabledRef.current = next;
    setSpeakEnabled(next);
    if (!next) {
      engineRef.current?.flush();
    }
  }, []);

  const setVoiceSettings = useCallback((patch: VoiceSettingsPatch) => {
    if (patch.ttsVoice !== undefined) {
      const nextVoice = sanitizeVoiceId(patch.ttsVoice);
      ttsVoiceRef.current = nextVoice;
      setTtsVoice(nextVoice);
      writeLocalStorageValue(STORAGE_TTS_VOICE_KEY, nextVoice);
    }
    if (patch.ttsSpeed !== undefined) {
      const nextSpeed = sanitizeVoiceSpeed(patch.ttsSpeed);
      ttsSpeedRef.current = nextSpeed;
      setTtsSpeed(nextSpeed);
      writeLocalStorageValue(STORAGE_TTS_SPEED_KEY, String(nextSpeed));
    }
    if (patch.voiceLanguage !== undefined) {
      const nextLanguage = sanitizeVoiceLanguage(patch.voiceLanguage);
      voiceLanguageRef.current = nextLanguage;
      setVoiceLanguage(nextLanguage);
      writeLocalStorageValue(STORAGE_VOICE_LANGUAGE_KEY, nextLanguage);
    }
  }, []);

  const stopRecordingAndSend = useCallback(() => {
    const recorder = recorderRef.current;
    if (!recorder || recorder.state === "inactive") return;
    recorder.stop();
  }, []);

  const toggleMic = useCallback(() => {
    if (voiceState === "speaking" || voiceState === "thinking" || voiceState === "transcribing") {
      bargeIn();
      return;
    }
    if (voiceState === "listening") {
      stopRecordingAndSend();
      return;
    }
    if (!micSupported) {
      setVoiceError("Microphone recording is unavailable in this browser.");
      return;
    }
    setVoiceError(null);
    void (async () => {
      try {
        const ws = await ensureSocket();
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        streamRef.current = stream;
        const mimeType = typeof MediaRecorder.isTypeSupported === "function" && MediaRecorder.isTypeSupported("audio/webm")
          ? "audio/webm"
          : "";
        const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
        recorderRef.current = recorder;
        chunksRef.current = [];

        recorder.ondataavailable = (ev) => {
          if (ev.data && ev.data.size > 0) {
            chunksRef.current.push(ev.data);
          }
        };

        recorder.onstop = () => {
          stream.getTracks().forEach((t) => t.stop());
          streamRef.current = null;
          recorderRef.current = null;
          const recordedType = recorder.mimeType || "audio/webm";
          const blob = new Blob(chunksRef.current, { type: recordedType });
          chunksRef.current = [];
          if (blob.size < 256) {
            updateVoiceState("idle");
            return;
          }
          updateVoiceState("transcribing");
          ignoreTurnId(activeTurnIdRef.current);
          activeTurnIdRef.current = null;
          void blobToBase64(blob).then((audioBase64) => {
            if (ws.readyState !== WebSocket.OPEN) {
              setVoiceError("Voice connection closed.");
              updateVoiceState("idle");
              return;
            }
            const payload: Record<string, unknown> = {
              type: "voice.audio",
              audio_base64: audioBase64,
              mime_type: recordedType,
              session_id: useChatStore.getState().sessionId,
              speak: speakEnabledRef.current,
              voice: ttsVoiceRef.current,
              speed: ttsSpeedRef.current,
            };
            if (voiceLanguageRef.current !== "auto") {
              payload.language = voiceLanguageRef.current;
            }
            ws.send(JSON.stringify(payload));
          }).catch(() => {
            setVoiceError("Could not read recorded audio.");
            updateVoiceState("idle");
          });
        };

        ignoreTurnId(activeTurnIdRef.current);
        activeTurnIdRef.current = null;
        turnFinalizedRef.current = false;
        recorder.start(250);
        updateVoiceState("listening");
      } catch {
        streamRef.current?.getTracks().forEach((t) => t.stop());
        streamRef.current = null;
        recorderRef.current = null;
        setVoiceError("Microphone permission or voice connection failed.");
        updateVoiceState("idle");
      }
    })();
  }, [bargeIn, ensureSocket, ignoreTurnId, micSupported, stopRecordingAndSend, updateVoiceState, voiceState]);

  return {
    voiceState,
    speakEnabled,
    ttsVoice,
    ttsSpeed,
    voiceLanguage,
    voiceError,
    micSupported,
    isPlayingAudio,
    toggleSpeak,
    setVoiceSettings,
    toggleMic,
    bargeIn,
  };
}

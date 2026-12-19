import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useVoiceMode } from "./useVoiceMode";

class FakeWebSocket {
  static OPEN = 1;
  static CONNECTING = 0;
  static instances: FakeWebSocket[] = [];
  readyState = FakeWebSocket.OPEN;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;

  constructor(_url: string) {
    FakeWebSocket.instances.push(this);
    queueMicrotask(() => {
      this.onopen?.();
    });
  }

  send(data: string) {
    this.sent.push(data);
  }

  close() {
    this.readyState = 3;
    this.onclose?.();
  }

  addEventListener() {}
}

class FakeMediaRecorder {
  static isTypeSupported = () => true;
  state: "inactive" | "recording" = "inactive";
  mimeType = "audio/webm";
  ondataavailable: ((ev: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;

  start() {
    this.state = "recording";
  }

  stop() {
    this.state = "inactive";
    this.ondataavailable?.({ data: new Blob([new Uint8Array(512)], { type: "audio/webm" }) });
    this.onstop?.();
  }
}

describe("useVoiceMode voice settings", () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
    window.localStorage.clear();
    vi.stubGlobal("WebSocket", FakeWebSocket);
    vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => ({
          getTracks: () => [{ stop: vi.fn() }],
        })),
      },
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.localStorage.clear();
  });

  it("persists sanitized voice settings and forwards them on voice.audio frames", async () => {
    const { result } = renderHook(() => useVoiceMode());

    act(() => {
      result.current.setVoiceSettings({
        ttsVoice: "ff_siwis",
        ttsSpeed: 3.5,
        voiceLanguage: "FR",
      });
    });

    expect(result.current.ttsVoice).toBe("ff_siwis");
    expect(result.current.ttsSpeed).toBe(2.0);
    expect(result.current.voiceLanguage).toBe("fr");
    expect(window.localStorage.getItem("seraph_tts_voice")).toBe("ff_siwis");
    expect(window.localStorage.getItem("seraph_tts_speed")).toBe("2");
    expect(window.localStorage.getItem("seraph_voice_language")).toBe("fr");

    await act(async () => {
      result.current.toggleMic();
    });

    await waitFor(() => {
      expect(result.current.voiceState).toBe("listening");
    });

    await act(async () => {
      result.current.toggleMic();
    });

    const ws = FakeWebSocket.instances[0];
    expect(ws).toBeDefined();
    await waitFor(() => {
      expect(ws.sent.length).toBe(1);
    });
    const frame = JSON.parse(ws.sent[0]) as Record<string, unknown>;
    expect(frame.type).toBe("voice.audio");
    expect(frame.voice).toBe("ff_siwis");
    expect(frame.speed).toBe(2.0);
    expect(frame.language).toBe("fr");
  });
});

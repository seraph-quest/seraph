import { seraphURL, seraphWebSocketURL } from "../connection";
import { SeraphVoiceClient, type MobileVoiceState } from "../voiceClient";
import type { SeraphVoiceNativeModule } from "../voiceNative";

const origin = "https://seraph.example.ts.net";
const pair = { origin, pairing_id: `pairing-${"1".repeat(32)}`, credential: "z".repeat(43) };

test("builds allowed Seraph HTTP and WebSocket URLs and rejects disallowed paths", () => {
  expect(seraphURL(pair, "/api/voice/status")).toBe(`${origin}/api/voice/status`);
  expect(seraphURL(pair, "/api/sessions")).toBe(`${origin}/api/sessions`);
  expect(seraphURL(pair, "/api/coach/journal/records")).toBe(`${origin}/api/coach/journal/records`);

  expect(() => seraphURL(pair, "/api/settings")).toThrow("outside allowed Seraph mobile routes");
  expect(() => seraphURL(pair, "/api/sessions_other")).toThrow("outside allowed Seraph mobile routes");
  expect(() => seraphURL(pair, "/api/voice/../settings")).toThrow("outside allowed Seraph mobile routes");

  expect(seraphWebSocketURL(pair, "/ws/voice")).toBe("wss://seraph.example.ts.net/ws/voice");
  expect(seraphWebSocketURL(pair, "/ws/chat")).toBe("wss://seraph.example.ts.net/ws/chat");
  expect(() => seraphWebSocketURL(pair, "/ws/work-board/events")).toThrow("outside allowed Seraph mobile routes");
});

test("SeraphVoiceClient streams deltas, enqueues audio chunks, and triggers instant barge-in", async () => {
  const sent: string[] = [];
  const fakeSocket = {
    readyState: 1,
    send: jest.fn((msg: string) => sent.push(msg)),
    close: jest.fn(),
    onopen: null as (() => void) | null,
    onmessage: null as ((ev: { data: string }) => void) | null,
    onerror: null as (() => void) | null,
    onclose: null as (() => void) | null,
  } as unknown as WebSocket;

  const listeners: Record<string, (ev: Record<string, unknown>) => void> = {};
  const nativeMock: SeraphVoiceNativeModule = {
    requestPermissions: jest.fn(async () => ({ microphone: true, speech: true })),
    startListening: jest.fn(async () => {}),
    stopListening: jest.fn(),
    startRecording: jest.fn(async () => true),
    stopRecording: jest.fn(async () => null),
    enqueueAudioChunk: jest.fn(async () => {}),
    bargeInStop: jest.fn(),
    addListener: jest.fn((eventName: string, listener: (ev: Record<string, unknown>) => void) => {
      listeners[eventName] = listener;
      return { remove: jest.fn() };
    }),
  };

  const deltas: string[] = [];
  const states: MobileVoiceState[] = [];
  const client = new SeraphVoiceClient(
    pair,
    {
      onDelta: (d) => deltas.push(d),
      onStateChange: (s) => states.push(s),
    },
    {
      nativeVoice: nativeMock,
      createSocket: () => {
        queueMicrotask(() => (fakeSocket as unknown as { onopen?: () => void }).onopen?.());
        return fakeSocket;
      },
    },
  );

  await client.sendTextTurn("Plan my afternoon", { sessionId: "sess-1", speak: true });
  expect(sent).toHaveLength(1);
  expect(JSON.parse(sent[0])).toEqual({
    type: "voice.turn",
    text: "Plan my afternoon",
    session_id: "sess-1",
    speak: true,
  });

  client.handleFrame(JSON.stringify({ type: "voice.delta", turn_id: "t1", content: "Focus on Phase 1." }));
  client.handleFrame(JSON.stringify({ type: "voice.audio_chunk", turn_id: "t1", seq: 1, audio_base64: "UklGRg==" }));
  // Server voice.status idle must NOT prematurely clear speaking while native playback is running.
  client.handleFrame(JSON.stringify({ type: "voice.status", turn_id: "t1", state: "idle" }));
  expect(client.currentState).toBe("speaking");
  expect(deltas).toEqual(["Focus on Phase 1."]);
  expect(nativeMock.enqueueAudioChunk).toHaveBeenCalledWith("UklGRg==");

  client.bargeIn();
  expect(nativeMock.bargeInStop).toHaveBeenCalledTimes(1);
  expect(JSON.parse(sent[1])).toEqual({ type: "voice.barge_in" });
  expect(client.currentState).toBe("idle");

  // Stale in-flight frames from interrupted turn_id "t1" must be dropped cleanly.
  client.handleFrame(JSON.stringify({ type: "voice.delta", turn_id: "t1", content: "Should be ignored" }));
  client.handleFrame(JSON.stringify({ type: "voice.audio_chunk", turn_id: "t1", seq: 2, audio_base64: "AAAA" }));
  expect(deltas).toEqual(["Focus on Phase 1."]);
  expect(nativeMock.enqueueAudioChunk).toHaveBeenCalledTimes(1);
  expect(states).toContain("speaking");
  expect(states[states.length - 1]).toBe("idle");

  // Native playback completion transitions speaking -> idle cleanly.
  listeners.onPlaybackState?.({ playing: true });
  expect(client.currentState).toBe("speaking");
  listeners.onPlaybackState?.({ playing: false });
  expect(client.currentState).toBe("idle");

  // Unrelated or finalized server voice.status: idle must not clobber active listening/pending state
  // or re-adopt a finalized turn_id across consecutive turns.
  client.handleFrame(JSON.stringify({ type: "voice.final", turn_id: "t-done", content: "Done." }));
  client.setListening(true);
  expect(client.currentState).toBe("listening");
  client.handleFrame(JSON.stringify({ type: "voice.status", state: "idle", turn_id: "t-done" }));
  expect(client.currentState).toBe("listening");
  client.setListening(false);
  expect(client.currentState).toBe("idle");

  // Consecutive Turn 2 binds "t2" cleanly even after t-done status: idle.
  client.handleFrame(JSON.stringify({ type: "voice.status", state: "transcribing", turn_id: "t2" }));
  expect(client.currentState).toBe("transcribing");
  client.bargeIn();
  client.handleFrame(JSON.stringify({ type: "voice.delta", turn_id: "t2", content: "Late delta" }));
  expect(deltas).toEqual(["Focus on Phase 1."]);
});

test("SeraphVoiceClient does not wedge when nativeVoice is null", async () => {
  const fakeSocket = {
    readyState: 1,
    send: jest.fn(),
    close: jest.fn(),
  } as unknown as WebSocket;

  const client = new SeraphVoiceClient(pair, {}, {
    nativeVoice: null,
    createSocket: () => {
      queueMicrotask(() => (fakeSocket as unknown as { onopen?: () => void }).onopen?.());
      return fakeSocket;
    },
  });

  await client.sendTextTurn("Hello without native", { sessionId: "s1", speak: true });
  expect(client.currentState).toBe("thinking");
  client.handleFrame(JSON.stringify({ type: "voice.audio_chunk", turn_id: "t-null", audio_base64: "UklGRg==" }));
  expect(client.currentState).toBe("thinking");
  client.handleFrame(JSON.stringify({ type: "voice.final", turn_id: "t-null", content: "Done." }));
  expect(client.currentState).toBe("idle");
});

test("SeraphVoiceClient recovers from enqueueAudioChunk failure and interrupts active playback on sendTextTurn", async () => {
  const sent: string[] = [];
  const errors: string[] = [];
  const fakeSocket = {
    readyState: 1,
    send: jest.fn((msg: string) => sent.push(msg)),
    close: jest.fn(),
  } as unknown as WebSocket;

  let shouldReject = true;
  const nativeMock: SeraphVoiceNativeModule = {
    requestPermissions: jest.fn(async () => ({ microphone: true, speech: true })),
    startListening: jest.fn(async () => {}),
    stopListening: jest.fn(),
    startRecording: jest.fn(async () => true),
    stopRecording: jest.fn(async () => null),
    enqueueAudioChunk: jest.fn(async () => {
      if (shouldReject) {
        throw new Error("decode failed");
      }
    }),
    bargeInStop: jest.fn(),
    addListener: jest.fn(() => ({ remove: jest.fn() })),
  };

  const client = new SeraphVoiceClient(pair, { onError: (msg) => errors.push(msg) }, {
    nativeVoice: nativeMock,
    createSocket: () => {
      queueMicrotask(() => (fakeSocket as unknown as { onopen?: () => void }).onopen?.());
      return fakeSocket;
    },
  });

  // Failure mid-turn drops speaking -> thinking, then voice.final completes cleanly to idle.
  await client.sendTextTurn("Turn A", { sessionId: "s1", speak: true });
  client.handleFrame(JSON.stringify({ type: "voice.audio_chunk", turn_id: "t-err", audio_base64: "UklGRg==" }));
  await Promise.resolve();
  await Promise.resolve();
  expect(errors).toEqual(["decode failed"]);
  expect(client.currentState).toBe("thinking");
  client.handleFrame(JSON.stringify({ type: "voice.final", turn_id: "t-err", content: "Recovered." }));
  expect(client.currentState).toBe("idle");

  // Starting Turn B while Turn A2 is speaking interrupts playback and emits voice.barge_in before voice.turn.
  shouldReject = false;
  await client.sendTextTurn("Turn A2", { sessionId: "s1", speak: true });
  client.handleFrame(JSON.stringify({ type: "voice.audio_chunk", turn_id: "t-speak", audio_base64: "UklGRg==" }));
  expect(client.currentState).toBe("speaking");
  sent.length = 0;
  await client.sendTextTurn("Turn B", { sessionId: "s1", speak: true });
  expect(nativeMock.bargeInStop).toHaveBeenCalled();
  expect(sent.map((raw) => JSON.parse(raw).type)).toEqual(["voice.barge_in", "voice.turn"]);
  client.handleFrame(JSON.stringify({ type: "voice.delta", turn_id: "t-speak", content: "Stale Turn A2" }));
  client.handleFrame(JSON.stringify({ type: "voice.final", turn_id: "t-b", content: "Turn B done." }));
  expect(client.currentState).toBe("idle");
});

test("SeraphVoiceClient preserves activeTurnId on mid-turn inter-sentence pauses and guards superseded/listening frames", async () => {
  const sent: string[] = [];
  const deltas: string[] = [];
  const listeners: Record<string, (ev: Record<string, unknown>) => void> = {};
  const fakeSocket = {
    readyState: 1,
    send: jest.fn((msg: string) => sent.push(msg)),
    close: jest.fn(),
  } as unknown as WebSocket;

  const nativeMock: SeraphVoiceNativeModule = {
    requestPermissions: jest.fn(async () => ({ microphone: true, speech: true })),
    startListening: jest.fn(async () => {}),
    stopListening: jest.fn(),
    startRecording: jest.fn(async () => true),
    stopRecording: jest.fn(async () => null),
    enqueueAudioChunk: jest.fn(async () => {}),
    bargeInStop: jest.fn(),
    addListener: jest.fn((eventName: string, listener: (ev: Record<string, unknown>) => void) => {
      listeners[eventName] = listener;
      return { remove: jest.fn() };
    }),
  };

  const client = new SeraphVoiceClient(pair, { onDelta: (d) => deltas.push(d) }, {
    nativeVoice: nativeMock,
    createSocket: () => {
      queueMicrotask(() => (fakeSocket as unknown as { onopen?: () => void }).onopen?.());
      return fakeSocket;
    },
  });

  // Mid-turn pause between sentences: playing:false before voice.final drops to "thinking", NOT "idle",
  // and keeps activeTurnId so a follow-up sendTextTurn still sends voice.barge_in and ignores late deltas.
  await client.sendTextTurn("Multi sentence", { sessionId: "s1", speak: true });
  client.handleFrame(JSON.stringify({ type: "voice.audio_chunk", turn_id: "t-multi", audio_base64: "UklGRg==" }));
  await Promise.resolve();
  listeners.onPlaybackState?.({ playing: true });
  listeners.onPlaybackState?.({ playing: false });
  expect(client.currentState).toBe("thinking");

  sent.length = 0;
  await client.sendTextTurn("Follow-up", { sessionId: "s1", speak: true });
  expect(sent.map((raw) => JSON.parse(raw).type)).toEqual(["voice.barge_in", "voice.turn"]);
  client.handleFrame(JSON.stringify({ type: "voice.delta", turn_id: "t-multi", content: "Sentence 2 leaked" }));
  expect(deltas).toEqual([]);

  // Superseded interruption and pre-turn_id frames must not clobber Turn 2 ("thinking") or active listening.
  client.handleFrame(JSON.stringify({ type: "voice.interrupted", turn_id: "t-multi", reason: "superseded" }));
  expect(client.currentState).toBe("thinking");

  client.setListening(true);
  expect(client.currentState).toBe("listening");
  client.handleFrame(JSON.stringify({ type: "voice.status", state: "transcribing", turn_id: "t-stale" }));
  client.handleFrame(JSON.stringify({ type: "voice.interrupted", turn_id: "t-stale", reason: "barge_in" }));
  client.handleFrame(JSON.stringify({ type: "voice.audio_chunk", turn_id: "t-stale", audio_base64: "UklGRg==" }));
  expect(client.currentState).toBe("listening");
});

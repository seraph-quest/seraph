import { describe, expect, it, vi } from "vitest";
import { SharedVoicePlaybackEngine, type AudioContextLike, type AudioSourceNodeLike } from "../voiceAudio";

function createFakeAudioContext() {
  const sources: Array<AudioSourceNodeLike & { startedAt?: number; stopped: boolean }> = [];
  const ctx: AudioContextLike = {
    state: "running",
    currentTime: 10,
    destination: {},
    resume: vi.fn(async () => {}),
    decodeAudioData: vi.fn(async () => ({ duration: 1.25 })),
    createBufferSource: () => {
      const node: AudioSourceNodeLike & { startedAt?: number; stopped: boolean } = {
        buffer: null,
        onended: null,
        stopped: false,
        connect: vi.fn(),
        start: vi.fn((when = 0) => {
          node.startedAt = when;
        }),
        stop: vi.fn(() => {
          node.stopped = true;
        }),
        disconnect: vi.fn(),
      };
      sources.push(node);
      return node;
    },
  };
  return { ctx, sources };
}

describe("SharedVoicePlaybackEngine", () => {
  it("schedules sequential sentence chunks gaplessly and notifies playback state", async () => {
    const { ctx, sources } = createFakeAudioContext();
    const playingEvents: boolean[] = [];
    const engine = new SharedVoicePlaybackEngine({
      createContext: () => ctx,
      onPlayingChange: (playing) => playingEvents.push(playing),
    });

    const sampleB64 = btoa("RIFF0000WAVE");
    await engine.enqueueWavBase64(sampleB64);
    await engine.enqueueWavBase64(sampleB64);

    expect(sources).toHaveLength(2);
    expect(sources[0].startedAt).toBe(10);
    expect(sources[1].startedAt).toBe(11.25);
    expect(playingEvents).toEqual([true]);
    expect(engine.isPlaying).toBe(true);

    sources[0].onended?.();
    expect(engine.isPlaying).toBe(true);
    sources[1].onended?.();
    expect(engine.isPlaying).toBe(false);
    expect(playingEvents).toEqual([true, false]);
  });

  it("flushes active sources immediately on barge-in and drops in-flight decodes", async () => {
    let resolveDecode!: (value: { duration: number }) => void;
    const decodeDeferred = new Promise<{ duration: number }>((resolve) => {
      resolveDecode = resolve;
    });
    const { ctx, sources } = createFakeAudioContext();
    const engine = new SharedVoicePlaybackEngine({ createContext: () => ctx });

    await engine.enqueueWavBase64(btoa("chunk-1"));
    expect(sources).toHaveLength(1);

    ctx.decodeAudioData = vi.fn(() => decodeDeferred);
    const pendingSecond = engine.enqueueWavBase64(btoa("chunk-2"));

    engine.flush();
    expect(sources[0].stopped).toBe(true);
    expect(engine.isPlaying).toBe(false);

    resolveDecode({ duration: 1.0 });
    await pendingSecond;
    // chunk-2 must NOT start because flush invalidated its generation
    expect(sources).toHaveLength(1);
  });

  it("reports isPlaying synchronously during async decode and resets cleanly on failure or flush", async () => {
    let rejectDecode!: (err: Error) => void;
    const decodeDeferred = new Promise<{ duration: number }>((_, reject) => {
      rejectDecode = reject;
    });
    const { ctx } = createFakeAudioContext();
    ctx.decodeAudioData = vi.fn(() => decodeDeferred);
    const playingEvents: boolean[] = [];
    const engine = new SharedVoicePlaybackEngine({
      createContext: () => ctx,
      onPlayingChange: (playing) => playingEvents.push(playing),
    });

    const pending = engine.enqueueWavBase64(btoa("chunk-pending"));
    expect(engine.isPlaying).toBe(true);

    rejectDecode(new Error("bad wav"));
    await pending;
    expect(engine.isPlaying).toBe(false);
    expect(playingEvents).toEqual([false]);

    ctx.decodeAudioData = vi.fn(() => new Promise<{ duration: number }>(() => {}));
    void engine.enqueueWavBase64(btoa("chunk-hanging"));
    expect(engine.isPlaying).toBe(true);
    engine.flush();
    expect(engine.isPlaying).toBe(false);
    expect(playingEvents).toEqual([false, false]);
  });

  it("resets queueChain on flush and prevents stale generation decodes from corrupting pendingCount", async () => {
    let resolveStale!: (value: { duration: number }) => void;
    const staleDeferred = new Promise<{ duration: number }>((resolve) => {
      resolveStale = resolve;
    });
    const { ctx, sources } = createFakeAudioContext();
    const playingEvents: boolean[] = [];
    const engine = new SharedVoicePlaybackEngine({
      createContext: () => ctx,
      onPlayingChange: (playing) => playingEvents.push(playing),
    });

    ctx.decodeAudioData = vi.fn(() => staleDeferred);
    const stalePromise = engine.enqueueWavBase64(btoa("chunk-stale"));
    expect(engine.isPlaying).toBe(true);

    engine.flush();
    expect(engine.isPlaying).toBe(false);

    // Next turn uses slow-resolving decode while stale generation resolves underneath it.
    let resolveFresh!: (value: { duration: number }) => void;
    const freshDeferred = new Promise<{ duration: number }>((resolve) => {
      resolveFresh = resolve;
    });
    ctx.decodeAudioData = vi.fn(() => freshDeferred);
    const freshPromise = engine.enqueueWavBase64(btoa("chunk-fresh"));
    expect(engine.isPlaying).toBe(true);

    resolveStale({ duration: 0.5 });
    await stalePromise;
    // Stale settlement must NOT decrement fresh pendingCount or emit false.
    expect(engine.isPlaying).toBe(true);
    expect(playingEvents).toEqual([false]);

    resolveFresh({ duration: 1.0 });
    await freshPromise;
    expect(sources).toHaveLength(1);
    expect(engine.isPlaying).toBe(true);
    expect(playingEvents).toEqual([false, true]);
  });
});

/** Scheduled Web Audio playback queue for sentence-chunked WAV synthesis with instant barge-in flush. */

export interface AudioBufferLike {
  duration: number;
}

export interface AudioSourceNodeLike {
  buffer: AudioBufferLike | null;
  onended: (() => void) | null;
  connect: (destination: unknown) => void;
  start: (when?: number) => void;
  stop: (when?: number) => void;
  disconnect: () => void;
}

export interface AudioContextLike {
  state: string;
  currentTime: number;
  destination: unknown;
  resume: () => Promise<void>;
  close?: () => Promise<void>;
  decodeAudioData: (audioData: ArrayBuffer) => Promise<AudioBufferLike>;
  createBufferSource: () => AudioSourceNodeLike;
}

export function decodeBase64ToArrayBuffer(base64: string): ArrayBuffer {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes.buffer;
}

export class SharedVoicePlaybackEngine {
  private ctx: AudioContextLike | null = null;
  private activeSources = new Set<AudioSourceNodeLike>();
  private pendingCount = 0;
  private nextStartTime = 0;
  private queueChain: Promise<void> = Promise.resolve();
  private generation = 0;
  private playingListener?: (playing: boolean) => void;
  private readonly createContext: () => AudioContextLike | null;

  constructor(options?: {
    createContext?: () => AudioContextLike | null;
    onPlayingChange?: (playing: boolean) => void;
  }) {
    this.playingListener = options?.onPlayingChange;
    this.createContext =
      options?.createContext
      ?? (() => {
        if (typeof window === "undefined") return null;
        const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
        return AudioCtx ? (new AudioCtx() as unknown as AudioContextLike) : null;
      });
  }

  get isPlaying(): boolean {
    return this.pendingCount > 0 || this.activeSources.size > 0;
  }

  private ensureContext(): AudioContextLike | null {
    if (!this.ctx) {
      this.ctx = this.createContext();
    }
    return this.ctx;
  }

  enqueueWavBase64(base64Wav: string): Promise<void> {
    if (!base64Wav) return Promise.resolve();
    const myGen = this.generation;
    this.pendingCount += 1;
    let decremented = false;
    const finishPending = () => {
      if (!decremented) {
        decremented = true;
        if (myGen === this.generation) {
          this.pendingCount = Math.max(0, this.pendingCount - 1);
        }
      }
    };
    this.queueChain = this.queueChain.then(async () => {
      try {
        if (myGen !== this.generation) return;
        const ctx = this.ensureContext();
        if (!ctx) return;
        if (ctx.state === "suspended") {
          await ctx.resume();
        }
        if (myGen !== this.generation) return;
        const rawBuffer = decodeBase64ToArrayBuffer(base64Wav);
        const decoded = await ctx.decodeAudioData(rawBuffer);
        if (myGen !== this.generation) return;

        const source = ctx.createBufferSource();
        source.buffer = decoded;
        source.connect(ctx.destination);

        const now = ctx.currentTime;
        const startAt = Math.max(now, this.nextStartTime);
        this.nextStartTime = startAt + Math.max(decoded.duration || 0, 0);

        const wasPlaying = this.activeSources.size > 0;
        this.activeSources.add(source);
        source.onended = () => {
          this.activeSources.delete(source);
          try {
            source.disconnect();
          } catch {
            // Ignore disconnect errors on already torn down nodes.
          }
          if (this.activeSources.size === 0 && this.pendingCount === 0) {
            this.playingListener?.(false);
          }
        };

        try {
          source.start(startAt);
        } catch (err) {
          source.onended = null;
          this.activeSources.delete(source);
          try {
            source.disconnect();
          } catch {
            // Ignore disconnect errors on failed start.
          }
          throw err;
        }
        finishPending();
        if (!wasPlaying) {
          this.playingListener?.(true);
        }
      } finally {
        finishPending();
        if (myGen === this.generation && this.pendingCount === 0 && this.activeSources.size === 0) {
          this.playingListener?.(false);
        }
      }
    }).catch(() => {
      // Never poison the serial promise chain after a decode error or interruption.
    });
    return this.queueChain;
  }

  flush(): void {
    const hadBusy = this.pendingCount > 0 || this.activeSources.size > 0;
    this.generation += 1;
    this.pendingCount = 0;
    this.nextStartTime = 0;
    this.queueChain = Promise.resolve();
    const sources = [...this.activeSources];
    this.activeSources.clear();
    for (const source of sources) {
      source.onended = null;
      try {
        source.stop(0);
      } catch {
        // Source may already be stopped.
      }
      try {
        source.disconnect();
      } catch {
        // Ignore disconnect errors.
      }
    }
    if (hadBusy) {
      this.playingListener?.(false);
    }
  }

  dispose(): void {
    this.flush();
    if (this.ctx?.close) {
      void this.ctx.close().catch(() => {});
    }
    this.ctx = null;
  }
}

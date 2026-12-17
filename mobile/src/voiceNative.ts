import { requireNativeModule } from "expo";

export interface VoicePermissions {
  microphone: boolean;
  speech: boolean;
}

export interface SeraphVoiceNativeModule {
  requestPermissions: () => Promise<VoicePermissions>;
  startListening: (locale?: string) => Promise<void>;
  stopListening: () => void;
  startRecording: () => Promise<boolean>;
  stopRecording: () => Promise<string | null>;
  enqueueAudioChunk: (base64Wav: string) => Promise<void>;
  bargeInStop: () => void;
  addListener?: (eventName: string, listener: (event: Record<string, unknown>) => void) => { remove: () => void };
}

let cachedModule: SeraphVoiceNativeModule | null = null;

export function getSeraphVoiceNative(): SeraphVoiceNativeModule | null {
  if (cachedModule) return cachedModule;
  try {
    cachedModule = requireNativeModule<SeraphVoiceNativeModule>("SeraphVoice");
    return cachedModule;
  } catch {
    return null;
  }
}

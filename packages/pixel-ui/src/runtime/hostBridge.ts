import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  type RpgView,
  SttBackendMode,
  type EdgeRuntimeStatus,
  type HudConfig,
  type PixelMessage,
  type SessionSummary,
  type ThemeMode,
  type VocabularyConfig,
  type VoiceEventPayload,
} from "../types";

export interface RuntimeStatusSummary {
  ready: boolean;
  label: string;
  detail?: string;
}

export interface ChatSnapshot {
  messages: PixelMessage[];
  sessions: SessionSummary[];
  sessionId: string | null;
  connected: boolean;
  busy: boolean;
  runtimeStatus: RuntimeStatusSummary;
  theme: ThemeMode;
  speakEnabled: boolean;
  voiceState: CompanionState;
  voiceRms: number;
  partialTranscript: string;
  voiceError: string | null;
}

export interface SeraphHostBridge {
  readonly platform: HostPlatform;
  readonly audioOwnership: AudioOwnership;

  apiFetch: (path: string, init?: RequestInit) => Promise<Response>;

  getSnapshot: () => ChatSnapshot;
  subscribe: (listener: () => void) => () => void;

  sendMessage: (text: string) => Promise<void>;
  selectSession: (sessionId: string) => Promise<void>;
  newSession: () => void;
  refreshRuntimeStatus: () => Promise<void>;
  setTheme: (theme: ThemeMode) => void;

  startVoiceInput: () => Promise<void>;
  stopVoiceInput: () => Promise<void>;
  bargeIn: () => Promise<void>;
  clearVoiceError?: () => void;
  setSpeakEnabled: (enabled: boolean) => Promise<void>;
  onVoiceEvent?: (listener: (event: VoiceEventPayload) => void) => () => void;
  onNavigateView?: (listener: (view: RpgView) => void) => () => void;

  expandToConsole?: () => Promise<void>;
  hideHud?: () => Promise<void>;
  getEdgeStatus?: () => Promise<EdgeRuntimeStatus>;
  updateHudConfig?: (config: Partial<HudConfig>) => Promise<EdgeRuntimeStatus>;
  getVocabulary?: () => Promise<VocabularyConfig>;
  saveVocabulary?: (vocab: VocabularyConfig) => Promise<VocabularyConfig>;
  reloadEdgeMcpBridge?: () => Promise<void>;
  desktopLogin?: (password: string) => Promise<boolean>;
  openSettings?: (section?: string) => void;
}

export const DEFAULT_EDGE_STATUS: EdgeRuntimeStatus = {
  platform: HostPlatform.Web,
  audioOwnership: AudioOwnership.WebFallback,
  sttMode: SttBackendMode.JupyterRemoteWs,
  whisperkitAvailable: false,
  appleSpeechAvailable: false,
  edgePaired: false,
  edgeDaemonRunning: false,
  mcpBridgeRunning: false,
  backendOrigin: "",
  hotkey: "Option+Space",
  lastHudPopMs: null,
};

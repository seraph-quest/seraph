import {
  AudioOwnership,
  CompanionState,
  HostPlatform,
  type RpgView,
  type SettingsSection,
  type SystemSettingsPane,
  SttBackendMode,
  type CapturePreview,
  type EdgeRuntimeStatus,
  type HudConfig,
  type MobilePairingSummary,
  type OfflineVoiceDraft,
  type PixelMessage,
  type SessionSummary,
  type ThemeMode,
  type VocabularyConfig,
  type VoiceEventPayload,
  type VpnConnectivityStatus,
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
  ttsWarning?: string | null;
  hudVisible?: boolean;
  vpnStatus?: VpnConnectivityStatus | null;
  ttsVoice?: string;
  ttsSpeed?: number;
  voiceLanguage?: string;
}

export interface SeraphHostBridge {
  readonly platform: HostPlatform;
  readonly audioOwnership: AudioOwnership;

  apiFetch: (path: string, init?: RequestInit) => Promise<Response>;

  getSnapshot: () => ChatSnapshot;
  subscribe: (listener: () => void) => () => void;

  sendMessage: (text: string) => Promise<void>;
  sendConfirmedMessage?: (text: string) => Promise<boolean>;
  selectSession: (sessionId: string) => Promise<void>;
  newSession: () => void;
  refreshRuntimeStatus: () => Promise<void>;
  setTheme: (theme: ThemeMode) => void;

  startVoiceInput: () => Promise<void>;
  stopVoiceInput: () => Promise<void>;
  bargeIn: () => Promise<void>;
  clearVoiceError?: () => void;
  clearTtsWarning?: () => void;
  setSpeakEnabled: (enabled: boolean) => Promise<void>;
  setVoiceSettings?: (settings: { ttsVoice?: string; ttsSpeed?: number; voiceLanguage?: string }) => Promise<void>;
  onVoiceEvent?: (listener: (event: VoiceEventPayload) => void) => () => void;
  onNavigateView?: (listener: (view: RpgView) => void) => () => void;

  expandToConsole?: (view?: RpgView) => Promise<void>;
  hideHud?: () => Promise<void>;
  setHudHeight?: (height: number) => Promise<void>;
  getEdgeStatus?: () => Promise<EdgeRuntimeStatus>;
  updateHudConfig?: (config: Partial<HudConfig>) => Promise<EdgeRuntimeStatus>;
  getVocabulary?: () => Promise<VocabularyConfig>;
  saveVocabulary?: (vocab: VocabularyConfig) => Promise<VocabularyConfig>;
  reloadEdgeMcpBridge?: () => Promise<void>;
  desktopLogin?: (password: string) => Promise<boolean>;
  refreshVpnConnectivity?: () => Promise<VpnConnectivityStatus>;
  getMobilePairingStatus?: () => Promise<MobilePairingSummary>;
  saveMobilePairing?: (pairingJson: string) => Promise<MobilePairingSummary>;
  clearMobilePairing?: () => Promise<void>;
  scheduleLocalReminder?: (hour: number, minute: number, enabled: boolean) => Promise<boolean>;
  onActionButtonVoice?: (listener: () => void) => () => void;
  onNotificationClicked?: (listener: (deepLink: string) => void) => () => void;
  captureRegionPreview?: () => Promise<CapturePreview | null>;
  confirmCaptureUpload?: (captureToken: string) => Promise<string>;
  discardCapturePreview?: (captureToken: string) => Promise<boolean>;
  listOfflineDrafts?: () => Promise<OfflineVoiceDraft[]>;
  enqueueOfflineDraft?: (
    text: string,
    sessionId?: string | null,
    clientMsgId?: string,
  ) => Promise<OfflineVoiceDraft>;
  replayOfflineDraft?: (clientMsgId: string) => Promise<boolean>;
  discardOfflineDraft?: (clientMsgId: string) => Promise<boolean>;
  openSettings?: (section?: SettingsSection | string) => void;
  openSystemSettings?: (pane: SystemSettingsPane | string) => Promise<boolean>;
  previewMobilePairingInput?: (input: string) => Promise<MobilePairingSummary>;
  scanIosPairingQr?: () => Promise<string | null>;
  onPairingLink?: (listener: (rawLink: string) => void) => () => void;
  previewVoiceSample?: (params: {
    text: string;
    voice: string;
    speed: number;
    language?: string;
  }) => Promise<void>;
}

export async function isMobilePairingActive(bridge: SeraphHostBridge): Promise<boolean> {
  if (!bridge.getMobilePairingStatus) {
    return false;
  }
  try {
    const summary = await bridge.getMobilePairingStatus();
    return Boolean(summary?.configured);
  } catch {
    return bridge.platform !== HostPlatform.Web;
  }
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

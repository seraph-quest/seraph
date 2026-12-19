export enum RpgView {
  Sanctum = "sanctum",
  QuestLog = "quest_log",
  Codex = "codex",
  Armory = "armory",
}

export enum CockpitOverlayMode {
  Zen = "zen",
  Companion = "companion",
  DeepWork = "deep_work",
}

export enum CompanionState {
  Idle = "idle",
  Listening = "listening",
  Thinking = "thinking",
  Speaking = "speaking",
  Alert = "alert",
}

export enum FrameVariant {
  Primary = "primary",
  Recessed = "recessed",
  Gold = "gold",
  Alert = "alert",
  Hud = "hud",
}

export enum ButtonVariant {
  Primary = "primary",
  Secondary = "secondary",
  Danger = "danger",
  Ghost = "ghost",
}

export enum BadgeTone {
  Ready = "ready",
  Working = "working",
  NeedsYou = "needs_you",
  Blocked = "blocked",
  Off = "off",
}

export enum PixelIconName {
  Sanctum = "sanctum",
  QuestLog = "quest_log",
  Codex = "codex",
  Armory = "armory",
  Mic = "mic",
  MicOff = "mic_off",
  Speaker = "speaker",
  SpeakerOff = "speaker_off",
  Send = "send",
  Stop = "stop",
  Expand = "expand",
  Settings = "settings",
  Plug = "plug",
  Spark = "spark",
  Shield = "shield",
  Refresh = "refresh",
  Plus = "plus",
  Check = "check",
  Close = "close",
  Alert = "alert",
  Keyboard = "keyboard",
}

export enum SttBackendMode {
  WhisperKitAne = "whisperkit_ane",
  AppleSpeechOnDevice = "apple_speech_on_device",
  JupyterRemoteWs = "jupyter_remote_ws",
}

export enum TalkKeyPreset {
  OptionSpace = "Option+Space",
  OptionS = "Option+S",
  OptionD = "Option+D",
  CtrlSpace = "Ctrl+Space",
  CmdShiftSpace = "Cmd+Shift+Space",
  F5 = "F5",
}

export enum GoalLevel {
  Vision = "vision",
  Annual = "annual",
  Quarterly = "quarterly",
  Monthly = "monthly",
  Weekly = "weekly",
  Daily = "daily",
}

export enum GoalDomain {
  Productivity = "productivity",
  Performance = "performance",
  Health = "health",
  Influence = "influence",
  Growth = "growth",
}

export enum ThemeMode {
  Night = "dark",
  Paper = "light",
  System = "system",
}

export enum HostPlatform {
  Web = "web",
  TauriMacos = "tauri-macos",
  TauriLinux = "tauri-linux",
  TauriIos = "tauri-ios",
}

export enum VpnConnectivityState {
  Connected = "connected",
  TailscaleOffline = "tailscale_offline",
  SidestoreRefreshSuspected = "sidestore_refresh_suspected",
  HostUnreachable = "host_unreachable",
}

export interface VpnConnectivityStatus {
  state: VpnConnectivityState;
  tailscale_interface_up: boolean;
  other_vpn_active: boolean;
  backend_reachable: boolean;
  detail: string;
}

export interface MobilePairingSummary {
  configured: boolean;
  origin: string | null;
  pairing_id_prefix: string | null;
}

export enum AudioOwnership {
  Native = "native",
  WebFallback = "web-fallback",
}

export enum MessageKind {
  User = "user",
  Agent = "agent",
  Tool = "tool",
  Status = "status",
  Proactive = "proactive",
  Approval = "approval",
  Clarification = "clarification",
  Error = "error",
}

export interface ToolStreamCard {
  id: string;
  toolName: string;
  summary: string;
  stepNumber?: number;
  status: "running" | "done" | "error";
}

export interface PixelMessage {
  id: string;
  kind: MessageKind;
  content: string;
  timestamp: number;
  sessionId?: string | null;
  toolCard?: ToolStreamCard;
  toolName?: string;
  approvalId?: string;
  riskLevel?: string;
  requiredPermissions?: string[];
  question?: string;
  reason?: string | null;
  options?: string[];
  turnId?: string | null;
  step?: number;
  category?: string;
  code?: string;
  recoveryAction?: string;
  settingsSection?: string;
}

export interface PendingApprovalItem {
  id: string;
  tool_name: string;
  risk_level: string;
  summary?: string | null;
  session_id?: string | null;
  required_permissions?: string[];
}

export interface SessionSummary {
  id: string;
  title: string;
  updated_at: string;
  last_message: string | null;
}

export interface GoalNode {
  id: string;
  title: string;
  level: string;
  domain: string;
  status: string;
  progress?: number;
  revision?: number;
  children?: GoalNode[];
}

export interface GoalDashboardStats {
  active_count?: number;
  completed_count?: number;
  by_domain?: Record<string, number>;
}

export interface GuardianOpportunity {
  id: string;
  title?: string;
  summary?: string;
  status: string;
  goal_id?: string | null;
  revision?: number;
  goal_revision?: number;
  created_at?: string;
}

export interface CoachRhythmSnapshot {
  morning_checkin_time?: string | null;
  evening_checkin_time?: string | null;
  paused?: boolean;
}

export interface CoachMorningFocus {
  headline?: string;
  focus?: string;
  summary?: string;
}

export interface MemoryRecordItem {
  id: string;
  kind: string;
  summary?: string | null;
  content?: string;
  status: string;
  confidence?: number;
  importance?: number;
  pinned?: boolean;
  is_pinned?: boolean;
  updated_at?: string;
}

export enum DreamingSuggestionDisposition {
  Pending = "pending",
  Drafted = "drafted",
  Dismissed = "dismissed",
}

export enum DreamingSuggestionAction {
  Draft = "draft",
  Dismiss = "dismiss",
}

export interface DreamingCapabilitySuggestion {
  target_type: string;
  objective: string;
  rationale: string;
  suggestion_digest: string;
  disposition: DreamingSuggestionDisposition;
  proposal_id?: string | null;
  draft_handle?: string | null;
}

export interface DreamingStatusSnapshot {
  has_run: boolean;
  episode_id: string | null;
  last_run_at: string | null;
  summary: string | null;
  sources: Record<string, number>;
  stored_count: number;
  created_count: number;
  merged_count: number;
  capability_suggestions: DreamingCapabilitySuggestion[];
  screen_evidence_included?: boolean;
  github_evidence_included?: boolean;
}

export interface MemoryAuditReceiptItem {
  id?: string;
  event_type: string;
  summary?: string;
  created_at?: string;
  timestamp?: string;
  actor?: string;
}

export interface TaskMemoryProposalItem {
  proposal_id: string;
  schema_version?: string;
  status: string;
  memory_kind?: string | null;
  preview_text?: string | null;
  reason_code?: string | null;
  preferred_capability_id?: string | null;
  created_at?: string | null;
}

export enum CommunicationTonePreset {
  CalmDirect = "calm_direct",
  WarmCoach = "warm_coach",
  LightRpgCompanion = "light_rpg_companion",
}

export enum StarterPackAvailability {
  Ready = "ready",
  Partial = "partial",
  Blocked = "blocked",
}

export enum StarterPackInstallItemType {
  Skill = "skill",
  McpServer = "mcp_server",
}

export interface UserProfileSnapshot {
  name?: string | null;
  onboarding_completed?: boolean;
  soul_sections?: Record<string, string>;
  soul_text?: string;
  soul_revision?: string | null;
  communication_tone_preset?: CommunicationTonePreset | null;
}

export interface StarterPackInstallItemStatus {
  name: string;
  type: StarterPackInstallItemType;
  installed: boolean;
  availability: string;
  blocked_reason?: string | null;
}

export interface StarterPackBlockedEntry {
  name: string;
  availability?: string;
  missing_tools?: string[];
  missing_skills?: string[];
}

export interface StarterPackItem {
  name: string;
  label: string;
  description: string;
  sample_prompt?: string;
  skills: string[];
  workflows: string[];
  install_items: string[];
  ready_skills?: string[];
  ready_workflows?: string[];
  ready_install_items?: string[];
  missing_install_items?: string[];
  install_item_statuses?: StarterPackInstallItemStatus[];
  blocked_skills?: StarterPackBlockedEntry[];
  blocked_workflows?: StarterPackBlockedEntry[];
  availability: StarterPackAvailability;
}

export interface MemoryProviderSummaryItem {
  name: string;
  provider_kind: string;
  runtime_state?: string;
  capabilities?: string[];
  configured?: boolean;
}

export interface FactProposalItem {
  id: string;
  entity_name?: string;
  predicate: string;
  value_text: string;
  revision: number;
  preview_digest: string;
  status: string;
}

export interface CoachJournalItem {
  record: {
    id: string;
    type: string;
    title: string;
    status: string;
    updated_at?: number;
  };
}

export interface EndOfDayReportItem {
  episode_id: string;
  title?: string;
  date?: string;
  report_date?: string;
  created_at?: string;
  body?: string;
  summary?: Record<string, unknown>;
}

export interface McpServerStatus {
  url?: string;
  description?: string;
  enabled: boolean;
  connected?: boolean;
  tool_count?: number;
  managed_by_mcp_host?: boolean;
}

export enum McpHostSyncState {
  Disabled = "disabled",
  SeamClosed = "seam_closed",
  Connected = "connected",
  Reconnecting = "reconnecting",
  Degraded = "degraded",
}

export interface McpHostSyncStatus {
  state: McpHostSyncState | string;
  configured: boolean;
  deferred?: boolean;
  synced_server_count?: number;
  failures?: number;
  error?: string | null;
  last_sync_at?: number | null;
}

export interface PluginsConfigServerEntry {
  enabled?: boolean;
  location?: string;
  transport?: string;
  description?: string | null;
  url?: string | null;
  command?: string | null;
  cwd?: string | null;
  args?: string[];
  headers?: Record<string, string>;
  env?: Record<string, string>;
  timeout_secs?: number;
  max_output_bytes?: number;
  allow_loopback_edge?: boolean;
  memory_provider?: Record<string, unknown> | null;
}

export interface PluginsConfigStatus {
  exists: boolean;
  path?: string;
  revision?: string;
  sync_status?: McpHostSyncStatus;
  config?: {
    version?: number;
    plugins?: Array<{
      name: string;
      location?: string;
      enabled?: boolean;
      transport?: string;
    }>;
    mcp_servers?: Record<string, PluginsConfigServerEntry>;
    skills?: { dirs?: string[] };
    site_policy?: Record<string, unknown>;
  } | null;
}

export interface PluginsConfigValidationResult {
  valid: boolean;
  issues: string[];
  warnings: string[];
  config?: PluginsConfigStatus["config"];
}

export interface SkillSummary {
  name: string;
  description?: string;
  enabled: boolean;
  file_path?: string;
  requires_tools?: string[];
  permission_status?: string;
  missing_manifest_tools?: string[];
}

export interface SkillDiagnosticsPayload {
  skills: SkillSummary[];
  load_errors: Array<{ file_path?: string; message: string; phase?: string }>;
  loaded_count: number;
  error_count: number;
}

export type SkillErrorItem = string | { file_path?: string; message?: string };

export interface SkillSourcePayload {
  name: string;
  file_path: string;
  content: string;
  valid: boolean;
  errors: SkillErrorItem[];
  runtime_ready?: boolean;
  missing_tools?: string[];
}

export interface SkillValidationResult {
  valid: boolean;
  errors: SkillErrorItem[];
  runtime_ready?: boolean;
  missing_tools?: string[];
  skill?: { name?: string; description?: string };
}

export interface EdgeRuntimeStatus {
  platform: HostPlatform;
  audioOwnership: AudioOwnership;
  sttMode: SttBackendMode;
  whisperkitAvailable: boolean;
  appleSpeechAvailable: boolean;
  edgePaired: boolean;
  edgeDaemonEnabled?: boolean;
  edgeDaemonRunning: boolean;
  mcpBridgeRunning: boolean;
  backendOrigin: string;
  hotkey: string;
  lastHudPopMs: number | null;
  ttsVoice?: string;
  ttsSpeed?: number;
  voiceLanguage?: string;
  setupCompleted?: boolean;
  hasOperatorSession?: boolean;
  hotkeyRegistered?: boolean;
  hotkeyError?: string | null;
  micPermission?: PermissionState | string;
  speechPermission?: PermissionState | string;
}

export interface HudConfig {
  hotkey: string;
  sttMode: SttBackendMode;
  autoSpeak: boolean;
  backendOrigin: string;
  ttsVoice?: string;
  ttsSpeed?: number;
  voiceLanguage?: string;
  edgeDaemonEnabled?: boolean;
  setupCompleted?: boolean;
}

export enum AttentionSourceKind {
  GuardianInbox = "guardian_inbox",
  ProgrammeDigest = "programme_digest",
  GuardianOpportunity = "guardian_opportunity",
  CoachCheckin = "coach_checkin",
}

export enum GuardianInboxActionKind {
  AcceptFollowup = "accept_followup",
  Snooze = "snooze",
  Dismiss = "dismiss",
}

export enum CheckinFinishOutcome {
  Sent = "sent",
  Ambiguous = "ambiguous",
  NotStarted = "not_started",
}

export interface AttentionItem {
  id: string;
  source_kind: AttentionSourceKind;
  title: string;
  summary: string;
  state: string;
  revision: number;
  created_at?: string | null;
  updated_at?: string | null;
  available_actions: string[];
  kind?: string;
  day?: string;
}

export interface AttentionProjection {
  items: AttentionItem[];
  unread_count: number;
  counts_by_source: Record<string, number>;
  degraded_sources: string[];
}

export interface CheckinClaim {
  kind: "morning" | "evening";
  day: string;
  receipt: string;
}

export interface CapturePreview {
  capture_token: string;
  app_name: string;
  window_title: string;
  byte_len: number;
  data_url: string;
}

export interface OfflineVoiceDraft {
  client_msg_id: string;
  session_id?: string | null;
  text: string;
  created_at_epoch: number;
}

export interface VocabularyConfig {
  terms: string[];
  replacements: Record<string, string>;
}

export interface VoiceEventPayload {
  state: CompanionState;
  rms: number;
  partialTranscript?: string | null;
  finalTranscript?: string | null;
  error?: string | null;
}

export enum SettingsSection {
  General = "general",
  Model = "model",
  Checkup = "checkup",
  Security = "security",
  Audit = "audit",
  Grants = "grants",
  Devices = "devices",
  Connectors = "connectors",
  Forgejo = "forgejo",
  Integrations = "integrations",
  Policies = "policies",
  Mcp = "mcp",
}

export enum PermissionState {
  NotDetermined = "not_determined",
  Granted = "granted",
  Denied = "denied",
  Restricted = "restricted",
  Unsupported = "unsupported",
}

export enum SystemSettingsPane {
  Microphone = "microphone",
  Speech = "speech",
  Camera = "camera",
  Accessibility = "accessibility",
  Notifications = "notifications",
  General = "general",
}

export enum CheckupStatus {
  Ok = "ok",
  Warn = "warn",
  Fail = "fail",
}

export enum CheckupActionKind {
  OpenSetup = "open_setup",
  OpenModelSettings = "open_model_settings",
  OpenArmory = "open_armory",
  OpenSettings = "open_settings",
  RetryCheckup = "retry_checkup",
  None = "none",
}

export interface CheckupRow {
  id: string;
  label: string;
  status: CheckupStatus | string;
  summary: string;
  action: CheckupActionKind | string;
  action_label?: string | null;
}

export interface CheckupReport {
  overall_status: CheckupStatus | string;
  generated_at: string;
  rows: CheckupRow[];
  technical_details?: Record<string, unknown>;
}

export interface VoiceMetadataItem {
  id: string;
  label: string;
  accent: string;
  tone: string;
  primary_locale: string;
  supported_locales: string[];
}

export enum WorkBoardStatus {
  Triage = "triage",
  Todo = "todo",
  Ready = "ready",
  Running = "running",
  Blocked = "blocked",
  Review = "review",
  Done = "done",
  Archived = "archived",
}

export enum WorkBoardAction {
  Promote = "promote",
  Block = "block",
  Unblock = "unblock",
  Retry = "retry",
  Cancel = "cancel",
  Pause = "pause",
  Resume = "resume",
  Archive = "archive",
  RequestReview = "request_review",
  RequestChanges = "request_changes",
  CompleteReview = "complete_review",
}

export interface WorkBoardTaskSummary {
  task_id: string;
  title: string;
  body?: string;
  goal_id: string;
  goal_revision?: number;
  status: WorkBoardStatus | string;
  task_revision: number;
  block_kind?: string | null;
  recovered_read_only?: boolean;
  capability_id?: string | null;
  input_artifact_id?: string | null;
  repository_review?: {
    repository_job_id?: string;
    job_id?: string;
    status?: string;
    [key: string]: unknown;
  } | null;
}

export enum WorkBoardCreateMode {
  BoardTask = "board-task",
  GeneralTask = "describe",
  ResearchDossier = "research",
  DocumentCompare = "document-compare",
}

export enum DocumentOutputSlot {
  Report = "report",
  Csv = "csv",
  Manifest = "manifest",
}

export enum TaskMethodReviewAction {
  Accept = "accept",
  Reject = "reject",
  Activate = "activate",
  Disable = "disable",
  Rollback = "rollback",
  Delete = "delete",
}

export enum RepoSourceRecoveryAction {
  ReconcileOriginalCleanup = "reconcile_original_cleanup",
  SettleOriginalHostBootCleanup = "settle_original_host_boot_cleanup",
}

export interface WorkBoardTaskTypeItem {
  id: string;
  label: string;
  description: string;
  capability_id?: string | null;
  available: boolean;
  unavailable_reason?: string | null;
}

export interface ResearchDossierSnapshot {
  task_id: string;
  task_revision: number;
  status: string;
  phase?: string | null;
  recoverable?: boolean;
  cancel_available?: boolean;
  report_available?: boolean;
  no_learning?: boolean;
  semantic_truth_verified?: boolean;
  costs?: Record<string, unknown> | null;
}

export interface DocumentComparisonSnapshot {
  task_id: string;
  task_revision: number;
  attempt_id?: string;
  job_id?: string;
  status: string;
  reason_code?: string | null;
  deadline_at?: string;
  attempt_count?: number;
  max_attempts?: number;
  cleanup_proven?: boolean;
  recoverable?: boolean;
  retryable?: boolean;
  quiescence_recorded?: boolean;
  cancel_requested?: boolean;
  report_available?: boolean;
  no_learning?: boolean;
  recovery_limit?: string;
  message?: string;
}

export interface RepoRepairPosture {
  kind?: string;
  profile?: string;
  isolation_claim?: string;
  network_isolation?: string;
  resource_enforcement?: string;
  host_access?: string;
  isolation_variant?: string;
  isolation_bwrap_sha256?: string;
  isolation_probe_sha256?: string;
  isolation_runtime_roots?: string;
  isolation_unavailable_reason?: string | null;
}

export interface RepoRepairSnapshot {
  job_id?: string;
  revision?: number;
  status?: string;
  executor_kind?: string;
  executor_profile?: string;
  executor_posture?: RepoRepairPosture | null;
  source_packet?: {
    packet_id?: string;
    state?: string;
    repository_ref?: string;
    base_snapshot_sha256?: string;
    source_manifest_sha256?: string;
    artifact_sha256?: string;
    revision?: number;
  } | null;
  egress?: {
    effective_profile_id?: string;
    effective_upstream?: string;
    effective_model_id?: string;
    [key: string]: unknown;
  } | null;
  repository_review?: {
    iteration_index?: number;
    iteration_id?: string;
    preparation_digest?: string;
    contact_state?: string;
    [key: string]: unknown;
  } | null;
  proposal?: {
    proposal_id?: string;
    revision?: number;
    approval_id?: string | null;
    status?: string;
  } | null;
  patch_proposal?: {
    proposal_id?: string;
    revision?: number;
    approval_id?: string | null;
    status?: string;
  } | null;
  approval?: {
    id?: string;
    approval_id?: string;
    status?: string;
  } | null;
  source_recovery?: Record<string, unknown> | null;
  recovery_action?: string | null;
}

export interface RepoRepairSourcePreview {
  job_id: string;
  status?: string;
  revision?: number;
  recovery_action?: string;
  repository_review?: {
    iteration_index?: number;
    iteration_id?: string;
    preparation_digest?: string;
    contact_state?: string;
  } | null;
  source_packet?: {
    packet_id?: string;
    repository_ref?: string;
    source_manifest_sha256?: string;
    artifact_sha256?: string;
    selected_files?: Array<{ path?: string; size_bytes?: number; sha256?: string; text?: string }>;
  } | null;
  egress?: {
    runtime_path?: string;
    effective_profile_id?: string;
    effective_upstream?: string;
    effective_model_id?: string;
    provider_plaintext_disclosure?: string;
    request_body?: { model?: string; [key: string]: unknown };
    request_body_digest?: string;
    request_route_digest?: string;
    egress_envelope_digest?: string;
    diagnostics_digest?: string;
    diagnostics?: unknown;
    redaction_version?: string;
    [key: string]: unknown;
  } | null;
}

export interface SaveMethodParameterOffer {
  offer_id: string;
  name?: string;
  [key: string]: unknown;
}

export interface SaveMethodEligibility {
  task_id: string;
  expected_revision: number;
  eligible: boolean;
  reason_code?: string | null;
  source_attempt?: string | null;
  parameter_offers?: SaveMethodParameterOffer[];
  behavior_changed?: boolean;
  quality_evidence?: string;
}

export interface TaskMethodSnapshot {
  proposal_id: string;
  status: string;
  expected_revision: number;
  artifact_digest?: string;
  digest?: string;
  scope_digest?: string;
  configured_baseline?: boolean;
  active_binding?: Record<string, unknown> | null;
}

export interface WorkBoardTaskDetail extends WorkBoardTaskSummary {
  attempts?: Array<{ attempt_id?: string; status?: string; workflow_run_id?: string }>;
  parents?: string[];
  children?: string[];
}

export interface AuditEventItem {
  id?: string | number;
  session_id?: string | null;
  actor?: string;
  event_type: string;
  tool_name?: string | null;
  risk_level?: string | null;
  summary?: string;
  created_at?: string;
}

export interface EffectiveGrantItem {
  grant_id: string;
  kind?: string;
  label?: string;
  title?: string;
  scope?: string;
  status?: string;
  revision?: number;
  controls?: string[];
}

export interface VaultKeyItem {
  key: string;
  created_at?: string;
  updated_at?: string;
}

export interface PairedDeviceItem {
  id: string;
  kind: "coach_phone" | "desktop_daemon" | "node";
  label: string;
  state: string;
  detail?: string;
}
